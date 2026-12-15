"""Tests for the runner's Cloud Logging setup."""

import io
import json
import logging
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from google.cloud.logging.handlers import StructuredLogHandler
from opentelemetry.sdk.trace import TracerProvider

from wt_runner_gcp.logging_setup import configure_logging


def test_configure_logging_off_cloud_run_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("K_SERVICE", raising=False)
    with patch("google.cloud.logging.Client") as client:
        assert configure_logging() is False
    client.assert_not_called()


def test_configure_logging_on_cloud_run_uses_structured_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("K_SERVICE", "wt-runner")
    with patch("google.cloud.logging.Client") as client:
        assert configure_logging() is True
    client.return_value.setup_logging.assert_called_once_with(log_level=logging.INFO)


@pytest.fixture
def stream_logger() -> Iterator[tuple[logging.Logger, io.StringIO]]:
    stream = io.StringIO()
    logger = logging.getLogger("wt_runner_gcp.test_structured")
    handler = StructuredLogHandler(project_id="p", stream=stream)
    logger.addHandler(handler)
    try:
        yield logger, stream
    finally:
        logger.removeHandler(handler)


def test_structured_log_carries_active_span_trace(
    stream_logger: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = stream_logger
    with TracerProvider().get_tracer("t").start_as_current_span("s") as span:
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("bad payload")
        trace_id = span.get_span_context().trace_id
    record = json.loads(stream.getvalue().splitlines()[-1])
    assert record["severity"] == "ERROR"
    assert (
        record["logging.googleapis.com/trace"] == f"projects/p/traces/{trace_id:032x}"
    )
    assert "ValueError: boom" in record["message"]
