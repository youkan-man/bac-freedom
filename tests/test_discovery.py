"""External clients start with no route table and no access to the service registry."""

import errno
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from bacpypes3.pdu import IPv4Address, LocalBroadcast, RemoteStation
from conftest import deadline, independent_client, wire_discover

from bacfreedom import BacnetService, BacnetSettings, discover_devices


async def _check_points(client, replies):
    assert len(replies) == 2
    by_id = {iam.iAmDeviceIdentifier[1]: iam for iam in replies}
    assert set(by_id) == {1, 2}
    for instance, temperature, count in [(1, 21.5, 17), (2, 28.0, 18)]:
        iam = by_id[instance]
        address, device = iam.pduSource, iam.iAmDeviceIdentifier
        assert isinstance(address, RemoteStation)
        objects = await client.read_object_list(address, device)
        assert set(map(str, objects)) == {
            f"device,{instance}",
            "network-port,1",
            "analog-input,1",
            "accumulator,2",
        }
        assert await client.read_property(address, device, "object-list", 0) == len(objects)
        assert await client.read_property(address, device, "object-list", 3) == objects[2]
        assert await client.read_property(address, "analog-input,1", "present-value") == temperature
        assert await client.read_property(address, "accumulator,2", "present-value") == count


def _create_devices(service):
    for index, temperature in enumerate((21.5, 28.0)):
        device = service.create_device(network=2200 + index)
        device.objects.analog_input("Temperature", temperature, instance=1)
        device.objects.accumulator("Pulses", 17 + index, instance=2)


@deadline(5)
async def test_external_discovery_and_factory_points_without_register_routes(udp_port):
    async with (
        BacnetService(BacnetSettings(port=udp_port)) as service,
        independent_client() as client,
    ):
        endpoint = f"127.0.0.1:{udp_port}"
        assert await discover_devices(client, endpoint, timeout=0.1) == []
        _create_devices(service)
        replies = await discover_devices(client, endpoint, timeout=0.15)
        await _check_points(client, replies)
        assert len(await service.discover(timeout=0.1)) == 2
        await service.remove_device(1)
        remaining = await discover_devices(client, endpoint, timeout=0.15)
        assert [iam.iAmDeviceIdentifier[1] for iam in remaining] == [2]


@deadline(3)
async def test_unreachable_router_and_invalid_timeout(udp_port):
    async with independent_client() as client:
        endpoint = f"127.0.0.1:{udp_port}"
        with pytest.raises(ValueError, match="timeout"):
            await discover_devices(client, endpoint, timeout=0)
        with pytest.raises(TimeoutError, match="no BACnet router response"):
            await discover_devices(client, endpoint, timeout=0.05)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux IP_PKTINFO and loopback broadcast")
@pytest.mark.parametrize("host", ["127.0.0.2/8", "127.0.0.1/32"])
@deadline(5)
async def test_broadcast_discovery_single_socket_and_routed_reads(udp_port, monkeypatch, host):
    # The client uses a separate ephemeral port on the same host. Set only
    # the destination for its local broadcasts, without giving it a router IP.
    async with independent_client() as client:
        link = next(iter(client.link_layers.values()))
        link.server.broadcast_address = ("127.255.255.255", udp_port)
        bindings = []
        original = socket.socket.bind

        def record_bind(sock, endpoint):
            if sock.family == socket.AF_INET and sock.type == socket.SOCK_DGRAM:
                bindings.append(endpoint)
            return original(sock, endpoint)

        settings = BacnetSettings(ip=host, port=udp_port)
        with monkeypatch.context() as patch:
            patch.setattr(socket.socket, "bind", record_bind)
            async with BacnetService(settings) as service:
                _create_devices(service)
                replies = await client.who_is(address=LocalBroadcast(), timeout=0.2)
                assert len(replies) == 3
                router = next(iam for iam in replies if iam.iAmDeviceIdentifier[1] == 4194302)
                assert router.pduSource == IPv4Address(service.endpoint)
                await _check_points(client, [iam for iam in replies if iam is not router])
                ports = await client.read_object_list(router.pduSource, router.iAmDeviceIdentifier)
                assert all(str(obj).startswith(("device,", "network-port,")) for obj in ports)
                assert bindings == [("0.0.0.0", udp_port)]
                assert not await wire_discover(f"127.0.0.3:{udp_port}")
                direct = await wire_discover(service.endpoint)
                assert set(direct) == {1, 2, 4194302}
                assert {peer for peer, _ in direct.values()} == {(host.split("/")[0], udp_port)}
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", udp_port))


def test_receive_broadcast_requires_explicit_boolean():
    assert BacnetSettings().receive_broadcast is True
    with pytest.raises(ValueError, match="receive_broadcast"):
        BacnetSettings(receive_broadcast="false")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux loopback broadcast")
def test_separate_bac0_process_finds_factory_points_without_router_ip(udp_port):
    settings = BacnetSettings(port=udp_port)
    with (
        BacnetService(settings) as service,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy,
    ):
        # --port 0 must work even if BAC0's fallback port is already in use.
        try:
            busy.bind(("127.0.0.1", 47808))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
        _create_devices(service)
        result = subprocess.run(
            [sys.executable, "examples/client.py", "--port", "0", "--broadcast", str(udp_port)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=15,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("BacFreedom Router") == 1
    for point in ("Temperature 21.5", "Temperature 28.0", "Pulses 17", "Pulses 18"):
        assert result.stdout.count(point) == 1
