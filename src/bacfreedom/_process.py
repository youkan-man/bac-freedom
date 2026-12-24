"""Local IPC for trusted child processes. All BACnet objects stay in the owner."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import weakref
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from itertools import count
from multiprocessing import AuthenticationError
from queue import Empty, SimpleQueue
from threading import Event, Thread

from bacpypes3.apdu import Error
from bacpypes3.app import Application
from bacpypes3.object import Object
from bacpypes3.primitivedata import CharacterString, PropertyIdentifier

from ._pipes import Pipes, connect
from ._worker import WorkerStopped, caller_callback, caller_future
from .device import VirtualDevice
from .factory import ObjectFactory
from .lab import Lab
from .objects import point_rows

_TYPES = (Lab, VirtualDevice, ObjectFactory, Application, Object)
_SCHEDULED = {"write", "i_am", "discover", "disconnect"}
_services = weakref.WeakSet()


def track(service):
    _services.add(service)


def _prepare_fork():
    # fork bypasses __reduce__. Prepare the same channel a spawned child uses.
    for service in list(_services):
        service._prepare_fork()


def _child():
    for service in list(_services):
        service._after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_prepare_fork, after_in_child=_child)


def _background(fn, args, kwargs, *, discard=None):
    future = Future()

    def run():
        if future.cancelled():
            return
        try:
            value = fn(*args, **kwargs)
        except BaseException as exc:
            if future.set_running_or_notify_cancel():
                future.set_exception(exc)
        else:
            if future.set_running_or_notify_cancel():
                future.set_result(value)
            elif discard is not None:
                try:
                    discard(value)
                except (WorkerStopped, KeyError):
                    pass  # the device has already been removed

    Thread(target=run, name="BacnetClient", daemon=True).start()
    return future


@dataclass(frozen=True)
class Channel:
    address: str = field(repr=False)
    key: bytes = field(repr=False)

    def connect(self):
        return connect(self.address, self.key)

    def exchange(self, target, name, args=(), kwargs=None, *, cancelled=None):
        try:
            with self.connect() as connection:
                connection.send((target, name, args, kwargs or {}))
                # A long wait can outlive the pipe's idle timeout. A heartbeat
                # also gives a cancelled caller a chance to close its own pipe.
                while (response := connection.recv()) is None:
                    if cancelled is not None and cancelled.is_set():
                        return
                ok, result = response
        except (OSError, EOFError, AuthenticationError) as exc:
            raise WorkerStopped() from exc
        if not ok:
            if isinstance(result, tuple):
                service, invoke_id, error_class, error_code = result
                raise Error(
                    service_choice=service,
                    invoke_id=invoke_id,
                    errorClass=error_class,
                    errorCode=error_code,
                )
            raise result
        return result


@dataclass(frozen=True)
class Reference:
    """An IPC handle, never a substitute BACnet object in an Application."""

    _channel: Channel
    _token: int
    _kind: int

    def __repr__(self):
        return f"<remote {_TYPES[self._kind].__name__} #{self._token}>"

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        member = getattr(_TYPES[self._kind], name, None)
        if name == "cov" and _TYPES[self._kind] is VirtualDevice:
            return self._subscribe
        if name == "on_change" and _TYPES[self._kind] in (VirtualDevice, ObjectFactory):
            return self._on_change
        if name == "watch" and _TYPES[self._kind] is VirtualDevice:
            # The context and callback stay in the subscribing process.
            return VirtualDevice.watch.__get__(self)
        if callable(member):
            return _Method(self, name)
        return self._channel.exchange(self._token, name)

    def _subscribe(self, address, objectID, lifetime=900, confirmed=False, callback=None):
        return self._receive_events("@cov", (address, objectID, lifetime, confirmed), callback)

    def _on_change(self, point, callback):
        if not callable(callback):
            raise TypeError("callback must be callable")
        return self._receive_events("@change", (point,), callback)

    def _receive_events(self, name, args, callback):
        # Callbacks stay in the subscriber process, including local closures.
        deliver = caller_callback(callback)
        ready = Future()

        async def receive():
            try:
                with self._channel.connect() as conn:
                    conn.send((self._token, name, args, {}))
                    ok, identifier = conn.recv()
                    if not ok:
                        raise identifier
                    ready.set_result(identifier)
                    while True:
                        event = conn.recv()
                        if event is None:
                            break
                        if isinstance(event, tuple):
                            raise event[1]
                        if event and deliver is not None:
                            try:
                                result = (
                                    deliver(*event["args"])
                                    if name == "@change"
                                    else deliver(**event)
                                )
                                if inspect.isawaitable(result):
                                    await result
                            except Exception:
                                logging.getLogger(__name__).exception("Subscriber callback failed")
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc)
                elif not isinstance(exc, (OSError, EOFError, asyncio.CancelledError)):
                    raise

        Thread(target=lambda: asyncio.run(receive()), name="BacnetEvents", daemon=True).start()
        return ready.result(timeout=5)

    def __getitem__(self, key):
        return self._channel.exchange(self._token, "__getitem__", (key,))

    def __iter__(self):
        return iter(self._channel.exchange(self._token, "__iter__"))


@dataclass(frozen=True)
class _Method:
    ref: Reference
    name: str

    def submit_wait(self, args, kwargs):
        cancelled = Event()
        pending = _background(
            self.ref._channel.exchange,
            (self.ref._token, self.name, args, kwargs),
            {"cancelled": cancelled},
        )
        pending.add_done_callback(lambda _: cancelled.set())
        return pending

    async def _wait(self, args, kwargs):
        return await asyncio.wrap_future(self.submit_wait(args, kwargs))

    def sync(self, *args, **kwargs):
        # Iterators cannot cross a process boundary. Consume them in the caller.
        if self.name == "device" and "objects" in kwargs:
            kwargs["objects"] = list(point_rows(kwargs["objects"]))
        if self.name in ("many", "create_many"):
            if args:
                args = (list(point_rows(args[0])), *args[1:])
            elif "definitions" in kwargs:
                kwargs["definitions"] = list(point_rows(kwargs["definitions"]))
        return self.ref._channel.exchange(self.ref._token, self.name, args, kwargs)

    def __call__(self, *args, **kwargs):
        cls = _TYPES[self.ref._kind]
        if self.name == "wait_for_value":
            return self._wait(args, kwargs)
        if inspect.iscoroutinefunction(getattr(cls, self.name)):
            return asyncio.to_thread(self.sync, *args, **kwargs)
        if cls is VirtualDevice and self.name in _SCHEDULED:
            return caller_future(_background(self.sync, args, kwargs))
        return self.sync(*args, **kwargs)


class ProcessClient:
    """A borrowed connection. Closing it never shuts down the owning process."""

    def __init__(self, channel):
        self.channel = channel
        self.lab = Reference(channel, 0, 0)
        self.running = True

    def alive(self):
        if not self.running:
            return False
        try:
            return self.channel.exchange(0, "@running")
        except WorkerStopped:
            return False

    def start(self):
        self.running = True
        if not self.alive():
            self.running = False
            raise WorkerStopped()

    def call(self, fn, /, *args, **kwargs):
        if isinstance(fn, _Method):
            return fn.sync(*args, **kwargs)
        if getattr(getattr(fn, "__self__", None), "_worker", None) is self:
            return self.channel.exchange(0, "@service", (fn.__name__, *args), kwargs)
        return self.channel.exchange(0, "@call", (fn, *args), kwargs)

    def submit(self, fn, /, *args, **kwargs):
        if isinstance(fn, _Method) and fn.name == "wait_for_value":
            return fn.submit_wait(args, kwargs)
        return _background(self.call, (fn, *args), kwargs)

    async def invoke(self, fn, /, *args, **kwargs):
        if isinstance(fn, _Method) and fn.name == "wait_for_value":
            return await fn(*args, **kwargs)
        return await asyncio.to_thread(self.call, fn, *args, **kwargs)

    def request_device(self, **options):
        return _background(self.lab.device.sync, (), options, discard=self.lab.remove_device.sync)


class Gateway:
    """Private local pipes for one service generation."""

    def __init__(self, service, worker):
        self.service = service
        self.worker = worker
        self._tokens = weakref.WeakKeyDictionary()
        self._objects = weakref.WeakValueDictionary({0: worker.lab})
        self._ids = count(1)
        self.listener = Pipes()
        self.channel = Channel(self.listener.address, self.listener.key)
        self.thread = Thread(target=self._listen, name="BacnetIPC", daemon=True)
        self.thread.start()

    def _listen(self):
        while True:
            try:
                connection = self.listener.accept()
            except (AuthenticationError, EOFError):
                continue
            except OSError:
                if self.worker.closing:
                    return
                continue
            if connection is None:
                return
            message = None
            if os.name == "nt":
                try:
                    message = connection.recv()
                except (EOFError, OSError):
                    connection.close()
                    continue
                if message is None:
                    connection.close()
                    return
            Thread(
                target=self._respond,
                args=(connection, message),
                name="BacnetIPC-request",
                daemon=True,
            ).start()

    def close(self):
        if self.thread.is_alive():
            try:
                self.listener.wake()
            except (OSError, EOFError):
                pass
            self.thread.join(timeout=2)
        self.listener.close()

    def _respond(self, connection, message):
        with connection:
            try:
                token, name, args, kwargs = message if message is not None else connection.recv()
                if name in ("@cov", "@change"):
                    self._send_events(connection, token, name, args)
                    return
                if name == "@running":
                    result = self.worker.running
                elif name == "wait_for_value":
                    pending = self.worker.submit(self._run, token, name, args, kwargs)
                    try:
                        while not wait([pending], timeout=0.5).done:
                            if connection.poll():
                                return
                            connection.send(None)
                        result = pending.result()
                    finally:
                        pending.cancel()
                else:
                    result = self.worker.call(self._run, token, name, args, kwargs)
                connection.send((True, result))
            except (EOFError, BrokenPipeError):
                return
            except Error as exc:
                # BACpypes generates a per-service exception class at runtime.
                # Rebuild the native exception from its wire fields in the caller.
                connection.send(
                    (
                        False,
                        (
                            exc.apduService,
                            exc.apduInvokeID,
                            int(exc.errorClass),
                            int(exc.errorCode),
                        ),
                    )
                )
            except BaseException as exc:
                try:
                    connection.send((False, exc))
                except Exception:
                    connection.send((False, RuntimeError(f"{type(exc).__name__}: {exc}")))

    def _send_events(self, connection, token, name, args):
        events = SimpleQueue()

        def subscribe():
            device = self._objects[token]
            if name == "@change":
                if isinstance(device, ObjectFactory):
                    device = device._device
                identifier = device.on_change(
                    *self._resolve(args), callback=lambda *v: events.put({"args": self._encode(v)})
                )
                task = device.app._listeners[identifier].task
                cancel = device.cancel_change
            else:
                identifier = device.cov(
                    *args, callback=lambda **event: events.put(self._encode(event))
                )
                task = device.cov_tasks[identifier]
                cancel = device.cancel_cov
            task.add_done_callback(lambda _: events.put(None))
            return cancel, identifier

        cancel, identifier = self.worker.call(subscribe)
        try:
            connection.send((True, identifier))
            while not self.worker.closing and not connection.poll():
                try:
                    event = events.get(timeout=1)
                except Empty:
                    event = {}  # detect a disconnected subscriber even if the value is stable
                connection.send(event)
                if event is None:
                    return
        finally:
            if self.worker.running:
                cancel(identifier)

    def _resolve(self, value):
        if isinstance(value, Reference):
            if value._channel != self.channel:
                raise ValueError("reference belongs to a different service")
            return self._objects[value._token]
        if isinstance(value, dict):
            return {self._resolve(k): self._resolve(v) for k, v in value.items()}
        if type(value) in (list, tuple):
            return type(value)(self._resolve(v) for v in value)
        return value

    def _encode(self, value):
        if isinstance(value, _TYPES):
            token = self._tokens.get(value)
            if token is None:
                token = next(self._ids)
                self._tokens[value] = token
                self._objects[token] = value
            kind = next(i for i, cls in enumerate(_TYPES) if isinstance(value, cls))
            return Reference(self.channel, token, kind)
        if isinstance(value, PropertyIdentifier):
            return PropertyIdentifier(int(value))
        if isinstance(value, CharacterString):
            return CharacterString(str(value))
        if type(value) in (list, tuple):
            return type(value)(self._encode(v) for v in value)
        if isinstance(value, dict):
            return {k: self._encode(v) for k, v in value.items()}
        return value

    async def _run(self, token, name, args, kwargs):
        args = self._resolve(args)
        kwargs = self._resolve(kwargs)
        if name == "@call":
            fn, *args = args
        else:
            if name == "@service":
                name, *args = args
                if name not in {
                    "create_device",
                    "create_device_async",
                    "get_device",
                    "remove_device",
                    "discover",
                }:
                    raise ValueError("unsupported service method")
                target = self.service
            else:
                if name == "closed" and token not in self._objects:
                    return True
                target = self._objects[token]
            if name.startswith("_") and name not in {"__getitem__", "__iter__"}:
                raise AttributeError(name)
            fn = getattr(target, name)
            if not callable(fn):
                return self._encode(fn)
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        if name == "__iter__":
            result = tuple(result)
        return self._encode(result)
