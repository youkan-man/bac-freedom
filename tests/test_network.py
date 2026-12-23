"""Discovery and I/O must work through real UDP, not just identity bookkeeping."""

import asyncio

import pytest
from bacpypes3.apdu import ErrorRejectAbortNack
from bacpypes3.pdu import RemoteBroadcast
from bacpypes3.primitivedata import Null
from conftest import deadline, independent_client, wire_discover

from bacfreedom import Lab

pytestmark = pytest.mark.asyncio


@deadline(4)
async def test_shared_ip_who_is_preserves_device_limits_and_network_scope(udp_port):
    async with Lab(port=udp_port, router_device_id=9000, ip_network=42) as lab:
        first = lab.device(device_id=1001, mac=1, network=2000)
        lab.device(device_id=1002, mac=1, network=2001)
        endpoint = ("127.0.0.1", udp_port)
        expected = {
            9000: (endpoint, None),
            1001: (endpoint, (2000, b"\x01")),
            1002: (endpoint, (2001, b"\x01")),
        }
        assert await wire_discover(lab.endpoint) == expected
        assert await wire_discover(lab.endpoint, 65535) == expected
        assert await wire_discover(lab.endpoint, 2001) == {1002: expected[1002]}
        assert await wire_discover(lab.endpoint, limits=(1001, 1001)) == {1001: expected[1001]}
        assert await wire_discover(lab.endpoint, limits=(9000, 9000)) == {9000: expected[9000]}
        await first.aclose()
        del expected[1001]
        assert await wire_discover(lab.endpoint) == expected


async def test_same_udp_endpoint_has_distinct_routed_sources(udp_port):
    async with Lab(port=udp_port) as lab:
        first = lab.device(device_id=1001, mac=1, name="AHU-1")
        second = lab.device(device_id=1002, mac=2, name="AHU-2")
        replies = await wire_discover(first.identity.endpoint, 2000)
        assert set(replies) == {1001, 1002}
        assert replies[1001] == (("127.0.0.1", udp_port), (2000, b"\x01"))
        assert replies[1002] == (("127.0.0.1", udp_port), (2000, b"\x02"))
        assert first.identity.endpoint == second.identity.endpoint
        assert first.app is not second.app


async def test_global_who_is_reaches_virtual_devices(udp_port):
    async with Lab(port=udp_port) as lab:
        first = lab.device(device_id=1001, mac=1, name="AHU-1")
        lab.device(device_id=1002, mac=2, name="AHU-2")
        replies = await wire_discover(first.identity.endpoint, 65535)
        assert {1001, 1002}.issubset(replies)
        assert replies[1001][1] == (2000, b"\x01")
        assert replies[1002][1] == (2000, b"\x02")


@pytest.mark.parametrize("prefix", [24, 32])
async def test_same_object_identifier_reads_and_writes_are_isolated(udp_port, prefix):
    async with Lab(ip=f"127.0.0.1/{prefix}", port=udp_port) as lab, independent_client() as client:
        first = lab.device(device_id=1001, mac=1, name="AHU-1")
        second = lab.device(device_id=1002, mac=2, name="AHU-2")
        first.add_analog_value("Temperature", 1, 21.5)
        second.add_analog_value("Temperature", 1, 28.0)
        await lab.register_routes(client)
        discovered = await client.who_is(address=RemoteBroadcast(2000), timeout=0.15)
        assert {item.iAmDeviceIdentifier[1] for item in discovered} == {1001, 1002}

        async def read(device):
            return float(
                await client.read_property(device.address, "analog-value,1", "present-value")
            )

        assert await asyncio.gather(read(first), read(second)) == [21.5, 28.0]
        await client.write_property(
            first.address, "analog-value,1", "present-value", 19.0, priority=8
        )
        assert await asyncio.gather(read(first), read(second)) == [19.0, 28.0]
        await client.write_property(
            first.address, "analog-value,1", "present-value", Null(()), priority=8
        )
        assert await asyncio.gather(read(first), read(second)) == [21.5, 28.0]


