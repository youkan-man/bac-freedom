"""One-step device setup, value batches and scoped subscriptions on real devices."""

import asyncio
import copy
import os
import pickle
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import get_args

import BAC0
import pytest
from BAC0.core.io.IOExceptions import ApplicationNotStarted
from bacpypes3.apdu import Error
from bacpypes3.basetypes import BinaryPV
from bacpypes3.local.analog import AnalogInputObject
from bacpypes3.object import AccumulatorObject
from bacpypes3.primitivedata import Real
from conftest import deadline, independent_client

from bacfreedom import (
    BacnetService,
    BacnetSettings,
    Lab,
    PointKind,
    install_patch,
    uninstall_patch,
)
from bacfreedom.objects import _CLASSES
from bacfreedom.transport import _ManagedApplication

TEMPLATE = {
    "Room": {"type": "analog-input", "units": "degreesCelsius", "value": 20.5},
    "Target": {"type": "analog-value", "value": 23.0},
    "Run": "binary-value",
    "Total": {"type": "accumulator", "max_pres_value": 99},
    "Label": "characterstring-value",
    "Mode": {"type": "multi-state-output", "states": ["Off", "On"]},
}


@deadline(7)
async def test_initial_template_factory_and_external_client(udp_port):
    original = copy.deepcopy(TEMPLATE)
    async with (
        BacnetService(BacnetSettings(port=udp_port)) as service,
        independent_client() as client,
    ):
        a = service.create_device(key="a", objects=TEMPLATE)
        b = await service.create_device_async(key="b", objects=TEMPLATE)
        assert list(a.get_values()) == list(TEMPLATE)
        assert a.get_values() == b.get_values()
        room, target, run, total, label, mode = a.objects.points()
        assert type(room) is AnalogInputObject
        assert type(total) is AccumulatorObject
        assert room is a.objects["Room"] and room is not b.objects["Room"]
        assert a.get_values((room, run)) == {"Room": 20.5, "Run": BinaryPV.inactive}
        assert list(a.get_values("Label", ("analogValue", 1), mode)) == ["Label", "Target", "Mode"]
        assert list(a.get_values(("analog-input", 1))) == ["Room"]
        # A snapshot can be used directly as a later update.
        initial = a.get_values()
        updated = a.set_values(
            {room: 22.0, ("binaryValue", 1): True, "Total": 10}, Mode=2, Label="運転中"
        )
        assert updated == {
            "Room": 22,
            "Run": BinaryPV.active,
            "Total": 10,
            "Mode": 2,
            "Label": "運転中",
        }
        assert isinstance(updated["Room"], Real)
        assert b.get_values() == initial
        await service.register_routes(client)
        assert await client.read_property(a.address, room.objectIdentifier, "present-value") == 22
        with pytest.raises(Error):
            await client.write_property(a.address, room.objectIdentifier, "present-value", 77)
        await client.write_property(
            a.address, target.objectIdentifier, "present-value", 26, priority=8
        )
        assert a.set_values(Target=25)["Target"] == 26
        assert await client.read_property(a.address, target.objectIdentifier, "present-value") == 26
        await b.release_value(target, priority=8)
        assert a.get_value(target) == 25
        assert a.set_values(initial) == initial
        assert TEMPLATE == original


@deadline(5)
async def test_all_point_kinds_support_defaults_batch_updates_and_restore(udp_port):
    assert set(get_args(PointKind)) == set(_CLASSES)
    async with Lab(port=udp_port) as lab:
        device = lab.device(objects={kind: kind for kind in get_args(PointKind)})
        before = device.get_values()
        events = asyncio.Queue()
        updates = {name: 2 for name in before}
        for name in ("binary-input", "binary-output", "binary-value"):
            updates[name] = True
        updates["characterstring-value"] = "運転中"

        def changed(point, old, new):
            events.put_nowait((str(point.objectName), old, new))

        with device.watch(changed):
            after = device.set_values(updates)
            assert list(after) == list(get_args(PointKind))
            assert after == updates
            assert [await events.get() for _ in before] == [
                (name, before[name], after[name]) for name in before
            ]
        assert device.set_values(before) == before


