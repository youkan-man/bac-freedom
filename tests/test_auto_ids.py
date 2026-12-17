"""Automatic Device instances remain unique, observable, and safe to mix with explicit IDs."""

import asyncio
import copy
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import BAC0
import pytest
from bacpypes3.primitivedata import ObjectIdentifier
from conftest import independent_client, wire_discover

from bacfreedom import Lab, install_patch, uninstall_patch
from bacfreedom import identity as identity_module
from bacfreedom.cli import ConfigurationError, main, validate_config

ROOT = Path(__file__).resolve().parents[1]


async def test_omitted_and_none_ids_are_announced_and_available_for_lookup(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        first = lab.device(key="first")
        second = lab.device(device_id=None, key="second")
        assert (first.identity.device_id, second.identity.device_id) == (1, 2)
        assert first.app.device_object.objectIdentifier == ObjectIdentifier(("device", 1))
        assert second.app.device_object.objectIdentifier == ObjectIdentifier(("device", 2))
        assert lab.get(1) is lab.get("first") is first
        assert lab.get(2) is lab.get("second") is second
        replies = await wire_discover(lab.endpoint, lab.network)
        assert set(replies) == {1, 2}
        assert replies[1] == (("127.0.0.1", udp_port), (2000, first.identity.mac))
        assert replies[2] == (("127.0.0.1", udp_port), (2000, second.identity.mac))
        first.add_analog_value("Measurement", 1, 21.5)
        second.add_analog_value("Measurement", 1, 28.0)
        await lab.register_routes(client)
        values = await asyncio.gather(
            client.read_property(first.address, "analog-value,1", "present-value"),
            client.read_property(second.address, "analog-value,1", "present-value"),
        )
        assert list(map(float, values)) == [21.5, 28.0]


async def test_mixed_ids_skip_router_and_keep_existing_devices_unchanged(udp_port):
    async with Lab(port=udp_port, router_device_id=2) as lab:
        explicit = lab.device(device_id=4, key="explicit")
        zero = lab.device(device_id=0, key="zero")
        first = lab.device(key="automatic-1")
        second = lab.device(network=2001, key="automatic-2")
        assert (first.Boid, second.Boid) == (1, 3)
        explicit_identity = explicit.identity
        second_identity = second.identity
        with pytest.raises(ValueError, match="duplicate device_id"):
            lab.device(device_id=4, mac=20)
        await first.aclose()
        replacement = lab.device()
        assert replacement.Boid == 1
        assert lab.get(4) is explicit and explicit.identity == explicit_identity
        assert lab.get(3) is second and second.identity == second_identity
        assert zero.Boid == 0 and lab.get(0) is zero


@pytest.mark.parametrize("invalid", [{"name": ""}, {"key": "taken"}, {"mac": 0}])
async def test_failed_validation_does_not_consume_an_automatic_id(udp_port, invalid):
    async with Lab(port=udp_port) as lab:
        original = lab.device(key="taken")
        with pytest.raises(ValueError):
            lab.device(**invalid)
        assert lab.devices == (original,)
        assert lab.device().Boid == 2


async def test_application_creation_failure_does_not_consume_an_id(udp_port, monkeypatch):
    async with Lab(port=udp_port) as lab:

        def unavailable_application(**kwargs):
            raise RuntimeError("fixture application creation failure")

        with monkeypatch.context() as patch:
            patch.setattr(lab._transport, "create_application", unavailable_application)
            with pytest.raises(RuntimeError, match="fixture application creation failure"):
                lab.device()
        assert not lab.devices
        assert lab.device().Boid == 1


async def test_generated_mac_collision_skips_auto_id_but_never_changes_explicit_id(udp_port):
    async with Lab(port=udp_port) as lab:
        blocker = lab.device(device_id=100, mac="0x000002")
        automatic = lab.device()
        assert automatic.Boid == 2
        assert automatic.identity.mac == b"\x00\x00\x03"
        with pytest.raises(ValueError, match="duplicate BACnet address"):
            lab.device(device_id=1)
        explicit = lab.device(device_id=1, mac=7)
        assert explicit.Boid == 1
        assert lab.get(100) is blocker and blocker.identity.mac == b"\x00\x00\x02"
        assert lab.get(2) is automatic


async def test_generated_mac_collision_is_scoped_to_its_network(udp_port):
    async with Lab(port=udp_port) as lab:
        lab.device(device_id=100, mac="0x000002", network=2001)
        automatic = lab.device(network=2000)
        assert automatic.Boid == 1
        assert automatic.identity.mac == b"\x00\x00\x02"


async def test_explicit_mac_does_not_exclude_a_free_automatic_id(udp_port):
    async with Lab(port=udp_port) as lab:
        lab.device(device_id=100, mac="0x000002")
        automatic = lab.device(mac=7)
        assert automatic.Boid == 1
        assert automatic.identity.mac == b"\x07"


@pytest.mark.parametrize("invalid_id", [False, "auto"])
async def test_invalid_explicit_ids_are_not_treated_as_automatic(udp_port, invalid_id):
    async with Lab(port=udp_port) as lab:
        with pytest.raises(ValueError):
            lab.device(device_id=invalid_id)
        assert lab.device().Boid == 1


async def test_exhaustion_preserves_devices_and_releases_deleted_id(udp_port, monkeypatch):
    # Exercise the actual Lab path at its range boundary without creating
    # millions of devices. The router owns the middle of this reduced range.
    monkeypatch.setattr(identity_module, "MAX_DEVICE_ID", 3)
    async with Lab(port=udp_port, router_device_id=2) as lab:
        first = lab.device()
        last = lab.device()
        assert (first.Boid, last.Boid) == (1, 3)
        with pytest.raises(ValueError, match="no free device_id"):
            lab.device()
        assert lab.devices == (first, last)
        zero = lab.device(device_id=0)
        assert zero.Boid == 0
        await first.aclose()
        assert lab.device().Boid == 1
        assert lab.get(3) is last


async def test_all_bac0_entry_points_accept_omitted_or_none_device_id(udp_port):
    install_patch()
    try:
        async with Lab(port=udp_port) as lab:
            first = BAC0.start(shared=lab)
            second = BAC0.lite(shared=lab, deviceId=None)
            third = BAC0.connect(shared=lab, device_id=None)
            explicit = BAC0.start(shared=lab, deviceId=0)
            assert [device.Boid for device in (first, second, third, explicit)] == [1, 2, 3, 0]
            assert all(lab.get(device.Boid) is device for device in lab.devices)
    finally:
        uninstall_patch()


def test_cli_reserves_later_explicit_ids_before_assigning_automatic_ids(monkeypatch):
    raw = {
        "lab": {"router_device_id": 2},
        "devices": [
            {"name": "Automatic A", "mac": 10},
            {"device_id": 0, "name": "Explicit zero", "mac": 11},
            {"device_id": 1, "name": "Explicit one", "mac": 12, "network": 2001},
            {"device_id": None, "name": "Automatic B", "mac": 13},
            {"device_id": 4, "name": "Explicit four", "mac": 14},
        ],
    }
    original = copy.deepcopy(raw)

    def forbidden_socket(*args, **kwargs):
        raise AssertionError("automatic IDs must be resolved before opening sockets")

    monkeypatch.setattr(socket, "socket", forbidden_socket)
    normalized = validate_config(raw)
    assert [device["device_id"] for device in normalized["devices"]] == [3, 0, 1, 5, 4]
    assert raw == original
    assert validate_config(normalized) == normalized


@pytest.mark.parametrize("explicit_id", [0, 1])
def test_cli_duplicate_explicit_ids_are_rejected_with_automatic_entries(explicit_id):
    raw = {
        "devices": [
            {"name": "Automatic", "mac": 10},
            {"device_id": explicit_id, "name": "Explicit A", "mac": 11},
            {"device_id": explicit_id, "name": "Explicit B", "mac": 12},
        ]
    }
    with pytest.raises(ConfigurationError, match="duplicate device ID"):
        validate_config(raw)


def test_cli_validate_and_serve_report_the_same_assigned_ids(tmp_path, udp_port, capsys):
    raw = {
        "lab": {"port": udp_port},
        "devices": [
            {"name": "Automatic A", "mac": 10},
            {"device_id": None, "name": "Automatic B", "mac": 11},
            {"device_id": 1, "name": "Explicit", "mac": 12},
        ],
    }
    path = tmp_path / "auto-ids.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert main(["validate", str(path)]) == 0
    preview = json.loads(capsys.readouterr().out)
    preview_ids = [device["device_id"] for device in preview["config"]["devices"]]
    assert preview_ids == [2, 3, 1]
    completed = subprocess.run(
        [sys.executable, "-m", "bacfreedom", "serve", str(path), "--duration", "0.05"],
        cwd=ROOT,
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    running = json.loads(completed.stdout)
    assert running["status"] == "ready"
    assert [device["device_id"] for device in running["devices"]] == preview_ids
    assert {device["endpoint"] for device in running["devices"]} == {f"127.0.0.1:{udp_port}"}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", udp_port))
