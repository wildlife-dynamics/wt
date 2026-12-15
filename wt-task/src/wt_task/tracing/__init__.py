"""OpenTelemetry tracing utilities for wt-task.

This package provides tracing configuration and decorators for instrumenting
task execution with OpenTelemetry. Tracing is optional and requires the
`gcp` extra: `pip install wt-task[gcp]`
"""

from ._config import (
    OTelConsoleExporterDst,
    OtelExporterChoice,
    attach_context,
    configure_tracer,
    make_otel_console_exporter_file_dst_kws,
)
from ._decorator import aggregate_item_spans, with_tracing

__all__ = [
    "OTelConsoleExporterDst",
    "OtelExporterChoice",
    "aggregate_item_spans",
    "attach_context",
    "configure_tracer",
    "make_otel_console_exporter_file_dst_kws",
    "with_tracing",
]
