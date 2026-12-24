"""One exclusive BACnet/IP endpoint routing to independent virtual devices.

BACpypes3 provides the objects and services. The application manages transport
ownership, remote write permissions and teardown. This module targets
BACpypes3 0.1.1; it does not modify process-wide BACpypes settings.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import sys
import uuid
from functools import partial
from typing import Any

from bacpypes3.apdu import (
    ConfirmedRequestPDU,
    UnconfirmedRequestPDU,
    WhoIsRequest,
    WritePropertyMultipleError,
    WritePropertyMultipleRequest,
    WritePropertyRequest,
)
from bacpypes3.app import Application
from bacpypes3.basetypes import ErrorType, ObjectPropertyReference, PropertyIdentifier
from bacpypes3.comm import ApplicationServiceElement, Server, bind
from bacpypes3.errors import InvalidTag, PropertyError
from bacpypes3.ipv4.bvll import BVLLCodec
from bacpypes3.ipv4.service import BIPNormal, UDPMultiplexer
from bacpypes3.local.device import DeviceObject
from bacpypes3.local.networkport import NetworkPortObject
from bacpypes3.npdu import NPDU
from bacpypes3.object import AccumulatorObject, Object
from bacpypes3.pdu import PDU, Address, IPv4Address, LocalBroadcast, LocalStation, RemoteStation
from bacpypes3.primitivedata import ObjectIdentifier, ObjectType, Unsigned
from bacpypes3.service.device import WHO_HAS_TIMEOUT, WHO_IS_TIMEOUT
from bacpypes3.vlan import VirtualNetwork

from ._broadcast import BroadcastTransport
from ._changes import ValueListener, has_value
from ._worker import Worker, on_worker, scheduled


def _integer(value: int, minimum: int, maximum: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return value


def _cancel_handle(owner: Any, name: str) -> None:
    handle = getattr(owner, name, None)
    if handle is not None:
        handle.cancel()


_DEVICE_IDENTITY = frozenset({PropertyIdentifier.objectIdentifier, PropertyIdentifier.objectName})
_PORT_IDENTITY = _DEVICE_IDENTITY | {
    PropertyIdentifier.networkType,
    PropertyIdentifier.protocolLevel,
    PropertyIdentifier.networkNumber,
    PropertyIdentifier.networkNumberQuality,
    PropertyIdentifier.networkInterfaceName,
    PropertyIdentifier.macAddress,
    PropertyIdentifier.ipAddress,
    PropertyIdentifier.ipSubnetMask,
    PropertyIdentifier.bacnetIPUDPPort,
    PropertyIdentifier.bacnetIPMode,
}


class _ManagedApplication(Application):
    """Application with locally owned send tasks and deterministic teardown."""

    _worker: Worker | None = None
    _router: SharedTransport | None = None
    read_property = on_worker(Application.read_property)
    write_property = on_worker(Application.write_property)
    read_property_multiple = on_worker(Application.read_property_multiple)
    read_object_list = on_worker(Application.read_object_list)
    read_range = on_worker(Application.read_range)
    i_am = on_worker(Application.i_am)
    get_object_id = on_worker(Application.get_object_id)
    get_object_name = on_worker(Application.get_object_name)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._owned_tasks: set[asyncio.Task] = set()
        self._read_only: set[Object] = set()
        self._listeners: dict[int, ValueListener] = {}
        self._closed = False

    @on_worker
    def add_object(self, obj: Object, *, writable: bool = True) -> None:
        if not isinstance(writable, bool):
            raise ValueError("writable must be a boolean")
        super().add_object(obj)
        if not writable:
            self._read_only.add(obj)
        if self._listeners and has_value(obj):
            for listener in self._listeners.values():
                if listener.follow:
                    listener.add(obj)

    @on_worker
    def delete_object(self, obj: Object) -> None:
        super().delete_object(obj)
        self._read_only.discard(obj)
        for identifier, listener in tuple(self._listeners.items()):
            if listener.remove(obj):
                self._listeners.pop(identifier).close()

    def _check_changes(self, obj: Object | None) -> None:
        if obj is None or not self._listeners or hasattr(obj, "_property_monitors"):
            return
        for listener in self._listeners.values():
            listener.check(obj)

    def _write_error(
        self, oid: ObjectIdentifier, prop: PropertyIdentifier, value: Any
    ) -> str | None:
        obj = self.get_object_id(oid)
        if obj is None:
            return None  # BACpypes3 handles unknown objects.
        if obj in self._read_only:
            return "writeAccessDenied"
        if obj is self.device_object and prop in _DEVICE_IDENTITY:
            return "writeAccessDenied"
        if isinstance(obj, NetworkPortObject) and prop in _PORT_IDENTITY:
            return "writeAccessDenied"
        if isinstance(obj, AccumulatorObject):
            # The native object validates Unsigned but has no local mixin
            # enforcing the configured counter limit or protecting its identity.
            if prop in _DEVICE_IDENTITY or prop in (
                PropertyIdentifier.objectType,
                PropertyIdentifier.propertyList,
                PropertyIdentifier.maxPresValue,
            ):
                return "writeAccessDenied"
            if prop == PropertyIdentifier.presentValue and obj.maxPresValue is not None:
                try:
                    count = value.cast_out(Unsigned)
                except (InvalidTag, ValueError, TypeError):
                    return "invalidDataType"
                if count > obj.maxPresValue:
                    return "valueOutOfRange"
        return None

    async def do_WritePropertyRequest(self, apdu: WritePropertyRequest) -> None:
        error = self._write_error(
            apdu.objectIdentifier, apdu.propertyIdentifier, apdu.propertyValue
        )
        if error:
            raise PropertyError(error)
        await super().do_WritePropertyRequest(apdu)
        self._check_changes(self.get_object_id(apdu.objectIdentifier))

    async def do_WritePropertyMultipleRequest(self, apdu: WritePropertyMultipleRequest) -> None:
        # Check permissions before handing the entire request to BACpypes3.
        # Never replace an object's write_property or emulate priority arrays.
        for spec in apdu.listOfWriteAccessSpecifications:
            oid = spec.objectIdentifier
            if oid == (ObjectType.device, 4194303):
                oid = self.device_object.objectIdentifier
            for prop in spec.listOfProperties:
                error = self._write_error(oid, prop.propertyIdentifier, prop.propertyValue)
                if error:
                    raise WritePropertyMultipleError(
                        errorType=ErrorType(errorClass="property", errorCode=error),
                        firstFailedWriteAttempt=ObjectPropertyReference(
                            objectIdentifier=oid,
                            propertyIdentifier=prop.propertyIdentifier,
                            propertyArrayIndex=prop.propertyArrayIndex,
                        ),
                    )
        try:
            await super().do_WritePropertyMultipleRequest(apdu)
        finally:
            # Earlier members can succeed even if a later property fails.
            for spec in apdu.listOfWriteAccessSpecifications:
                self._check_changes(self.get_object_id(spec.objectIdentifier))

    def _local_destination(self, address: Any) -> Any:
        if self._closed:
            raise RuntimeError("BACnet application is closed")
        if isinstance(address, str):
            address = Address(address)
        adapter = self.nsap.local_adapter
        if (
            address is not None
            and address.is_remotestation
            and adapter is not None
            and address.addrNet == adapter.adapterNet
        ):
            return LocalStation(address.addrAddr)
        return address

    @scheduled
    def who_is(self, low_limit=None, high_limit=None, address=None, timeout=WHO_IS_TIMEOUT):
        # Its response matcher must use the same source form as request keys.
        return super().who_is(low_limit, high_limit, self._local_destination(address), timeout)

    @scheduled
    def who_has(
        self,
        low_limit=None,
        high_limit=None,
        object_identifier=None,
        object_name=None,
        address=None,
        timeout=WHO_HAS_TIMEOUT,
    ):
        return super().who_has(
            low_limit,
            high_limit,
            object_identifier,
            object_name,
            self._local_destination(address),
            timeout,
        )

    def change_of_value(
        self,
        address,
        monitored_object_identifier,
        subscriber_process_identifier=None,
        issue_confirmed_notifications=True,
        lifetime=None,
    ):
        return super().change_of_value(
            self._local_destination(address),
            monitored_object_identifier,
            subscriber_process_identifier,
            issue_confirmed_notifications,
            lifetime,
        )

    @scheduled
    def request(self, apdu: Any) -> asyncio.Future:
        # Same transaction contract as Application.request(), but retain its
        # send task so stopping one virtual device cannot leak work or stop
        # another device's tasks.
        if self._closed:
            raise RuntimeError("BACnet application is closed")
        # A station on our own network answers as LocalStation, without SNET
        # and SADR.  Normalize before recording transaction keys so the native
        # Application API and inherited BAC0 methods match that response.
        apdu.pduDestination = self._local_destination(apdu.pduDestination)
        future = asyncio.get_running_loop().create_future()
        if isinstance(apdu, UnconfirmedRequestPDU):
            future.set_result(None)
        elif isinstance(apdu, ConfirmedRequestPDU):
            destination = apdu.pduDestination
            if destination is None:
                raise ValueError("confirmed request requires a destination")
            requests = self._requests.setdefault(destination, [])
            used = {pdu.apduInvokeID for pdu, _ in requests}
            if len(used) >= 256:
                raise RuntimeError("256 requests are already pending for this device")
            if apdu.apduInvokeID is None or apdu.apduInvokeID in used:
                while self.next_invoke_id in used:
                    self.next_invoke_id = (self.next_invoke_id + 1) % 256
                apdu.apduInvokeID = self.next_invoke_id
                self.next_invoke_id = (self.next_invoke_id + 1) % 256
            requests.append((apdu, future))
            future.add_done_callback(partial(self._request_done, apdu))
        else:
            raise TypeError("APDU must be a confirmed or unconfirmed request")

        task = asyncio.create_task(self._send_request(apdu))
        self._owned_tasks.add(task)

        def sent(completed: asyncio.Task) -> None:
            self._owned_tasks.discard(completed)
            if completed.cancelled():
                if not future.done():
                    future.cancel()
                return
            error = completed.exception()
            if error is not None:
                if not future.done():
                    future.set_exception(error)
                elif not self._closed:
                    completed.get_loop().call_exception_handler(
                        {"message": "BACnet send failed", "exception": error}
                    )

        task.add_done_callback(sent)
        return future

    async def _send_request(self, apdu: Any) -> None:
        # Concurrent first reads to one VLAN can otherwise start overlapping
        # Who-Is-Router requests and complete one BACpypes future twice.
        destination = apdu.pduDestination
        if (
            self._router is not None
            and isinstance(destination, RemoteStation)
            and destination.addrNet in self._router._vlans
        ):
            local = self.nsap.local_adapter.adapterNet
            if not await self.nsap.router_info_cache.get_path_info(local, destination.addrNet):
                await self._router.register_routes(self)
        await ApplicationServiceElement.request(self, apdu)

    async def indication(self, apdu: Any) -> None:
        if not self._closed:
            await super().indication(apdu)

    @on_worker
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for listener in self._listeners.values():
            listener.close()
        self._listeners.clear()
        for task in tuple(self._owned_tasks):
            task.cancel()
        for requests in tuple(self._requests.values()):
            for _, future in tuple(requests):
                future.cancel()
        for name in ("_who_is_futures", "_who_has_futures"):
            for pending in tuple(getattr(self, name, ())):
                pending.future.cancel()
        for context in tuple(self._cov_contexts.values()):
            _cancel_handle(context, "refresh_subscription_handle")
            task = getattr(context, "refresh_subscription_task", None)
            if task is not None:
                task.cancel()
                self._owned_tasks.add(task)
        self._cov_contexts.clear()
        for detection in tuple(self._cov_detections.values()):
            _cancel_handle(detection, "_execute_handle")
            for subscription in tuple(detection.cov_subscriptions):
                detection.cancel_subscription(subscription)
            detection.unbind()
        self._cov_detections.clear()
        for transactions in (self.asap.clientTransactions, self.asap.serverTransactions):
            for transaction in tuple(transactions):
                transaction.stop_timer()
                _cancel_handle(transaction, "_timer_expired_request")
            transactions.clear()
        _cancel_handle(self.nse, "network_number_is_task")
        for name in ("who_is_router_to_network_futures", "initialize_routing_table_futures"):
            for pending in tuple(getattr(self.nse, name, ())):
                pending.future.cancel()
        for pending in tuple(self.nse.what_is_network_number_resolution.values()):
            pending.cancel()
        _cancel_handle(self, "_dcc_enable_handle")
        for obj in self.objectIdentifier.values():
            # Schedule objects can keep their next transition timer alive.
            _cancel_handle(obj, "_interpret_schedule_handle")
        for link in self.link_layers.values():
            node = getattr(link, "node", None)
            if node is not None and node.lan is not None:
                node.lan.remove_node(node)
        super().close()

    @on_worker
    async def aclose(self) -> None:
        self.close()
        if self._owned_tasks:
            await asyncio.gather(*tuple(self._owned_tasks), return_exceptions=True)


class _RouterApplication(_ManagedApplication):
    async def do_WhoIsRequest(self, apdu: WhoIsRequest) -> None:
        # BACpypes validates the limits and answers for the router itself.
        await super().do_WhoIsRequest(apdu)
        if not isinstance(apdu.pduSource, IPv4Address) or not isinstance(
            apdu.pduDestination, (IPv4Address, LocalBroadcast)
        ):
            # Routed/global requests already follow the normal network layer.
            return

        # A client addressing only the shared IP doesn't know our DNETs yet.
        # Deliver the same Who-Is on the final leg of each virtual network.
        # Its routed source lets each device reply directly to the UDP client.
        ingress = self.nsap.local_adapter
        request = NPDU(apdu.encode().encode(), destination=LocalBroadcast())
        request.npduSADR = RemoteStation(ingress.adapterNet, apdu.pduSource.addrAddr)
        request.pduNetworkPriority = apdu.pduNetworkPriority
        for adapter in self.nsap.adapters.values():
            if adapter is not ingress:
                await adapter.process_npdu(request)


class _DatagramProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: _ExclusiveDatagramServer) -> None:
        self.server = server

    def datagram_received(self, data: bytes, address: tuple[str, int]) -> None:
        if self.server.closed or address == self.server.address.addrTuple:
            return
        pdu = PDU(data, source=IPv4Address(address), destination=self.server.address)
        task = asyncio.create_task(self.server.response(pdu))
        self.server.tasks.add(task)
        task.add_done_callback(self.server.received)


class _ExclusiveDatagramServer(Server[PDU]):
    """Fail-fast UDP binding, without SO_REUSEPORT or retrying bind loops."""

    def __init__(self, address: IPv4Address, receive_broadcast: bool) -> None:
        super().__init__()
        self.address = address
        self.receive_broadcast = receive_broadcast
        self.socket: socket.socket | None = None
        self.local_transport: asyncio.DatagramTransport | BroadcastTransport | None = None
        self.tasks: set[asyncio.Task] = set()
        self.closed = False

    async def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket = sock
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            # Outbound broadcasts use the same socket as unicast traffic.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setblocking(False)
            # Linux needs destination metadata to accept broadcasts with one
            # socket. On other platforms keep the interface-specific bind.
            if self.receive_broadcast and sys.platform == "linux":
                self.local_transport = BroadcastTransport(
                    sock, self.address, _DatagramProtocol(self)
                )
                return
            sock.bind(self.address.addrTuple)
            self.local_transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _DatagramProtocol(self), sock=sock
            )
        except BaseException:
            sock.close()
            raise

    def received(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None and not self.closed:
                task.get_loop().call_exception_handler(
                    {"message": "BACnet datagram processing failed", "exception": error}
                )

    async def indication(self, pdu: PDU) -> None:
        if self.closed or self.local_transport is None:
            return
        destination = pdu.pduDestination
        if isinstance(destination, LocalBroadcast):
            endpoint = self.address.addrBroadcastTuple
        elif isinstance(destination, IPv4Address):
            endpoint = destination.addrTuple
        elif isinstance(destination, LocalStation):
            endpoint = IPv4Address(destination).addrTuple
        else:
            raise ValueError(f"invalid BACnet/IP destination: {destination}")
        # All 127/8 addresses are NOT the same endpoint.  Sending real UDP is
        # essential when an external test client uses another loopback IP.
        self.local_transport.sendto(pdu.pduData, endpoint)

    def close(self) -> None:
        self.closed = True
        if self.local_transport is not None:
            self.local_transport.close()
        for task in tuple(self.tasks):
            task.cancel()

    async def aclose(self) -> None:
        self.close()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
        # DatagramTransport.close() releases its socket in the next loop turn.
        await asyncio.sleep(0)


class _ExclusiveLinkLayer(BIPNormal):
    def __init__(self, address: IPv4Address, receive_broadcast: bool) -> None:
        super().__init__()
        self.codec = BVLLCodec()
        self.multiplexer = UDPMultiplexer()
        self.server = _ExclusiveDatagramServer(address, receive_broadcast)
        bind(self, self.codec, self.multiplexer.annexJ)
        bind(self.multiplexer, self.server)

    def close(self) -> None:
        self.server.close()


class _OwnedVirtualNetwork(VirtualNetwork):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.closed = False
        self.tasks: set[asyncio.Task] = set()

    async def process_pdu(self, pdu: PDU) -> None:
        if self.closed:
            return
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            await super().process_pdu(pdu)
        finally:
            self.tasks.discard(task)

    async def aclose(self) -> None:
        self.closed = True
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for node in tuple(self.nodes):
            self.remove_node(node)
        if VirtualNetwork._networks.get(self.name) is self:
            del VirtualNetwork._networks[self.name]


def _virtual_port(network: int, mac: bytes, interface: str, instance: int) -> NetworkPortObject:
    return NetworkPortObject(
        objectIdentifier=("network-port", instance),
        objectName=f"NetworkPort-{instance}",
        networkType="virtual",
        protocolLevel="bacnet-application",
        networkNumber=network,
        networkNumberQuality="configured",
        networkInterfaceName=interface,
        macAddress=mac,
        statusFlags=[0, 0, 0, 0],
        reliability="no-fault-detected",
        outOfService=False,
        changesPending=False,
        linkSpeed=0.0,
    )


async def register_app_routes(
    app: Application,
    networks: tuple[int, ...],
    endpoint: str,
    *,
    child_ip_network: int | None = None,
) -> None:
    """Update the receiving application's routing table on its own event loop."""
    if not isinstance(app, Application):
        raise TypeError("client must be a BAC0 instance or BACpypes3 Application")
    adapter = app.nsap.local_adapter
    if adapter is None:
        raise ValueError("client has no network adapter")
    destinations = [network for network in networks if network not in app.nsap.adapters]
    if child_ip_network is None:
        if adapter.adapterNet in networks:
            raise ValueError("client local network conflicts with a virtual network number")
        router_address = IPv4Address(endpoint)
    else:
        router_address = LocalStation(b"\x00")
        destinations.append(child_ip_network)
    if destinations:
        await app.nsap.update_router_references(adapter.adapterNet, router_address, destinations)


