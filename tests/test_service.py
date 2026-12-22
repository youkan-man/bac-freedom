"""DI consumers share operations while the composition root owns network lifecycle."""

import asyncio
import socket
from concurrent.futures import Future
from dataclasses import FrozenInstanceError
from typing import get_type_hints
from unittest.mock import Mock, create_autospec

import pytest
from conftest import deadline, independent_client, wire_discover

from bacfreedom import BacnetService, BacnetServiceProtocol, BacnetSettings, Lab


class _Signal:
    """One-shot test signal shared by the test loop and the service loop."""

    def __init__(self):
        self.future = Future()

    def set(self):
        if not self.future.done():
            self.future.set_result(None)

    def is_set(self):
        return self.future.done()

    async def wait(self):
        await asyncio.shield(asyncio.wrap_future(self.future))


class _TemperatureConsumer:
    def __init__(self, bacnet: BacnetServiceProtocol):
        self.bacnet = bacnet

    def add(self, key, value):
        device = self.bacnet.create_device(name=key, key=key)
        device.add_analog_value("Temperature", 1, value)
        return device

    def find(self, key):
        return self.bacnet.get_device(key)


def _assert_port_available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", port))


def test_service_can_be_resolved_synchronously_without_socket_or_event_loop(udp_port, monkeypatch):
    def forbidden_operation(*args, **kwargs):
        raise AssertionError("DI construction must not open a socket or resolve an event loop")

    with monkeypatch.context() as patch:
        patch.setattr(socket, "socket", forbidden_operation)
        patch.setattr(asyncio, "get_running_loop", forbidden_operation)
        patch.setattr(asyncio, "get_event_loop", forbidden_operation)
        settings = BacnetSettings(port=udp_port)
        service = BacnetService(settings)
        assert service.endpoint == f"127.0.0.1:{udp_port}"
        assert service.devices == ()
        assert not service.is_running
        # Python 3.10/3.11 inspect protocol properties through getattr.
        assert isinstance(service, BacnetServiceProtocol)
        assert get_type_hints(BacnetService.__init__)["settings"] == BacnetSettings | None
        assert get_type_hints(BacnetService.start)["return"] is BacnetService
        assert get_type_hints(BacnetSettings)["port"] is int
        for api in (BacnetServiceProtocol, BacnetService):
            for name in (
                "endpoint",
                "devices",
                "create_device",
                "create_device_async",
                "get_device",
                "remove_device",
                "register_routes",
                "discover",
                "submit",
                "call",
                "invoke",
            ):
                member = getattr(api, name)
                if isinstance(member, property):
                    member = member.fget
                assert get_type_hints(member)
        with pytest.raises(FrozenInstanceError):
            settings.port = udp_port + 1


def test_consumer_accepts_protocol_test_double_without_network_or_lifecycle(monkeypatch):
    dependency = create_autospec(BacnetServiceProtocol, instance=True, spec_set=True)
    point_owner = Mock(spec_set=["add_analog_value"])
    dependency.create_device.return_value = point_owner
    dependency.get_device.return_value = point_owner

    def forbidden_socket(*args, **kwargs):
        raise AssertionError("a consumer unit test must not open sockets")

    monkeypatch.setattr(socket, "socket", forbidden_socket)
    consumer = _TemperatureConsumer(dependency)
    assert consumer.add("room-a", 21.5) is point_owner
    assert consumer.find("room-a") is point_owner
    dependency.create_device.assert_called_once_with(name="room-a", key="room-a")
    point_owner.add_analog_value.assert_called_once_with("Temperature", 1, 21.5)
    dependency.get_device.assert_called_once_with("room-a")
    for owner_operation in ("start", "aclose", "__aenter__", "__aexit__"):
        with pytest.raises(AttributeError):
            getattr(dependency, owner_operation)


