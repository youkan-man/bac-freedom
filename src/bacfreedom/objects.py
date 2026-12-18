"""Point definitions shared by the CLI and the device-local factory.

Validation and numbering run without constructing BACpypes3 objects. Native
local objects schedule work on the event loop during construction.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, cast

from BAC0.core.devices.local.object import CharacterStringValueObject
from bacpypes3.basetypes import BinaryPV, EngineeringUnits
from bacpypes3.local.analog import (
    AnalogInputObject,
    AnalogOutputObject,
    AnalogValueObject,
    AnalogValueObjectCmd,
)
from bacpypes3.local.binary import (
    BinaryInputObject,
    BinaryOutputObject,
    BinaryValueObject,
    BinaryValueObjectCmd,
)
from bacpypes3.local.multistate import (
    MultiStateInputObject,
    MultiStateOutputObject,
    MultiStateValueObject,
)
from bacpypes3.object import Object
from bacpypes3.primitivedata import ObjectType

# Only class references are shared. Names and identifiers belong to the Application.
_CLASSES = {
    str(cls.objectType): cls
    for cls in (
        AnalogInputObject,
        AnalogOutputObject,
        AnalogValueObject,
        BinaryInputObject,
        BinaryOutputObject,
        BinaryValueObject,
        MultiStateInputObject,
        MultiStateOutputObject,
        MultiStateValueObject,
        CharacterStringValueObject,
    )
}
_COMMANDABLE = {"analog-value": AnalogValueObjectCmd, "binary-value": BinaryValueObjectCmd}
_FIELDS = {"type", "name", "value", "instance", "writable", "units", "states", "description"}
_MAX_INSTANCE = 4194302
_REAL_MAX = 3.4028234663852886e38


def native_units(units: str | int) -> EngineeringUnits:
    """Allow native enumeration values and integer IDs in Python calls."""
    if isinstance(units, bool) or not isinstance(units, (int, str)):
        raise ValueError("units must be a BACnet unit name or ID")
    return EngineeringUnits(units)


def _normalize_point(raw: Mapping[str, Any], location: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{location}: object definition required")
    obj = dict(raw)
    extra = obj.keys() - _FIELDS
    if extra:
        raise ValueError(f"{location}: unknown fields: {', '.join(sorted(map(str, extra)))}")
    missing = {"type", "name", "value"} - obj.keys()
    if missing:
        raise ValueError(f"{location}: missing fields: {', '.join(sorted(missing))}")
    kind = obj["type"]
    if not isinstance(kind, str) or kind not in _CLASSES:
        raise ValueError(f"{location}.type: unsupported object type {kind!r}")
    if not isinstance(obj["name"], str) or not obj["name"].strip():
        raise ValueError(f"{location}.name: non-empty string required")
    if "description" in obj and not isinstance(obj["description"], str):
        raise ValueError(f"{location}.description: string required")
    if not isinstance(obj.setdefault("writable", not kind.endswith("-input")), bool):
        raise ValueError(f"{location}.writable: boolean required")
    if "states" in obj and not kind.startswith("multi-state-"):
        raise ValueError(f"{location}.states: only multi-state objects have states")
    if "units" in obj and not kind.startswith("analog-"):
        raise ValueError(f"{location}.units: {kind.split('-')[0]} values do not have units")

    value = obj["value"]
    if kind.startswith("analog-"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{location}.value: a finite number is required")
        if not -_REAL_MAX <= value <= _REAL_MAX:
            raise ValueError(f"{location}.value: outside BACnet Real range")
        obj["value"] = float(value)
        units = obj.setdefault("units", "noUnits")
        if not isinstance(units, (str, EngineeringUnits)):
            raise ValueError(f"{location}.units: BACnet units required")
        try:
            EngineeringUnits(units)
        except ValueError as exc:
            raise ValueError(f"{location}.units: unknown BACnet units {units!r}") from exc
    elif kind.startswith("binary-"):
        if not isinstance(value, bool):
            raise ValueError(f"{location}.value: a boolean is required")
    elif kind.startswith("multi-state-"):
        states = obj.get("states")
        if isinstance(states, Sequence) and not isinstance(states, (str, bytes)):
            if any(not isinstance(s, str) or not s.strip() for s in states):
                raise ValueError(f"{location}.states: non-empty state labels required")
            obj["states"] = list(states)
            states = len(states)
        if type(states) is not int or not 1 <= states <= 65535:
            raise ValueError(
                f"{location}.states: provide a list of labels or a count from 1 to 65535"
            )
        if type(value) is not int or not 1 <= value <= states:
            raise ValueError(f"{location}.value: state must be an integer from 1 to {states}")
    elif not isinstance(value, str):
        raise ValueError(f"{location}.value: string required")
    return obj


def validate_instance(instance: int, location: str) -> None:
    if (
        isinstance(instance, bool)
        or not isinstance(instance, int)
        or not 0 <= instance <= _MAX_INSTANCE
    ):
        raise ValueError(f"{location}.instance: integer from 0 to {_MAX_INSTANCE} required")


def next_instance(
    kind: ObjectType, occupied: Collection, reserved: Collection = (), start: int = 1
) -> int:
    for instance in range(start, _MAX_INSTANCE + 1):
        if (kind, instance) not in occupied and (kind, instance) not in reserved:
            return instance
    raise ValueError(f"no free instance for {kind}")


def resolve_objects(
    definitions: Iterable[Mapping[str, Any]],
    *,
    names: Collection[str] = (),
    identifiers: Collection = (),
    location: str = "objects",
) -> list[dict[str, Any]]:
    """Copy and validate a batch, reserving later explicit instances before automatic ones."""
    result = []
    pending_names: set[str] = set()
    reserved: set[tuple[ObjectType, int]] = set()
    for index, raw in enumerate(definitions):
        path = f"{location}[{index}]"
        obj = _normalize_point(raw, path)
        name = obj["name"]
        if name in names or name in pending_names:
            raise ValueError(f"{path}.name: duplicate or reserved object name {name!r}")
        pending_names.add(name)
        instance = obj.get("instance")
        if instance is not None:
            validate_instance(instance, path)
            oid = (_CLASSES[obj["type"]].objectType, instance)
            if oid in identifiers or oid in reserved:
                raise ValueError(f"{path}: duplicate object type/instance {obj['type']},{instance}")
            reserved.add(oid)
        result.append(obj)

    starts: dict[ObjectType, int] = {}
    for obj in result:
        if obj.get("instance") is None:
            kind = _CLASSES[obj["type"]].objectType
            instance = next_instance(kind, identifiers, reserved, starts.get(kind, 1))
            obj["instance"] = instance
            starts[kind] = instance + 1
    return result


def build_point(obj: Mapping[str, Any], **properties: Any) -> Object:
    """Construct a validated point with native property names and no registration side effects."""
    kind = obj["type"]
    cls = _CLASSES[kind]
    if obj["writable"]:
        cls = _COMMANDABLE.get(kind, cls)
    kwargs = dict(
        objectIdentifier=(cls.objectType, obj["instance"]),
        objectName=obj["name"],
        presentValue=obj["value"],
        description=obj.get("description", obj["name"]),
        statusFlags=[0, 0, 0, 0],
        eventState="normal",
        outOfService=False,
    )
    if kind.startswith("analog-"):
        kwargs.update(units=EngineeringUnits(obj["units"]), covIncrement=0.1)
    elif kind.startswith("binary-"):
        kwargs["presentValue"] = BinaryPV("active" if obj["value"] else "inactive")
        if kind != "binary-value":
            kwargs["polarity"] = "normal"
    elif kind.startswith("multi-state-"):
        states = obj["states"]
        if isinstance(states, list):
            kwargs["stateText"] = list(states)
            states = len(states)
        kwargs["numberOfStates"] = states
    protected = properties.keys() & {
        "objectIdentifier",
        "objectName",
        "objectType",
        "presentValue",
        "stateText",
        "numberOfStates",
    }
    if protected:
        raise ValueError(f"conflicting point properties: {', '.join(sorted(protected))}")
    kwargs.update(properties)
    return cls(**kwargs)


def analog_value(name, instance, value, *, units="noUnits", writable=True) -> AnalogValueObject:
    """Build an unregistered native analog value for callers using the original API."""
    validate_instance(instance, "analog-value")
    spec = dict(
        type="analog-value",
        name=name,
        instance=instance,
        value=value,
        units=native_units(units),
        writable=writable,
    )
    return cast(AnalogValueObject, build_point(_normalize_point(spec, "analog-value")))


def binary_value(name, instance, value, *, writable=True) -> BinaryValueObject:
    """Build an unregistered native binary value for callers using the original API."""
    validate_instance(instance, "binary-value")
    spec = dict(type="binary-value", name=name, instance=instance, value=value, writable=writable)
    return cast(BinaryValueObject, build_point(_normalize_point(spec, "binary-value")))
