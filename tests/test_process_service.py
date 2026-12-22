"""Real processes share one running service and its native BACnet registry."""

import asyncio
import multiprocessing
import os
import pickle
import socket
import threading

import pytest
from bacpypes3.apdu import Error
from bacpypes3.basetypes import ErrorCode, PropertyIdentifier
from bacpypes3.object import AccumulatorObject

from bacfreedom import BacnetService, BacnetSettings


def _child(service, index, parent_pid):
    assert os.getpid() != parent_pid
    with service:
        assert service.call(os.getpid) == parent_pid
        meter = service.get_device("meter")
        total = meter.objects["Total"]
        for _ in range(10):
            meter.add_pulses(total)

        device = service.create_device(key=f"sensor-{index}", network=2001)
        point = device.objects.analog_value("Temperature", 20 + index)
        assert device == service.get_device(device.Boid)
        assert device in service.devices
        assert device.objects["Temperature"] == point
        assert point.objectName == "Temperature"
        assert device.endpoint == service.endpoint
        assert service.submit(meter.read_value, point).result(timeout=4) == 20 + index
        assert service.call(meter.read_value, point) == 20 + index
        with pytest.raises(Error) as denied:
            service.call(device.write_value, total, 999)
        assert denied.value.errorCode == ErrorCode.writeAccessDenied

        async def exercise():
            reader = await service.create_device_async(key=f"reader-{index}")
            changes = asyncio.Queue()
            caller = asyncio.get_running_loop()

            def changed(property_identifier, property_value):
                assert asyncio.get_running_loop() is caller
                if property_identifier == PropertyIdentifier.presentValue:
                    changes.put_nowait(float(property_value))

            sub = reader.cov(device.address, point.objectIdentifier, lifetime=30, callback=changed)
            assert await asyncio.wait_for(changes.get(), 3) == 20 + index
            await reader.write_value(point, 25 + index, priority=8)
            assert await asyncio.wait_for(changes.get(), 3) == 25 + index
            reader.cancel_cov(sub)
            assert await reader.read_value(point) == 25 + index
            assert await service.invoke(reader.read_value, point) == 25 + index
            await reader.release_value(point, priority=8)
            assert device.get_value(point) == 20 + index
            assert device.Boid in [
                reply.iAmDeviceIdentifier[1] for reply in await service.discover(timeout=0.1)
            ]
            await service.remove_device(reader)
            assert reader.closed

        asyncio.run(exercise())
        with pytest.raises(ValueError, match="duplicate"):
            service.create_device(key=f"sensor-{index}")
    assert not service.is_running


def _join(processes):
    try:
        for process in processes:
            process.join(timeout=15)
            assert not process.is_alive(), "child process deadlocked"
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=3)
            process.close()


@pytest.mark.parametrize("module", ["multiprocessing", "multiprocess"])
@pytest.mark.parametrize("method", multiprocessing.get_all_start_methods())
def test_children_share_the_parent_and_do_not_rebind(module, method, udp_port):
    mp = pytest.importorskip(module)
    ctx = mp.get_context(method)
    if method == "forkserver":
        try:
            with socket.socket(socket.AF_UNIX):
                pass
        except PermissionError:
            pytest.skip("the Python forkserver itself requires AF_UNIX")
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        meter = service.create_device(key="meter")
        total = meter.objects.accumulator("Total")
        processes = [ctx.Process(target=_child, args=(service, i, os.getpid())) for i in range(2)]
        for process in processes:
            process.start()
        _join(processes)
        assert service.is_running
        assert isinstance(total, AccumulatorObject)
        assert meter.objects["Total"] is total
        assert meter.get_value(total) == 20
        assert len(service.devices) == len({d.Boid for d in service.devices}) == 3
        for i in range(2):
            point = service.get_device(f"sensor-{i}").objects["Temperature"]
            assert service.call(meter.read_value, point) == 20 + i


def _watch_parent(service, signal, control):
    assert service.is_running
    signal.send(True)
    assert control.poll(10)
    control.recv()
    assert not service.is_running
    with pytest.raises(RuntimeError, match="not running"):
        service.create_device(key="stale")


@pytest.mark.parametrize(
    "method", [m for m in ("fork", "spawn") if m in multiprocessing.get_all_start_methods()]
)
def test_parent_can_release_port_while_child_survives(method, udp_port):
    ctx = multiprocessing.get_context(method)
    ready, signal = ctx.Pipe(duplex=False)
    control, resume = ctx.Pipe(duplex=False)
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        child = ctx.Process(target=_watch_parent, args=(service, signal, control))
        child.start()
        try:
            assert ready.poll(6) and ready.recv()
            service.close()
            service.start_sync()
            assert service.create_device(key="new").Boid == 1
        finally:
            resume.send(True)
            _join([child])
            for pipe in (ready, signal, control, resume):
                pipe.close()
        assert len(service.devices) == 1


def test_shared_client_timeout_cleans_up_late_registration(udp_port, monkeypatch):
    entered, release, removed = threading.Event(), threading.Event(), threading.Event()
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        client = pickle.loads(pickle.dumps(service))
        lab = service._worker.lab
        original_create, original_remove = lab.device, lab.remove_device

        def create(**kwargs):
            device = original_create(**kwargs)
            entered.set()
            assert release.wait(3)
            return device

        async def remove(device):
            await original_remove(device)
            removed.set()

        monkeypatch.setattr(lab, "device", create)
        monkeypatch.setattr(lab, "remove_device", remove)
        try:
            with pytest.raises(TimeoutError, match="create_device"):
                client.create_device(key="late", timeout=0.3)
            assert entered.is_set()
        finally:
            release.set()
        assert removed.wait(2)
        assert service.devices == ()