async def test_named_and_row_templates_share_numbering_and_strict_validation(udp_port):
    async with Lab(port=udp_port) as lab:
        dev = lab.device(
            objects={"A": "analog-input", "B": {"type": "analog-input", "instance": 1}}
        )
        assert [p.objectIdentifier[1] for p in dev.objects.points()] == [2, 1]
        extra = dev.objects.many({"C": "analog-input", "D": {"type": "binary-value", "unused": 12}})
        assert dev.get_values(extra) == {"C": 0, "D": BinaryPV.inactive}
        assert extra[0].objectIdentifier[1] == 3
        with pytest.raises(ValueError, match="missing fields"):
            dev.objects.create_many({"X": "analog-value"}, strict=True)
        assert dev.get_values([]) == {}
        assert "X" not in dev.get_values()
        install_patch()
        try:
            patched = BAC0.start(shared=lab, objects=[{"type": "accumulator", "name": "A"}])
            assert patched.get_values() == {"A": 0}
        finally:
            uninstall_patch()


async def test_rejected_initialization_does_not_reserve_key_id_mac_or_publish_points(
    udp_port, monkeypatch
):
    async with Lab(port=udp_port) as lab:
        options = dict(device_id=1, mac=7, name="Meter", network=2100, key="meter")
        for bad in (
            {"Meter": "binary-value"},
            {"X": {"type": "analog-value", "name": "Y"}},
            {"A": "bad-type"},
            {"NetworkPort-1": "binary-input"},
            [{"name": "A", "type": "analog-value"}, {"name": "A", "type": "binary-value"}],
        ):
            with pytest.raises(ValueError):
                lab.device(**options, objects=bad)
            assert not lab.devices and 2100 not in lab.networks
        original = _ManagedApplication.add_object

        def fail(self, obj, **kwargs):
            original(self, obj, **kwargs)
            if obj.objectName == "Total":
                raise RuntimeError("injected registration error")

        with monkeypatch.context() as patch:
            patch.setattr(_ManagedApplication, "add_object", fail)
            with pytest.raises(RuntimeError, match="registration error"):
                lab.device(**options, objects=TEMPLATE)
        assert not lab.devices
        assert not lab._transport._children
        assert not await lab.discover(timeout=0.06)
        dev = lab.device(**options, objects=TEMPLATE)
        assert dev is lab.get("meter")
        assert len(await lab.discover(timeout=0.08)) == 1


async def test_preflight_rejects_bad_batches_before_any_setter(udp_port):
    async with Lab(port=udp_port) as lab:
        dev = lab.device(objects=TEMPLATE)
        foreign = lab.device(objects=TEMPLATE)
        initial = dev.get_values()
        for key, bad in [
            ("Total", 100),
            ("Room", "invalid"),
            ("Mode", 3),
            ("Mode", 0),
            (foreign.objects["Target"], 20),
            (dev.objects["Run"], True),
            ("missing", 0),
        ]:
            with pytest.raises((ValueError, KeyError)):
                dev.set_values({"Run": True, key: bad})
            assert dev.get_values() == initial
        with pytest.raises(ValueError, match="duplicate"):
            dev.set_values({"Room": 21}, Room=22)
        assert dev.get_values() == initial


