"""Shared fixtures for wt-task tests."""

from typing import Any

import pytest


@pytest.fixture(scope="session")
def _span_exporter() -> Any:
    pytest.importorskip("opentelemetry.sdk")
    # optional deps: only importable with the gcp extra
    from opentelemetry import trace  # noqa: PLC0415
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    # The global provider is set-once, so reuse an SDK provider if one is already installed.
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def spans(_span_exporter: Any) -> Any:
    """In-memory exporter holding the spans finished during the test."""
    _span_exporter.clear()
    return _span_exporter
