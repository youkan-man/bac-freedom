"""Native BACnet pulse counters and their registration and wire behavior."""

import copy

import pytest
from bacpypes3.apdu import Error, WritePropertyMultipleError, WritePropertyMultipleRequest
from bacpypes3.basetypes import (
    EngineeringUnits,
    ErrorCode,
    Prescale,
    PropertyIdentifier,
    PropertyValue,
    Scale,
    WriteAccessSpecification,
)
from bacpypes3.object import AccumulatorObject
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier, Real, Unsigned
from conftest import deadline, independent_client

from bacfreedom import BacnetService, BacnetSettings, Lab
from bacfreedom.cli import ConfigurationError, validate_config


@deadline(5)
async def test_accumulator_properties_and_permissions_over_udp(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device(network=2001)
        meter = device.objects.accumulator(
            "Energy",
            1234,
            units="kilowattHours",
            scale=0.01,
            prescale=(2, 15),
            max_pres_value=999999,
            deviceType="Pulse meter",
        )
        assert type(meter) is AccumulatorObject
        assert meter.write_property.__func__ is AccumulatorObject.write_property
        assert meter is device["Energy"] is device.objects["accumulator", 1]
        assert meter.objectIdentifier in device.app.device_object.objectList
        await lab.register_routes(client)

        async def read(prop):
            return await client.read_property(device.address, meter.objectIdentifier, prop)

        properties = await read("propertyList")
        assert all(PropertyIdentifier(name) in properties for name in AccumulatorObject._required)
        assert PropertyIdentifier.prescale in properties
        assert PropertyIdentifier.pulseRate not in properties
        assert await read("deviceType") == "Pulse meter"
        assert isinstance(await read("presentValue"), Unsigned)
        assert await read("presentValue") == 1234
        assert await read("units") == EngineeringUnits.kilowattHours
        assert (await read("scale")).floatScale == pytest.approx(0.01)
        ratio = await read("prescale")
        assert (ratio.multiplier, ratio.moduloDivide) == (2, 15)
        assert await read("maxPresValue") == 999999
        assert list(await read("statusFlags")) == [0, 0, 0, 0]
        assert not await read("outOfService")
        with pytest.raises(Error) as denied:
            await client.write_property(device.address, meter.objectIdentifier, "presentValue", 2)
        assert denied.value.errorCode == ErrorCode.writeAccessDenied
        device.set_value(meter, 999999)
        device.add_pulses(meter, 8)
        assert await read("presentValue") == 0


@deadline(5)
async def test_pulse_carry_is_isolated_by_native_instance_and_reset_on_assignment(udp_port):
    definitions = [
        {
            "type": "accumulator",
            "name": "Water",
            "value": 8,
            "maxPresValue": 9,
            "scale": {"integerScale": -2},
            "prescale": [2, 3],
            "writable": True,
        },
        {"type": "accumulator", "name": "Gas", "instance": 1, "value": 0},
    ]
    original = copy.deepcopy(definitions)
    async with BacnetService(BacnetSettings(port=udp_port)) as service:
        a = service.create_device()
        b = service.create_device(network=2001)
        reader = service.create_device()
        water, gas = a.objects.create_many(definitions)
        other, _ = b.objects.create_many(definitions)
        assert definitions == original
        assert (
            water.objectIdentifier == other.objectIdentifier == ObjectIdentifier(("accumulator", 2))
        )
        assert water.prescale is not other.prescale and water.scale is not other.scale
        assert water.scale.integerScale == -2
        assert gas.scale.floatScale == 1.0 and gas.prescale is None
        assert gas.maxPresValue == (1 << 32) - 1
        assert a.add_pulses(gas, 1 << 32) == 0
        assert a.add_pulses("Water") == 8
        assert b.add_pulses(other) == 8
        assert a.add_pulses(("accumulator", 2)) == 9
        assert a.add_pulses(water) == 0
        assert await reader.read_value(water) == 0
        assert await reader.read(f"{b.address} accumulator 2 presentValue") == 8
        assert b.add_pulses(other) == 9
        b.set_value(other, 1)
        assert b.add_pulses(other) == 1
        await reader.write_value(other, 7)
        assert b.add_pulses(other) == 7
        assert b.add_pulses(other, 16) == 8
        assert await reader.read_value(water) == 0


async def test_native_parameters_and_out_of_service_simulation(udp_port):
    async with Lab(port=udp_port) as lab:
        device = lab.device()
        meter = device.add_accumulator(
            "Energy",
            0,
            20,
            maxPresValue=99,
            scale=Scale(integerScale=-1),
            prescale=Prescale(multiplier=1, moduloDivide=5),
            outOfService=True,
        )
        assert meter is device.objects["accumulator", 0]
        assert meter.scale.integerScale == -1
        assert meter.statusFlags[3]
        assert device.add_pulses(meter, 25) == 20
        device.set_value(meter, 42)
        assert device.get_value(meter) == 42
        for invalid in (-1, 1.5, True):
            with pytest.raises(ValueError, match="pulses"):
                device.add_pulses(meter, invalid)
            with pytest.raises(ValueError, match="presentValue"):
                device.set_value(meter, invalid)
        with pytest.raises(ValueError, match="presentValue"):
            device.set_value(meter, 100)
        temperature = device.objects.analog_input("Temperature", maxPresValue=99.5)
        assert temperature.maxPresValue == 99.5
        with pytest.raises(TypeError, match="AccumulatorObject"):
            device.add_pulses(temperature)
        assert device.get_value(meter) == 42


@deadline(5)
async def test_remote_counter_limit_is_checked_before_any_write(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device()
        meter = device.objects.accumulator("Counter", writable=True, max_pres_value=99)
        await lab.register_routes(client)
        await client.write_property(device.address, meter.objectIdentifier, "presentValue", 99)
        with pytest.raises(Error) as failed:
            await client.write_property(device.address, meter.objectIdentifier, "presentValue", 100)
        assert failed.value.errorCode == ErrorCode.valueOutOfRange
        for value, code in [
            (Unsigned(100), ErrorCode.valueOutOfRange),
            (Real(1), ErrorCode.invalidDataType),
        ]:
            request = WritePropertyMultipleRequest(
                destination=Address(device.address),
                listOfWriteAccessSpecifications=[
                    WriteAccessSpecification(
                        objectIdentifier=meter.objectIdentifier,
                        listOfProperties=[
                            PropertyValue(
                                propertyIdentifier="presentValue", propertyValue=Unsigned(0)
                            ),
                            PropertyValue(propertyIdentifier="presentValue", propertyValue=value),
                        ],
                    )
                ],
            )
            with pytest.raises(WritePropertyMultipleError) as rejected:
                await client.request(request)
            assert rejected.value.errorType.errorCode == code
            assert rejected.value.firstFailedWriteAttempt.objectIdentifier == meter.objectIdentifier
            assert meter.presentValue == 99


@pytest.mark.parametrize(
    "invalid",
    [
        {"value": -1},
        {"value": 1.5},
        {"value": True},
        {"value": 1 << 32},
        {"value": 10, "max_pres_value": 9},
        {"maxPresValue": -1},
        {"max_pres_value": 10, "maxPresValue": 20},
        {"max_pres_value": False},
        {"units": "unknown-unit"},
        {"scale": True},
        {"scale": float("inf")},
        {"scale": {"integerScale": 0.5}},
        {"scale": {"integerScale": 1, "floatScale": 2}},
        {"prescale": {"multiplier": 1}},
        {"prescale": [1, 0]},
        {"prescale": [False, 1]},
        {"prescale": [1, 1.5]},
        {"states": 2},
        {"type": "analog-input", "scale": 1},
    ],
)
async def test_invalid_meter_settings_fail_before_registration(udp_port, invalid):
    batch = [
        {"type": "accumulator", "name": "First", "value": 0},
        {"type": "accumulator", "name": "Second", "value": 0, **invalid},
    ]
    with pytest.raises(ConfigurationError, match=r"devices\[0\]\.objects\[1\]"):
        validate_config({"devices": [{"name": "Meter", "mac": 1, "objects": batch}]})
    async with Lab(port=udp_port) as lab:
        device = lab.device()
        with pytest.raises(ValueError, match=r"objects\[1\]"):
            device.objects.create_many(batch, strict=True)
        assert device.objects.accumulator("First").objectIdentifier[1] == 1
