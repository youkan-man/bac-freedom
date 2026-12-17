"""Command line launcher for reproducible local BACnet test networks."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import math
import signal
import sys
from pathlib import Path
from typing import Any

from bacpypes3.basetypes import EngineeringUnits

from .identity import allocate_device_id, parse_mac, validate_device_id, validate_network


class ConfigurationError(ValueError):
    """A configuration cannot be started without changing its contents."""


_LAB_DEFAULTS = {
    "ip": "127.0.0.1/32",
    "port": 47808,
    "network": 2000,
    "ip_network": 1,
    "router_device_id": 4194302,
}
_DEVICE_FIELDS = {"device_id", "mac", "name", "key", "network", "objects"}
_OBJECT_FIELDS = {"type", "name", "instance", "value", "units", "writable"}
_REAL_MAX = 3.4028234663852886e38


def _mapping(value: Any, location: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigurationError(f"{location}: JSON object required")
    unexpected = value.keys() - allowed
    if unexpected:
        raise ConfigurationError(f"{location}: unknown fields: {', '.join(sorted(unexpected))}")
    return value


def _required(data: dict[str, Any], fields: set[str], location: str) -> None:
    missing = fields - data.keys()
    if missing:
        raise ConfigurationError(f"{location}: missing fields: {', '.join(sorted(missing))}")


def _text(value: Any, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{location}: non-empty string required")
    return value


def _integer(value: Any, location: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConfigurationError(f"{location}: integer from {minimum} to {maximum} required")
    return value


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ConfigurationError(f"non-finite JSON number is not allowed: {value}")


def validate_config(raw: Any) -> dict[str, Any]:
    """Validate the complete configuration before any network socket is opened.

    The result contains defaults, resolved device IDs, normalized MAC strings,
    and independent copies of the accepted fields. Unknown fields are errors,
    including object options which do not apply to the selected object type.
    """
    document = _mapping(raw, "config", {"lab", "devices"})
    _required(document, {"devices"}, "config")
    lab_raw = _mapping(document.get("lab", {}), "lab", set(_LAB_DEFAULTS))
    lab = dict(_LAB_DEFAULTS, **lab_raw)

    ip = _text(lab["ip"], "lab.ip")
    try:
        interface = ipaddress.IPv4Interface(ip)
    except (ValueError, TypeError) as exc:
        raise ConfigurationError(
            "lab.ip: an IPv4 address with optional prefix is required"
        ) from exc
    if (
        interface.ip.is_unspecified
        or interface.ip.is_multicast
        or int(interface.ip) == 0xFFFFFFFF
        or (
            interface.network.prefixlen < 31 and interface.ip == interface.network.broadcast_address
        )
    ):
        raise ConfigurationError("lab.ip: use a specific unicast IPv4 address")
    lab["ip"] = str(interface)
    lab["port"] = _integer(lab["port"], "lab.port", 1, 65535)
    for field in ("network", "ip_network"):
        _integer(lab[field], f"lab.{field}", 1, 65534)
        validate_network(lab[field])
    _integer(lab["router_device_id"], "lab.router_device_id", 0, 4194302)
    validate_device_id(lab["router_device_id"])
    if lab["network"] == lab["ip_network"]:
        raise ConfigurationError("lab.network must differ from lab.ip_network")

    if not isinstance(document["devices"], list) or not document["devices"]:
        raise ConfigurationError("devices: a non-empty array is required")

    # Reserve explicit IDs across the entire configuration first. An automatic
    # device earlier in the array must never consume a later device's fixed ID.
    device_ids = {lab["router_device_id"]}
    devices = []
    for index, raw_device in enumerate(document["devices"]):
        location = f"devices[{index}]"
        device = dict(_mapping(raw_device, location, _DEVICE_FIELDS))
        _required(device, {"mac", "name"}, location)
        if device.get("device_id") is not None:
            device_id = _integer(device["device_id"], f"{location}.device_id", 0, 4194302)
            validate_device_id(device_id)
            if device_id in device_ids:
                raise ConfigurationError(f"{location}.device_id: duplicate device ID {device_id}")
            device_ids.add(device_id)
        devices.append(device)

    addresses: set[tuple[int, bytes]] = set()
    keys: set[str] = set()
    for index, device in enumerate(devices):
        location = f"devices[{index}]"
        if device.get("device_id") is None:
            try:
                device["device_id"] = allocate_device_id(device_ids)
            except ValueError as exc:
                raise ConfigurationError(f"{location}.device_id: {exc}") from exc
            device_ids.add(device["device_id"])
        device["name"] = _text(device["name"], f"{location}.name")
        if device["name"] == "NetworkPort-1":
            raise ConfigurationError(f"{location}.name: NetworkPort-1 is reserved")
        network = device.setdefault("network", lab["network"])
        _integer(network, f"{location}.network", 1, 65534)
        validate_network(network)
        if network == lab["ip_network"]:
            raise ConfigurationError(f"{location}.network conflicts with lab.ip_network")
        try:
            if type(device["mac"]) not in (int, str):
                raise ValueError("JSON MAC must be an integer or string")
            mac = parse_mac(device["mac"])
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"{location}.mac: {exc}") from exc
        address = (network, mac)
        if address in addresses:
            raise ConfigurationError(f"{location}: duplicate network/MAC address")
        addresses.add(address)
        device["mac"] = "0x" + mac.hex()
        if "key" in device:
            key = _text(device["key"], f"{location}.key")
            if key in keys:
                raise ConfigurationError(f"{location}.key: duplicate key {key!r}")
            keys.add(key)

        objects_raw = device.get("objects", [])
        if not isinstance(objects_raw, list):
            raise ConfigurationError(f"{location}.objects: an array is required")
        object_ids: set[tuple[str, int]] = set()
        object_names = {device["name"], "NetworkPort-1"}
        objects = []
        for object_index, raw_object in enumerate(objects_raw):
            obj_location = f"{location}.objects[{object_index}]"
            obj = dict(_mapping(raw_object, obj_location, _OBJECT_FIELDS))
            _required(obj, {"type", "name", "instance", "value"}, obj_location)
            if obj["type"] not in ("analog-value", "binary-value"):
                raise ConfigurationError(f"{obj_location}.type: use analog-value or binary-value")
            obj["name"] = _text(obj["name"], f"{obj_location}.name")
            obj["instance"] = _integer(obj["instance"], f"{obj_location}.instance", 0, 4194302)
            oid = (obj["type"], obj["instance"])
            if oid in object_ids:
                raise ConfigurationError(f"{obj_location}: duplicate object type/instance")
            if obj["name"] in object_names:
                raise ConfigurationError(f"{obj_location}.name: duplicate or reserved object name")
            object_ids.add(oid)
            object_names.add(obj["name"])
            obj.setdefault("writable", True)
            if type(obj["writable"]) is not bool:
                raise ConfigurationError(f"{obj_location}.writable: a JSON boolean is required")
            if obj["type"] == "analog-value":
                value = obj["value"]
                if type(value) not in (int, float):
                    raise ConfigurationError(f"{obj_location}.value: a finite number is required")
                try:
                    value = float(value)
                except (ValueError, OverflowError) as exc:
                    raise ConfigurationError(
                        f"{obj_location}.value: outside BACnet Real range"
                    ) from exc
                if not math.isfinite(value) or abs(value) > _REAL_MAX:
                    raise ConfigurationError(f"{obj_location}.value: outside BACnet Real range")
                obj["value"] = value
                units = obj.setdefault("units", "noUnits")
                _text(units, f"{obj_location}.units")
                try:
                    EngineeringUnits(units)
                except ValueError as exc:
                    raise ConfigurationError(
                        f"{obj_location}.units: unknown BACnet units {units!r}"
                    ) from exc
            else:
                if "units" in obj:
                    raise ConfigurationError(
                        f"{obj_location}.units: binary values do not have units"
                    )
                if type(obj["value"]) is not bool:
                    raise ConfigurationError(f"{obj_location}.value: a JSON boolean is required")
            objects.append(obj)
        device["objects"] = objects
    return {"lab": lab, "devices": devices}


def load_config(path: str | Path) -> dict[str, Any]:
    """Read UTF-8 JSON without accepting duplicate keys or NaN/Infinity."""
    with Path(path).open(encoding="utf-8") as stream:
        data = json.load(
            stream,
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    return validate_config(data)


async def serve(config: dict[str, Any], duration: float | None = None) -> None:
    """Run a validated configuration until a signal or the requested duration."""
    from . import Lab

    config = validate_config(config)
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        raise ConfigurationError("duration must be a positive finite number")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            signals.append(sig)
        except (NotImplementedError, RuntimeError):
            # asyncio.run handles Ctrl+C on platforms without signal handlers.
            pass
    try:
        async with Lab(**config["lab"]) as lab:
            inventory = []
            for cfg in config["devices"]:
                device = lab.device(**{k: v for k, v in cfg.items() if k != "objects"})
                for obj in cfg["objects"]:
                    kwargs = {"writable": obj["writable"]}
                    if obj["type"] == "analog-value":
                        kwargs["units"] = obj["units"]
                        device.add_analog_value(
                            obj["name"], obj["instance"], obj["value"], **kwargs
                        )
                    else:
                        device.add_binary_value(
                            obj["name"], obj["instance"], obj["value"], **kwargs
                        )
                inventory.append(
                    {
                        "device_id": device.identity.device_id,
                        "name": cfg["name"],
                        "key": device.identity.key,
                        "endpoint": device.identity.endpoint,
                        "address": device.address,
                        "objects": len(cfg["objects"]),
                    }
                )
            print(
                json.dumps({"status": "ready", "devices": inventory}, ensure_ascii=False),
                flush=True,
            )
            if duration is None:
                await stop.wait()
            else:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=duration)
                except asyncio.TimeoutError:
                    pass
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bac-freedom",
        description="Run multiple routed BACnet test devices behind one IPv4/UDP endpoint.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser(
        "validate", help="Validate a JSON configuration without opening sockets."
    )
    validate.add_argument("config", type=Path)
    run = commands.add_parser("serve", help="Start the configured BACnet test devices.")
    run.add_argument("config", type=Path)
    run.add_argument(
        "--duration", type=float, metavar="SECONDS", help="Stop automatically after this duration."
    )
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command == "validate":
            print(json.dumps({"status": "valid", "config": config}, ensure_ascii=False, indent=2))
        else:
            asyncio.run(serve(config, args.duration))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"bac-freedom: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
