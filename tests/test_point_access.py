"""Access the very same native instances locally and from BACnet peers."""

import asyncio

import pytest
from BAC0.core.io.IOExceptions import ApplicationNotStarted
from bacpypes3.apdu import Error
from bacpypes3.basetypes import BinaryPV, ErrorCode
from bacpypes3.local.analog import AnalogValueObject
from bacpypes3.primitivedata import CharacterString, Real
from conftest import deadline, independent_client

from bacfreedom import BacnetService, BacnetSettings, Lab


@deadline(5)
async def test_held_instances_route_to_their_own_devices(udp_port):
    async with BacnetService(BacnetSettings(port=udp_port)) as service:
        a = service.create_device(mac=1)
        b = service.create_device(mac=1, network=2001)
        client = service.create_device()
        first = a.objects.analog_input("Room", 21.5)
        second = b.objects.analog_input("Room", 28.0)
        assert first.objectIdentifier == second.objectIdentifier
        assert a.get_value(first) is first.presentValue
        a.set_value(first, 22.0)
        b.set_value("Room", 29.0)
        assert a.get_value(("analogInput", 1)) == 22.0
        assert b.get_value(second.objectIdentifier) == 29.0
        readings = await asyncio.gather(client.read_value(first), client.read_value(second))
        assert readings == [22.0, 29.0]
        assert all(isinstance(value, Real) for value in readings)
        with pytest.raises(Error) as denied:
            await client.write_value(first, 99.0)
        assert denied.value.errorCode == ErrorCode.writeAccessDenied
        with pytest.raises(ValueError, match="this device"):
            a.set_value(second, 99.0)
        with pytest.raises(ValueError, match="this device"):
            b.get_value(first)
        assert (first.presentValue, second.presentValue) == (22.0, 29.0)


@deadline(5)
async def test_local_updates_and_peer_commands_share_the_native_priority_array(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as external:
        device, client = lab.device(), lab.device()
        start = device.objects.binary_output("Start")
        target = device.objects.analog_value("Target", 23)
        await lab.register_routes(external)
        await client.write_value(start, True)
        assert device.get_value(start) == BinaryPV.active
        await client.release_value(start)
        assert await client.read_value(start) == BinaryPV.inactive

        await client.write_value(target, 25.0, priority=8)
        device.set_value(target, 22.0)
        assert device.get_value(target) == 25.0
        assert (
            await external.read_property(device.address, target.objectIdentifier, "present-value")
            == 25.0
        )
        await client.release_value(target, priority=8)
        assert await client.read_value(target) == 22.0
        await client.release_value(target, priority=16)
        assert device.get_value(target) == 23.0


@deadline(5)
async def test_bac0_strings_and_manually_registered_points(udp_port):
    async with Lab(port=udp_port) as lab:
        device, client = lab.device(), lab.device()
        label = device.objects.character_string("Label")
        await client.write_value(label, "設備 A")
        assert isinstance(device.get_value(label), CharacterString)
        assert await client.read_value(label) == "設備 A"
        native = AnalogValueObject(
            objectIdentifier=("analogValue", 9), objectName="Manual", presentValue=12.5
        )
        device.add_object(native)
        assert await client.read_value(native) == 12.5
        with pytest.raises(ValueError, match="commandable"):
            await client.release_value(native, priority=8)


@deadline(5)
async def test_deleted_points_and_reused_device_ids_cannot_redirect_commands(udp_port):
    async with Lab(port=udp_port) as lab:
        device, client = lab.device(), lab.device()
        old = device.objects.analog_value("Target")
        device.app.delete_object(old)
        current = device.objects.analog_value("Target", 22)
        assert old.objectIdentifier == current.objectIdentifier
        with pytest.raises(ValueError, match="registered"):
            device.get_value(old)
        with pytest.raises(ValueError, match="registered"):
            await client.write_value(old, 99)
        assert await client.read_value(current) == 22

        await device.aclose()
        with pytest.raises(ApplicationNotStarted):
            device.get_value(current)
        with pytest.raises(ValueError, match="registered"):
            await client.read_value(current)
        replacement = lab.device()
        new = replacement.objects.analog_value("Target", 23)
        assert replacement.address == device.address
        assert replacement.Boid == device.Boid
        with pytest.raises(ValueError, match="registered"):
            await client.write_value(current, 99)
        assert await client.read_value(new) == 23


@deadline(5)
async def test_reject_foreign_instances_self_requests_and_invalid_properties(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as other:
        device = lab.device(device_id=other.device_object.objectIdentifier[1])
        client = lab.device()
        target = device.objects.analog_value("Target", 23)
        foreign = AnalogValueObject(
            objectIdentifier=target.objectIdentifier, objectName="Target", presentValue=10.0
        )
        other.add_object(foreign)
        with pytest.raises(ValueError, match="this Lab"):
            await client.read_value(foreign)
        with pytest.raises(ValueError, match="get_value"):
            await device.read_value(target)
        with pytest.raises(TypeError, match="object"):
            await client.read_value("Target")
        with pytest.raises(ValueError, match="presentValue"):
            device.set_value(device.app.device_object, 1)
        with pytest.raises(ValueError, match="presentValue"):
            await client.read_value(device.app.device_object)
        for invalid in (0, 17, True, 1.5):
            with pytest.raises(ValueError, match="priority"):
                await client.write_value(target, 99, priority=invalid)
        assert target.presentValue == 23
