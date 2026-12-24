"""BAC0-compatible facade for an independent virtual BACnet application.

The BAC0 Lite I/O mixins are reused; its IPv4 constructor and global task
shutdown are deliberately not used for virtual devices.
"""

from __future__ import annotations

import asyncio
import inspect
import shlex
import weakref
from collections.abc import Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from itertools import chain
from math import isfinite
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar

from BAC0.core.functions.TimeSync import TimeHandler
from BAC0.core.io.IOExceptions import ApplicationNotStarted
from BAC0.scripts.Base import LocalObjects
from BAC0.scripts.Lite import Lite
from bacpypes3.basetypes import PropertyIdentifier
from bacpypes3.local.analog import AnalogValueObject
from bacpypes3.local.binary import BinaryValueObject
from bacpypes3.object import AccumulatorObject, DeviceObject, NetworkPortObject, Object
from bacpypes3.pdu import (
    Address,
    GlobalBroadcast,
    IPv4Address,
    LocalBroadcast,
    LocalStation,
    RemoteBroadcast,
)
from bacpypes3.primitivedata import Null, ObjectIdentifier, Unsigned

from ._changes import ChangeCallback, ValueListener
from ._worker import caller_callback, caller_future, on_worker, scheduled
from .identity import DeviceIdentity
from .objects import validate_count

if TYPE_CHECKING:
    from .lab import Lab
    from .transport import _ManagedApplication

_ObjectT = TypeVar("_ObjectT", bound=Object)
_LocalPoint = Object | str | tuple[str | int, int]
PointSelection = _LocalPoint | list[_LocalPoint] | tuple[_LocalPoint, ...]


def _require_present_value(point: Object) -> None:
    if not isinstance(point, Object):
        raise TypeError("pass a registered BAC0 or BACpypes3 object")
    if point.get_property_type(PropertyIdentifier.presentValue) is None:
        raise ValueError(f"{point.objectIdentifier} has no presentValue")