async def test_parallel_requests_do_not_cross_devices(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        devices = [
            lab.device(device_id=1100 + index, mac=index + 1, name=f"Device-{index}")
            for index in range(12)
        ]
        for index, device in enumerate(devices):
            device.add_analog_value("Same point name", 1, 10.0 + index)
        await lab.register_routes(client)
        await client.who_is(address=RemoteBroadcast(2000), timeout=0.15)
        requests = [
            client.read_property(device.address, "analog-value,1", "present-value")
            for _ in range(4)
            for device in devices
        ]
        values = await asyncio.wait_for(asyncio.gather(*requests), timeout=5)
        assert list(map(float, values)) == [10.0 + index for _ in range(4) for index in range(12)]


async def test_same_mac_on_different_networks_remains_distinct(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        first = lab.device(device_id=1001, mac=1, network=2000, name="Floor-1")
        second = lab.device(device_id=1002, mac=1, network=2001, name="Floor-2")
        first.add_analog_value("Temperature", 1, 20.0)
        second.add_analog_value("Temperature", 1, 30.0)
        await lab.register_routes(client)
        values = await asyncio.gather(
            client.read_property(first.address, "analog-value,1", "present-value"),
            client.read_property(second.address, "analog-value,1", "present-value"),
        )
        assert list(map(float, values)) == [20.0, 30.0]
        assert first.identity.endpoint == second.identity.endpoint
        assert first.address != second.address


@deadline(3)
async def test_native_application_read_on_same_virtual_network(udp_port):
    async with Lab(port=udp_port) as lab:
        target = lab.device(device_id=1001, mac=1, name="Native target")
        client = lab.device(device_id=1002, mac=2, name="Native client")
        target.add_analog_value("Value", 1, 17.25)
        value = await client.app.read_property(target.address, "analog-value,1", "present-value")
        assert float(value) == 17.25


@pytest.mark.parametrize(
    ("mac", "expected"),
    [
        (1, b"\x01"),
        ("0x000101", b"\x00\x01\x01"),
        ("0x000001020304", b"\x00\x00\x01\x02\x03\x04"),
    ],
)
async def test_mac_bytes_are_preserved_on_wire_and_network_port_metadata(udp_port, mac, expected):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device(device_id=1001, mac=mac, name="MAC metadata")
        device.add_analog_value("Temperature", 1, 22.0)
        replies = await wire_discover(device.identity.endpoint, 2000)
        assert replies[1001][1] == (2000, expected)
        await lab.register_routes(client)
        value = await client.read_property(device.address, "analog-value,1", "present-value")
        assert float(value) == 22.0
        metadata_mac = await client.read_property(device.address, "network-port,1", "mac-address")
        assert bytes(metadata_mac) == expected


@pytest.mark.parametrize(
    ("object_identifier", "property_identifier", "value"),
    [
        ("device,1001", "object-identifier", "device,2001"),
        ("device,1001", "object-name", "Renamed over the network"),
        ("network-port,1", "network-number", 2010),
        ("network-port,1", "mac-address", b"\x05"),
    ],
)
async def test_remote_writes_cannot_corrupt_identity_or_routing(
    udp_port, object_identifier, property_identifier, value
):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device(device_id=1001, mac=1, name="Protected identity")
        await lab.register_routes(client)
        with pytest.raises(ErrorRejectAbortNack):
            await client.write_property(
                device.address, object_identifier, property_identifier, value
            )
        name = await client.read_property(device.address, "device,1001", "object-name")
        assert str(name) == "Protected identity"
        replies = await wire_discover(device.identity.endpoint, 2000)
        assert set(replies) == {1001}
        assert replies[1001][1] == (2000, b"\x01")


async def test_readonly_point_rejects_remote_change_and_stays_readable(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device(device_id=1001, mac=1, name="Sensor")
        device.add_analog_value("Measurement", 1, 12.5, writable=False)
        await lab.register_routes(client)
        with pytest.raises(ErrorRejectAbortNack):
            await client.write_property(device.address, "analog-value,1", "present-value", 9.0)
        value = await client.read_property(device.address, "analog-value,1", "present-value")
        assert float(value) == 12.5