class SharedTransport:
    """Route many independent devices through one IPv4 address and UDP port.

    ``network`` is the default virtual BACnet network.  Further network numbers
    can be supplied to :meth:`create_application`.  The router reserves MAC 0
    on each virtual network; all Device instances remain unique across this
    transport.  All methods belong to the event loop that calls ``start``.
    """

    def __init__(
        self,
        ip: str = "127.0.0.1/8",
        port: int = 47808,
        network: int = 2000,
        ip_network: int = 1,
        router_device_id: int = 4194302,
        receive_broadcast: bool = True,
    ) -> None:
        interface = ipaddress.IPv4Interface(ip)
        if interface.ip.is_unspecified or interface.ip.is_multicast:
            raise ValueError("ip must identify one local unicast IPv4 interface")
        if not isinstance(receive_broadcast, bool):
            raise ValueError("receive_broadcast must be a boolean")
        self.receive_broadcast = receive_broadcast
        self.network = _integer(network, 1, 65534, "network")
        self.ip_network = _integer(ip_network, 1, 65534, "ip_network")
        if network == ip_network:
            raise ValueError("virtual network must differ from ip_network")
        self.router_device_id = _integer(router_device_id, 0, 4194302, "router_device_id")
        self.port = _integer(port, 1, 65535, "port")
        self.ip = str(interface)
        self.endpoint = f"{interface.ip}:{self.port}"
        self.address = IPv4Address(f"{self.ip}:{self.port}")
        self.app: _ManagedApplication | None = None
        self._link: _ExclusiveLinkLayer | None = None
        self._vlans: dict[int, _OwnedVirtualNetwork] = {}
        self._children: dict[Application, tuple[int, bytes, int]] = {}
        self._started = False
        self._closing = False
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._token = uuid.uuid4().hex

    @property
    def networks(self) -> list[int]:
        return sorted(self._vlans)

    @property
    def started(self) -> bool:
        return self._started and not self._closing

    def _check_running(self) -> None:
        if not self._started or self._closing:
            raise RuntimeError("shared transport is not running")
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("shared transport belongs to another event loop")

    async def start(self) -> SharedTransport:
        async with self._lock:
            if self._started:
                self._check_running()
                return self
            self._loop = asyncio.get_running_loop()
            self._closing = False
            self._link = _ExclusiveLinkLayer(self.address, self.receive_broadcast)
            try:
                await self._link.server.start()
                self.app = _RouterApplication.from_object_list(
                    [
                        DeviceObject(
                            objectIdentifier=("device", self.router_device_id),
                            objectName="BacFreedom Router",
                            description="Shared BACnet/IP endpoint for virtual test devices",
                        )
                    ]
                )
                port = NetworkPortObject(
                    self.address,
                    objectIdentifier=("network-port", 1),
                    objectName="NetworkPort-1",
                    networkNumber=self.ip_network,
                    networkNumberQuality="configured",
                )
                # Application.add_object normally creates a REUSEPORT UDP
                # listener.  Register this port with our already-bound link.
                self.app.objectName[port.objectName] = port
                self.app.objectIdentifier[port.objectIdentifier] = port
                port._app = self.app
                self.app.link_layers[port.objectIdentifier] = self._link
                self.app.nsap.bind(self._link, net=self.ip_network, address=self.address)
                self._add_network(self.network)
                self._started = True
            except BaseException:
                await self._dispose()
                raise
            return self

    def _add_network(self, network: int) -> None:
        if network in self._vlans:
            return
        _integer(network, 1, 65534, "network")
        if network == self.ip_network:
            raise ValueError("virtual network must differ from ip_network")
        assert self.app is not None
        vlan = _OwnedVirtualNetwork(f"bacfreedom-{self._token}-{network}")
        try:
            self.app.add_object(_virtual_port(network, b"\x00", vlan.name, len(self._vlans) + 2))
        except BaseException:
            for node in tuple(vlan.nodes):
                vlan.remove_node(node)
            del VirtualNetwork._networks[vlan.name]
            raise
        self._vlans[network] = vlan

    def create_application(
        self,
        *,
        device_id: int,
        mac: bytes,
        name: str,
        network: int | None = None,
        vendor_id: int = 999,
        description: str = "",
        points: tuple[tuple[Object, bool], ...] = (),
    ) -> Application:
        self._check_running()
        network = self.network if network is None else network
        _integer(network, 1, 65534, "network")
        _integer(device_id, 0, 4194302, "device_id")
        _integer(vendor_id, 0, 65535, "vendor_id")
        if not isinstance(mac, bytes) or len(mac) not in (1, 3, 6):
            raise ValueError("mac must contain 1, 3 or 6 bytes for BACpypes3 interoperability")
        if not any(mac):
            raise ValueError("MAC 0 is reserved for the virtual router")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("device name must not be empty")
        if name == "NetworkPort-1":
            raise ValueError("device name conflicts with the network port name")
        if device_id == self.router_device_id or any(
            identity[2] == device_id for identity in self._children.values()
        ):
            raise ValueError(f"device instance {device_id} is already registered")
        if any(identity[:2] == (network, mac) for identity in self._children.values()):
            raise ValueError(f"BACnet address {network}:0x{mac.hex()} is already registered")
        device = DeviceObject(
            objectIdentifier=("device", device_id),
            objectName=name,
            vendorIdentifier=vendor_id,
            description=description,
        )
        self._add_network(network)
        app = _ManagedApplication.from_object_list(
            [
                device,
                _virtual_port(network, mac, self._vlans[network].name, 1),
            ]
        )
        try:
            for point, writable in points:
                app.add_object(point, writable=writable)
        except BaseException:
            # This app is not yet visible in the router or the lab.
            app.close()
            raise
        app._router = self
        self._children[app] = (network, mac, device_id)
        return app

    async def remove_application(self, app: Application) -> None:
        self._check_running()
        if app not in self._children:
            raise ValueError("application does not belong to this transport")
        device_id = self._children[app][2]
        await app.aclose()
        del self._children[app]
        # Reusing a route for a replacement device must not leave stale vendor
        # and segmentation metadata in the other applications we own.  Remote
        # clients own their caches and will refresh them on their next Who-Is.
        for peer in (self.app, *self._children):
            if peer is None:
                continue
            cache = peer.device_info_cache
            cache.instance_cache.pop(device_id, None)
            for address, info in tuple(cache.address_cache.items()):
                if info.device_instance == device_id:
                    del cache.address_cache[address]

    async def register_routes(self, client_or_application: Any) -> None:
        """Teach an external BAC0/BACpypes client the shared router's routes."""
        self._check_running()
        app = client_or_application
        if not isinstance(app, Application):
            app = app.this_application.app
        if app is self.app:
            return
        await register_app_routes(
            app,
            tuple(self.networks),
            self.endpoint,
            child_ip_network=self.ip_network if app in self._children else None,
        )

    @staticmethod
    def get_address(network: int, mac: bytes) -> RemoteStation:
        return RemoteStation(network, mac)

    async def _dispose(self) -> None:
        self._closing = True
        # Stop packet delivery before closing per-device services.
        for vlan in tuple(self._vlans.values()):
            await vlan.aclose()
        for app in tuple(self._children):
            await app.aclose()
        self._children.clear()
        if self.app is not None:
            await self.app.aclose()
        if self._link is not None:
            await self._link.server.aclose()
        self._vlans.clear()
        self.app = None
        self._link = None
        self._started = False
        self._closing = False

    async def aclose(self) -> None:
        async with self._lock:
            await self._dispose()

    async def __aenter__(self) -> SharedTransport:
        return await self.start()

    async def __aexit__(self, *exc_details: Any) -> None:
        await self.aclose()