@deadline(4)
async def test_injected_consumers_share_devices_and_real_udp_communication(udp_port):
    service = BacnetService(BacnetSettings(port=udp_port))
    first_consumer = _TemperatureConsumer(service)
    second_consumer = _TemperatureConsumer(service)
    async with service as running, independent_client() as client:
        assert running is service and service.is_running
        first = first_consumer.add("room-a", 21.5)
        second = second_consumer.add("room-b", 28.0)
        assert (first.Boid, second.Boid) == (1, 2)
        assert first_consumer.find("room-b") is second
        assert second_consumer.find("room-a") is first
        assert service.devices == (first, second)
        replies = await wire_discover(service.endpoint, 2000)
        assert set(replies) == {1, 2}
        assert {udp for udp, _route in replies.values()} == {("127.0.0.1", udp_port)}
        await service.register_routes(client)
        values = await asyncio.gather(
            client.read_property(first.address, "analog-value,1", "present-value"),
            client.read_property(second.address, "analog-value,1", "present-value"),
        )
        assert list(map(float, values)) == [21.5, 28.0]
        discovered = await service.discover(timeout=0.05)
        assert {iam.iAmDeviceIdentifier[1] for iam in discovered} == {1, 2}
        await service.remove_device("room-a")
        assert first.closed and not second.closed
        assert service.devices == (second,)
    assert second.closed and not service.is_running
    assert service.devices == ()
    _assert_port_available(udp_port)


async def _assert_operations_require_running(service):
    with pytest.raises(RuntimeError):
        service.create_device()
    with pytest.raises(RuntimeError):
        service.get_device("missing")
    with pytest.raises(RuntimeError):
        await service.remove_device("missing")
    with pytest.raises(RuntimeError):
        await service.register_routes(object())
    with pytest.raises(RuntimeError):
        await service.discover(timeout=0.01)


@deadline(3)
async def test_context_failure_closes_service_and_same_loop_restart_is_empty(udp_port):
    service = BacnetService(BacnetSettings(port=udp_port))
    await _assert_operations_require_running(service)
    with pytest.raises(LookupError, match="consumer failed"):
        async with service:
            first = service.create_device(key="before-restart")
            raise LookupError("consumer failed")
    assert first.closed and not service.is_running
    await _assert_operations_require_running(service)
    _assert_port_available(udp_port)
    async with service:
        assert service.devices == ()
        with pytest.raises(KeyError):
            service.get_device("before-restart")
        assert service.create_device().Boid == 1
    await service.aclose()  # Already closed is safe for DI container cleanup.
    _assert_port_available(udp_port)


@deadline(4)
async def test_concurrent_starts_and_cancelled_queued_waiter_share_one_lab(udp_port, monkeypatch):
    service = BacnetService(BacnetSettings(port=udp_port))
    original_start = Lab.start
    entered = _Signal()
    release = _Signal()
    starts = 0

    async def paused_start(lab):
        nonlocal starts
        starts += 1
        entered.set()
        await release.wait()
        return await original_start(lab)

    monkeypatch.setattr(Lab, "start", paused_start)
    tasks = [asyncio.create_task(service.start())]
    try:
        await entered.wait()
        cancelled = asyncio.create_task(service.start())
        other = asyncio.create_task(service.start())
        tasks.extend((cancelled, other))
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not tasks[0].done()
        release.set()
        assert await asyncio.gather(tasks[0], other) == [service, service]
        assert starts == 1
        assert service.is_running
        assert service.create_device().Boid == 1
        await asyncio.gather(service.aclose(), service.aclose())
        assert not service.is_running
        _assert_port_available(udp_port)
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.aclose()


@deadline(4)
async def test_cancelled_active_start_rolls_back_bound_socket_and_can_retry(udp_port, monkeypatch):
    service = BacnetService(BacnetSettings(port=udp_port))
    original_start = Lab.start
    bound = _Signal()
    release = _Signal()

    async def paused_after_bind(lab):
        result = await original_start(lab)
        bound.set()
        await release.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Lab, "start", paused_after_bind)
        startup = asyncio.create_task(service.start())
        try:
            await bound.wait()
            assert not service.is_running
            with pytest.raises(RuntimeError):
                service.create_device()
            startup.cancel()
            with pytest.raises(asyncio.CancelledError):
                await startup
            assert not service.is_running and service.devices == ()
            _assert_port_available(udp_port)
        finally:
            release.set()
            if not startup.done():
                startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
            await service.aclose()
    async with service:
        assert service.create_device().Boid == 1
    _assert_port_available(udp_port)


