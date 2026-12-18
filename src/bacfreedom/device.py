"""BAC0-compatible facade for an independent virtual BACnet application.

The BAC0 Lite I/O mixins are reused; its IPv4 constructor and global task
shutdown are deliberately not used for virtual devices.
"""

from __future__ import annotations

import asyncio
import inspect
import shlex
import weakref
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypeVar

from BAC0.core.functions.TimeSync import TimeHandler
from BAC0.core.io.IOExceptions import ApplicationNotStarted
from BAC0.scripts.Base import LocalObjects
from BAC0.scripts.Lite import Lite
from bacpypes3.basetypes import PropertyIdentifier
from bacpypes3.local.analog import AnalogValueObject
from bacpypes3.local.binary import BinaryValueObject
from bacpypes3.object import DeviceObject, NetworkPortObject, Object
from bacpypes3.pdu import (
    Address,
    GlobalBroadcast,
    IPv4Address,
    LocalBroadcast,
    LocalStation,
    RemoteBroadcast,
)
from bacpypes3.primitivedata import Null, ObjectIdentifier

from .identity import DeviceIdentity

if TYPE_CHECKING:
    from .lab import Lab
    from .transport import _ManagedApplication

_ObjectT = TypeVar("_ObjectT", bound=Object)


def build_write_request(args: str):
    """Parse the BAC0 write form, including multioctet BACnet MAC addresses.

    BAC0's upstream regex accepts only decimal routed MACs. Parse the address
    separately with BACpypes so ``2000:0x000101`` remains a valid destination.
    """
    tokens = shlex.split(args)
    if len(tokens) < 4:
        raise ValueError(
            "write expects address object[:instance] property value [index] [priority]"
        )
    address = Address(tokens.pop(0))
    if not (address.is_localstation or address.is_remotestation):
        raise ValueError("WriteProperty requires an individual device address")
    obj = tokens.pop(0)
    if ":" in obj:
        obj_type, instance = obj.rsplit(":", 1)
    else:
        obj_type, instance = obj, tokens.pop(0)
    if len(tokens) not in (2, 3, 4):
        raise ValueError("write expects property value [index] [priority]")
    prop, value, *optional = tokens
    if obj_type.startswith("@obj_"):
        obj_type = obj_type[5:]
    if prop.startswith("@prop_"):
        prop = prop[6:]
    oid = ObjectIdentifier((int(obj_type) if obj_type.isdecimal() else obj_type, int(instance)))
    pid = PropertyIdentifier(int(prop) if prop.isdecimal() else prop)
    index = None if not optional or optional[0] == "-" else int(optional[0])
    priority = int(optional[1]) if len(optional) == 2 else None
    if index is not None and index < 0:
        raise ValueError("array index must be nonnegative")
    if priority is not None and not 1 <= priority <= 16:
        raise ValueError("priority must be 1 to 16")
    return address, oid, pid, Null(()) if value == "null" else value, index, priority


