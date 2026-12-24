"""Lifecycle and identity management for devices sharing one UDP endpoint."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .device import VirtualDevice
from .discovery import _discover_networks
from .identity import (
    DeviceIdentity,
    allocate_device_id,
    parse_mac,
    validate_device_id,
    validate_network,
)
from .objects import PointDefinitions, prepare_points
from .transport import SharedTransport

if TYPE_CHECKING:
    from ._worker import Worker


class Lab:
    """A BACnet/IP router and any number of independent virtual BAC0 devices."""

    def __init__(
        self,
        ip="127.0.0.1/8",
        port=47808,
        network=2000,
        ip_network=1,
        router_device_id=4194302,
        receive_broadcast=True,
    ):
        self._worker: Worker | None = None
        self._transport = SharedTransport(
            ip=ip,
            port=port,
            network=network,
            ip_network=ip_network,
            router_device_id=router_device_id,
            receive_broadcast=receive_broadcast,
        )
        self.network = validate_network(network)
        self.ip_network = validate_network(ip_network)
        self.router_device_id = validate_device_id(router_device_id)
        self._devices: dict[int, VirtualDevice] = {}
        self._keys: dict[str, VirtualDevice] = {}
        self._routes: dict[tuple[int, bytes], VirtualDevice] = {}
        self._loop = None
        self._started = False
        self._closing = False
        self._close_lock = None
        self._close_task = None

    @property
    def endpoint(self) -> str:
        return self._transport.endpoint

    @property
    def app(self):
        return self._transport.app

    @property
    def networks(self) -> tuple[int, ...]:
        return tuple(self._transport.networks)

    @property
    def devices(self) -> tuple[VirtualDevice, ...]:
        return tuple(self._devices.values())

    def _check_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("use a Lab and its devices only on the event loop that started it")

    def _ensure_open(self):
        self._check_loop()
        if not self._started or self._closing:
            raise RuntimeError("start the Lab with 'async with Lab(...)' before creating devices")

    async def start(self):
        if self._started:
            self._ensure_open()
            return self
        self._loop = asyncio.get_running_loop()
        self._close_lock = asyncio.Lock()
        await self._transport.start()
        self.app._worker = self._worker
        self._started = True
        self._closing = False
        self._close_task = None
        return self

    def device(
        self,
        *,
        device_id=None,
        mac=None,
        name=None,
        network=None,
        key=None,
        vendor_id=999,
        description="",
        objects: PointDefinitions = (),
        strict: bool = False,
    ) -> VirtualDevice:
        self._ensure_open()
        network = self.network if network is None else validate_network(network)
        if device_id is None:
            unavailable = set(self._devices) | {self.router_device_id}
            if mac is None:
                # Avoid choosing an ID whose default MAC is already occupied by
                # a manually addressed device on this network. Length matters:
                # a one-byte MAC and a padded three-byte MAC are distinct.
                unavailable.update(
                    int.from_bytes(address, "big") - 1
                    for (number, address) in self._routes
                    if number == network and len(address) == 3
                )
            device_id = allocate_device_id(unavailable)
        else:
            device_id = validate_device_id(device_id)
        if mac is None:
            # Derived from the selected ID; explicit IDs keep stable MACs.
            mac = (device_id + 1).to_bytes(3, "big")
        mac = parse_mac(mac)
        identity = DeviceIdentity(self.endpoint, network, mac, device_id, key)
        name = f"Device-{device_id}" if name is None else name
        if not isinstance(name, str) or not name.strip() or name == "NetworkPort-1":
            raise ValueError("name must be nonempty and different from NetworkPort-1")
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        if (
            isinstance(vendor_id, bool)
            or not isinstance(vendor_id, int)
            or not 0 <= vendor_id <= 65535
        ):
            raise ValueError("vendor_id must be an integer from 0 to 65535")
        if device_id == self.router_device_id or device_id in self._devices:
            raise ValueError(f"duplicate device_id: {device_id}")
        if network == self.ip_network:
            raise ValueError("virtual network must differ from ip_network")
        if (network, mac) in self._routes:
            raise ValueError(f"duplicate BACnet address: {identity.address}")
        if key is not None and key in self._keys:
            raise ValueError(f"duplicate key: {key!r}")
        points = prepare_points(objects, names=(name, "NetworkPort-1"), strict=strict)
        app = self._transport.create_application(
            device_id=device_id,
            mac=mac,
            name=name,
            network=network,
            vendor_id=vendor_id,
            description=description,
            points=points,
        )
        device = VirtualDevice(self, app, identity)
        self._devices[device_id] = device
        self._routes[network, mac] = device
        if key is not None:
            self._keys[key] = device
        return device

    def get(self, key_or_device_id) -> VirtualDevice:
        if isinstance(key_or_device_id, str):
            return self._keys[key_or_device_id]
        if isinstance(key_or_device_id, bool) or not isinstance(key_or_device_id, int):
            raise KeyError(key_or_device_id)
        return self._devices[key_or_device_id]

    async def register_routes(self, client):
        self._ensure_open()
        await self._transport.register_routes(client)

    async def discover(self, timeout=0.3):
        """Issue real Who-Is requests from the router to every virtual network."""
        self._ensure_open()
        return await _discover_networks(self.app, self.networks, timeout)

    async def remove_device(self, device):
        self._check_loop()
        if not isinstance(device, VirtualDevice):
            device = self.get(device)
        if device._lab is not self:
            raise ValueError("device belongs to another Lab")
        await self._finish_cleanup(asyncio.create_task(self._remove_device(device)))

    @staticmethod
    async def _finish_cleanup(task):
        # Cancellation of a caller is not permission to abandon its UDP socket
        # and background tasks. Finish teardown, then propagate cancellation.
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            finally:
                raise

    async def _remove_device(self, device):
        async with self._close_lock:
            if self._devices.get(device.Boid) is not device:
                return
            try:
                await device._shutdown()
            finally:
                try:
                    await self._transport.remove_application(device.app)
                finally:
                    self._devices.pop(device.Boid, None)
                    self._routes.pop((device.identity.network, device.identity.mac), None)
                    if device.identity.key is not None:
                        self._keys.pop(device.identity.key, None)

    async def aclose(self):
        if not self._started:
            return
        self._check_loop()
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_all())
        await self._finish_cleanup(self._close_task)

    async def _close_all(self):
        errors = []
        try:
            # COV receivers send an unsubscribe during cancellation. Keep all
            # peers reachable until those requests have completed.
            receivers = [task for device in self.devices for task in device.cov_tasks.values()]
            for task in receivers:
                task.cancel()
            if receivers:
                await asyncio.gather(*receivers, return_exceptions=True)
            for device in self.devices:
                try:
                    await self._remove_device(device)
                except BaseException as error:
                    errors.append(error)
        finally:
            try:
                await self._transport.aclose()
            finally:
                self._devices.clear()
                self._keys.clear()
                self._routes.clear()
                self._started = False
        if errors:
            raise errors[0]

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.aclose()
