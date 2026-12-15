"""OpenTelemetry tracing configuration for Google Cloud Trace.

This module provides utilities for configuring OpenTelemetry tracing with
various exporters including console and Google Cloud Trace.

Note: This is adapted from https://github.com/PADAS/cdip-routing.
"""

import logging
import os
import warnings
from pathlib import Path
from typing import Literal

try:
    from opentelemetry import context, propagate, trace
    from opentelemetry.propagate import set_global_textmap
    from opentelemetry.propagators.composite import CompositePropagator
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        ConsoleSpanExporter,
        SpanExporter,
    )
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    TRACING_AVAILABLE = True
except ImportError:
    TRACING_AVAILABLE = False

try:
    from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

    HAS_GCP_EXPORTER = True
except ImportError:
    CloudTraceSpanExporter = None  # type: ignore[misc,assignment,unused-ignore]
    HAS_GCP_EXPORTER = False

try:
    from opentelemetry.propagators.cloud_trace_propagator import CloudTraceFormatPropagator

    HAS_GCP_PROPAGATOR = True
except ImportError:
    CloudTraceFormatPropagator = None  # type: ignore[misc,assignment,unused-ignore]
    HAS_GCP_PROPAGATOR = False

logger = logging.getLogger(__name__)

OtelExporterChoice = Literal["console", "gcp"]
"""Type for OpenTelemetry exporter choices."""

OTelConsoleExporterDst = Literal["stdout", "file"]
"""Type for console exporter destination choices."""


def otel_span_formatter(span: "ReadableSpan") -> str:
    """Format an OTEL span as an unindented JSON line.

    Args:
        span: OpenTelemetry span to format

    Returns:
        JSON line string with span data
    """
    if not TRACING_AVAILABLE:
        return ""
    result: str = span.to_json(indent=None) + os.linesep
    return result


def make_otel_console_exporter_file_dst_kws(target_dir: Path) -> dict[str, object]:
    """Create kwargs for a console exporter writing to a file.

    This function:
    1. Ensures the target directory exists (creating if necessary)
    2. Opens a file `otel_traces.jsonl` in the target directory for appending
    3. Uses a JSON line formatter for spans (unindented for easier parsing)

    Args:
        target_dir: Directory where trace file will be created

    Returns:
        Dictionary of kwargs for ConsoleSpanExporter

    Raises:
        ValueError: If target_dir exists but is not a directory
    """
    if target_dir.exists() and not target_dir.is_dir():
        raise ValueError(f"Target dir {target_dir} exists but is not a directory")
    if not target_dir.exists():
        target_dir.mkdir(parents=True, exist_ok=True)
    traces_outpath = target_dir / "otel_traces.jsonl"
    return {
        "out": traces_outpath.open("a", buffering=1),
        "formatter": otel_span_formatter,
    }


