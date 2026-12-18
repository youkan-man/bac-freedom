"""Convenience constructors for unmodified BACpypes3 local objects.

Remote write permissions belong to the application registering the object.
"""

from __future__ import annotations

import math

from bacpypes3.basetypes import BinaryPV, EngineeringUnits
from bacpypes3.local.analog import AnalogValueObject, AnalogValueObjectCmd
from bacpypes3.local.binary import BinaryValueObject, BinaryValueObjectCmd

from .identity import validate_device_id


def _point(name: str, instance: int, writable: bool) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("object name must be a nonempty string")
    validate_device_id(instance)
    if not isinstance(writable, bool):
        raise ValueError("writable must be a boolean")


def analog_value(name, instance, value, *, units="noUnits", writable=True) -> AnalogValueObject:
    _point(name, instance, writable)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("analog value must be a finite number")
    if not math.isfinite(value) or abs(value) > 3.4028234663852886e38:
        raise ValueError("analog value must fit a finite BACnet Real")
    unit = EngineeringUnits(units)
    cls = AnalogValueObjectCmd if writable else AnalogValueObject
    return cls(
        objectIdentifier=("analog-value", instance),
        objectName=name,
        presentValue=float(value),
        units=unit,
        statusFlags=[0, 0, 0, 0],
        eventState="normal",
        outOfService=False,
        covIncrement=0.1,
        description=name,
    )


def binary_value(name, instance, value, *, writable=True) -> BinaryValueObject:
    _point(name, instance, writable)
    if not isinstance(value, bool):
        raise ValueError("binary value must be a boolean")
    cls = BinaryValueObjectCmd if writable else BinaryValueObject
    return cls(
        objectIdentifier=("binary-value", instance),
        objectName=name,
        presentValue=BinaryPV("active" if value else "inactive"),
        statusFlags=[0, 0, 0, 0],
        eventState="normal",
        outOfService=False,
        description=name,
    )
