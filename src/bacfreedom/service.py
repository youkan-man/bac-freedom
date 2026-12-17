"""Container-independent dependency injection service for one BACnet test lab.

Register one ``BacnetService`` instance in the application's container and inject
``BacnetServiceProtocol`` into consumers.  The application composition root owns
startup and shutdown; consumers do not borrow separate lifecycle contexts.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from typing import Protocol, runtime_checkable

from BAC0.scripts.Lite import Lite
from bacpypes3.apdu import IAmRequest
from bacpypes3.app import Application

from .device import VirtualDevice
from .lab import Lab


@dataclass(frozen=True, slots=True)
class BacnetSettings:
    """Immutable, validated options for the service's shared BACnet endpoint."""

    ip: str = "127.0.0.1/32"
    port: int = 47808
    network: int = 2000
    ip_network: int = 1
    router_device_id: int = 4194302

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
    ) -> VirtualDevice: ...

    def get_device(self, key_or_device_id: str | int) -> VirtualDevice: ...

    async def remove_device(self, device: VirtualDevice | str | int) -> None: ...

    async def register_routes(self, client: Lite | Application) -> None: ...

    async def discover(self, timeout: float = 0.3) -> list[IAmRequest]: ...


class BacnetService:
    """Own one shared Lab for the lifetime of an application DI scope.

    Construction is synchronous and performs no network I/O.  ``start`` binds
    the instance to its first event loop.  Repeated startup/shutdown calls are
    idempotent and serialized; restarting on that same loop creates a fresh,
    empty Lab.  Use a new service instance for another loop.

    Cancelling an active startup rolls it back before another startup can run.
    Shutdown finishes even if its caller is cancelled, then propagates that
    cancellation.  Enter the context only at the lifecycle-owning composition
    root, not separately in each consumer of this singleton service.
    """

    def __init__(self, settings: BacnetSettings | None = None) -> None:
        if settings is not None and not isinstance(settings, BacnetSettings):
            raise TypeError("settings must be a BacnetSettings instance")
        self._settings = settings if settings is not None else BacnetSettings()
        self._lab = Lab(**asdict(self._settings))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lifecycle_lock: asyncio.Lock | None = None
        self._is_running = False
        self._needs_new_lab = False

    @property
    def settings(self) -> BacnetSettings:
        return self._settings

    @property
    def endpoint(self) -> str:
        """The configured endpoint, also available while the service is stopped."""
        return self._lab.endpoint

    @property
    def devices(self) -> tuple[VirtualDevice, ...]:
        """Snapshot of active devices; empty outside the running lifecycle."""
        return self._lab.devices if self._is_running else ()

    @property
    def is_running(self) -> bool:
        return self._is_running

    def _check_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is not None and loop is not self._loop:
            raise RuntimeError(
                "BacnetService belongs to its first event loop; create another service for this loop"
            )
        return loop

    def _running_lab(self) -> Lab:
        if not self._is_running:
            raise RuntimeError("BacnetService is not running; call start() or use async with")
        self._check_loop()
        return self._lab

    async def start(self) -> BacnetService:
        loop = self._check_loop()
        if self._loop is None:
            self._loop = loop
            self._lifecycle_lock = asyncio.Lock()
        assert self._lifecycle_lock is not None
        async with self._lifecycle_lock:
            if self._is_running:
                return self
            if self._needs_new_lab:
                self._lab = Lab(**asdict(self._settings))
                self._needs_new_lab = False
            try:
                await self._lab.start()
            except BaseException:
                self._needs_new_lab = True
                # Also cover a startup hook failing/cancelling after Lab.start
                # has successfully opened its endpoint.
                await self._finish_cleanup(asyncio.create_task(self._lab.aclose()))
                raise
            self._is_running = True
        return self

    @staticmethod
    async def _finish_cleanup(task: asyncio.Task[None]) -> None:
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                break
        if cancelled:
            try:
                task.result()
            except BaseException as error:
                raise asyncio.CancelledError from error
            raise asyncio.CancelledError
        task.result()

    async def _close_locked(self) -> None:
        assert self._lifecycle_lock is not None
        async with self._lifecycle_lock:
            if not self._is_running:
                return
            self._is_running = False
            try:
                await self._lab.aclose()
            finally:
                self._needs_new_lab = True

    async def aclose(self) -> None:
        if self._loop is None:
            return
        self._check_loop()
        # The owned task also protects a close waiting for startup's lock: a
        # cancelled waiter must not leave the newly started endpoint running.
        await self._finish_cleanup(asyncio.create_task(self._close_locked()))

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
    ) -> VirtualDevice:
        """Create an independent device, allocating omitted IDs/MACs/names."""
        return self._running_lab().device(
            device_id=device_id,
            mac=mac,
            name=name,
            network=network,
            key=key,
            vendor_id=vendor_id,
            description=description,
        )

    def get_device(self, key_or_device_id: str | int) -> VirtualDevice:
        return self._running_lab().get(key_or_device_id)

    async def remove_device(self, device: VirtualDevice | str | int) -> None:
        await self._running_lab().remove_device(device)

    async def register_routes(self, client: Lite | Application) -> None:
        """Register this service's virtual networks with a BAC0/BACpypes client."""
        await self._running_lab().register_routes(client)

    async def discover(self, timeout: float = 0.3) -> list[IAmRequest]:
        """Discover devices by sending Who-Is through the shared router."""
        return await self._running_lab().discover(timeout=timeout)

    async def __aenter__(self) -> BacnetService:
        return await self.start()

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.aclose()
