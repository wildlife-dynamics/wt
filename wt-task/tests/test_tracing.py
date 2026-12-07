"""Tests that verify GCP tracing dependencies are available when installed."""

import subprocess
import sys
import textwrap

import pytest

from wt_task import task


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
