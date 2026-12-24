"""Container-independent dependency injection service for one BACnet test lab.

Register one ``BacnetService`` instance in the application's container and inject
``BacnetServiceProtocol`` into consumers.  The application composition root owns
startup and shutdown; consumers do not borrow separate lifecycle contexts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass
from ipaddress import IPv4Interface
from math import isfinite
from threading import Lock
from typing import ParamSpec, Protocol, TypeVar, runtime_checkable

from BAC0.scripts.Lite import Lite
from bacpypes3.apdu import IAmRequest
from bacpypes3.app import Application

from ._process import ProcessClient, track
from ._worker import Worker, WorkerStopped
from .device import VirtualDevice
from .lab import Lab
from .objects import PointDefinitions
from .transport import register_app_routes

_P = ParamSpec("_P")
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class BacnetSettings:
    """Immutable, validated options for the service's shared BACnet endpoint."""

    ip: str = "127.0.0.1/8"
    port: int = 47808
    network: int = 2000
    ip_network: int = 1
    router_device_id: int = 4194302
    receive_broadcast: bool = True

    def __post_init__(self) -> None:
        # Lab construction validates the same options as the module API.  It
        # neither opens a socket nor requires a running event loop.
        Lab(**asdict(self))


@runtime_checkable
class BacnetServiceProtocol(Protocol):
    """Consumer-facing contract; replace with a fake or mock in unit tests.

    Lifecycle is deliberately absent: the application/container that provides
    the service owns it.  Observations are safe before startup and after stop.
    """

    @property
    def endpoint(self) -> str: ...

    @property
    def devices(self) -> tuple[VirtualDevice, ...]: ...

    def create_device(
        self,
        *,
        device_id: int | None = None,
        mac: int | str | bytes | None = None,
        name: str | None = None,
        network: int | None = None,
        key: str | None = None,
        vendor_id: int = 999,
        description: str = "",
        objects: PointDefinitions = (),
        strict: bool = False,
        timeout: float = 5.0,
    ) -> VirtualDevice: ...

    async def create_device_async(
        self,
        *,
        device_id: int | None = None,
        mac: int | str | bytes | None = None,
        name: str | None = None,
        network: int | None = None,
        key: str | None = None,
        vendor_id: int = 999,
        description: str = "",
        objects: PointDefinitions = (),
        strict: bool = False,
    ) -> VirtualDevice: ...

    def get_device(self, key_or_device_id: str | int) -> VirtualDevice: ...

    async def remove_device(self, device: VirtualDevice | str | int) -> None: ...

    async def register_routes(self, client: Lite | Application) -> None: ...

    async def discover(self, timeout: float = 0.3) -> list[IAmRequest]: ...

    def submit(
        self, fn: Callable[_P, _T | Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> Future[_T]: ...

    def call(
        self, fn: Callable[_P, _T | Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T: ...

    async def invoke(
        self, fn: Callable[_P, _T | Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T: ...


def _attach(settings, channel):
    service = BacnetService(settings)
    service._worker = ProcessClient(channel)
    return service


class BacnetService:
    """Thread-safe DI entry point. One running service owns one Lab and worker loop."""

    def __init__(self, settings: BacnetSettings | None = None) -> None:
        if settings is not None and not isinstance(settings, BacnetSettings):
            raise TypeError("settings must be a BacnetSettings instance")
        self._settings = settings if settings is not None else BacnetSettings()
        self._endpoint = f"{IPv4Interface(self._settings.ip).ip}:{self._settings.port}"
        self._lock = Lock()
        self._worker: Worker | ProcessClient | None = None
        self._starters = 0
        self._claimed = False
        track(self)

    def __reduce__(self):
        worker = self._worker
        if isinstance(worker, ProcessClient):
            return _attach, (self.settings, worker.channel)
        if worker is None or not worker.running:
            return type(self), (self.settings,)
        return _attach, (self.settings, worker.share(self))

    def _prepare_fork(self):
        worker = self._worker
        if isinstance(worker, Worker) and worker.running:
            worker.share(self)

    def _after_fork(self):
        self._lock = Lock()
        worker = self._worker
        if isinstance(worker, Worker):
            worker.detach_after_fork()
            if worker.gateway is not None:
                self._worker = ProcessClient(worker.gateway.channel)
            else:
                self._worker = None

    @property
    def settings(self) -> BacnetSettings:
        return self._settings

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def devices(self) -> tuple[VirtualDevice, ...]:
        """Snapshot captured on the worker, empty while stopped or stopping."""
        try:
            worker = self._active()
            if isinstance(worker, ProcessClient):
                return worker.lab.devices
            return worker.call(lambda: worker.lab.devices)
        except (WorkerStopped, CancelledError):
            return ()

    @property
    def is_running(self) -> bool:
        worker = self._worker
        if isinstance(worker, ProcessClient):
            return worker.alive()
        return worker is not None and worker.running

    def _active(self) -> Worker | ProcessClient:
        # Never take the lifecycle lock on a request path. Capture one
        # generation and let it recheck admission when enqueuing the request.
        worker = self._worker
        if worker is None or not worker.running:
            raise WorkerStopped()
        return worker

    def _begin_start(self) -> tuple[Worker, bool]:
        with self._lock:
            worker = self._worker
            if worker is None or worker.stopped.done():
                worker = Worker(asdict(self.settings))
                worker.thread.start()
                self._worker = worker
                self._starters = 0
                self._claimed = False
            elif worker.closing:
                if worker.owner:
                    raise WorkerStopped()
                return worker, False
            self._starters += 1
            return worker, True

    def _end_start(self, worker: Worker, cancelled: bool = False) -> bool:
        # A caller cancelling its wait must not tear down another caller's startup.
        with self._lock:
            if worker is not self._worker:
                return False
            self._starters -= 1
            # The worker may be ready while every caller is still waiting to
            # enter its context. At least one start must actually return.
            if not cancelled:
                self._claimed = True
            elif not self._starters and not self._claimed:
                worker.stop(abort_start=True)
                return True
            return False

    def _begin_close(self) -> Worker | None:
        if isinstance(self._worker, ProcessClient):
            self._worker.running = False
            return None
        with self._lock:
            worker = self._worker
            if worker is not None and not worker.stopped.done():
                worker.stop()
                return worker
        return None

    @staticmethod
    async def _wait_stopped(worker: Worker) -> None:
        # Never propagate caller cancellation to the shared completion future.
        stopped = asyncio.wrap_future(worker.stopped)
        cancelled = False
        try:
            while not stopped.done():
                try:
                    await asyncio.shield(stopped)
                except asyncio.CancelledError:
                    cancelled = True
            stopped.result()
        finally:
            worker.thread.join()
        if cancelled:
            raise asyncio.CancelledError

    async def start(self) -> BacnetService:
        if isinstance(self._worker, ProcessClient):
            await asyncio.to_thread(self._worker.start)
            return self
        while True:
            worker, starting = self._begin_start()
            if starting:
                break
            await self._wait_stopped(worker)
        cancelled = False
        try:
            if not worker.ready.done():
                await asyncio.shield(asyncio.wrap_future(worker.ready))
            worker.ready.result()
            return self
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if self._end_start(worker, cancelled):
                await self._wait_stopped(worker)

    def start_sync(self) -> BacnetService:
        """Start from a synchronous composition root without a caller event loop."""
        if isinstance(self._worker, ProcessClient):
            self._worker.start()
            return self
        while True:
            worker, starting = self._begin_start()
            if starting:
                break
            worker.stopped.result()
        try:
            worker.ready.result()
            return self
        finally:
            self._end_start(worker)

    async def aclose(self) -> None:
        worker = self._begin_close()
        if worker is not None:
            await self._wait_stopped(worker)

    def close(self) -> None:
        worker = self._begin_close()
        if worker is not None:
            worker.thread.join()
            worker.stopped.result()

    def submit(
        self, fn: Callable[_P, _T | Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> Future[_T]:
        """Queue a function or coroutine function and return a concurrent future."""
        return self._active().submit(fn, *args, **kwargs)

    def call(
        self, fn: Callable[_P, _T | Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        """Run a call on the service loop and block the calling thread for its result."""
        return self._active().call(fn, *args, **kwargs)

    async def invoke(
        self, fn: Callable[_P, _T | Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        """Run a call on the service loop without blocking the caller's event loop."""
        return await self._active().invoke(fn, *args, **kwargs)

    def create_device(
        self,
        *,
        device_id: int | None = None,
        mac: int | str | bytes | None = None,
        name: str | None = None,
        network: int | None = None,
        key: str | None = None,
        vendor_id: int = 999,
        description: str = "",
        objects: PointDefinitions = (),
        strict: bool = False,
        timeout: float = 5.0,
    ) -> VirtualDevice:
        """Wait for a local registration, withdrawing it if the worker stalls."""
        worker = self._active()
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")
        request = worker.request_device(
            device_id=device_id,
            mac=mac,
            name=name,
            network=network,
            key=key,
            vendor_id=vendor_id,
            description=description,
            objects=objects,
            strict=strict,
        )
        try:
            return request.result(timeout=timeout)
        except FutureTimeout:
            if not request.cancel():
                # The worker committed the result concurrently with expiry.
                return request.result()
            raise TimeoutError(
                f"create_device timed out after {timeout}s waiting for the BACnet worker"
            ) from None

    async def create_device_async(
        self,
        *,
        device_id: int | None = None,
        mac: int | str | bytes | None = None,
        name: str | None = None,
        network: int | None = None,
        key: str | None = None,
        vendor_id: int = 999,
        description: str = "",
        objects: PointDefinitions = (),
        strict: bool = False,
    ) -> VirtualDevice:
        """Register a device without blocking the caller's event loop."""
        worker = self._active()
        request = worker.request_device(
            device_id=device_id,
            mac=mac,
            name=name,
            network=network,
            key=key,
            vendor_id=vendor_id,
            description=description,
            objects=objects,
            strict=strict,
        )
        return await asyncio.wrap_future(request)

    def get_device(self, key_or_device_id: str | int) -> VirtualDevice:
        worker = self._active()
        return worker.call(worker.lab.get, key_or_device_id)

    async def remove_device(self, device: VirtualDevice | str | int) -> None:
        worker = self._active()
        await worker.invoke(worker.lab.remove_device, device)

    async def register_routes(self, client: Lite | Application) -> None:
        """Use the caller's loop for an external client's own routing table."""
        worker = self._active()
        app = client if isinstance(client, Application) else client.this_application.app
        owner = getattr(app, "_worker", None)
        if owner is worker:
            await worker.invoke(worker.lab.register_routes, app)
            return
        if isinstance(worker, ProcessClient):
            networks = await asyncio.to_thread(lambda: worker.lab.networks)
        else:
            networks = await worker.invoke(lambda: worker.lab.networks)
        if isinstance(owner, Worker):
            await owner.invoke(register_app_routes, app, networks, self.endpoint)
        else:
            await register_app_routes(app, networks, self.endpoint)

    async def discover(self, timeout: float = 0.3) -> list[IAmRequest]:
        worker = self._active()
        return await worker.invoke(worker.lab.discover, timeout=timeout)

    def __enter__(self) -> BacnetService:
        return self.start_sync()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    async def __aenter__(self) -> BacnetService:
        return await self.start()

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.aclose()
