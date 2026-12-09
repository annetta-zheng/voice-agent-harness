"""Named crash points for the chaos run. Nothing is armed unless a test arms it."""

from __future__ import annotations

import threading

_armed: dict[str, int] = {}
_lock = threading.Lock()


class SimulatedCrash(BaseException):
    """The process died here. BaseException, so no handler in the engine can tidy up after it."""


def arm(point: str, times: int = 1) -> None:
    with _lock:
        _armed[point] = times


def clear() -> None:
    with _lock:
        _armed.clear()


def fault(point: str) -> None:
    with _lock:
        left = _armed.get(point, 0)
        if left <= 0:
            return
        _armed[point] = left - 1
    raise SimulatedCrash(point)
