"""The factory owns no object registry; the native Application is authoritative."""

import copy

import pytest
from BAC0.core.devices.local.factory import ObjectFactory as BAC0Factory
from BAC0.core.devices.local.object import CharacterStringValueObject, DateValueObject
from BAC0.core.io.IOExceptions import ApplicationNotStarted
from bacpypes3.apdu import Error
from bacpypes3.basetypes import BinaryPV, ErrorCode
from bacpypes3.local.analog import (
    AnalogInputObject,
    AnalogOutputObject,
    AnalogValueObject,
    AnalogValueObjectCmd,
)
from bacpypes3.local.binary import BinaryInputObject, BinaryOutputObject, BinaryValueObjectCmd
from bacpypes3.local.device import DeviceObject
from bacpypes3.local.multistate import (
    MultiStateInputObject,
    MultiStateOutputObject,
    MultiStateValueObject,
)
from bacpypes3.primitivedata import Date, Null
from conftest import deadline, independent_client

from bacfreedom import BacnetService, BacnetSettings, Lab, ObjectFactory
from bacfreedom.cli import ConfigurationError, validate_config


async def test_reusing_definitions_across_injected_devices_is_isolated(udp_port, monkeypatch):
    # An unrelated BAC0 factory may already own names/instances in this process.
    original = object()
    monkeypatch.setattr(BAC0Factory, "objects", {"Room": original})
    monkeypatch.setattr(BAC0Factory, "instances", {"AnalogInputObject": {1, 2}})
    definitions = [
        {"name": "Room", "type": "analog-input", "value": 21.5, "units": "degreesCelsius"},
        {"name": "Mode", "type": "multi-state-value", "states": ["Off", "Cool"], "value": 2},
        {"name": "Outdoor", "type": "analog-input", "instance": 1, "value": 12},
        {"name": "Return", "type": "analog-input", "instance": None, "value": 24},
    ]
    pristine = copy.deepcopy(definitions)
    async with BacnetService(BacnetSettings(port=udp_port)) as service:
        a = service.create_device()
        b = service.create_device()
        assert isinstance(a.objects, ObjectFactory)
        first = a.objects.create_many(definitions)
        second = b.objects.create_many(iter(definitions))
        assert [obj.objectIdentifier[1] for obj in first] == [2, 1, 1, 3]
        for left, right in zip(first, second, strict=True):
            assert left is not right and left.objectIdentifier == right.objectIdentifier
            assert a.objects[left.objectIdentifier] is left
            assert b.objects[left.objectName] is right
        assert a.objects["analogInput", 2] is a["analog-input", 2] is first[0]
        first[0].presentValue = 25.0
        first[1].stateText[0] = "Stop"
        assert second[0].presentValue == 21.5
        assert list(second[1].stateText) == ["Off", "Cool"]
        assert definitions == pristine
        assert BAC0Factory.objects == {"Room": original}
        assert BAC0Factory.instances == {"AnalogInputObject": {1, 2}}


