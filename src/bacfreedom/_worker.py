"""One private event loop per running service. Only calls and results cross threads."""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import Callable
from concurrent.futures import Future
from functools import wraps
from threading import Thread, current_thread, local
from typing import TYPE_CHECKING, Any, TypeVar, cast

if TYPE_CHECKING:
    from .lab import Lab

_F = TypeVar("_F", bound=Callable[..., Any])


class WorkerStopped(RuntimeError):
    def __init__(self) -> None:
        super().__init__("BacnetService is not running or is stopping")


_current = local()


class _Request(Future):
    """A caller can wait for a result, but a worker must never wait on itself."""

    def __init__(self, worker: Worker):
        super().__init__()
        self.worker = worker

    def result(self, timeout=None):
        return self._wait(super().result, timeout)

    def exception(self, timeout=None):
        return self._wait(super().exception, timeout)

    def _wait(self, wait, timeout):
        caller = getattr(_current, "worker", None)
        if caller is None or self.done() or timeout == 0:
            return wait(timeout)
        # Each thread publishes only its own outgoing wait. Publishing before
        # checking also catches two workers entering a cycle simultaneously.
        caller.waiting_for = self.worker
        try:
            target = self.worker
            seen = set()
            while target is not None:
                if target is caller or target in seen:
                    self.cancel()
                    raise RuntimeError("cyclic service wait: use await service.invoke()")
                seen.add(target)
                target = target.waiting_for
            return wait(timeout)
        finally:
            caller.waiting_for = None


class Worker:
    """Own a single generation of Lab, including all its requests and cleanup."""

    def __init__(self, options: dict[str, Any]) -> None:
        self.pid = os.getpid()
        self.gateway = None
        self._options = options
        self.thread = Thread(target=self._main, name="BacnetService", daemon=True)
        self.ready: Future[None] = Future()
        self.stopped: Future[None] = Future()
        self.lab: Lab
        self.waiting_for: Worker | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Both flags are monotonic for this generation. A concurrent start
        # cannot reopen a worker once a close has been requested.
        self._started = False
        self.closing = False
        self._abort_start = False
        self._pending: set[asyncio.Future] = set()
        self._observers: dict[asyncio.Task, Future] = {}

    @property
    def owner(self) -> bool:
        return current_thread() is self.thread

    @property
    def running(self) -> bool:
        return self._started and not self.closing and self.pid == os.getpid()

    def _main(self) -> None:
        _current.worker = self
        try:
            asyncio.run(self._serve())
        except BaseException as exc:
            if self.ready.done():
                self.stopped.set_exception(exc)
                return
            # Publish startup failure only after asyncio.run has closed the loop.
            self.closing = True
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
        self._loop = asyncio.get_running_loop()
        if self.closing:
            self._signal_stop()
        try:
            await self._startup
            self._started = True
            self.ready.set_result(None)
            await self._stop.wait()
        finally:
            self.closing = True
            self._loop = None
            requests = tuple(self._pending)
            for task in requests:
                task.cancel()
            if requests:
                await asyncio.gather(*requests, return_exceptions=True)
            try:
                await self.lab.aclose()
            finally:
                if self.gateway is not None:
                    self.gateway.close()
                    self.gateway = None

    def share(self, service):
        from ._process import Gateway

        def open_channel():
            if self.gateway is None:
                self.gateway = Gateway(service, self)
            return self.gateway.channel

        if self.gateway is not None:
            return self.gateway.channel
        return self.submit(open_channel).result(timeout=5)

    def detach_after_fork(self):
        # Never operate the parent's copied asyncio loop. Drop the inherited
        # descriptors without running shutdown or unlinking its IPC address.
        self.closing = True
        if self.gateway is not None:
            self.gateway.listener.detach()
        if hasattr(self, "lab"):
            link = self.lab._transport._link
            if link is not None and link.server.socket is not None:
                link.server.socket.close()

    def _signal_stop(self) -> None:
        if self._abort_start:
            self._startup.cancel()
        self._stop.set()

    def stop(self, *, abort_start: bool = False) -> None:
        if self.owner:
            raise RuntimeError("close the service from its lifecycle owner outside the worker")
        if self.closing and not abort_start:
            return
        if abort_start:
            self._abort_start = True
        self.closing = True
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._signal_stop)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    async def _execute(self, request, fn, args, kwargs, discard):
        if request.cancelled() or self.closing:
            raise asyncio.CancelledError
        value = fn(*args, **kwargs)
        if inspect.isawaitable(value):
            value = await value
        if discard is not None:
            # Claim a registration before yielding. If a timeout won the race,
            # remove it on this loop while the Lab still owns the device.
            if request.set_running_or_notify_cancel():
                request.set_result(value)
            else:
                await discard(value)
        return value

    def _dispatch(self, request, fn, args, kwargs, discard):
        # Only the owner loop creates tasks and mutates the pending set.
        if self.closing or request.cancelled():
            request.cancel()
            return
        task = asyncio.create_task(self._execute(request, fn, args, kwargs, discard))
        self._track(request, task)

    def _track(self, request, task):
        self._pending.add(task)

        def finished(done):
            self._pending.discard(done)
            if done.cancelled():
                request.cancel()  # includes cancellation before the first step
                return
            error = done.exception()
            if request.done() or not request.set_running_or_notify_cancel():
                return
            if error is None:
                request.set_result(done.result())
            else:
                request.set_exception(error)

        def cancel_task(future):
            if future.cancelled() and not task.done() and self._loop is not None:
                task.get_loop().call_soon_threadsafe(task.cancel)

        task.add_done_callback(finished)
        request.add_done_callback(cancel_task)

    def _enqueue(self, fn, args, kwargs, discard=None):
        loop = self._loop
        if not self.running or loop is None:
            raise WorkerStopped()
        request = _Request(self)
        try:
            loop.call_soon_threadsafe(self._dispatch, request, fn, args, kwargs, discard)
        except RuntimeError:
            if loop.is_closed():
                raise WorkerStopped() from None
            raise
        # If stop raced the enqueue, the loop may never visit this callback.
        # No coroutine exists yet, and no caller can be left waiting for it.
        if self.closing:
            request.cancel()
        return request

    def submit(self, fn, /, *args, **kwargs) -> Future:
        """Enqueue a callable, executing nested synchronous submissions inline."""
        if not self.owner or inspect.iscoroutinefunction(fn):
            return self._enqueue(fn, args, kwargs)
        if not self.running:
            raise WorkerStopped()
        request = _Request(self)
        try:
            value = fn(*args, **kwargs)
        except BaseException as error:
            request.set_exception(error)
        else:
            if inspect.isawaitable(value):
                self._track(request, asyncio.ensure_future(value))
            else:
                request.set_result(value)
        return request

    def request_device(self, **options) -> Future:
        if self.owner:
            return self.submit(self.lab.device, **options)
        return self._enqueue(self.lab.device, (), options, self.lab.remove_device)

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


def caller_callback(callback, *, offload=False):
    """Deliver events on the subscriber's loop, preserving notification order."""
    if callback is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        if offload and not inspect.iscoroutinefunction(callback):

            async def threaded(*args, **kwargs):
                result = await asyncio.to_thread(callback, *args, **kwargs)
                if inspect.isawaitable(result):
                    await result

            return threaded
        return callback

    async def deliver(args, kwargs):
        result = callback(*args, **kwargs)
        if inspect.isawaitable(result):
            await result

    async def forward(*args, **kwargs):
        coroutine = deliver(args, kwargs)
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