def _point_value(obj: Object, value: Any) -> Any:
    """Use each native property's cast and respect configured counter and state limits."""
    if isinstance(obj, AccumulatorObject) and obj.maxPresValue is not None:
        validate_count(value, obj.maxPresValue, str(obj.objectName))
    datatype = obj.get_property_type(PropertyIdentifier.presentValue)
    try:
        converted = value if isinstance(value, datatype) else datatype(datatype.cast(value))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid presentValue for {obj.objectName!r}: {exc}") from exc
    states = getattr(obj, "numberOfStates", None)
    if states is not None and not 1 <= converted <= states:
        raise ValueError(f"{obj.objectName}: state must be between 1 and {states}")
    return converted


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

    # Enter the owner loop before BAC0 looks up devices or creates requests.
    read = on_worker(Lite.read)
    readMultiple = on_worker(Lite.readMultiple)
    readRange = on_worker(Lite.readRange)
    read_priority_array = on_worker(Lite.read_priority_array)
    read_weeklySchedule = on_worker(Lite.read_weeklySchedule)
    who_is = on_worker(Lite.who_is)
    whohas = on_worker(Lite.whohas)
    iam = on_worker(Lite.iam)
    whois_router_to_network = on_worker(Lite.whois_router_to_network)
    use_router = on_worker(Lite.use_router)
    what_is_network_number = on_worker(Lite.what_is_network_number)
    init_routing_table = on_worker(Lite.init_routing_table)
    register_device = on_worker(Lite.register_device)
    unregister_device = on_worker(Lite.unregister_device)
    get_device_by_id = on_worker(Lite.get_device_by_id)
    sim = on_worker(Lite.sim)
    release = on_worker(Lite.release)
    out_of_service = on_worker(Lite.out_of_service)
    is_out_of_service = on_worker(Lite.is_out_of_service)
    force_reliability = on_worker(Lite.force_reliability)

    def __init__(self, lab: Lab, app: _ManagedApplication, identity: DeviceIdentity):
        from .factory import ObjectFactory

        # Do not call Lite/Base.__init__: they bind a new IPv4 socket and register
        # process-wide background jobs. Keep all ownership within this instance.
        self._lab = lab
        self._worker = app._worker = lab._worker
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
        self._next_change_id = 0
        self._owned_tasks: set[asyncio.Task] = set()
        self._pulse_remainders: weakref.WeakKeyDictionary[
            AccumulatorObject, tuple[Unsigned, int, int, int]
        ] = weakref.WeakKeyDictionary()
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
    def tasks(self) -> list[asyncio.Future | Future]:
        worker = self._worker
        if worker is None or worker.owner:
            return list(self._owned_tasks)
        if self.closed:
            return []
        return [
            caller_future(f)
            for f in worker.call(lambda: [worker.observe(task) for task in self._owned_tasks])
        ]

    @property
    def cov_tasks(self):
        worker = self._worker
        if worker is None or worker.owner:
            return dict(self._running_cov_tasks)
        if self.closed:
            return {}
        futures = worker.call(
            lambda: {key: worker.observe(task) for key, task in self._running_cov_tasks.items()}
        )
        return {key: caller_future(f) for key, f in futures.items()}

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

    @on_worker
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

    def add_accumulator(
        self, name: str, instance: int | None = None, value: int = 0, **properties: Any
    ) -> AccumulatorObject:
        return self.objects.accumulator(name, value, instance=instance, **properties)

    @on_worker
    def __getitem__(self, key):
        if isinstance(key, tuple):
            key = ObjectIdentifier(key)
        return self.local_objects[key]

    def _local_point(self, point: _LocalPoint) -> Object:
        self._ensure_open()
        if isinstance(point, (str, tuple)):
            point = self.objects[point]
        _require_present_value(point)
        if self.app.get_object_id(point.objectIdentifier) is not point:
            raise ValueError("point is not registered on this device")
        return point

    @on_worker
    def get_value(self, point: _LocalPoint) -> Any:
        """Read this device's current native presentValue without network traffic."""
        return self._local_point(point).presentValue

    def _select_points(self, selection: PointSelection | None) -> tuple[Object, ...]:
        self._ensure_open()
        if selection is None:
            return self.objects.points()
        # BACnet identifiers are also pairs. A tuple of two names or native
        # points, including the return value of many(), is a group.
        if isinstance(selection, tuple) and len(selection) == 2 and isinstance(selection[1], int):
            return (self._local_point(selection),)
        if isinstance(selection, (tuple, list)):
            return tuple(
                dict.fromkeys(obj for item in selection for obj in self._select_points(item))
            )
        return (self._local_point(selection),)

    @on_worker
    def get_values(self, *points: PointSelection) -> dict[str, Any]:
        """Capture selected local values in one worker call. Omit points for all."""
        selected = self._select_points(points or None)
        return {str(obj.objectName): obj.presentValue for obj in selected}

    @on_worker
    def set_values(
        self, values: Mapping[_LocalPoint, Any] | None = None, /, **named: Any
    ) -> dict[str, Any]:
        """Resolve and convert all inputs first. Return effective values after priority resolution."""
        self._ensure_open()
        if values is not None and not isinstance(values, Mapping):
            raise TypeError("set_values expects a mapping or named values")
        prepared: dict[Object, Any] = {}
        items = () if values is None else values.items()
        for key, value in chain(items, named.items()):
            obj = self._local_point(key)
            if obj in prepared:
                raise ValueError(f"duplicate update for {obj.objectName!r}")
            prepared[obj] = _point_value(obj, value)
        for obj, value in prepared.items():
            self.set_value(obj, value)
        return {str(obj.objectName): obj.presentValue for obj in prepared}

    def on_change(self, point: PointSelection | None, callback: ChangeCallback) -> int:
        """Subscribe to effective presentValue changes as callback(point, old, new)."""
        if not callable(callback):
            raise TypeError("callback must be callable")
        if self._worker is not None and not self._worker.owner:
            return self._worker.call(self.on_change, point, caller_callback(callback, offload=True))
        points = self._select_points(point)
        if not points and point is not None:
            raise ValueError("choose at least one point or use None to watch all points")
        self._next_change_id += 1
        identifier = self._next_change_id
        listener = ValueListener(points, callback, self._spawn, follow=point is None)
        self.app._listeners[identifier] = listener
        # A subscriber loop can close independently of the device.
        listener.task.add_done_callback(lambda _: self.cancel_change(identifier))
        return identifier

    @contextmanager
    def watch(self, callback: ChangeCallback, *points: PointSelection) -> Iterator[int]:
        """Subscribe for a with-block. No selection includes points added later."""
        token = self.on_change(points or None, callback)
        try:
            yield token
        finally:
            if not self.closed:
                self.cancel_change(token, drain=True)

    @on_worker
    async def wait_for_value(
        self, point: _LocalPoint, expected: Any, *, timeout: float = 5.0
    ) -> Any:
        """Wait for a matching effective value without a polling loop on the caller."""
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")
        obj = self._local_point(point)
        expected = _point_value(obj, expected)
        current = obj.presentValue
        if current == expected:
            return current
        ready = asyncio.get_running_loop().create_future()

        def changed(_obj, _old, new):
            if not ready.done() and new == expected:
                ready.set_result(new)

        def removed(_task):
            if not ready.done():
                ready.set_exception(ApplicationNotStarted("point or device was removed"))

        token = self.on_change(obj, changed)
        try:
            self.app._listeners[token].task.add_done_callback(removed)
            return await asyncio.wait_for(ready, timeout)
        finally:
            self.cancel_change(token)

    @on_worker
    def cancel_change(self, identifier: int, *, drain: bool = False) -> None:
        """Remove a local listener. Repeated cancellation is harmless."""
        listener = self.app._listeners.pop(identifier, None)
        if listener is not None:
            listener.close(drain=drain)

    @on_worker
    def set_value(self, point: _LocalPoint, value: Any) -> None:
        """Update a local point, including simulated inputs, using its native setter."""
        obj = self._local_point(point)
        if isinstance(obj, AccumulatorObject):
            if obj.maxPresValue is not None:
                validate_count(value, obj.maxPresValue, "presentValue")
            self._pulse_remainders.pop(obj, None)
        obj.presentValue = value
        self.app._check_changes(obj)

    @on_worker
    def add_pulses(self, point: _LocalPoint, pulses: int = 1) -> Unsigned:
        """Simulate physical pulses, retaining fractional counts across calls."""
        obj = self._local_point(point)
        if not isinstance(obj, AccumulatorObject):
            raise TypeError("add_pulses requires an AccumulatorObject")
        if isinstance(pulses, bool) or not isinstance(pulses, int) or pulses < 0:
            raise ValueError("pulses must be a nonnegative integer")
        if obj.presentValue is None or obj.maxPresValue is None:
            raise ValueError("initialize presentValue and maxPresValue before adding pulses")
        if obj.outOfService or not pulses:
            return obj.presentValue

        multiplier, divisor = 1, 1
        if obj.prescale is not None:
            multiplier, divisor = obj.prescale.multiplier, obj.prescale.moduloDivide
            if not multiplier or not divisor:
                raise ValueError("prescale requires a positive multiplier and moduloDivide")

        # A native assignment (including WriteProperty) replaces the Unsigned
        # instance. Keep the fraction only while the count and ratio are intact.
        previous = self._pulse_remainders.get(obj)
        carry = 0
        if previous and previous[0] is obj.presentValue and previous[1:3] == (multiplier, divisor):
            carry = previous[3]
        increment, remainder = divmod(carry + pulses * multiplier, divisor)
        obj.presentValue = (obj.presentValue + increment) % (obj.maxPresValue + 1)
        self.app._check_changes(obj)
        if remainder:
            self._pulse_remainders[obj] = (obj.presentValue, multiplier, divisor, remainder)
        else:
            self._pulse_remainders.pop(obj, None)
        return obj.presentValue

    def _peer_address(self, point: Object) -> Address:
        self._ensure_open()
        _require_present_value(point)
        app = getattr(point, "_app", None)
        device = getattr(app, "device_object", None)
        if device is None:
            raise ValueError("point is not registered on a device")
        # Both device IDs and object IDs can be reused after removal.
        try:
            owner = self._lab.get(device.objectIdentifier[1])
        except KeyError:
            raise ValueError("point is not registered in this Lab") from None
        if owner.app is not app:
            raise ValueError("point is not registered in this Lab")
        if app.get_object_id(point.objectIdentifier) is not point:
            raise ValueError("point is not registered on a device")
        if owner is self:
            raise ValueError("use get_value or set_value for a local point")
        owner._ensure_open()
        return self._destination(owner.address)

    @on_worker
    async def read_value(self, point: Object) -> Any:
        """Read an instance on another device in this Lab via BACnet ReadProperty."""
        return await self.app.read_property(
            self._peer_address(point), point.objectIdentifier, PropertyIdentifier.presentValue
        )

    @on_worker
    async def write_value(self, point: Object, value: Any, *, priority: int | None = None) -> None:
        """Write a peer's presentValue through BACnet, respecting its write permissions."""
        address = self._peer_address(point)
        if priority is not None and (
            isinstance(priority, bool) or not isinstance(priority, int) or not 1 <= priority <= 16
        ):
            raise ValueError("priority must be an integer from 1 to 16")
        if isinstance(value, Null) and (
            priority is None or getattr(point, "priorityArray", None) is None
        ):
            raise ValueError("releasing a command requires a priority and a commandable point")
        await self.app.write_property(
            address,
            point.objectIdentifier,
            PropertyIdentifier.presentValue,
            value,
            priority=priority,
        )

    async def release_value(self, point: Object, *, priority: int = 16) -> None:
        """Relinquish a peer's command at just the specified priority."""
        await self.write_value(point, Null(()), priority=priority)

    def _destination(self, address):
        self._ensure_open()
        address = Address(address) if isinstance(address, str) else address
        # A reply from a neighbour on the same VLAN has no SNET/SADR: it is a
        # LocalStation. Use the same form for transaction/Who-Is/cache keys.
        if address.is_remotestation and address.addrNet == self.identity.network:
            return LocalStation(address.addrAddr)
        return address

    @on_worker
    def build_rp_request(self, args, arr_index=None, vendor_id=0, bacoid=None):
        address, *request = super().build_rp_request(args, arr_index, vendor_id, bacoid)
        return self._destination(address), *request

    @on_worker
    async def build_rpm_request(self, args, vendor_id=0):
        args = [str(self._destination(args[0])), *args[1:]]
        return await super().build_rpm_request(args, vendor_id)

    @on_worker
    async def build_rpm_request_from_regex(self, args, vendor_id=0):
        address, *request = await super().build_rpm_request_from_regex(args, vendor_id)
        return self._destination(address), *request

    @on_worker
    async def build_rpm_request_from_dict(self, request_dict, vendor_id=0):
        request_dict = dict(request_dict, address=str(self._destination(request_dict["address"])))
        return await super().build_rpm_request_from_dict(request_dict, vendor_id)

    @on_worker
    def build_wp_request(self, args, vendor_id=0):
        address, *request = build_write_request(args)
        return self._destination(address), *request

    @on_worker
    async def _write(self, args):
        self._ensure_open()
        return await self.app.write_property(*self.build_wp_request(args))

    @scheduled
    def write(self, args) -> asyncio.Future | Future:
        """Schedule a write and return a future for completion."""
        self._ensure_open()
        return self._spawn(self._write(args))

    @on_worker
    async def _i_am(self):
        self._ensure_open()
        result = self.app.i_am(address=LocalBroadcast())
        if inspect.isawaitable(result):
            await result

    @scheduled
    def i_am(self) -> asyncio.Future | Future:
        self._ensure_open()
        return self._spawn(self._i_am())

    @scheduled
    def discover(self, networks="known", limits=(0, 4194303), global_broadcast=False, reset=False):
        self._ensure_open()
        return self._spawn(self._discover(networks, limits, global_broadcast, reset=reset))

    @on_worker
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
        if self._worker is not None and not self._worker.owner:
            return self._worker.call(
                self.cov, address, objectID, lifetime, confirmed, caller_callback(callback)
            )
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

    @on_worker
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
            for identifier in tuple(self.app._listeners):
                self.cancel_change(identifier)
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
        if self.closed:
            return
        if self._worker is None:
            await self._lab.remove_device(self)
        else:
            await self._worker.invoke(self._lab.remove_device, self)

    async def _disconnect(self):
        await self.aclose()

    @scheduled
    def disconnect(self) -> asyncio.Future | Future:
        return asyncio.create_task(self.aclose())

    @on_worker
    async def __aenter__(self):
        self._ensure_open()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.aclose()

    def __repr__(self):
        return f"VirtualDevice({self.Boid}, {self.address!r}, via={self.endpoint!r})"
