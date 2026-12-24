"""Point definitions shared by the CLI and the device-local factory.

Validation and numbering run without constructing BACpypes3 objects. Native
local objects schedule work on the event loop during construction.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, Literal, TypeAlias, cast

from BAC0.core.devices.local.object import CharacterStringValueObject
from bacpypes3.basetypes import BinaryPV, EngineeringUnits, Prescale, PropertyIdentifier, Scale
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
from bacpypes3.object import AccumulatorObject, Object
from bacpypes3.primitivedata import ObjectType

PointKind: TypeAlias = Literal[
    "accumulator",
    "analog-input",
    "analog-output",
    "analog-value",
    "binary-input",
    "binary-output",
    "binary-value",
    "multi-state-input",
    "multi-state-output",
    "multi-state-value",
    "characterstring-value",
]
PointDefinitions: TypeAlias = (
    Iterable[Mapping[str, Any]] | Mapping[str, PointKind | Mapping[str, Any]]
)

# Only class references are shared. Names and identifiers belong to the Application.
_CLASSES = {
    str(cls.objectType): cls
    for cls in (
        AccumulatorObject,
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
_FIELDS = {"type", "name", "value", "instance", "writable"}
_COMMON_OPTIONS = frozenset({"units", "states", "description"})
_METER_OPTIONS = _COMMON_OPTIONS | {"scale", "prescale", "max_pres_value", "maxPresValue"}
_UINT_MAX = (1 << 32) - 1
_MAX_INSTANCE = 4194302
_REAL_MAX = 3.4028234663852886e38


def point_options(kind: str) -> frozenset[str]:
    """Fields shared with JSON. Other Python keywords go to the native constructor."""
    return _METER_OPTIONS if kind == "accumulator" else _COMMON_OPTIONS


def native_units(units: str | int) -> EngineeringUnits:
    """Allow native enumeration values and integer IDs in Python calls."""
    if isinstance(units, bool) or not isinstance(units, (int, str)):
        raise ValueError("units must be a BACnet unit name or ID")
    return EngineeringUnits(units)


def validate_count(value: int, maximum: int, location: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
        raise ValueError(f"{location}: integer from 0 to {maximum} required")


def _meter_scale(value: Any, location: str) -> dict[str, int | float]:
    """A scalar is a multiplier. BACnet integerScale is a decimal exponent."""
    if isinstance(value, Scale):
        value = value.dict_contents()
    if isinstance(value, Mapping):
        if value.keys() == {"integerScale"}:
            exponent = value["integerScale"]
            if (
                isinstance(exponent, bool)
                or not isinstance(exponent, int)
                or not -(1 << 31) <= exponent < (1 << 31)
            ):
                raise ValueError(f"{location}.integerScale: signed 32-bit integer required")
            return {"integerScale": int(exponent)}
        if value.keys() != {"floatScale"}:
            raise ValueError(f"{location}: specify one of floatScale or integerScale")
        value = value["floatScale"]
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not -_REAL_MAX <= value <= _REAL_MAX
    ):
        raise ValueError(f"{location}: finite BACnet Real multiplier required")
    return {"floatScale": float(value)}


def _meter_prescale(value: Any, location: str) -> dict[str, int]:
    if isinstance(value, Prescale):
        value = value.dict_contents()
    if isinstance(value, (list, tuple)) and len(value) == 2:
        value = {"multiplier": value[0], "moduloDivide": value[1]}
    if not isinstance(value, Mapping) or value.keys() != {"multiplier", "moduloDivide"}:
        raise ValueError(f"{location}: multiplier and moduloDivide required")
    for field, number in value.items():
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= _UINT_MAX:
            raise ValueError(f"{location}.{field}: positive unsigned 32-bit integer required")
    return {key: int(number) for key, number in value.items()}


def _batch_point(raw: Mapping[str, Any], location: str) -> dict[str, Any]:
    """Allow mixed spreadsheet columns without weakening the CLI or single-point API."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{location}: object definition required")
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in _CLASSES:
        raise ValueError(f"{location}.type: unsupported object type {kind!r}")
    spec = {key: raw[key] for key in ("type", "name", "instance") if key in raw}
    fields = ["description", "writable"]
    if kind.startswith("multi-state-"):
        value = raw.get("value")
        spec["states"] = max(2, value) if type(value) is int and 1 <= value <= 65535 else 2
        spec["value"] = 1
        fields.append("states")
    elif kind.startswith("binary-"):
        spec["value"] = False
    elif kind == "characterstring-value":
        spec["value"] = ""
    else:
        spec["value"] = 0 if kind == "accumulator" else 0.0
        fields.append("units")
        if kind == "accumulator":
            fields.extend(("scale", "prescale", "max_pres_value", "maxPresValue"))

    supplied = {key: raw[key] for key in (*fields, "value") if raw.get(key) is not None}
    if "units" in supplied:
        try:
            supplied["units"] = native_units(supplied["units"])
        except ValueError:
            del supplied["units"]
    try:
        return _normalize_point({**spec, **supplied}, location)
    except ValueError:
        # Recover only the bad cells. Check limits before the initial value,
        # so an out-of-range count cannot discard a valid maximum or scale.
        result = _normalize_point(spec, location)
        for key, candidate in supplied.items():
            try:
                result = _normalize_point({**spec, key: candidate}, location)
            except ValueError:
                continue
            spec[key] = candidate
        return result