@deadline(5)
async def test_native_points_and_access_modes_over_udp(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device()
        f = device.objects
        points = [
            (
                f.analog_input("Room", 21.5, units="degreesCelsius", covIncrement=0.25),
                AnalogInputObject,
                21.5,
            ),
            (f.analog_output("Valve", 15), AnalogOutputObject, 15),
            (f.analog_value("Target", 23.5), AnalogValueObjectCmd, 23.5),
            (f.binary_input("Alarm"), BinaryInputObject, BinaryPV.inactive),
            (f.binary_output("Start"), BinaryOutputObject, BinaryPV.inactive),
            (f.binary_value("Enabled", True), BinaryValueObjectCmd, BinaryPV.active),
            (
                f.multistate_input("Mode", 2, states=["Off", "Cool", "Heat"]),
                MultiStateInputObject,
                2,
            ),
            (f.multistate_output("Mode command", states=3), MultiStateOutputObject, 1),
            (f.multistate_value("Schedule", states=2), MultiStateValueObject, 1),
            (f.character_string("Label", "設備A"), CharacterStringValueObject, "設備A"),
        ]
        await lab.register_routes(client)

        async def read(obj, prop="present-value"):
            return await client.read_property(device.address, obj.objectIdentifier, prop)

        for obj, cls, value in points:
            assert type(obj) is cls and obj.objectIdentifier[1] == 1
            assert await read(obj) == value
        assert await read(f["Room"], "cov-increment") == 0.25
        assert list(await read(f["Mode"], "state-text")) == ["Off", "Cool", "Heat"]
        assert await read(f["Mode"], "number-of-states") == 3
        for name, command in (("Room", 20.0), ("Alarm", "active"), ("Mode", 3)):
            with pytest.raises(Error) as denied:
                await client.write_property(
                    device.address, f[name].objectIdentifier, "present-value", command
                )
            assert denied.value.errorCode == ErrorCode.writeAccessDenied
        for name, command in (("Valve", 33.0), ("Start", BinaryPV("active")), ("Mode command", 2)):
            obj = f[name]
            before = await read(obj)
            await client.write_property(
                device.address, obj.objectIdentifier, "present-value", command, priority=8
            )
            assert await read(obj) == command
            await client.write_property(
                device.address, obj.objectIdentifier, "present-value", Null(()), priority=8
            )
            assert await read(obj) == before


async def test_direct_native_legacy_and_factory_registrations_share_one_namespace(udp_port):
    async with Lab(port=udp_port) as lab:
        device = lab.device()
        f = device.objects
        native = AnalogValueObject(
            objectIdentifier=("analogValue", 1), objectName="Raw", presentValue=1.0
        )
        assert f.add(native) is native
        zero = device.add_analog_value("Legacy", 0, 0.0)
        fourth = f.create(AnalogValueObject, "Fourth", instance=4, presentValue=4.0)
        third = f.analog_value("Third", 3, instance=3, writable=False)
        second = f.analog_value("Second", 2)
        assert type(second) is AnalogValueObjectCmd and type(third) is AnalogValueObject
        assert [o.objectIdentifier[1] for o in (zero, native, second, third, fourth)] == list(
            range(5)
        )
        assert f["analogValue", 0] is zero
        assert f.create(DateValueObject, "Date", presentValue=Date.now()).objectIdentifier[1] == 1
        with pytest.raises(ValueError, match="duplicate"):
            f.binary_input("Raw")
        with pytest.raises(ValueError, match="duplicate"):
            f.analog_value("Conflict", instance=1)
        with pytest.raises(ValueError, match="owned"):
            f.create(DeviceObject, "Extra")
        with pytest.raises(ValueError):
            f.binary_value("Alias", objectIdentifier=("binary-value", 10))
        device.app.delete_object(native)
        assert f.analog_value("Reused").objectIdentifier[1] == 1
        assert f["Second"] is second
        await device.aclose()
        with pytest.raises(ApplicationNotStarted):
            f.analog_input("Closed")


async def test_registration_failure_rolls_back_only_the_new_batch(udp_port, monkeypatch):
    async with Lab(port=udp_port) as lab:
        device = lab.device()
        existing = device.objects.binary_value("Existing")
        batch = [
            {"name": "A", "type": "analog-input", "value": 10},
            {"name": "B", "type": "analog-input", "value": 20},
        ]
        register = device.app.add_object

        def fail_second(obj, **kwargs):
            register(obj, **kwargs)
            if obj.objectName == "B":
                raise RuntimeError("registration failed")

        with monkeypatch.context() as patch:
            patch.setattr(device.app, "add_object", fail_second)
            with pytest.raises(RuntimeError, match="registration failed"):
                device.objects.create_many(batch)
        assert device["Existing"] is existing
        assert device.app.get_object_name("A") is None
        assert device.app.get_object_name("B") is None
        assert [obj.objectIdentifier[1] for obj in device.objects.create_many(batch)] == [1, 2]


@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "binary-output", "name": "Flag", "value": 1},
        {"type": "analog-input", "name": "Bad", "value": 0, "instance": False},
        {"type": "analog-output", "name": "Bad", "value": 1, "states": 3},
        {"type": "multi-state-input", "name": "Bad", "states": ["One", "Two"], "value": 3},
        {"type": "multi-state-output", "name": "Bad", "states": [], "value": 1},
        {"type": "characterstring-value", "name": "Bad", "value": 1},
        {"type": "binary-input", "name": "NetworkPort-1", "value": False},
    ],
)
async def test_invalid_batch_leaves_no_partial_device_or_consumed_id(udp_port, invalid):
    batch = [{"name": "First", "type": "analog-input", "value": 10}, invalid]
    with pytest.raises(ConfigurationError, match=r"devices\[0\]\.objects\[1\]"):
        validate_config({"devices": [{"name": "Example", "mac": 1, "objects": batch}]})
    async with Lab(port=udp_port) as lab:
        device = lab.device()
        with pytest.raises(ValueError, match=r"objects\[1\]"):
            device.objects.create_many(batch, strict=True)
        assert device.objects.analog_input("First").objectIdentifier[1] == 1