@deadline(5)
async def test_group_watch_follows_new_points_and_detaches_deleted_instances(udp_port):
    async with BacnetService(BacnetSettings(port=udp_port)) as service:
        dev = service.create_device()
        events = asyncio.Queue()
        loop = asyncio.get_running_loop()

        async def changed(point, old, new):
            assert asyncio.get_running_loop() is loop
            events.put_nowait((point, old, new))

        with dev.watch(changed):
            x, y = dev.objects.many({"x": "analog-value", "y": "accumulator"})
            dev.set_values(x=1, y=1)
            dev.add_pulses(y)
            assert [await events.get() for _ in range(3)] == [(x, 0, 1), (y, 0, 1), (y, 1, 2)]
            dev.app.delete_object(x)
            dev.app.delete_object(y)
            assert not x._property_monitors["presentValue"]
            updated = dev.objects.analog_value("x")
            x.presentValue = 15
            dev.set_value(updated, 4)
            assert await events.get() == (updated, 0, 4)
        assert not dev.app._listeners
        assert not updated._property_monitors["presentValue"]
        dev.set_value(updated, 5)
        assert events.empty()


@deadline(5)
async def test_partial_group_resolves_first_and_unsubscribes_after_exception(udp_port):
    async with Lab(port=udp_port) as lab:
        d = lab.device(objects=TEMPLATE)
        r, t = d.objects["Room"], d.objects["Total"]
        events = asyncio.Queue()

        def record(p, old, new):
            events.put_nowait((p, old, new))

        with pytest.raises(KeyError):
            d.on_change([r, "missing"], record)
        assert not d.app._listeners
        with pytest.raises(RuntimeError, match="leave block"), d.watch(record, r, t, "Room"):
            assert len(d.app._listeners) == 1
            d.set_values(Room=21, Run=True, Total=5)
            assert await events.get() == (r, 20.5, 21)
            assert await events.get() == (t, 0, 5)
            d.app.delete_object(r)
            d.add_pulses(t)
            assert await events.get() == (t, 5, 6)
            raise RuntimeError("leave block")
        assert not d.app._listeners
        token = d.objects.on_change(d.objects.points(), record)
        d.objects.cancel_change(token)
        assert not d.app._listeners


@deadline(5)
async def test_wait_for_value_ready_transient_timeout_cancel_and_removal(udp_port):
    async with Lab(port=udp_port) as lab:
        d = lab.device(objects=TEMPLATE)
        assert await d.wait_for_value("Room", 20.5) == 20.5

        async def wait(point):
            task = asyncio.create_task(d.wait_for_value(point, 8, timeout=3))
            await asyncio.sleep(0)
            assert d.app._listeners
            return task

        pending = await wait("Total")
        d.add_pulses("Total", 8)
        d.add_pulses("Total")
        assert await pending == 8
        with pytest.raises(asyncio.TimeoutError):
            await d.wait_for_value("Total", 5, timeout=0.02)
        assert not d.app._listeners
        pending = await wait("Room")
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not d.app._listeners
        pending = await wait("Room")
        d.app.delete_object(d.objects["Room"])
        with pytest.raises(ApplicationNotStarted):
            await pending
        pending = await wait("Total")
        await d.aclose()
        with pytest.raises(ApplicationNotStarted):
            await pending


def test_batch_snapshots_are_consistent_across_threads(udp_port):
    with BacnetService(BacnetSettings(port=udp_port)) as s, ThreadPoolExecutor(6) as pool:
        dev = s.create_device(objects={"a": "analog-value", "b": "analog-value"})

        def update(i):
            assert dev.set_values(a=i, b=i) == {"a": i, "b": i}
            snapshot = dev.get_values()
            assert snapshot["a"] == snapshot["b"]

        list(pool.map(update, range(200), timeout=6))


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFO cleanup")
def test_shutdown_retires_namespace_before_concurrent_unlink(monkeypatch):
    from bacfreedom import _pipes

    channel = _pipes.Pipes()
    root = Path(channel.directory)
    original = _pipes.rmtree

    def check(directory):
        assert not root.exists()
        original(directory)

    monkeypatch.setattr(_pipes, "rmtree", check)
    with _pipes.connect(channel.address, channel.key):
        channel.close()
    assert not Path(str(root) + ".closing").exists()


