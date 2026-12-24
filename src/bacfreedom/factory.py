"""Device-scoped construction and registration of native BACnet objects."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, TypeVar

from BAC0.core.devices.local.object import CharacterStringValueObject
from bacpypes3.basetypes import Prescale, Scale
from bacpypes3.local.analog import AnalogInputObject, AnalogOutputObject, AnalogValueObject
from bacpypes3.local.binary import BinaryInputObject, BinaryOutputObject, BinaryValueObject
from bacpypes3.local.multistate import (
    MultiStateInputObject,
    MultiStateOutputObject,
    MultiStateValueObject,
)
from bacpypes3.object import AccumulatorObject, DeviceObject, NetworkPortObject, Object
from bacpypes3.primitivedata import ObjectIdentifier, ObjectType

from ._changes import ChangeCallback, has_value
from ._worker import on_worker
from .device import PointSelection, VirtualDevice
from .objects import (
    PointDefinitions,
    build_point,
    native_units,
    next_instance,
    point_options,
    prepare_points,
    resolve_objects,
    validate_instance,
)

_T = TypeVar("_T", bound=Object)


class ObjectFactory:
    """Use device.objects to create, register and retrieve objects on one device.

    The device's Application is the only registry. Each call returns its native
    object, ready to use. No global reset or separate publish step is needed.
    """

    def __init__(self, device: VirtualDevice) -> None:
        self._device = device
        self._worker = device._worker

    @on_worker
    def __getitem__(self, key: str | tuple[str | int, int]) -> Object:
        self._device._ensure_open()
        app = self._device.app
        if isinstance(key, str):
            return app.objectName[key]
        return app.objectIdentifier[ObjectIdentifier(key)]

    @on_worker
    def __iter__(self) -> Iterator[Object]:
        """Iterate over the same objects as Application.iter_objects(), including system objects."""
        self._device._ensure_open()
        objects = self._device.app.iter_objects()
        return iter(tuple(objects)) if self._worker else objects

    @on_worker
    def points(self) -> tuple[Object, ...]:
        """Return native objects with a presentValue, excluding system objects."""
        return tuple(obj for obj in self if has_value(obj))

    def add(self, obj: _T, *, writable: bool = True) -> _T:
        """Register an existing native instance without replacing it."""
        return self._device.add_object(obj, writable=writable)

    def on_change(self, point: PointSelection | None, callback: ChangeCallback) -> int:
        return self._device.on_change(point, callback)

    def cancel_change(self, identifier: int, *, drain: bool = False) -> None:
        self._device.cancel_change(identifier, drain=drain)

    @on_worker
    def create(
        self,
        cls: type[_T],
        name: str,
        *,
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> _T:
        """Construct a native class with its own keyword properties and register it."""
        self._device._ensure_open()
        if (
            not isinstance(cls, type)
            or not issubclass(cls, Object)
            or not isinstance(getattr(cls, "objectType", None), ObjectType)
        ):
            raise TypeError("provide a concrete BAC0 or BACpypes3 object class")
        if issubclass(cls, (DeviceObject, NetworkPortObject)):
            raise ValueError("device and network-port objects are owned by the lab")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("object name must be a nonempty string")
        if not isinstance(writable, bool):
            raise ValueError("writable must be a boolean")
        if properties.keys() & {"objectName", "objectIdentifier", "objectType"}:
            raise ValueError("use cls, name and instance to specify the object identity")
        app = self._device.app
        if name in app.objectName:
            raise ValueError(f"duplicate or reserved object name {name!r}")
        if instance is None:
            instance = next_instance(cls.objectType, app.objectIdentifier)
        else:
            validate_instance(instance, name)
            if (cls.objectType, instance) in app.objectIdentifier:
                raise ValueError(f"duplicate object type/instance {cls.objectType},{instance}")
        obj = cls(objectIdentifier=(cls.objectType, instance), objectName=name, **properties)
        return self.add(obj, writable=writable)

    @on_worker
    def create_many(
        self, definitions: PointDefinitions, *, strict: bool = False
    ) -> tuple[Object, ...]:
        """Register rows or a name-indexed template. Return native objects in input order."""
        self._device._ensure_open()
        app = self._device.app
        prepared = prepare_points(
            definitions, names=app.objectName, identifiers=app.objectIdentifier, strict=strict
        )
        try:
            for obj, writable in prepared:
                self.add(obj, writable=writable)
        except BaseException:
            # An application may fail after inserting the current object.
            for obj, _ in reversed(prepared):
                if app.get_object_id(obj.objectIdentifier) is obj:
                    app.delete_object(obj)
            raise
        return tuple(obj for obj, _ in prepared)

    many = create_many

    @on_worker
    def _point(
        self,
        kind: str,
        name: str,
        value: Any,
        instance: int | None,
        writable: bool,
        properties: dict[str, Any],
    ) -> Any:
        spec = dict(type=kind, name=name, value=value, instance=instance, writable=writable)
        for field in properties.keys() & point_options(kind):
            spec[field] = properties.pop(field)
        self._device._ensure_open()
        app = self._device.app
        (resolved,) = resolve_objects(
            [spec], names=app.objectName, identifiers=app.objectIdentifier
        )
        return self.add(build_point(resolved, **properties), writable=writable)

    def accumulator(
        self,
        name: str,
        value: int = 0,
        *,
        units: str | int = "noUnits",
        scale: float | Scale | Mapping[str, float] = 1.0,
        prescale: tuple[int, int] | Prescale | Mapping[str, int] | None = None,
        max_pres_value: int | None = None,
        instance: int | None = None,
        writable: bool = False,
        **properties: Any,
    ) -> AccumulatorObject:
        """Register a pulse counter. Scalar scale is a multiplier, not a decimal exponent."""
        properties.update(units=native_units(units), scale=scale)
        if prescale is not None:
            properties["prescale"] = prescale
        if max_pres_value is not None:
            properties["max_pres_value"] = max_pres_value
        return self._point("accumulator", name, value, instance, writable, properties)

    def analog_input(
        self,
        name: str,
        value: float = 0.0,
        *,
        units: str | int = "noUnits",
        instance: int | None = None,
        writable: bool = False,
        **properties: Any,
    ) -> AnalogInputObject:
        return self._point(
            "analog-input",
            name,
            value,
            instance,
            writable,
            dict(properties, units=native_units(units)),
        )

    def analog_output(
        self,
        name: str,
        value: float = 0.0,
        *,
        units: str | int = "noUnits",
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> AnalogOutputObject:
        return self._point(
            "analog-output",
            name,
            value,
            instance,
            writable,
            dict(properties, units=native_units(units)),
        )

    def analog_value(
        self,
        name: str,
        value: float = 0.0,
        *,
        units: str | int = "noUnits",
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> AnalogValueObject:
        return self._point(
            "analog-value",
            name,
            value,
            instance,
            writable,
            dict(properties, units=native_units(units)),
        )

    def binary_input(
        self,
        name: str,
        value: bool = False,
        *,
        instance: int | None = None,
        writable: bool = False,
        **properties: Any,
    ) -> BinaryInputObject:
        return self._point("binary-input", name, value, instance, writable, properties)

    def binary_output(
        self,
        name: str,
        value: bool = False,
        *,
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> BinaryOutputObject:
        return self._point("binary-output", name, value, instance, writable, properties)

    def binary_value(
        self,
        name: str,
        value: bool = False,
        *,
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> BinaryValueObject:
        return self._point("binary-value", name, value, instance, writable, properties)

    def multistate_input(
        self,
        name: str,
        value: int = 1,
        *,
        states: Sequence[str] | int,
        instance: int | None = None,
        writable: bool = False,
        **properties: Any,
    ) -> MultiStateInputObject:
        return self._point(
            "multi-state-input", name, value, instance, writable, dict(properties, states=states)
        )

    def multistate_output(
        self,
        name: str,
        value: int = 1,
        *,
        states: Sequence[str] | int,
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> MultiStateOutputObject:
        return self._point(
            "multi-state-output", name, value, instance, writable, dict(properties, states=states)
        )

    def multistate_value(
        self,
        name: str,
        value: int = 1,
        *,
        states: Sequence[str] | int,
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> MultiStateValueObject:
        return self._point(
            "multi-state-value", name, value, instance, writable, dict(properties, states=states)
        )

    def character_string(
        self,
        name: str,
        value: str = "",
        *,
        instance: int | None = None,
        writable: bool = True,
        **properties: Any,
    ) -> CharacterStringValueObject:
        return self._point("characterstring-value", name, value, instance, writable, properties)
