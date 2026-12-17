"""Validated identities: BACnet routes on the wire, optional keys in the test harness."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass

from bacpypes3.pdu import RemoteStation

MAX_DEVICE_ID = 4194302


def _integer(value: int, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


def validate_device_id(value: int) -> int:
    """The all-ones instance 4194303 is a BACnet wildcard, not a device identity."""
    return _integer(value, "device_id", 0, MAX_DEVICE_ID)


def allocate_device_id(unavailable: Collection[int]) -> int:
    """Return the lowest available positive Device instance without reserving it.

    Callers include the router and every explicit/active device in unavailable.
    Keeping selection side-effect free means failed creation does not consume an
    ID. Instance zero remains available for explicit assignments.
    """
    for device_id in range(1, MAX_DEVICE_ID + 1):
        if device_id not in unavailable:
            return device_id
    raise ValueError(f"no free device_id available in range 1 to {MAX_DEVICE_ID}")


def validate_network(value: int) -> int:
    """Zero is unspecified; 65535 denotes the global broadcast network."""
    return _integer(value, "network", 1, 65534)


def parse_mac(value: int | str | bytes) -> bytes:
    """Accept decimal integers, 0x-prefixed hex, separated octets, or raw bytes.

    Integer addresses use their shortest supported big-endian encoding. Hex/bytes preserve
    leading zero octets: ``1`` and ``0x000001`` are different BACnet addresses.
    The all-zero address is reserved for the lab router.
    """
    if isinstance(value, bool):
        raise ValueError("mac must be an integer, a hex/decimal string, or bytes")
    if isinstance(value, int):
        _integer(value, "mac", 1, (1 << 48) - 1)
        length = 1 if value <= 255 else 3 if value <= 0xFFFFFF else 6
        raw = value.to_bytes(length, "big")
    elif isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"[0-9]+", value):
            return parse_mac(int(value))
        if re.fullmatch(r"0[xX](?:[0-9a-fA-F]{2})+", value):
            raw = bytes.fromhex(value[2:])
        elif re.fullmatch(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2})+", value):
            raw = bytes.fromhex(value.replace(":", ""))
        elif re.fullmatch(r"[0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2})+", value):
            raw = bytes.fromhex(value.replace("-", ""))
        else:
            raise ValueError("mac must be decimal, even-length 0x hex, or separated hex octets")
    else:
        raise ValueError("mac must be an integer, a hex/decimal string, or bytes")
    if len(raw) not in (1, 3, 6):
        raise ValueError("mac must contain 1, 3, or 6 octets (BACpypes3 MACAddress support)")
    if not any(raw):
        raise ValueError("the all-zero mac is reserved for the router")
    return raw


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    """Immutable address and local alias of a virtual device."""

    endpoint: str
    network: int
    mac: bytes
    device_id: int
    key: str | None = None

    def __post_init__(self) -> None:
        validate_network(self.network)
        validate_device_id(self.device_id)
        object.__setattr__(self, "mac", parse_mac(self.mac))
        if self.key is not None and (not isinstance(self.key, str) or not self.key.strip()):
            raise ValueError("key must be a nonempty string or None")

    @property
    def address(self) -> str:
        """BACnet address, used after registering the gateway route on a client."""
        return str(RemoteStation(self.network, self.mac))

    @property
    def route_key(self) -> tuple[str, int, bytes]:
        return self.endpoint, self.network, self.mac

    def as_dict(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "network": self.network,
            "mac": "0x" + self.mac.hex(),
            "address": self.address,
            "device_id": self.device_id,
            "key": self.key,
        }
