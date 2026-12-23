"""Configurations fail before binding; CLI startup is reviewable and restartable."""

import copy
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from bacfreedom.cli import ConfigurationError, load_config, main, validate_config

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def configuration():
    return json.loads((ROOT / "examples/lab.json").read_text(encoding="utf-8"))


def test_validate_does_not_open_sockets(configuration, tmp_path, monkeypatch, capsys):
    path = tmp_path / "lab.json"
    path.write_text(json.dumps(configuration), encoding="utf-8")

    def forbidden_socket(*args, **kwargs):
        raise AssertionError("validation must not open a socket")

    monkeypatch.setattr(socket, "socket", forbidden_socket)
    assert main(["validate", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "valid"
    assert result["config"]["lab"]["receive_broadcast"] is True
    assert [device["mac"] for device in result["config"]["devices"]] == ["0x01", "0x02", "0x01"]


def test_factory_example_resolves_fixed_and_automatic_instances_before_startup():
    config = load_config(ROOT / "examples/object_factory.json")
    objects = config["devices"][0]["objects"]
    assert [(obj["name"], obj["instance"], obj["writable"]) for obj in objects] == [
        ("Room", 2, False),
        ("Outdoor", 1, False),
        ("Setpoint", 1, True),
        ("Start", 1, True),
        ("Mode", 1, True),
        ("Energy", 1, False),
    ]
    assert validate_config(config) == config
    assert validate_config(json.loads(json.dumps(config))) == config


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("lab", "ip"), "::1"),
        (("lab", "ip"), "224.0.0.1/32"),
        (("lab", "ip"), "192.168.1.255/24"),
        (("lab", "port"), True),
        (("lab", "receive_broadcast"), "false"),
        (("lab", "network"), 65535),
        (("lab", "ip_network"), 2000),
        (("devices", 0, "name"), "NetworkPort-1"),
        (("devices", 0, "mac"), "0x00"),
        (("devices", 0, "mac"), True),
        (("devices", 0, "network"), 1),
        (("devices", 0, "device_id"), 4194302),
        (("devices", 1, "device_id"), 1001),
        (("devices", 1, "mac"), "0x01"),
        (("devices", 1, "key"), "floor1/ahuA"),
        (("devices", 0, "objects", 0, "name"), "AHU-A"),
        (("devices", 0, "objects", 0, "instance"), True),
        (("devices", 0, "objects", 0, "value"), float("nan")),
        (("devices", 0, "objects", 0, "value"), 1e100),
        (("devices", 0, "objects", 0, "value"), False),
        (("devices", 0, "objects", 0, "units"), "invented-unit"),
        (("devices", 0, "objects", 0, "writable"), "false"),
        (("devices", 0, "objects", 1, "value"), 1),
    ],
)
def test_invalid_configurations_are_rejected(configuration, path, value):
    selected = configuration
    for component in path[:-1]:
        selected = selected[component]
    selected[path[-1]] = value
    with pytest.raises(ConfigurationError):
        validate_config(configuration)


def test_unknown_or_inapplicable_fields_are_not_silently_ignored(configuration):
    configuration["devices"][0]["objects"][1]["units"] = "percent"
    with pytest.raises(ConfigurationError, match="binary values do not have units"):
        validate_config(configuration)
    configuration["devices"][0]["objects"][1].pop("units")
    configuration["devices"][0]["mac_address"] = 17
    with pytest.raises(ConfigurationError, match="unknown fields"):
        validate_config(configuration)


def test_same_object_id_only_conflicts_within_its_device(configuration):
    # The example intentionally reuses analog-value:1 across three devices.
    validate_config(configuration)
    point = copy.deepcopy(configuration["devices"][0]["objects"][0])
    point["name"] = "Another temperature"
    configuration["devices"][0]["objects"].append(point)
    with pytest.raises(ConfigurationError, match="duplicate object type/instance"):
        validate_config(configuration)


@pytest.mark.parametrize(
    "text",
    ['{"devices": [], "devices": []}', '{"devices": [], "bad": NaN}'],
)
def test_json_duplicate_keys_and_nonfinite_constants_fail(text, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_config(path)


def test_cli_duration_emits_shared_inventory_and_releases_socket(configuration, tmp_path, udp_port):
    configuration["lab"]["port"] = udp_port
    path = tmp_path / "lab.json"
    path.write_text(json.dumps(configuration), encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    for _ in range(2):
        completed = subprocess.run(
            [sys.executable, "-m", "bacfreedom", "serve", str(path), "--duration", "0.05"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        report = json.loads(completed.stdout)
        assert report["status"] == "ready"
        assert {device["endpoint"] for device in report["devices"]} == {f"127.0.0.1:{udp_port}"}
        assert {device["address"] for device in report["devices"]} == {"2000:1", "2000:2", "2001:1"}
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", udp_port))
