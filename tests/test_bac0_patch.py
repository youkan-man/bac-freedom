"""The opt-in patch accepts familiar BAC0 calls and has no process-wide teardown."""

import asyncio

import BAC0
import pytest
from BAC0.tasks.TaskManager import Task
from bacpypes3.basetypes import PropertyIdentifier
from conftest import deadline

from bacfreedom import Lab, install_patch, uninstall_patch


@pytest.fixture
def patched_bac0():
    originals = {name: getattr(BAC0, name) for name in ("start", "lite", "connect")}
    install_patch()
    try:
        yield originals
    finally:
        uninstall_patch()
    for name, original in originals.items():
        assert getattr(BAC0, name) is original


@pytest.mark.asyncio
async def test_patch_dispatches_all_three_entry_points(udp_port, patched_bac0):
    async with Lab(port=udp_port) as lab:
        devices = [
            getattr(BAC0, name)(shared=lab, deviceId=1200 + index, mac=index + 1, localObjName=name)
            for index, name in enumerate(("start", "lite", "connect"))
        ]
        for device in devices:
            assert device.identity.endpoint == f"127.0.0.1:{udp_port}"
            assert device.this_application.app is device.app
        devices[0].add_analog_value("Value", 1, 10)
        devices[1].add_analog_value("Value", 1, 20)
        values = await asyncio.gather(
            devices[2].read(f"{devices[0].address} analogValue 1 presentValue"),
            devices[2].read(f"{devices[1].address} analogValue 1 presentValue"),
        )
        assert list(map(float, values)) == [10, 20]
        await devices[2]._write(f"{devices[0].address} analogValue 1 presentValue 15 - 8")
        assert (
            float(await devices[2].read(f"{devices[0].address} analogValue 1 presentValue")) == 15
        )
        assert (
            float(await devices[2].read(f"{devices[1].address} analogValue 1 presentValue")) == 20
        )


def test_install_is_idempotent(patched_bac0):
    wrappers = {name: getattr(BAC0, name) for name in ("start", "lite", "connect")}
    install_patch()
    assert wrappers == {name: getattr(BAC0, name) for name in wrappers}


@pytest.mark.asyncio
async def test_bac0_style_write_accepts_multibyte_mac(udp_port, patched_bac0):
    async with Lab(port=udp_port) as lab:
        target = BAC0.start(shared=lab, deviceId=1001, mac="0x000101", localObjName="Target")
        client = BAC0.start(shared=lab, deviceId=1002, mac=2, localObjName="Client")
        target.add_analog_value("Value", 1, 23.5)
        await client._write(f"{target.address} analogValue 1 presentValue 17.5 - 8")
        assert float(await client.read(f"{target.address} analogValue 1 presentValue")) == 17.5
        await client._write(f"{target.address} analogValue 1 presentValue null - 8")
        assert float(await client.read(f"{target.address} analogValue 1 presentValue")) == 23.5


@pytest.mark.asyncio
@deadline(3)
async def test_read_multiple_on_same_virtual_network(udp_port):
    async with Lab(port=udp_port) as lab:
        target = lab.device(device_id=1001, mac=1, name="Target")
        client = lab.device(device_id=1002, mac=2, name="Client")
        target.add_analog_value("Measurement", 1, 23.5)
        values = await client.readMultiple(
            f"{target.address} analogValue:1 presentValue objectName"
        )
        assert float(values[0]) == 23.5
        assert str(values[1]) == "Measurement"


@pytest.mark.asyncio
@deadline(4)
async def test_cov_notification_and_cancel_are_isolated(udp_port):
    async with Lab(port=udp_port) as lab:
        first = lab.device(device_id=1001, mac=1, name="Sensor-1")
        second = lab.device(device_id=1002, mac=2, name="Sensor-2")
        subscriber = lab.device(device_id=1003, mac=3, name="Subscriber")
        measurement = first.add_analog_value("Measurement", 1, 20.0, writable=False)
        second.add_analog_value("Measurement", 1, 30.0, writable=False)
        first_values = asyncio.Queue()
        second_values = asyncio.Queue()

        def callback(queue):
            def receive(property_identifier, property_value):
                if property_identifier == PropertyIdentifier.presentValue:
                    queue.put_nowait(float(property_value))

            return receive

        first_id = subscriber.cov(
            first.address, ("analog-value", 1), lifetime=30, callback=callback(first_values)
        )
        second_id = subscriber.cov(
            second.address, ("analog-value", 1), lifetime=30, callback=callback(second_values)
        )
        assert await first_values.get() == 20.0
        assert await second_values.get() == 30.0
        first.set_value(measurement, 21.0)
        second["Measurement"].presentValue = 31.0
        assert await first_values.get() == 21.0
        assert await second_values.get() == 31.0

        first_task = subscriber.cov_tasks[first_id]
        subscriber.cancel_cov(first_id)
        await asyncio.gather(first_task, return_exceptions=True)
        assert not first.app._cov_detections
        assert (
            sum(
                len(detection.cov_subscriptions)
                for detection in second.app._cov_detections.values()
            )
            == 1
        )
        assert second_id in subscriber.cov_tasks
        assert not subscriber.cov_tasks[second_id].done()
        first["Measurement"].presentValue = 22.0
        second["Measurement"].presentValue = 32.0
        assert await second_values.get() == 32.0
        await asyncio.sleep(0.02)
        assert first_values.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [24, 32])
@deadline(4)
async def test_plain_bac0_start_keeps_upstream_constructor(udp_port, patched_bac0, prefix):
    # The compatibility patch must let the ordinary BAC0 context enter even
    # when BACpypes exposes synchronous i_am rather than a coroutine.
    original_class = patched_bac0["start"]
    loop = asyncio.get_running_loop()
    original_handler = loop.get_exception_handler()
    unhandled = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        async with BAC0.start(
            ip=f"127.0.0.1/{prefix}", port=udp_port, deviceId=1250, ping=False
        ) as client:
            assert isinstance(client, original_class)
            assert client.localIPAddr.addrTuple == ("127.0.0.1", udp_port)
            assert client._initialized
        await asyncio.sleep(0)
        assert not unhandled
    finally:
        loop.set_exception_handler(original_handler)


@pytest.mark.asyncio
async def test_closing_virtual_device_does_not_cancel_unrelated_task(udp_port, patched_bac0):
    completed = asyncio.Event()

    async def other_work():
        await asyncio.sleep(0.04)
        completed.set()

    async with Lab(port=udp_port) as lab:
        device = BAC0.start(shared=lab, deviceId=1001, mac=1, localObjName="Short-lived")
        task = Task(fn=other_work, name="Unrelated BAC0 task")
        task.start()
        try:
            await device.aclose()
            await task.aio_task
            assert completed.is_set()
        finally:
            task.stop()