@deadline(4)
async def test_cancelled_close_waiter_finishes_owned_cleanup(udp_port, monkeypatch):
    service = await BacnetService(BacnetSettings(port=udp_port)).start()
    device = service.create_device()
    original_close = Lab.aclose
    closing = _Signal()
    release = _Signal()

    async def paused_close(lab):
        closing.set()
        await release.wait()
        await original_close(lab)

    with monkeypatch.context() as patch:
        patch.setattr(Lab, "aclose", paused_close)
        closer = asyncio.create_task(service.aclose())
        try:
            await closing.wait()
            with pytest.raises(RuntimeError):
                service.create_device()
            closer.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await closer
            assert device.closed and not service.is_running
            assert service.devices == ()
            _assert_port_available(udp_port)
        finally:
            release.set()
            if not closer.done():
                closer.cancel()
            await asyncio.gather(closer, return_exceptions=True)
    await service.aclose()


@deadline(4)
async def test_cancelled_close_queued_behind_startup_still_closes_endpoint(udp_port, monkeypatch):
    service = BacnetService(BacnetSettings(port=udp_port))
    original_start = Lab.start
    original_close = Lab.aclose
    bound = _Signal()
    release_start = _Signal()
    entered_close = _Signal()

    async def paused_start(lab):
        result = await original_start(lab)
        bound.set()
        await release_start.wait()
        return result

    async def observed_close(lab):
        entered_close.set()
        await original_close(lab)

    with monkeypatch.context() as patch:
        patch.setattr(Lab, "start", paused_start)
        patch.setattr(Lab, "aclose", observed_close)
        startup = asyncio.create_task(service.start())
        closer = None
        try:
            await bound.wait()
            closer = asyncio.create_task(service.aclose())
            # Let close signal the worker while startup is paused.
            await asyncio.sleep(0)
            assert not startup.done() and not closer.done()
            assert not entered_close.is_set()
            closer.cancel()
            await asyncio.sleep(0)
            assert not closer.done()
            assert not entered_close.is_set()
            release_start.set()
            assert await startup is service
            with pytest.raises(asyncio.CancelledError):
                await closer
            assert entered_close.is_set()
            assert not service.is_running and service.devices == ()
            _assert_port_available(udp_port)
        finally:
            release_start.set()
            tasks = [startup] + ([closer] if closer is not None else [])
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await service.aclose()
    async with service:
        assert service.create_device().Boid == 1
    _assert_port_available(udp_port)


@deadline(3)
async def test_bind_failure_does_not_poison_injected_service(udp_port):
    service = BacnetService(BacnetSettings(port=udp_port))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
        occupied.bind(("127.0.0.1", udp_port))
        with pytest.raises(OSError):
            await service.start()
        assert not service.is_running and service.devices == ()
    async with service:
        assert service.create_device().Boid == 1
    _assert_port_available(udp_port)


@deadline(4)
async def test_caller_loops_can_exit_between_start_use_close_and_restart(udp_port):
    service = BacnetService(BacnetSettings(port=udp_port))
    await asyncio.to_thread(lambda: asyncio.run(service.aclose()))
    await asyncio.to_thread(lambda: asyncio.run(service.start()))
    try:
        original = await asyncio.to_thread(service.create_device)
        assert await service.start() is service
        assert service.get_device(original.Boid) is original
        replies = await asyncio.to_thread(lambda: asyncio.run(service.discover(timeout=0.05)))
        assert [iam.iAmDeviceIdentifier[1] for iam in replies] == [original.Boid]
        await asyncio.to_thread(lambda: asyncio.run(service.aclose()))
        assert original.closed and not service.is_running
        await asyncio.to_thread(service.start_sync)
        assert service.devices == ()
        assert service.create_device().Boid == 1
    finally:
        await service.aclose()
    _assert_port_available(udp_port)


@deadline(4)
async def test_last_start_cancelled_just_after_worker_became_ready(udp_port, monkeypatch):
    service = BacnetService(BacnetSettings(port=udp_port))
    original_start = Lab.start
    bound, release = _Signal(), _Signal()

    async def paused_start(lab):
        result = await original_start(lab)
        bound.set()
        await release.wait()
        return result

    monkeypatch.setattr(Lab, "start", paused_start)
    startup = asyncio.create_task(service.start())
    try:
        await bound.wait()
        release.set()
        # Hold this caller loop until the worker has signalled readiness.
        # The caller is cancelled before its async context can be entered.
        service._worker.ready.result(timeout=2)
        startup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await startup
        assert not service.is_running
        _assert_port_available(udp_port)
    finally:
        release.set()
        await service.aclose()