class VirtualDevice(Lite):
    """One device, one object namespace, one transaction stack, no UDP socket."""

    def __init__(self, lab: Lab, app: _ManagedApplication, identity: DeviceIdentity):
        from .factory import ObjectFactory

        # Do not call Lite/Base.__init__: they bind a new IPv4 socket and register
        # process-wide background jobs. Keep all ownership within this instance.
        self._lab = lab
        self.app = app
        self.identity = identity
        self.localIPAddr = IPv4Address(identity.endpoint)
        self.networkNumber = identity.network
        self.Boid = identity.device_id
        self.localObjName = str(app.device_object.objectName)
        self.this_application = SimpleNamespace(
            app=app,
            localIPAddr=self.localIPAddr,
            _learnedNetworks={identity.network},
            bdt=[],
        )
        self.local_objects = LocalObjects(self)
        self.objects = ObjectFactory(self)
        self.timehandler = TimeHandler("UTC")
        self.response = None
        self.discoveredDevices = {}
        self._registered_devices = weakref.WeakValueDictionary()
        self._points_to_trend = weakref.WeakValueDictionary()
        self._ric = {}
        self.subscription_contexts = {}
        self._running_cov_tasks = {}
        self._next_cov_id = 0
        self._owned_tasks: set[asyncio.Task] = set()
        self.database = None
        self.bokehserver = False
        self._initialized = True
        self._started = True
        self._stopped = False
        self._closing = False

    @property
    def address(self) -> str:
        return self.identity.address

    @property
    def endpoint(self) -> str:
        return self.identity.endpoint

    @property
    def closed(self) -> bool:
        return self._stopped

    @property
    def tasks(self) -> list[asyncio.Task]:
        return list(self._owned_tasks)

    @property
    def cov_tasks(self):
        return dict(self._running_cov_tasks)

    def _ensure_open(self) -> None:
        if not self._started or self._closing:
            raise ApplicationNotStarted("virtual device is closed")
        self._lab._check_loop()

    def _spawn(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._owned_tasks.add(task)

        def done(finished):
            self._owned_tasks.discard(finished)
            if not finished.cancelled() and (error := finished.exception()) is not None:
                self._log.error("Virtual device background operation failed: %s", error)

        task.add_done_callback(done)
        return task

    def add_object(self, obj: _ObjectT, *, writable: bool = True) -> _ObjectT:
        """Register and return the supplied BAC0/BACpypes3 object unchanged.

        By default the object's own write behavior applies. Pass writable=False
        to deny remote writes while retaining the native local API.
        """
        self._ensure_open()
        if isinstance(obj, (DeviceObject, NetworkPortObject)):
            raise ValueError("device and network-port objects are owned by the lab")
        if getattr(obj, "_app", None) is not None:
            raise ValueError(
                "object already belongs to an application; construct a separate object"
            )
        self.app.add_object(obj, writable=writable)
        return obj

    def add_analog_value(
        self, name, instance, value, *, units="noUnits", writable=True
    ) -> AnalogValueObject:
        return self.objects.analog_value(
            name, value, instance=instance, units=units, writable=writable
        )

    def add_binary_value(self, name, instance, value, *, writable=True) -> BinaryValueObject:
        return self.objects.binary_value(name, value, instance=instance, writable=writable)

    def __getitem__(self, key):
        if isinstance(key, tuple):
            key = ObjectIdentifier(key)
        return self.local_objects[key]

    def _destination(self, address):
        self._ensure_open()
        address = Address(address) if isinstance(address, str) else address
        # A reply from a neighbour on the same VLAN has no SNET/SADR: it is a
        # LocalStation. Use the same form for transaction/Who-Is/cache keys.
        if address.is_remotestation and address.addrNet == self.identity.network:
            return LocalStation(address.addrAddr)
        return address

    def build_rp_request(self, args, arr_index=None, vendor_id=0, bacoid=None):
        address, *request = super().build_rp_request(args, arr_index, vendor_id, bacoid)
        return self._destination(address), *request

    async def build_rpm_request(self, args, vendor_id=0):
        args = [str(self._destination(args[0])), *args[1:]]
        return await super().build_rpm_request(args, vendor_id)

    async def build_rpm_request_from_regex(self, args, vendor_id=0):
        address, *request = await super().build_rpm_request_from_regex(args, vendor_id)
        return self._destination(address), *request

    async def build_rpm_request_from_dict(self, request_dict, vendor_id=0):
        request_dict = dict(request_dict, address=str(self._destination(request_dict["address"])))
        return await super().build_rpm_request_from_dict(request_dict, vendor_id)

    def build_wp_request(self, args, vendor_id=0):
        address, *request = build_write_request(args)
        return self._destination(address), *request

    async def _write(self, args):
        self._ensure_open()
        return await self.app.write_property(*self.build_wp_request(args))

    def write(self, args) -> asyncio.Task:
        """Schedule a write; the returned task can also be awaited for completion."""
        self._ensure_open()
        return self._spawn(self._write(args))

    async def _i_am(self):
        self._ensure_open()
        result = self.app.i_am(address=LocalBroadcast())
        if inspect.isawaitable(result):
            await result

    def i_am(self) -> asyncio.Task:
        self._ensure_open()
        return self._spawn(self._i_am())

    def discover(self, networks="known", limits=(0, 4194303), global_broadcast=False, reset=False):
        self._ensure_open()
        return self._spawn(self._discover(networks, limits, global_broadcast, reset=reset))

    async def _discover(
        self, networks="known", limits=(0, 4194303), global_broadcast=False, timeout=3, reset=False
    ):
        self._ensure_open()
        if reset:
            self.discoveredDevices = {}
        if global_broadcast:
            destinations = [GlobalBroadcast()]
        elif networks == "known":
            destinations = [RemoteBroadcast(number) for number in self._lab.networks]
        elif isinstance(networks, int):
            destinations = [RemoteBroadcast(networks)]
        elif networks:
            destinations = [RemoteBroadcast(number) for number in networks]
        else:
            destinations = [LocalBroadcast()]
        replies = await asyncio.gather(
            *(
                self.app.who_is(
                    low_limit=limits[0], high_limit=limits[1], address=address, timeout=timeout
                )
                for address in destinations
            )
        )
        for group in replies:
            for iam in group:
                source = iam.pduSource
                number = source.addrNet if source.is_remotestation else self.identity.network
                self.discoveredDevices[str(iam.iAmDeviceIdentifier)] = {
                    "object_instance": iam.iAmDeviceIdentifier,
                    "address": source,
                    "network_number": {number},
                    "vendor_id": iam.vendorID,
                    "vendor_name": "unknown",
                }
                self.this_application._learnedNetworks.add(number)
        return self.discoveredDevices

    def cov(self, address, objectID, lifetime=900, confirmed=False, callback=None):
        """Subscribe with an owned task so closing a device cannot stop its peers."""
        self._ensure_open()
        self._next_cov_id += 1
        identifier = self._next_cov_id

        async def receive():
            subscription = self.app.change_of_value(
                self._destination(address),
                ObjectIdentifier(objectID),
                identifier,
                confirmed,
                lifetime,
            )
            try:
                await subscription.__aenter__()
                while True:
                    prop, value = await subscription.get_value()
                    if callback is not None:
                        result = callback(property_identifier=prop, property_value=value)
                        if inspect.isawaitable(result):
                            await result
            finally:
                context_key = (subscription.address, identifier)
                if context_key in self.app._cov_contexts:
                    # Upstream __aexit__ skips the unsubscribe on CancelledError.
                    # Gracefully exit even when this owned receiver is cancelled.
                    try:
                        await asyncio.wait_for(subscription.__aexit__(None, None, None), 2)
                    except Exception as error:
                        self._log.debug("COV unsubscribe did not complete: %s", error)

        task = self._spawn(receive())
        self._running_cov_tasks[identifier] = task
        task.add_done_callback(lambda _: self._running_cov_tasks.pop(identifier, None))
        return identifier

    def cancel_cov(self, task_id):
        task = self._running_cov_tasks.pop(task_id, None)
        if task is not None:
            task.cancel()

    async def _shutdown(self):
        if self._stopped:
            return
        self._closing = True
        errors = []
        try:
            tasks = tuple(self._owned_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            # A failing registered handle must not leave other owned handles
            # running or leave this facade falsely marked as connected.
            for remote in tuple(self.registered_devices):
                try:
                    await remote._disconnect()
                except BaseException as error:
                    errors.append(error)
        finally:
            self._registered_devices.clear()
            self._running_cov_tasks.clear()
            self._started = False
            self._initialized = False
            self._stopped = True
        if errors:
            raise errors[0]

    async def aclose(self):
        await self._lab.remove_device(self)

    async def _disconnect(self):
        await self.aclose()

    def disconnect(self) -> asyncio.Task:
        return asyncio.create_task(self.aclose())

    async def __aenter__(self):
        self._ensure_open()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.aclose()

    def __repr__(self):
        return f"VirtualDevice({self.Boid}, {self.address!r}, via={self.endpoint!r})"