async def test_many_uses_type_defaults_and_ignores_irrelevant_and_invalid_cells(udp_port):
    rows = [
        {"type": "analog-input", "name": "A", "units": "degreesCelsius", "states": 3},
        {"type": "analog-output", "name": "B", "value": None, "units": "unknown"},
        {"type": "analog-value", "name": "C", "description": 4, "value": 13.5, "units": 62},
        {"type": "binary-input", "name": "D", "units": "noUnits", "value": "bad"},
        {"type": "binary-output", "name": "E", "value": True, "states": []},
        {"type": "binary-value", "name": "F", "scale": 1},
        {"type": "multi-state-input", "name": "G"},
        {"type": "multi-state-output", "name": "H", "value": 4},
        {"type": "multi-state-value", "name": "I", "states": ["Low", "High"], "value": 6},
        {"type": "characterstring-value", "name": "J", "units": None, "writable": "bad"},
        {
            "type": "accumulator",
            "name": "K",
            "prescale": [2, 0],
            "scale": 0.5,
            "maxPresValue": 9,
            "value": -1,
        },
    ]
    for row in rows:
        row["spreadsheet_column"] = 123
        row["presentValue"] = 987
    original = copy.deepcopy(rows)
    async with Lab(port=udp_port) as lab:
        dev = lab.device()
        points = dev.objects.create_many(iter(rows))
        assert [p.presentValue for p in points] == [
            0,
            0,
            13.5,
            BinaryPV.inactive,
            BinaryPV.active,
            BinaryPV.inactive,
            1,
            4,
            1,
            "",
            0,
        ]
        assert points[0].units == 62
        assert points[2].units == 62
        assert points[2].description == "C"
        assert points[6].numberOfStates == 2
        assert points[7].numberOfStates == 4
        assert list(points[8].stateText) == ["Low", "High"]
        assert points[10].maxPresValue == 9 and points[10].prescale is None
        assert points[10].scale.floatScale == 0.5
        assert all(dev.objects[p.objectName] is p for p in points)
        assert rows == original
        with pytest.raises(ValueError, match="unknown fields"):
            lab.device().objects.create_many(rows, strict=True)


@pytest.mark.parametrize(
    "invalid",
    [
        {"name": "Bad"},
        {"type": "binary-value"},
        {"type": "unknown", "name": "Bad"},
        {"type": "binary-value", "name": "First"},
        {"type": "analog-input", "name": "Bad", "instance": False},
        {"type": "analog-input", "name": "Bad", "instance": 3},
        {"type": "analog-input", "name": "NetworkPort-1"},
    ],
)
async def test_many_never_ignores_invalid_identity_or_partially_registers(udp_port, invalid):
    async with Lab(port=udp_port) as lab:
        dev = lab.device()
        with pytest.raises(ValueError):
            dev.objects.many([dict(type="analog-input", name="First", instance=3), invalid])
        assert dev.app.get_object_name("First") is None
