"""Observe real presentValue changes on the native objects and the service boundary."""

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from bacpypes3.apdu import Error, WritePropertyMultipleRequest
from bacpypes3.basetypes import PropertyValue, WriteAccessSpecification
from bacpypes3.object import AccumulatorObject
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import Null, Unsigned
from conftest import deadline, independent_client

from bacfreedom import BacnetService, BacnetSettings, Lab


@deadline(6)
async def test_changes_follow_effective_value_and_unsubscribe_on_delete(udp_port):
    async with (
        BacnetService(BacnetSettings(port=udp_port)) as service,
        independent_client() as client,
    ):
        target = service.create_device()
        other = service.create_device()
        point = target.objects.analog_value("Target", 12)
        with pytest.raises(ValueError, match="not registered"):
            other.on_change(point, print)
        with pytest.raises(TypeError):
            target.on_change(point, None)
        await service.register_routes(client)
        caller = asyncio.get_running_loop()
        events = asyncio.Queue()

        async def record(obj, old, new):
            await asyncio.sleep(0)
            events.put_nowait((asyncio.get_running_loop(), obj, old, new))

        token = target.objects.on_change("Target", record)
        second = target.on_change(("analog-value", 1), record)
        target.cancel_change(second)
        target.set_value(point, 12)
        target.set_value(point, 13)
        point.presentValue = 14
        await client.write_property(
            target.address, point.objectIdentifier, "present-value", 15, priority=8
        )
        await client.write_property(
            target.address, point.objectIdentifier, "present-value", 16, priority=16
        )
        await client.write_property(
            target.address, point.objectIdentifier, "present-value", Null(()), priority=8
        )
        for before, after in ((12, 13), (13, 14), (14, 15), (15, 16)):
            assert await events.get() == (caller, point, before, after)
        target.objects.cancel_change(token)
        target.cancel_change(token)
        target.set_value(point, 17)
        target.on_change(point, record)
        target.app.delete_object(point)
        assert not point._property_monitors["presentValue"]
        replacement = target.objects.analog_value("Target", 0)
        target.set_value(replacement, 1)
        await asyncio.sleep(0.04)
        assert events.empty()


@deadline(6)
async def test_accumulator_pulses_raw_and_external_write_changes(udp_port):
    async with Lab(port=udp_port) as lab, independent_client() as client:
        device = lab.device()
        meter = device.objects.accumulator(
            "Counter", writable=True, max_pres_value=10, prescale=(1, 2)
        )
        assert type(meter) is AccumulatorObject
        assert meter.write_property.__func__ is AccumulatorObject.write_property
        await lab.register_routes(client)
        events = asyncio.Queue()
        token = device.on_change(meter, lambda obj, old, new: events.put_nowait((obj, old, new)))
        device.add_pulses(meter)
        device.add_pulses(meter)
        device.set_value(meter, 10)
        device.add_pulses(meter, 2)
        await client.write_property(device.address, meter.objectIdentifier, "present-value", 5)
        with pytest.raises(Error):
            await client.write_property(device.address, meter.objectIdentifier, "present-value", 11)
        request = WritePropertyMultipleRequest(
            destination=Address(device.address),
            listOfWriteAccessSpecifications=[
                WriteAccessSpecification(
                    objectIdentifier=meter.objectIdentifier,
                    listOfProperties=[
                        PropertyValue(propertyIdentifier="presentValue", propertyValue=Unsigned(8))
                    ],
                )
            ],
        )
        await client.request(request)
        for before, after in ((0, 1), (1, 10), (10, 0), (0, 5), (5, 8)):
            assert await events.get() == (meter, before, after)
        meter.presentValue = 9
        assert await events.get() == (meter, 8, 9)
        device.cancel_change(token)
        assert not device.app._listeners


@deadline(4)
async def test_listener_failure_does_not_stop_writes_or_future_changes(udp_port, caplog):
    async with Lab(port=udp_port) as lab:
        dev = lab.device()
        point = dev.objects.character_string("Text")
        seen = asyncio.Event()

        def record(obj, old, new):
            if not old:
                raise RuntimeError("first event")
            if new == "last":
                seen.set()

        dev.on_change(point, record)
        dev.set_value(point, "first")
        dev.set_value(point, "last")
        await seen.wait()
        assert "first event" in caplog.text
        await dev.aclose()
        assert not point._property_monitors["presentValue"]


def test_thread_listener_can_reenter_without_blocking_service(udp_port):
    with BacnetService(BacnetSettings(port=udp_port)) as service:
        dev = service.create_device()
        point = dev.objects.analog_input("Space")
        entered, release = threading.Event(), threading.Event()

        def slow(obj, old, new):
            if dev.get_value(obj) == new:
                entered.set()
            release.wait(2)

        with ThreadPoolExecutor(1) as pool:
            token = pool.submit(dev.on_change, point, slow).result(timeout=2)
        try:
            dev.set_value(point, 17.5)
            assert entered.wait(2)
            assert service.submit(dev.get_value, point).result(timeout=0.5) == 17.5
        finally:
            release.set()
            dev.cancel_change(token)


def _subscribe_in_child(service, pipe):
    async def exercise():
        with service:
            meter = service.get_device("meter")
            obj = meter.objects["Total"]
            events = asyncio.Queue()

            def record(point, old, new):
                events.put_nowait((point == obj, int(old), int(new), os.getpid()))

            token = meter.objects.on_change(obj, record)
            pipe.send(True)
            pipe.send(await asyncio.wait_for(events.get(), 4))
            meter.cancel_change(token)

    asyncio.run(exercise())


@pytest.mark.parametrize("module", ["multiprocessing", "multiprocess"])
def test_spawn_callback_runs_in_subscriber_process(udp_port, module):
    mp = pytest.importorskip(module).get_context("spawn")
    recv, send = mp.Pipe(duplex=False)
    with BacnetService(BacnetSettings(port=udp_port)) as service, recv, send:
        dev = service.create_device(key="meter")
        point = dev.objects.accumulator("Total")
        child = mp.Process(target=_subscribe_in_child, args=(service, send))
        child.start()
        try:
            assert recv.poll(6) and recv.recv()
            dev.add_pulses(point, 7)
            assert recv.poll(6) and recv.recv() == (True, 0, 7, child.pid)
            child.join(6)
            assert child.exitcode == 0
            assert not dev.app._listeners
        finally:
            if child.is_alive():
                child.terminate()
                child.join(3)
            child.close()