def configure_tracer(
    name: str,
    version: str = "",
    exporter: OtelExporterChoice | None = None,
    exporter_kws: dict[str, object] | None = None,
) -> None:
    """Configure OpenTelemetry tracer with specified exporter.

    Sets up the global tracer provider with the specified service name, version,
    and exporter. If no exporter is specified, tracing is configured but no spans
    are exported.

    Args:
        name: Service name for traces
        version: Service version
        exporter: Type of exporter to use ("console" or "gcp")
        exporter_kws: Additional kwargs for the exporter

    Tracing never fails a run: if ``exporter`` names one whose dependencies are
    missing, a WARNING is logged and no provider is installed.

    Raises:
        ValueError: If an unknown exporter type is specified

    Warns:
        UserWarning: If tracing dependencies are not installed and no exporter was requested

    Examples:
        >>> # Configure with console exporter to stdout
        >>> configure_tracer("my-service", "1.0.0", "console")
        >>> # Configure with file output
        >>> from pathlib import Path
        >>> kws = make_otel_console_exporter_file_dst_kws(Path("./traces"))
        >>> configure_tracer("my-service", "1.0.0", "console", kws)
    """
    if not TRACING_AVAILABLE:
        if exporter:
            logger.warning(
                "Tracing exporter %r requested but opentelemetry-sdk is not installed; "
                "running without tracing. Install wt-task[gcp] or wt-task-gcp "
                "(a compiled workflow: recompile with `wt-compiler compile --variant=gcp`).",
                exporter,
            )
            return
        warnings.warn(
            "OpenTelemetry dependencies not installed. Tracing is disabled. "
            "Install with: pip install wt-task[gcp]",
            stacklevel=2,
        )
        return
    if exporter == "gcp" and not HAS_GCP_EXPORTER:
        logger.warning(
            "Tracing exporter 'gcp' requested but opentelemetry-exporter-gcp-trace is not "
            "installed; running without tracing. Depend on wt-task-gcp, e.g. recompile "
            "with `wt-compiler compile --variant=gcp`."
        )
        return

    resource = Resource.create(
        {
            "service.name": name,
            "service.version": version,
        }
    )
    tracer_provider = TracerProvider(resource=resource)
    if exporter:
        _exporter: SpanExporter
        _exporter_kws = exporter_kws or {}
        match exporter:
            case "console":
                _exporter = ConsoleSpanExporter(**_exporter_kws)  # type: ignore[arg-type]
            case "gcp":
                _exporter = CloudTraceSpanExporter(**_exporter_kws)  # type: ignore[no-untyped-call]
            case _:
                raise ValueError(f"Unknown exporter: {exporter}")

        tracer_provider.add_span_processor(
            # BatchSpanProcessor buffers spans and sends them in batches in a
            # background thread. The default parameters are sensible, but can be
            # tweaked to optimize your performance
            BatchSpanProcessor(_exporter)
        )
    trace.set_tracer_provider(tracer_provider)


class TraceContextHeaders(dict[str, str]):
    """Type for trace context headers.

    Contains traceparent and optionally tracestate headers for distributed tracing.
    """

    traceparent: str
    tracestate: str | None


def build_context_headers() -> TraceContextHeaders:
    """Build trace context headers from current context.

    Returns:
        Dictionary with traceparent and tracestate headers

    Raises:
        ImportError: If tracing dependencies are not installed
    """
    if not TRACING_AVAILABLE:
        raise ImportError(
            "OpenTelemetry dependencies not installed. Install with: pip install wt-task[gcp]"
        )

    headers: TraceContextHeaders = TraceContextHeaders()
    _W3C_PROPAGATOR.inject(headers)
    return headers


def attach_context(traceparent: str, tracestate: str | None = None) -> None:
    """Attach tracing context from given traceparent and tracestate headers.

    This allows continuing a trace started in another process or service.

    Args:
        traceparent: W3C traceparent header value
        tracestate: Optional W3C tracestate header value

    Warns:
        UserWarning: If tracing dependencies are not installed (context attachment is skipped)

    Examples:
        >>> # In a distributed system, receive headers and attach context
        >>> attach_context(
        ...     "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
        ... )
    """
    if not TRACING_AVAILABLE:
        warnings.warn(
            "OpenTelemetry dependencies not installed. Cannot attach trace context. "
            "Install with: pip install wt-task[gcp]",
            stacklevel=2,
        )
        return

    carrier: dict[str, str] = {"traceparent": traceparent}
    if tracestate:
        carrier["tracestate"] = tracestate
    ctx = propagate.extract(carrier=carrier)
    context.attach(ctx)


if TRACING_AVAILABLE:
    # Child env carries W3C only; a hyphenated x-cloud-trace-context can't be an env var name.
    _W3C_PROPAGATOR = TraceContextTextMapPropagator()
    # W3C last so `traceparent` wins when both headers are present.
    set_global_textmap(
        CompositePropagator([CloudTraceFormatPropagator(), _W3C_PROPAGATOR])
        if HAS_GCP_PROPAGATOR
        else _W3C_PROPAGATOR
    )
