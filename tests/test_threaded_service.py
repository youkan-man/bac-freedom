"""Exercise the public DI boundary from threads and unrelated asyncio loops."""

import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor

import pytest
from bacpypes3.apdu import Error
from bacpypes3.basetypes import PropertyIdentifier
from bacpypes3.local.analog import AnalogInputObject
from bacpypes3.object import AccumulatorObject
from conftest import deadline

from bacfreedom import BacnetService, BacnetSettings


def test_simultaneous_sync_consumers_share_one_worker_and_allocate_unique_ids(udp_port):
    service = BacnetService(BacnetSettings(port=udp_port))
    rendezvous = threading.Barrier(8, timeout=5)

    def create(index):
        rendezvous.wait()
        assert service.start_sync() is service
        device = service.create_device(key=str(index))
        assert service.get_device(str(index)) is device
        return device, service.call(threading.current_thread)

    with ThreadPoolExecutor(max_workers=8) as pool:
        try:
            results = list(pool.map(create, range(8)))
            assert {device.Boid for device, _ in results} == set(range(1, 9))
            workers = {thread for _, thread in results}
            assert len(workers) == 1
            worker = workers.pop()
            assert worker is not threading.current_thread()
            assert worker.is_alive()
            device = service.get_device(1)
            points = list(pool.map(device.objects.analog_input, map(str, range(16))))
            assert all(
                isinstance(p, AnalogInputObject) and device.objects[str(i)] is p
                for i, p in enumerate(points)
            )
            assert len({p.objectIdentifier for p in points}) == len(points)
            snapshot = iter(device.objects)
            counter = device.objects.accumulator("Total", prescale=(1, 2))
            assert isinstance(counter, AccumulatorObject) and counter not in list(snapshot)
            totals = list(pool.map(device.add_pulses, [counter] * 100))
            assert sorted(totals) == [i // 2 for i in range(1, 101)]
            assert device.get_value(counter) == 50
        finally:
            list(pool.map(lambda _: service.close(), range(8)))
    assert not worker.is_alive()
    assert all(device.closed for device, _ in results)


def test_cancel_before_dispatch_does_not_mutate_the_lab(udp_port):
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        entered, release = threading.Event(), threading.Event()

        def hold_worker():
            entered.set()
            assert release.wait(timeout=3)

        blocked = service.submit(hold_worker)
        try:
            assert entered.wait(timeout=2)
            pending = service.submit(service.create_device, key="cancelled")
            assert pending.cancel()
        finally:
            release.set()
        blocked.result(timeout=2)
        assert service.devices == ()


def test_sync_submit_call_and_bac0_scheduled_operations(udp_port):
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        server, reader = service.create_device(mac=1), service.create_device(mac=2)
        point = server.objects.analog_value("Target", 21.5)
        assert server["Target"] is point
        pending = service.submit(reader.read_value, point)
        assert isinstance(pending, Future)
        assert pending.result(timeout=3) == 21.5
        operation = reader.write(f"{server.address} analogValue 1 presentValue 25 - 8")
        assert isinstance(operation, Future)
        operation.result(timeout=3)
        assert service.call(reader.read_value, point) == 25
        assert service.call(lambda: service.call(server.get_value, point)) == 25
        service.call(reader.release_value, point, priority=8)
        assert server.get_value(point) == 21.5
        with pytest.raises(ValueError, match="duplicate"):
            service.submit(service.create_device, device_id=reader.Boid).result(timeout=3)
        readonly = server.objects.analog_input("Measurement", 42)
        with pytest.raises(Error):
            service.call(reader.write_value, readonly, 24)
        reader.disconnect().result(timeout=3)
        assert reader.closed and service.devices == (server,)


@deadline(8)
async def test_concurrent_foreign_loops_use_bac0_and_native_requests(udp_port):
    async with BacnetService(BacnetSettings(port=udp_port)) as service:
        target = service.create_device(mac=1)
        reader = service.create_device(mac=2)
        points = target.objects.create_many(
            [{"type": "analog-value", "name": f"Target-{i}", "value": 0} for i in range(4)]
        )
        rendezvous = threading.Barrier(len(points), timeout=4)
        owner = await service.invoke(asyncio.get_running_loop)
        assert owner is not asyncio.get_running_loop()

        async def consumer(index, point):
            assert asyncio.get_running_loop() is not owner
            assert await service.invoke(asyncio.get_running_loop) is owner
            assert await service.start() is service
            await reader.write_value(point, index, priority=8)
            assert await reader.read_value(point) == index
            oid = point.objectIdentifier
            assert await reader.app.read_property(target.address, oid, "present-value") == index
            assert await reader.read(f"{target.address} analogValue {oid[1]} presentValue") == index
            values = await reader.readMultiple(
                f"{target.address} analogValue:{oid[1]} presentValue objectName"
            )
            assert values == [index, point.objectName]
            await reader.release_value(point, priority=8)
            assert await service.invoke(reader.read_value, point) == 0

        def run(index, point):
            rendezvous.wait()
            asyncio.run(consumer(index, point))

        await asyncio.gather(*(asyncio.to_thread(run, i, p) for i, p in enumerate(points, 1)))
        assert len(await reader.who_is(address=target.address, timeout=0.1)) == 1
        await service.register_routes(reader)
        await service.remove_device(reader)
        assert reader.closed


@deadline(5)
async def test_cov_callback_and_task_handles_belong_to_subscriber_loop(udp_port):
    async with BacnetService(BacnetSettings(port=udp_port)) as service:
        sensor, subscriber = service.create_device(), service.create_device()
        point = sensor.objects.analog_value("Temperature", 20, writable=False)
        events = asyncio.Queue()
        caller = asyncio.get_running_loop()

        async def receive(property_identifier, property_value):
            assert asyncio.get_running_loop() is caller
            if property_identifier == PropertyIdentifier.presentValue:
                assert await service.invoke(sensor.get_value, point) == property_value
                events.put_nowait(float(property_value))

        identifier = subscriber.cov(
            sensor.address, point.objectIdentifier, lifetime=30, callback=receive
        )
        assert await events.get() == 20
        monitor = subscriber.cov_tasks[identifier]
        assert monitor.get_loop() is caller
        assert all(f.get_loop() is caller for f in subscriber.tasks)
        await asyncio.to_thread(sensor.set_value, point, 21)
        assert await events.get() == 21
        await asyncio.to_thread(subscriber.cancel_cov, identifier)
        with pytest.raises(asyncio.CancelledError):
            await monitor
        assert subscriber.cov_tasks == {}
        assert not await service.invoke(lambda: sensor.app._cov_detections)


def test_close_unsubscribes_before_removing_the_sensor(udp_port, monkeypatch):
    ready = threading.Event()
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        sensor, subscriber = service.create_device(), service.create_device()
        point = sensor.objects.analog_input("Temperature", 21)
        shutdown = sensor._shutdown
        owner = service.call(threading.current_thread)

        def receive(**kwargs):
            assert threading.current_thread() is owner
            ready.set()

        async def check_subscriptions():
            assert subscriber.cov_tasks == {}
            assert not sensor.app._cov_detections
            await shutdown()

        subscriber.cov(sensor.address, point.objectIdentifier, callback=receive)
        assert ready.wait(timeout=3)
        monkeypatch.setattr(sensor, "_shutdown", check_subscriptions)
    assert sensor.closed and subscriber.closed
    assert not owner.is_alive()


@deadline(5)
async def test_cancelling_caller_is_isolated_and_close_drains_active_work(udp_port):
    service = BacnetService(BacnetSettings(port=udp_port))
    async with service:
        worker = await service.invoke(threading.current_thread)
        started = [threading.Event(), threading.Event()]
        finished = [threading.Event(), threading.Event()]

        async def pending(index):
            try:
                started[index].set()
                await asyncio.Event().wait()
            finally:
                assert threading.current_thread() is worker
                await asyncio.sleep(0)
                finished[index].set()

        first = asyncio.create_task(service.invoke(pending, 0))
        second = service.submit(pending, 1)
        for signal in started:
            assert await asyncio.to_thread(signal.wait, 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await asyncio.to_thread(finished[0].wait, 2)
        assert not second.done()
        assert await service.invoke(lambda: service.create_device().Boid) == 1
        with pytest.raises(RuntimeError, match="outside the worker"):
            await service.invoke(service.close)
        assert service.is_running
    assert finished[1].is_set() and second.cancelled()
    assert not worker.is_alive()
    with pytest.raises(RuntimeError):
        service.submit(service.create_device)
