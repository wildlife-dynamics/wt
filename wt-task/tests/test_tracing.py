"""Tests that verify GCP tracing dependencies are available when installed."""

import pytest


def test_tracing_available_with_gcp_extra():
    """TRACING_AVAILABLE is True when gcp extra is installed."""
    pytest.importorskip("opentelemetry")
    # optional-dep presence test
    from wt_task.tracing._config import TRACING_AVAILABLE  # noqa: PLC0415

    assert TRACING_AVAILABLE is True


def test_cloud_trace_exporter_importable():
    """CloudTraceSpanExporter can be imported when gcp extra is installed."""
    pytest.importorskip("opentelemetry.exporter.cloud_trace")
    # optional-dep presence test
    from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter  # noqa: PLC0415

    assert CloudTraceSpanExporter is not None


def _inner(x: int) -> int:
    return x + 1


@pytest.mark.parametrize(
    ("build", "invoke", "expected"),
    [
        # A task an ecoscope task runs inside itself has no instance id.
        (lambda t: t.validate(), lambda t: t.call(x=1), "_inner"),
        (lambda t: t.validate().partial(x=1), lambda t: t.call(), "_inner"),
        (lambda t: t.validate(), lambda t: t.map(argnames="x", argvalues=[1, 2]), "_inner"),
        (lambda t: t.validate().set_task_instance_id("step"), lambda t: t.call(x=1), "step"),
    ],
)
def test_span_is_named_without_an_instance_id(monkeypatch, build, invoke, expected):
    """Cloud Trace rejects an unnamed span and every span exported with it."""
    pytest.importorskip("opentelemetry.sdk")
    # optional-dep test
    from opentelemetry import trace  # noqa: PLC0415
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415
        InMemorySpanExporter,
    )

    from wt_task import task  # noqa: PLC0415

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)

    invoke(build(task(_inner)))

    assert [s.name for s in exporter.get_finished_spans()] == [expected]
