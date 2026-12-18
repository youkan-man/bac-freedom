"""The object exposed to BAC0, BACpypes3 and local callers must be the same instance."""

import pytest
from BAC0.core.devices.local.object import CharacterStringValueObject
from bacpypes3.apdu import (
    Error,
    SimpleAckPDU,
    WritePropertyMultipleError,
    WritePropertyMultipleRequest,
)
from bacpypes3.basetypes import (
    BinaryPV,
    ErrorCode,
    PropertyIdentifier,
    PropertyValue,
    WriteAccessSpecification,
)
from bacpypes3.local.analog import AnalogValueObject, AnalogValueObjectCmd
from bacpypes3.local.binary import BinaryValueObject, BinaryValueObjectCmd
from bacpypes3.local.device import DeviceObject
from bacpypes3.local.multistate import MultiStateValueObject
from bacpypes3.local.networkport import NetworkPortObject
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import CharacterString, Null, ObjectIdentifier, Real, Unsigned
from conftest import independent_client

from bacfreedom import Lab


async def test_router_devices_and_points_have_exact_upstream_types(udp_port):
    async with Lab(port=udp_port) as lab:
        device = lab.device(network=2001)
        for app, port_count in ((lab.app, 3), (device.app, 1)):
            assert type(app.device_object) is DeviceObject
            ports = [obj for obj in app.iter_objects() if isinstance(obj, NetworkPortObject)]
            assert len(ports) == port_count
            assert all(type(port) is NetworkPortObject for port in ports)

        points = (
            (device.add_analog_value("Temperature", 1, 21.5, writable=False), AnalogValueObject),
            (device.add_analog_value("Setpoint", 2, 23), AnalogValueObjectCmd),
            (device.add_binary_value("Status", 1, False, writable=False), BinaryValueObject),
            (device.add_binary_value("Enable", 2, True), BinaryValueObjectCmd),
        )
        for point, expected_type in points:
            assert type(point) is expected_type
            assert point.write_property.__func__ is expected_type.write_property
            assert (
                device[point.objectName]
                is device.app.get_object_id(point.objectIdentifier)
                is point
            )


async def test_register_native_bac0_and_bacpypes_objects_without_conversion(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device()
        label = CharacterStringValueObject(
            objectIdentifier=("characterstringValue", 1),
            objectName="Label",
            presentValue="Normal",
            statusFlags=[0, 0, 0, 0],
        )
        level = MultiStateValueObject(
            objectIdentifier=("multiStateValue", 1),
            objectName="Level",
            numberOfStates=3,
            presentValue=2,
            statusFlags=[0, 0, 0, 0],
        )
        for obj in (label, level):
            assert device.add_object(obj) is obj
            assert device[obj.objectName] is obj
            assert obj.objectIdentifier in device.app.device_object.objectList
        await lab.register_routes(client)
        await client.write_property(device.address, label.objectIdentifier, "present-value", "Test")
        assert str(label.presentValue) == "Test"
        level.presentValue = 3
        assert (
            await client.read_property(device.address, level.objectIdentifier, "present-value") == 3
        )


async def test_write_permissions_belong_to_registration_and_leave_native_api_intact(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        first = lab.device()
        second = lab.device()
        sensor = first.add_binary_value("Status", 1, False, writable=False)
        command = second.add_binary_value("Status", 1, False)
        await lab.register_routes(client)
        with pytest.raises(Error) as denied:
            await client.write_property(
                first.address, sensor.objectIdentifier, "present-value", "active"
            )
        assert denied.value.errorCode == ErrorCode.writeAccessDenied
        await client.write_property(
            second.address, command.objectIdentifier, "present-value", "active", priority=8
        )
        assert command.presentValue == BinaryPV.active and sensor.presentValue == BinaryPV.inactive
        await sensor.write_property("presentValue", BinaryPV("active"))
        assert (
            await client.read_property(first.address, sensor.objectIdentifier, "present-value")
            == BinaryPV.active
        )

        # Native removal followed by re-registration uses the new permissions.
        first.app.delete_object(sensor)
        first.add_object(sensor)
        await client.write_property(
            first.address, sensor.objectIdentifier, "present-value", "inactive"
        )
        assert sensor.presentValue == BinaryPV.inactive


def _write(oid, prop, value, priority=None):
    return WriteAccessSpecification(
        objectIdentifier=oid,
        listOfProperties=[
            PropertyValue(propertyIdentifier=prop, propertyValue=value, priority=priority)
        ],
    )


async def test_multiple_writes_use_native_priority_and_relinquish(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device()
        temperature = device.add_analog_value("Setpoint", 1, 20)
        enabled = device.add_binary_value("Enable", 1, False)
        await lab.register_routes(client)
        for value, state in ((Real(23), BinaryPV("active")), (Null(()), Null(()))):
            request = WritePropertyMultipleRequest(
                destination=Address(device.address),
                listOfWriteAccessSpecifications=[
                    _write(temperature.objectIdentifier, "presentValue", value, 8),
                    _write(enabled.objectIdentifier, "presentValue", state, 8),
                ],
            )
            assert isinstance(await client.request(request), SimpleAckPDU)
            if isinstance(value, Null):
                assert (temperature.presentValue, enabled.presentValue) == (20, BinaryPV.inactive)
            else:
                assert (temperature.presentValue, enabled.presentValue) == (23, BinaryPV.active)


@pytest.mark.parametrize(
    ("oid", "prop", "value"),
    [
        (("analog-value", 1), "presentValue", Real(99)),
        (("binary-value", 1), "presentValue", BinaryPV("active")),
        (("device", 1), "objectName", CharacterString("Changed")),
        (("device", 4194303), "objectName", CharacterString("Changed")),
        (("network-port", 1), "networkNumber", Unsigned(2010)),
    ],
    ids=["analog", "binary", "device", "wildcard-device", "network-port"],
)
async def test_multiple_write_denial_identifies_the_protected_property(udp_port, oid, prop, value):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device()
        sensor = device.add_analog_value("Sensor", 1, 21, writable=False)
        status = device.add_binary_value("Status", 1, False, writable=False)
        command = device.add_analog_value("Setpoint", 2, 20)
        await lab.register_routes(client)
        request = WritePropertyMultipleRequest(
            destination=Address(device.address),
            listOfWriteAccessSpecifications=[
                _write(command.objectIdentifier, "presentValue", Real(22)),
                _write(oid, prop, value),
            ],
        )
        with pytest.raises(WritePropertyMultipleError) as denied:
            await client.request(request)
        assert denied.value.errorType.errorCode == ErrorCode.writeAccessDenied
        failure = denied.value.firstFailedWriteAttempt
        expected = ("device", 1) if oid == ("device", 4194303) else oid
        assert failure.objectIdentifier == ObjectIdentifier(expected)
        assert failure.propertyIdentifier == PropertyIdentifier(prop)
        assert (sensor.presentValue, status.presentValue) == (21, BinaryPV.inactive)
        assert device.app.device_object.objectName == "Device-1"
        assert device["NetworkPort-1"].networkNumber == 2000
        assert command.presentValue == 20
