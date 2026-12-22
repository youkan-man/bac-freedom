"""One private event loop per running service. Only calls and results cross threads."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from concurrent.futures import Future
from functools import wraps
from threading import Lock, Thread, current_thread
from typing import TYPE_CHECKING, Any, TypeVar, cast

if TYPE_CHECKING:
    from .lab import Lab

_F = TypeVar("_F", bound=Callable[..., Any])


class WorkerStopped(RuntimeError):
    def __init__(self) -> None:
        super().__init__("BacnetService is not running or is stopping")


class Worker:
    """Own a single generation of Lab, including all its requests and cleanup."""

    def __init__(self, options: dict[str, Any]) -> None:
        self._options = options
        self.thread = Thread(target=self._main, name="BacnetService", daemon=True)
        self.ready: Future[None] = Future()
        self.stopped: Future[None] = Future()
        self.lab: Lab
        self._gate = Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closing = False
        self._abort_start = False
        self._pending: set[asyncio.Task] = set()
        self._observers: dict[asyncio.Task, Future] = {}

    @property
    def owner(self) -> bool:
        return current_thread() is self.thread

    @property
    def closing(self) -> bool:
        with self._gate:
            return self._closing

    @property
    def running(self) -> bool:
        with self._gate:
            return self.ready.done() and not self._closing

    def _main(self) -> None:
        try:
            asyncio.run(self._serve())
        except BaseException as exc:
            if self.ready.done():
                self.stopped.set_exception(exc)
                return
            # Publish startup failure only after asyncio.run has closed the loop.
            with self._gate:
                self._closing = True
            if isinstance(exc, asyncio.CancelledError):
                self.ready.cancel()
            else:
                self.ready.set_exception(exc)
        self.stopped.set_result(None)

    async def _serve(self) -> None:
        from .lab import Lab

        self.lab = Lab(**self._options)
        self.lab._worker = self
        self._stop = asyncio.Event()
        self._startup = asyncio.create_task(self.lab.start())
        with self._gate:
            self._loop = asyncio.get_running_loop()
            if self._closing:
                self._signal_stop()
        try:
            await self._startup
            self.ready.set_result(None)
            await self._stop.wait()
        finally:
            with self._gate:
                self._closing = True
                self._loop = None
            # Every accepted submission was queued before the stop notification.
            requests = tuple(self._pending)
            for task in requests:
                task.cancel()
            if requests:
                await asyncio.gather(*requests, return_exceptions=True)
            await self.lab.aclose()

    def _signal_stop(self) -> None:
        if self._abort_start:
            self._startup.cancel()
        self._stop.set()

    def stop(self, *, abort_start: bool = False) -> None:
        if self.owner:
            raise RuntimeError("close the service from its lifecycle owner outside the worker")
        # Serialize acceptance and the stop notification. Never wait under the lock.
        with self._gate:
            if self._closing and not abort_start:
                return
            self._closing = True
            self._abort_start |= abort_start
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._signal_stop)

    async def _execute(self, fn, args, kwargs):
        task = asyncio.current_task()
        assert task is not None
        self._pending.add(task)
        try:
            # run_coroutine_threadsafe creates its task before forwarding a
            # queued Future.cancel(). Let that cancellation reach us before
            # a synchronous operation can change the Lab.
            await asyncio.sleep(0)
            result = fn(*args, **kwargs)
            return await result if inspect.isawaitable(result) else result
        finally:
            self._pending.discard(task)

    def submit(self, fn, /, *args, **kwargs) -> Future:
        """Enqueue a callable. Even coroutine creation happens on the worker."""
        with self._gate:
            if self._closing or self._loop is None or not self.ready.done():
                raise WorkerStopped()
            return asyncio.run_coroutine_threadsafe(self._execute(fn, args, kwargs), self._loop)

    def observe(self, task: asyncio.Task) -> Future:
        """Mirror each live device task at most once, even if consumers poll it."""
        if task not in self._observers:
            self._observers[task] = self.submit(lambda: task)
            task.add_done_callback(self._observers.pop)
        return self._observers[task]

    def call(self, fn, /, *args, **kwargs):
        if not self.owner:
            return self.submit(fn, *args, **kwargs).result()
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise RuntimeError("use await service.invoke() for async calls inside the worker")
        return result

    async def invoke(self, fn, /, *args, **kwargs):
        if self.owner:
            result = fn(*args, **kwargs)
            return await result if inspect.isawaitable(result) else result
        return await asyncio.wrap_future(self.submit(fn, *args, **kwargs))


def caller_future(future: Future):
    """Return a caller-loop future, or a concurrent future on a plain thread."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return future
    return asyncio.wrap_future(future, loop=loop)


def caller_callback(callback):
    """Deliver COV events on the subscriber's loop, preserving notification order."""
    if callback is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return callback

    async def deliver(kwargs):
        result = callback(**kwargs)
        if inspect.isawaitable(result):
            await result

    async def forward(**kwargs):
        coroutine = deliver(kwargs)
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        except RuntimeError:
            coroutine.close()
            if loop.is_closed():
                raise asyncio.CancelledError from None
            raise
        await asyncio.wrap_future(future)

    return forward


def on_worker(fn: _F) -> _F:
    """Keep standalone Lab and nested worker calls on their existing path."""
    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def invoke(self, *args, **kwargs):
            worker = self._worker
            if worker is None or worker.owner:
                return await fn(self, *args, **kwargs)
            return await worker.invoke(fn, self, *args, **kwargs)

        return cast(_F, invoke)

    @wraps(fn)
    def call(self, *args, **kwargs):
        worker = self._worker
        if worker is None or worker.owner:
            return fn(self, *args, **kwargs)
        return worker.call(fn, self, *args, **kwargs)

    return cast(_F, call)


def scheduled(fn: _F) -> _F:
    """Dispatch a method that immediately schedules an awaitable on its own loop."""

    @wraps(fn)
    def schedule(self, *args, **kwargs):
        worker = self._worker
        if worker is None or worker.owner:
            return fn(self, *args, **kwargs)
        return caller_future(worker.submit(fn, self, *args, **kwargs))

    return cast(_F, schedule)
