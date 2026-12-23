"""Local presentValue listeners. The BACnet objects and their setters stay native."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import Any

from bacpypes3.object import Object

ChangeCallback = Callable[[Object, Any, Any], Any]
_log = logging.getLogger(__name__)


class ValueListener:
    """Deliver changes in order without running user code in a BACnet setter."""

    def __init__(self, point: Object, callback: ChangeCallback, spawn) -> None:
        self.point = point
        self._callback = callback
        self._loop = asyncio.get_running_loop()
        self._events: asyncio.Queue = asyncio.Queue()
        self._last = point.presentValue
        self._monitors = getattr(point, "_property_monitors", None)
        self._timer: asyncio.TimerHandle | None = None
        if self._monitors is not None:
            self._monitors["presentValue"].append(self._changed)
        else:
            # AccumulatorObject is a bare BACpypes Object. Explicit writes and
            # pulses call check() immediately. Sample raw attribute assignments
            # only while this object has a listener.
            self._sample()
        self.task = spawn(self._deliver())

    def _changed(self, old: Any, new: Any) -> None:
        if old != new and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._events.put_nowait, (old, new))

    def check(self) -> None:
        if self._monitors is None:
            old, self._last = self._last, self.point.presentValue
            self._changed(old, self._last)

    def _sample(self) -> None:
        self.check()
        self._timer = self._loop.call_later(0.05, self._sample)

    async def _deliver(self) -> None:
        while True:
            old, new = await self._events.get()
            try:
                result = self._callback(self.point, old, new)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                _log.exception("Value callback failed for %s", self.point.objectIdentifier)

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self._monitors is not None:
            self._monitors["presentValue"].remove(self._changed)
        if not self.task.done():
            self.task.cancel()