def _normalize_point(raw: Mapping[str, Any], location: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{location}: object definition required")
    obj = dict(raw)
    extra = obj.keys() - _FIELDS - point_options(obj.get("type", ""))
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
    writable = not kind.endswith("-input") and kind != "accumulator"
    if not isinstance(obj.setdefault("writable", writable), bool):
        raise ValueError(f"{location}.writable: boolean required")
    if "states" in obj and not kind.startswith("multi-state-"):
        raise ValueError(f"{location}.states: only multi-state objects have states")
    if kind.startswith("analog-") or kind == "accumulator":
        units = obj.setdefault("units", "noUnits")
        if not isinstance(units, (str, EngineeringUnits)):
            raise ValueError(f"{location}.units: BACnet units required")
        try:
            EngineeringUnits(units)
        except ValueError as exc:
            raise ValueError(f"{location}.units: unknown BACnet units {units!r}") from exc
    elif "units" in obj:
        raise ValueError(f"{location}.units: {kind.split('-')[0]} values do not have units")

    value = obj["value"]
    if kind == "accumulator":
        if "maxPresValue" in obj:
            if "max_pres_value" in obj:
                raise ValueError(f"{location}: maxPresValue and max_pres_value conflict")
            obj["max_pres_value"] = obj.pop("maxPresValue")
        maximum = obj.setdefault("max_pres_value", _UINT_MAX)
        validate_count(maximum, _UINT_MAX, f"{location}.max_pres_value")
        validate_count(value, maximum, f"{location}.value")
        obj["scale"] = _meter_scale(obj.get("scale", 1.0), f"{location}.scale")
        if "prescale" in obj:
            obj["prescale"] = _meter_prescale(obj["prescale"], f"{location}.prescale")
    elif kind.startswith("analog-"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{location}.value: a finite number is required")
        if not -_REAL_MAX <= value <= _REAL_MAX:
            raise ValueError(f"{location}.value: outside BACnet Real range")
        obj["value"] = float(value)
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


def point_rows(definitions: PointDefinitions) -> Iterable[Mapping[str, Any]]:
    """Expand a name-indexed template without mutating the caller's dictionaries."""
    if isinstance(definitions, (str, bytes)):
        raise TypeError("expected a sequence of object definitions or a name mapping")
    if not isinstance(definitions, Mapping):
        yield from definitions
        return
    for name, options in definitions.items():
        if isinstance(options, str):
            yield {"name": name, "type": options}
        elif isinstance(options, Mapping):
            if options.get("name", name) != name:
                raise ValueError(f"conflicting object name for {name!r}")
            yield {**options, "name": name}
        else:
            raise TypeError(f"expected a point type or options for {name!r}")


def prepare_points(
    definitions: PointDefinitions,
    *,
    names: Collection[str],
    identifiers: Collection = (),
    strict: bool = False,
) -> tuple[tuple[Object, bool], ...]:
    """Validate a batch and construct its native objects before publishing any of them."""
    specs = resolve_objects(
        point_rows(definitions), names=names, identifiers=identifiers, strict=strict
    )
    return tuple((build_point(spec), spec["writable"]) for spec in specs)


def resolve_objects(
    definitions: Iterable[Mapping[str, Any]],
    *,
    names: Collection[str] = (),
    identifiers: Collection = (),
    location: str = "objects",
    strict: bool = True,
) -> list[dict[str, Any]]:
    """Copy and validate a batch, reserving later explicit instances before automatic ones."""
    result = []
    pending_names: set[str] = set()
    reserved: set[tuple[ObjectType, int]] = set()
    for index, raw in enumerate(definitions):
        path = f"{location}[{index}]"
        obj = _normalize_point(raw, path) if strict else _batch_point(raw, path)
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
    if kind == "accumulator":
        kwargs.update(
            units=EngineeringUnits(obj["units"]),
            scale=Scale(**obj["scale"]),
            maxPresValue=obj["max_pres_value"],
        )
        if "prescale" in obj:
            kwargs["prescale"] = Prescale(**obj["prescale"])
        if properties.get("outOfService"):
            kwargs["statusFlags"] = [0, 0, 0, 1]
    elif kind.startswith("analog-"):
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
    # BACpypes3 supplies AccumulatorObject in object.py, without the local
    # mixin that generates propertyList. Advertise only populated properties.
    if kind == "accumulator" and "propertyList" not in kwargs:
        kwargs["propertyList"] = [
            PropertyIdentifier(key)
            for key, value in kwargs.items()
            if value is not None and key not in ("objectIdentifier", "objectName")
        ]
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
