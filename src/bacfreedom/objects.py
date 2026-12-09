"""Per-device point factories without BAC0's process-wide ObjectFactory registry."""

from __future__ import annotations

import math

from bacpypes3.basetypes import BinaryPV, EngineeringUnits
from bacpypes3.errors import PropertyError
from bacpypes3.local.analog import AnalogValueObject, AnalogValueObjectCmd
from bacpypes3.local.binary import BinaryValueObject, BinaryValueObjectCmd

from .identity import validate_device_id


class _ReadOnly:
    async def write_property(self, attr, value, index=None, priority=None):
        raise PropertyError("writeAccessDenied")


class ReadOnlyAnalogValue(_ReadOnly, AnalogValueObject):
    """A sensor value changed by local test code, never by remote WriteProperty."""


class ReadOnlyBinaryValue(_ReadOnly, BinaryValueObject):
    """A binary sensor changed by local test code."""


def _point(name: str, instance: int, writable: bool) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("object name must be a nonempty string")
    validate_device_id(instance)
    if not isinstance(writable, bool):
        raise ValueError("writable must be a boolean")


def analog_value(name, instance, value, *, units="noUnits", writable=True):
    _point(name, instance, writable)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("analog value must be a finite number")
    if not math.isfinite(value) or abs(value) > 3.4028234663852886e38:
        raise ValueError("analog value must fit a finite BACnet Real")
    unit = EngineeringUnits(units)
    cls = AnalogValueObjectCmd if writable else ReadOnlyAnalogValue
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


def binary_value(name, instance, value, *, writable=True):
    _point(name, instance, writable)
    if not isinstance(value, bool):
        raise ValueError("binary value must be a boolean")
    cls = BinaryValueObjectCmd if writable else ReadOnlyBinaryValue
    return cls(
        objectIdentifier=("binary-value", instance),
        objectName=name,
        presentValue=BinaryPV("active" if value else "inactive"),
        statusFlags=[0, 0, 0, 0],
        eventState="normal",
        outOfService=False,
        description=name,
    )
