"""Tracing decorator for task functions.

This module provides a decorator that adds OpenTelemetry tracing spans to
function execution.
"""

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any, TypeVar

from wt_task.skip import SkipSentinel

try:
    from opentelemetry.trace import get_tracer

    TRACING_AVAILABLE = True
except ImportError:
    TRACING_AVAILABLE = False
    get_tracer = None  # type: ignore[assignment]

F = TypeVar("F", bound=Callable[..., Any])

MAX_ITEM_SPANS_ENV = "WT_TRACING__MAX_ITEM_SPANS"
DEFAULT_MAX_ITEM_SPANS = 50


@dataclass
class _ItemTiming:
    count: int = 0
    skipped: int = 0
    sum_seconds: float = 0.0
    max_seconds: float = 0.0

    def record(self, seconds: float, skipped: bool) -> None:
        self.count += 1
        self.skipped += skipped
        self.sum_seconds += seconds
        self.max_seconds = max(self.max_seconds, seconds)


# Thread-local by nature: an executor running items on other threads won't see it
# and falls back to per-item spans.
_item_timing: ContextVar[_ItemTiming | None] = ContextVar("_item_timing", default=None)


def _max_item_spans() -> int:
    try:
        return int(os.environ.get(MAX_ITEM_SPANS_ENV, DEFAULT_MAX_ITEM_SPANS))
    except ValueError:
        return DEFAULT_MAX_ITEM_SPANS


@contextmanager
def aggregate_item_spans(span: Any, ncalls: int) -> Iterator[None]:  # noqa: ANN401  # an OTel span
    """Replace per-item spans with aggregate timing on ``span`` for large maps.

    Applies only when ``span`` is given and ``ncalls`` exceeds
    ``WT_TRACING__MAX_ITEM_SPANS`` (default 50); otherwise a no-op.

    Args:
        span: The map's outer span, or None when tracing is off.
        ncalls: Number of items the map will run.

    Yields:
        None
    """
    if span is None or ncalls <= _max_item_spans():
        yield
        return
    timing = _ItemTiming()
    token = _item_timing.set(timing)
    try:
        yield
    finally:
        _item_timing.reset(token)
        span.set_attribute("items.spans_suppressed", True)
        span.set_attribute("items.count", timing.count)
        span.set_attribute("items.skipped", timing.skipped)
        span.set_attribute("items.duration_ms.sum", timing.sum_seconds * 1000)
        span.set_attribute("items.duration_ms.max", timing.max_seconds * 1000)


def with_tracing(func: F) -> F:
    """Wrap a function to create a tracing span on execution.

    This decorator creates an OpenTelemetry span when the function is called,
    capturing the function name and module as span attributes. If OpenTelemetry
    is not installed, the function is returned unchanged.

    Args:
        func: Function to wrap with tracing

    Returns:
        Wrapped function that creates a tracing span

    Examples:
        >>> @with_tracing
        ... def my_function(x: int) -> int:
        ...     return x * 2
        >>> result = my_function(5)  # Creates a tracing span
        >>> result
        10
    """
    if not TRACING_AVAILABLE:
        return func

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401  # generic wrapper passes args through
        timing = _item_timing.get()
        if timing is not None:
            start = time.perf_counter()
            skipped = False
            try:
                result = func(*args, **kwargs)
                skipped = isinstance(result, SkipSentinel)
                return result
            finally:
                timing.record(time.perf_counter() - start, skipped)
        tracer = get_tracer(__name__)
        with tracer.start_as_current_span(
            func.__name__,
            attributes={
                "func.__module__": func.__module__,
                "func.__name__": func.__name__,
            },
        ) as span:
            result = func(*args, **kwargs)
            if isinstance(result, SkipSentinel):
                span.set_attribute("skipped", True)
            return result

    return wrapper  # type: ignore[return-value]
