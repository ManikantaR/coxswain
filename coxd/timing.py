"""Tiny timing helper: one log line per request / heavy step, plus a rolling summary.

`timing path=/api/tasks ms=412` for requests, `timing step=store.list_tasks ms=31`
for steps. Steps slower than SLOW_MS are logged as `timing SLOW ...`. The summary
(count / p50 / max per label over the last N samples) is served by GET /api/timing
so before/after numbers can be read without grepping logs. Never raises."""
from __future__ import annotations

import functools
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

SLOW_MS = 500.0
_KEEP = 200  # samples kept per label
_MAX_LABELS = 200  # bound memory if labels (paths) are unbounded

_LOCK = threading.Lock()
_SAMPLES: dict[str, deque[float]] = {}

F = TypeVar("F", bound=Callable)


def record(kind: str, label: str, ms: float, *, quiet: bool = False,
           log_label: str | None = None) -> None:
    """Log one measurement (kind is "path" or "step") and add it to the summary.
    `log_label` is the (possibly high-cardinality) text printed; `label` is the
    bounded summary key."""
    key = f"{kind}:{label}"
    try:
        with _LOCK:
            dq = _SAMPLES.get(key)
            if dq is None and len(_SAMPLES) < _MAX_LABELS:
                dq = _SAMPLES[key] = deque(maxlen=_KEEP)
            if dq is not None:
                dq.append(ms)
        if not quiet or ms >= SLOW_MS:
            tag = "timing SLOW" if ms >= SLOW_MS and kind == "step" else "timing"
            print(f"{tag} {kind}={log_label or label} ms={ms:.0f}")
    except Exception:  # noqa: BLE001 - timing must never break a request
        pass


@contextmanager
def timed(label: str, kind: str = "step", *, quiet: bool = False) -> Iterator[None]:
    """Time a block. `quiet` logs only when slow (for hot, cheap steps)."""
    t0 = time.perf_counter()
    try:
        yield
    finally:
        record(kind, label, (time.perf_counter() - t0) * 1000.0, quiet=quiet)


def timed_step(label: str, *, quiet: bool = False) -> Callable[[F], F]:
    """Decorator form of `timed`."""
    def deco(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*a, **k):
            with timed(label, quiet=quiet):
                return fn(*a, **k)
        return wrapper  # type: ignore[return-value]
    return deco


def summary() -> dict[str, dict[str, float]]:
    """{label: {count, p50_ms, max_ms}} over the retained samples."""
    out: dict[str, dict[str, float]] = {}
    with _LOCK:
        items = [(k, sorted(v)) for k, v in _SAMPLES.items() if v]
    for k, vals in items:
        out[k] = {"count": len(vals), "p50_ms": round(vals[len(vals) // 2], 1),
                  "max_ms": round(vals[-1], 1)}
    return out


def reset() -> None:
    with _LOCK:
        _SAMPLES.clear()
