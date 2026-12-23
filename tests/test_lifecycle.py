"""Ownership, removal, and failed startup must not leave ghost devices."""

import asyncio
import socket
from ipaddress import IPv4Interface

import pytest
from bacpypes3.vlan import VirtualNetwork
from conftest import deadline, independent_client, wire_discover

from bacfreedom import Lab

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("prefix", [16, 24, 32])
@deadline(4)
async def test_lab_binds_only_the_configured_address(udp_port, monkeypatch, prefix):
    interface = IPv4Interface(f"127.0.0.1/{prefix}")
    bindings = []
    bind = socket.socket.bind

    def record_bind(sock, endpoint):
        if sock.family == socket.AF_INET and sock.type == socket.SOCK_DGRAM:
            bindings.append(endpoint)
        return bind(sock, endpoint)

    monkeypatch.setattr(socket.socket, "bind", record_bind)
    async with Lab(ip=str(interface), port=udp_port, receive_broadcast=False) as lab:
        meter = lab.device()
        reader = lab.device(network=2001)
        point = meter.objects.accumulator("Energy", 12)
        assert await reader.read_value(point) == 12
        port = lab.app.get_object_name("NetworkPort-1")
        assert bytes(port.ipSubnetMask) == interface.netmask.packed
    assert bindings == [("127.0.0.1", udp_port)]


