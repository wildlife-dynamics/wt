"""Tests that verify GCP tracing dependencies are available when installed."""

import subprocess
import sys
import textwrap
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from wt_task import task
from wt_task.executors import AsyncExecutor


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


_TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def _run_isolated(code: str, *blocked: str) -> subprocess.CompletedProcess[str]:
    """Run ``code`` in a child interpreter with the GCP exporter (and ``blocked``) unimportable."""
    blocked_modules = ["opentelemetry.exporter.cloud_trace", *blocked]
    prelude = "import logging, sys\nlogging.basicConfig()\n" + "".join(
        f"sys.modules[{m!r}] = None\n" for m in blocked_modules
    )
    return subprocess.run(  # noqa: S603  # fixed test snippets, not user input
        [sys.executable, "-c", prelude + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_sdk_available_without_gcp_exporter():
    pytest.importorskip("opentelemetry.sdk")
    proc = _run_isolated(
        """
        from wt_task.tracing._config import TRACING_AVAILABLE, HAS_GCP_EXPORTER
        print(TRACING_AVAILABLE, HAS_GCP_EXPORTER)
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "True False"


def test_traceparent_honoured_without_gcp_exporter():
    pytest.importorskip("opentelemetry.sdk")
    proc = _run_isolated(
        f"""
        from opentelemetry import trace
        from wt_task.tracing import attach_context, configure_tracer
        configure_tracer("x", exporter="console")
        attach_context({_TRACEPARENT!r})
        with trace.get_tracer("t").start_as_current_span("s") as span:
            print(span.is_recording(), format(span.get_span_context().trace_id, "032x"))
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[0] == "True 0af7651916cd43dd8448eb211c80319c"
    assert "UserWarning" not in proc.stderr


def test_gcp_exporter_requested_but_missing_warns():
    pytest.importorskip("opentelemetry.sdk")
    proc = _run_isolated(
        """
        from wt_task.tracing import configure_tracer
        configure_tracer("x", exporter="gcp")
        print("ok")
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
    assert "WARNING" in proc.stderr
    assert "wt-task-gcp" in proc.stderr
    assert "--variant=gcp" in proc.stderr


def test_console_exporter_requested_without_sdk_warns():
    pytest.importorskip("opentelemetry.sdk")
    proc = _run_isolated(
        """
        from wt_task.tracing import configure_tracer
        configure_tracer("x", exporter="console")
        print("ok")
        """,
        "opentelemetry.sdk",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
    assert "WARNING" in proc.stderr
    assert "opentelemetry-sdk" in proc.stderr


def test_no_exporter_without_sdk_still_only_warns():
    pytest.importorskip("opentelemetry.sdk")
    proc = _run_isolated(
        """
        from wt_task.tracing import configure_tracer
        configure_tracer("x")
        print("ok")
        """,
        "opentelemetry.sdk",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
    assert "Tracing is disabled" in proc.stderr


_CLOUD_TRACE_HEADER = "105445aa7843bc8bf206b12000100000/1;o=1"


def test_global_propagator_reads_cloud_trace_header():
    pytest.importorskip("opentelemetry.propagators.cloud_trace_propagator")
    from opentelemetry import propagate, trace  # noqa: PLC0415  # optional dep

    import wt_task.tracing._config  # noqa: F401, PLC0415  # installs the global textmap

    ctx = propagate.extract({"x-cloud-trace-context": _CLOUD_TRACE_HEADER})
    assert trace.get_current_span(ctx).get_span_context().trace_id == int(
        "105445aa7843bc8bf206b12000100000", 16
    )


def test_traceparent_wins_over_cloud_trace_header():
    pytest.importorskip("opentelemetry.propagators.cloud_trace_propagator")
    from opentelemetry import propagate, trace  # noqa: PLC0415  # optional dep

    import wt_task.tracing._config  # noqa: F401, PLC0415  # installs the global textmap

    ctx = propagate.extract(
        {
            "x-cloud-trace-context": _CLOUD_TRACE_HEADER,
            "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
        }
    )
    assert trace.get_current_span(ctx).get_span_context().trace_id == int(
        "0af7651916cd43dd8448eb211c80319c", 16
    )


def test_build_context_headers_is_w3c_only():
    pytest.importorskip("opentelemetry.propagators.cloud_trace_propagator")
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415  # optional dep

    from wt_task.tracing._config import build_context_headers  # noqa: PLC0415  # optional dep

    with TracerProvider().get_tracer("t").start_as_current_span("s"):
        headers = build_context_headers()
    assert set(headers) <= {"traceparent", "tracestate"}
    assert "traceparent" in headers


def test_w3c_only_without_gcp_propagator():
    pytest.importorskip("opentelemetry.sdk")
    proc = _run_isolated(
        """
        from opentelemetry import propagate
        import wt_task.tracing._config
        print(sorted(propagate.get_global_textmap().fields))
        """,
        "opentelemetry.propagators.cloud_trace_propagator",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "['traceparent', 'tracestate']"


def _named(spans, name):
    return [s for s in spans.get_finished_spans() if s.name == name]


def test_skipped_call_has_inner_span_marked_skipped(spans):
    @task
    def process(x: int) -> int:
        return x

    process.skipif([lambda x: x < 0]).with_tracing().set_task_instance_id("t").call(-1)
    (span,) = _named(spans, "process")
    assert span.attributes["skipped"] is True


def test_unskipped_call_has_no_skipped_attribute(spans):
    @task
    def process(x: int) -> int:
        return x

    process.skipif([lambda x: x < 0]).with_tracing().set_task_instance_id("t").call(1)
    (span,) = _named(spans, "process")
    assert "skipped" not in span.attributes


@task
def double(x: int) -> int:
    if x == 99:
        raise ValueError("boom")
    return x * 2


@pytest.fixture
def max_item_spans_3(monkeypatch):
    monkeypatch.setenv("WT_TRACING__MAX_ITEM_SPANS", "3")


@pytest.mark.usefixtures("max_item_spans_3")
def test_map_at_threshold_keeps_item_spans(spans):
    double.with_tracing().set_task_instance_id("t").map("x", [1, 2, 3])
    assert len(_named(spans, "double")) == 3
    (outer,) = _named(spans, "t")
    assert "items.spans_suppressed" not in outer.attributes


@pytest.mark.usefixtures("max_item_spans_3")
def test_map_above_threshold_suppresses_item_spans(spans):
    result = double.with_tracing().set_task_instance_id("t").map("x", [1, 2, 3, 4])
    assert result == [2, 4, 6, 8]
    assert _named(spans, "double") == []
    (outer,) = _named(spans, "t")
    attrs = outer.attributes
    assert attrs["items.spans_suppressed"] is True
    assert attrs["items.count"] == 4
    assert attrs["ncalls"] == "4"
    assert 0 <= attrs["items.duration_ms.max"] <= attrs["items.duration_ms.sum"]


@pytest.mark.usefixtures("max_item_spans_3")
def test_mapvalues_above_threshold_counts_skips(spans):
    double.skipif([lambda x: x < 0]).with_tracing().set_task_instance_id("t").mapvalues(
        "x", [("a", -1), ("b", 1), ("c", -2), ("d", 2)]
    )
    assert _named(spans, "double") == []
    (outer,) = _named(spans, "t")
    assert outer.attributes["items.count"] == 4
    assert outer.attributes["items.skipped"] == 2


@pytest.mark.usefixtures("max_item_spans_3")
def test_item_error_lands_on_outer_span_and_resets_suppression(spans):
    from opentelemetry.trace import StatusCode  # noqa: PLC0415  # optional dep

    with pytest.raises(ValueError, match="boom"):
        double.with_tracing().set_task_instance_id("t").map("x", [1, 99, 3, 4])
    (outer,) = _named(spans, "t")
    assert outer.status.status_code is StatusCode.ERROR
    assert any(e.name == "exception" for e in outer.events)
    assert outer.attributes["items.spans_suppressed"] is True

    double.with_tracing().set_task_instance_id("u").call(1)
    assert len(_named(spans, "double")) == 1


def test_invalid_threshold_falls_back_to_default(spans, monkeypatch):
    monkeypatch.setenv("WT_TRACING__MAX_ITEM_SPANS", "abc")
    double.with_tracing().set_task_instance_id("t").map("x", [1, 2, 3, 4])
    assert len(_named(spans, "double")) == 4


def test_gcp_exporter_requested_without_sdk_names_variant():
    """A plain-wt-task workflow has no OTel at all; the warning still names the fix."""
    pytest.importorskip("opentelemetry.sdk")
    proc = _run_isolated(
        """
        from wt_task.tracing import configure_tracer
        configure_tracer("x", exporter="gcp")
        print("ok")
        """,
        "opentelemetry.sdk",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
    assert "wt-task-gcp" in proc.stderr
    assert "--variant=gcp" in proc.stderr


def _inner(x: int) -> int:
    return x + 1


def _on_async_executor(t):
    return t.validate().set_executor(MagicMock(spec=AsyncExecutor))


@pytest.mark.parametrize(
    ("build", "invoke", "expected"),
    [
        # A task an ecoscope task runs inside itself has no instance id.
        (lambda t: t.validate(), lambda t: t.call(x=1), "_inner"),
        (lambda t: t.validate().partial(x=1), lambda t: t.call(), "_inner"),
        (lambda t: t.validate(), lambda t: t.map(argnames="x", argvalues=[1, 2]), "_inner"),
        (
            lambda t: t.validate(),
            lambda t: t.mapvalues(argnames="x", argvalues=[("a", 1)]),
            "_inner",
        ),
        (_on_async_executor, lambda t: t.call(x=1), "_inner"),
        (_on_async_executor, lambda t: t.map(argnames="x", argvalues=[1, 2]), "_inner"),
        (_on_async_executor, lambda t: t.mapvalues(argnames="x", argvalues=[("a", 1)]), "_inner"),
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

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)

    invoke(build(task(_inner)))

    assert [s.name for s in exporter.get_finished_spans()] == [expected]


class _SelfWrapping:
    """A proxy whose ``__wrapped__`` points back at itself."""

    __name__ = "proxy"

    def __init__(self) -> None:
        self.__wrapped__ = self

    def __call__(self, x: int) -> int:
        return x


def test_span_name_stops_at_a_wrapper_cycle():
    assert replace(task(_inner), func=_SelfWrapping()).display_name == "proxy"