def _batch_child(service):
    async def run():
        with service:
            dev = await service.create_device_async(key="batch", objects=TEMPLATE)
            rows = ({"name": name, "type": "analog-value"} for name in ("A", "B"))
            a, b = dev.objects.many(rows)
            events = asyncio.Queue()

            def observe(point, old, new):
                events.put_nowait((point, old, new))

            with dev.watch(observe, a, b):
                actual = dev.set_values({a: 12, ("analog-value", 3): 13, "Label": "試験"}, Run=True)
                assert actual == {"A": 12, "B": 13, "Label": "試験", "Run": BinaryPV.active}
                assert await asyncio.wait_for(events.get(), 2) == (a, 0, 12)
                assert await asyncio.wait_for(events.get(), 2) == (b, 0, 13)
            assert dev.get_values([a, b]) == {"A": 12, "B": 13}
            assert await dev.wait_for_value(a, 12, timeout=0.5) == 12
            assert dev.get_values()["Label"] == "試験"
            with dev.watch(observe):
                (count,) = dev.objects.many({"counter": "accumulator"})
                dev.add_pulses(count)
                assert await asyncio.wait_for(events.get(), 2) == (count, 0, 1)

    asyncio.run(run())


@pytest.mark.parametrize("module", ["multiprocessing", "multiprocess"])
def test_spawn_native_references_in_updates_and_group_listener(udp_port, module):
    ctx = pytest.importorskip(module).get_context("spawn")
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        child = ctx.Process(target=_batch_child, args=(service,))
        child.start()
        try:
            child.join(timeout=12)
            assert child.exitcode == 0
            dev = service.get_device("batch")
            assert dev.get_values("A", "B", "counter") == {"A": 12, "B": 13, "counter": 1}
            assert not dev.app._listeners
        finally:
            if child.is_alive():
                child.terminate()
                child.join(3)
            child.close()


@deadline(8)
async def test_ipc_wait_survives_idle_intervals_and_cancels_in_owner(udp_port):
    async with BacnetService(BacnetSettings(port=udp_port)) as owner:
        dev = owner.create_device(key="sensor", objects={"Room": "analog-input"})
        client = pickle.loads(pickle.dumps(owner))

        async def expect_listener(active):
            for _ in range(200):
                if owner.call(lambda: bool(dev.app._listeners)) == active:
                    return
                await asyncio.sleep(0.01)
            pytest.fail(f"expected subscription active={active}")

        with client:
            remote = client.get_device("sensor")
            with pytest.raises(asyncio.TimeoutError):
                await remote.wait_for_value("Room", 8, timeout=0.65)
            await expect_listener(False)
            pending = asyncio.create_task(remote.wait_for_value("Room", 8, timeout=60))
            await expect_listener(True)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            await expect_listener(False)
            request = client.submit(remote.wait_for_value, "Room", 8, timeout=60)
            await expect_listener(True)
            assert request.cancel()
            await expect_listener(False)
            pending = asyncio.create_task(client.invoke(remote.wait_for_value, "Room", 8))
            await expect_listener(True)
            dev.set_value("Room", 8)
            assert await pending == 8
            await expect_listener(False)


@deadline(5)
async def test_short_watch_scope_keeps_pending_events_but_not_later_updates(udp_port):
    async with BacnetService(BacnetSettings(port=udp_port)) as service:
        dev = service.create_device(objects=TEMPLATE)
        events = asyncio.Queue()

        async def observe(point, old, new):
            await asyncio.sleep(0)
            events.put_nowait((str(point.objectName), old, new))

        with dev.watch(observe, "Room", "Total"):
            for i in range(1, 11):
                dev.set_values(Room=i, Total=i)
        dev.set_values(Room=70, Total=70, Run=True)
        assert await dev.wait_for_value("Run", "active", timeout=0.5) == BinaryPV.active
        for i in range(1, 11):
            assert await events.get() == ("Room", i - 1 if i > 1 else 20.5, i)
            assert await events.get() == ("Total", i - 1, i)
        assert events.empty()
        assert not dev.app._listeners