async def test_removing_one_device_keeps_sibling_online(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        first = lab.device(device_id=1001, mac=1, name="First")
        second = lab.device(device_id=1002, mac=2, name="Second")
        second.add_analog_value("Value", 1, 42)
        await lab.register_routes(client)
        await first.aclose()
        replies = await wire_discover(second.identity.endpoint, 2000)
        assert set(replies) == {1002}
        value = await client.read_property(second.address, "analog-value,1", "present-value")
        assert float(value) == 42
        replacement = lab.device(device_id=1001, mac=1, name="Replacement")
        replies = await wire_discover(replacement.identity.endpoint, 2000)
        assert set(replies) == {1001, 1002}
        await lab.remove_device(replacement)
        await replacement.aclose()  # idempotent cleanup


async def test_close_releases_endpoint_and_virtual_registry(udp_port):
    original_networks = dict(VirtualNetwork._networks)
    for _ in range(2):
        async with Lab(port=udp_port) as lab:
            device = lab.device(device_id=1001, mac=1, name="Restartable")
            replies = await wire_discover(device.identity.endpoint, 2000)
            assert set(replies) == {1001}
        assert VirtualNetwork._networks == original_networks
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", udp_port))


async def test_occupied_udp_port_fails_without_leaking(udp_port):
    original_networks = dict(VirtualNetwork._networks)

    async def try_occupied():
        async with Lab(port=udp_port):
            pytest.fail("Lab silently reused an occupied UDP endpoint")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
        occupied.bind(("127.0.0.1", udp_port))
        with pytest.raises((OSError, RuntimeError)):
            await asyncio.wait_for(try_occupied(), timeout=2)
    assert VirtualNetwork._networks == original_networks
    async with Lab(port=udp_port) as lab:
        device = lab.device(device_id=1001, mac=1, name="Retry")
        assert set(await wire_discover(device.identity.endpoint, 2000)) == {1001}


async def test_duplicate_id_mac_and_key_are_rejected_without_losing_device(udp_port):
    async with Lab(port=udp_port) as lab:
        first = lab.device(device_id=1001, mac=1, name="First", key="plant/ahu/1")
        with pytest.raises(ValueError):
            lab.device(device_id=1001, mac=2, name="Duplicate ID")
        with pytest.raises(ValueError):
            lab.device(device_id=1002, mac=1, name="Duplicate MAC")
        with pytest.raises(ValueError):
            lab.device(device_id=1002, mac=2, name="Duplicate key", key="plant/ahu/1")
        with pytest.raises(ValueError):
            lab.device(device_id=4194302, mac=3, name="Router ID")
        assert lab.get("plant/ahu/1") is first
        assert lab.get(1001) is first
        assert set(await wire_discover(first.identity.endpoint, 2000)) == {1001}


async def test_default_mac_allocation_is_stable_and_independent_of_creation_order(udp_port):
    first_addresses = {}
    async with Lab(port=udp_port) as lab:
        for device_id in (1, 1001, 65535):
            device = lab.device(device_id=device_id)
            first_addresses[device_id] = device.address
        assert len(set(first_addresses.values())) == 3
    async with Lab(port=udp_port) as lab:
        for device_id in (65535, 1001, 1):
            assert lab.device(device_id=device_id).address == first_addresses[device_id]


@deadline(3)
async def test_remote_disconnect_failure_still_closes_all_devices(udp_port):
    original_networks = dict(VirtualNetwork._networks)
    lab = await Lab(port=udp_port).start()
    first = lab.device(device_id=1001, mac=1, key="first")
    second = lab.device(device_id=1002, mac=2, key="second")
    started = asyncio.Event()
    stopped = asyncio.Event()

    class BrokenRemote:
        async def _disconnect(self):
            raise RuntimeError("fixture remote disconnect failure")

    remote = BrokenRemote()
    first.register_device(remote)

    async def worker():
        try:
            started.set()
            await asyncio.Future()
        finally:
            stopped.set()

    task = second._spawn(worker())
    try:
        await started.wait()
        with pytest.raises(RuntimeError, match="fixture remote disconnect failure"):
            await lab.aclose()
        assert first.closed and second.closed
        assert task.done() and stopped.is_set()
        assert lab.devices == ()
        assert not lab._keys and not lab._routes
        assert VirtualNetwork._networks == original_networks
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", udp_port))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await lab.aclose()


@deadline(4)
async def test_cancelling_close_waiter_preserves_full_cleanup(udp_port):
    original_networks = dict(VirtualNetwork._networks)
    lab = await Lab(port=udp_port).start()
    first = lab.device(device_id=1001, mac=1, key="first")
    second = lab.device(device_id=1002, mac=2, key="second")
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release_cleanup = asyncio.Event()
    sibling_stopped = asyncio.Event()

    async def delayed_cleanup():
        try:
            started.set()
            await asyncio.Future()
        finally:
            cleaning.set()
            await release_cleanup.wait()

    async def sibling_work():
        try:
            await asyncio.Future()
        finally:
            sibling_stopped.set()

    first_task = first._spawn(delayed_cleanup())
    second_task = second._spawn(sibling_work())
    closer = None
    try:
        await started.wait()
        closer = asyncio.create_task(lab.aclose())
        await cleaning.wait()
        closer.cancel()
        await asyncio.sleep(0)
        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await closer
        assert first.closed and second.closed
        assert first_task.done() and second_task.done() and sibling_stopped.is_set()
        assert lab.devices == ()
        assert not lab._keys and not lab._routes
        assert VirtualNetwork._networks == original_networks
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", udp_port))
    finally:
        release_cleanup.set()
        for task in (first_task, second_task):
            task.cancel()
        await asyncio.gather(first_task, second_task, return_exceptions=True)
        if closer is not None and not closer.done():
            closer.cancel()
            await asyncio.gather(closer, return_exceptions=True)
        await lab.aclose()


@pytest.mark.parametrize(
    "overrides",
    [
        {"device_id": -1},
        {"device_id": 4194303},
        {"device_id": True},
        {"mac": 0},
        {"mac": -1},
        {"mac": b""},
        {"mac": b"12"},
        {"mac": b"1234"},
        {"mac": b"12345"},
        {"mac": b"1234567"},
        {"network": 0},
        {"network": 65535},
        {"network": 1},
    ],
)
async def test_invalid_identity_is_rejected(udp_port, overrides):
    async with Lab(port=udp_port) as lab:
        arguments = {"device_id": 1001, "mac": 1, "name": "Invalid"}
        arguments.update(overrides)
        with pytest.raises((TypeError, ValueError)):
            lab.device(**arguments)
        valid = lab.device(device_id=1001, mac=1, name="Valid")
        assert lab.get(1001) is valid
