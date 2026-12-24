"""Local presentValue listeners. The BACnet objects and their setters stay native."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from functools import partial
from typing import Any

from bacpypes3.basetypes import PropertyIdentifier
from bacpypes3.object import DeviceObject, NetworkPortObject, Object

ChangeCallback = Callable[[Object, Any, Any], Any]
_log = logging.getLogger(__name__)


def has_value(point: Object) -> bool:
    return not isinstance(point, (DeviceObject, NetworkPortObject)) and (
        point.get_property_type(PropertyIdentifier.presentValue) is not None
    )


class ValueListener:
    """One ordered queue, delivery task and optional sampling timer per subscription."""

    def __init__(
        self, points: tuple[Object, ...], callback: ChangeCallback, spawn, *, follow: bool
    ) -> None:
        self.follow = follow
        self._callback = callback
        self._loop = asyncio.get_running_loop()
        self._events: asyncio.Queue = asyncio.Queue()
        self._draining = False
        self._hooks: dict[Object, Callable] = {}
        self._last: dict[Object, Any] = {}
        self._timer: asyncio.TimerHandle | None = None
        try:
            for point in points:
                self.add(point)
            self.task = spawn(self._deliver())
        except BaseException:
            self._detach()
            raise

    def add(self, point: Object) -> None:
        monitors = getattr(point, "_property_monitors", None)
        if monitors is not None:
            hook = partial(self._changed, point)
            monitors["presentValue"].append(hook)
            self._hooks[point] = hook
        else:
            # Bare BACpypes objects such as AccumulatorObject have no monitors.
            # Explicit writes and pulses call check immediately. Sample bare
            # attribute assignments only while the subscription needs it.
            self._last[point] = point.presentValue
            if self._timer is None:
                self._timer = self._loop.call_later(0.05, self._sample)

    def remove(self, point: Object) -> bool:
        """Detach this exact instance. Return whether the subscription is finished."""
        hook = self._hooks.pop(point, None)
        if hook is not None:
            point._property_monitors["presentValue"].remove(hook)
        self._last.pop(point, None)
        if self._timer is not None and not self._last:
            self._timer.cancel()
            self._timer = None
        return not self.follow and not self._hooks and not self._last

    def _changed(self, point: Object, old: Any, new: Any) -> None:
        if old != new and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._events.put_nowait, (point, old, new))

    def check(self, point: Object) -> None:
        if point in self._last:
            old, self._last[point] = self._last[point], point.presentValue
            self._changed(point, old, self._last[point])

    def _sample(self) -> None:
        for point in self._last:
            self.check(point)
        self._timer = self._loop.call_later(0.05, self._sample)

    async def _deliver(self) -> None:
        while True:
            event = await self._events.get()
            if event is None:
                return
            point, old, new = event
            if not self._draining and point not in self._hooks and point not in self._last:
                continue
            try:
                result = self._callback(point, old, new)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                _log.exception("Value callback failed for %s", point.objectIdentifier)

    def _detach(self) -> None:
        for point in (*self._hooks, *self._last):
            self.remove(point)

    def close(self, *, drain: bool = False) -> None:
        self._detach()
        if drain and not self.task.done():
            # Setters enqueue even from other threads. Place the end marker
            # after their pending put callbacks without blocking either loop.
            self._draining = True
            self._loop.call_soon(self._events.put_nowait, None)
        elif not self.task.done():
            self.task.cancel()
