"""Tests for FastAPI application endpoints."""

import base64
import importlib
import json
import logging
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from obstore.exceptions import AlreadyExistsError
from rattler import MatchSpec
from wt_contracts import ValidationError, ValidationErrorResponse

from wt_runner.app import (
    _convert,
    _get_metadata_attribute,
    app,
    data_source_providers,
    earthranger_providers,
    extract_payload_from_pubsub_request,
    prepare_invoker_parameters,
    resolve_invoker,
    resolve_matchspec,
    resolve_results_url,
    upload_error_to_gcs,
)

# `wt_runner.app` is shadowed by the FastAPI instance re-exported from the package.
app_module = importlib.import_module("wt_runner.app")


@pytest.fixture
def client() -> TestClient:
    """Create test client for FastAPI app.

    Returns:
        TestClient instance
    """
    return TestClient(app)


def test_health_check(client: TestClient):
    """Test health check endpoint returns ok status."""
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_resolve_matchspec_with_query_param():
    """Test matchspec resolution with query parameter."""
    matchspec = resolve_matchspec(matchspec="numpy>=1.20")
    assert isinstance(matchspec, MatchSpec)
    assert str(matchspec) == "numpy >=1.20"


def test_resolve_matchspec_without_param_raises():
    """Test matchspec resolution raises without parameter."""
    with pytest.raises(ValueError, match="Query param `matchspec` is required"):
        resolve_matchspec(matchspec=None)


def test_resolve_results_url_with_scheme():
    """Test results URL resolution with scheme."""
    url = "gs://bucket/results"
    result = resolve_results_url(results_url=url)
    assert result == url


def test_resolve_results_url_with_absolute_path(tmp_path):
    """Test results URL resolution with absolute local path."""
    path = tmp_path / "results"
    path.mkdir()
    result = resolve_results_url(results_url=str(path))
    assert result.startswith("file://")


def test_resolve_results_url_with_relative_path_raises():
    """Test results URL resolution raises with relative path."""
    with pytest.raises(
        ValueError, match="Results URL must be an absolute local path or a URL with scheme"
    ):
        resolve_results_url(results_url="relative/path")


def test_prepare_invoker_parameters():
    """Test invoker parameter preparation from command payload."""
    pytest.importorskip("ecoscope_eda_core", reason="ecoscope_eda_core not installed")
    # optional-dep presence test
    from ecoscope_eda_core.messages.commands import RunWorkflowParams  # noqa: PLC0415

    payload = RunWorkflowParams(
        match_spec="test-workflow>=1.0",
        command="run",
        invoker_type="BlockingLocalSubprocessInvoker",
        invoker_kwargs={
            "workflow_run_id": "test-123",
            "results_url": "gs://bucket/results",
            "params": {"key": "value"},
            "data_connections_env_vars": {"SECRET": "value"},
            "trace_context": {"traceparent": "00-123-456-01"},
            "execution_mode": "sequential",
            "mock_io": True,
        },
    )

    invoker_params, trace_context = prepare_invoker_parameters(payload)

    assert invoker_params["workflow_run_id"] == "test-123"
    assert invoker_params["results_url"] == "gs://bucket/results"
    assert invoker_params["execution_mode"] == "sequential"
    assert invoker_params["mock_io"] is True
    assert "config_text" in invoker_params
    assert invoker_params["extra_env"] == {"SECRET": "value"}
    assert trace_context == {"traceparent": "00-123-456-01"}


def test_prepare_invoker_parameters_with_async_mode():
    """Test invoker parameter preparation with async execution mode."""
    pytest.importorskip("ecoscope_eda_core", reason="ecoscope_eda_core not installed")
    # optional-dep presence test
    from ecoscope_eda_core.messages.commands import RunWorkflowParams  # noqa: PLC0415

    payload = RunWorkflowParams(
        match_spec="test-workflow>=1.0",
        command="run",
        invoker_type="BlockingLocalSubprocessInvoker",
        invoker_kwargs={
            "workflow_run_id": "test-123",
            "results_url": "gs://bucket/results",
            "params": {"key": "value"},
            "execution_mode": "async",
            "mock_io": False,
        },
    )

    invoker_params, _ = prepare_invoker_parameters(payload)

    assert invoker_params["execution_mode"] == "async"
    assert "lithops_config_text" in invoker_params


@pytest.mark.asyncio
async def test_extract_payload_from_pubsub_request():
    """Test payload extraction from Pub/Sub request."""
    pytest.importorskip("ecoscope_eda_core", reason="ecoscope_eda_core not installed")

    # Create mock request with Pub/Sub message format
    payload_data = {
        "match_spec": "test-workflow>=1.0",
        "command": "run",
        "invoker_type": "BlockingLocalSubprocessInvoker",
        "invoker_kwargs": {
            "workflow_run_id": "test-123",
            "results_url": "gs://bucket/results",
            "params": {},
        },
    }

    message = {
        "message": {
            "data": base64.b64encode(
                json.dumps({"type": "RunWorkflow", "payload": payload_data}).encode()
            ).decode()
        }
    }

    mock_request = MagicMock(spec=Request)
    mock_request.json = AsyncMock(return_value=message)

    result = await extract_payload_from_pubsub_request(mock_request)

    assert result.match_spec == "test-workflow>=1.0"
    assert result.invoker_type == "BlockingLocalSubprocessInvoker"


@pytest.mark.asyncio
async def test_upload_error_to_gcs():
    """Test error upload to GCS."""
    # Get the actual module from sys.modules to avoid namespace collision
    # between wt_runner.app (module) and wt_runner.app (FastAPI instance
    # imported in __init__.py)
    app_module = sys.modules["wt_runner.app"]

    error_details = {"error": "Test error", "trace": "Stack trace"}
    results_url = "gs://test-bucket/results"

    with patch.object(app_module, "obstore") as mock_obstore_module:
        mock_store = AsyncMock()
        mock_obstore_module.store.from_url.return_value = mock_store

        await upload_error_to_gcs(error_details, results_url)

        mock_obstore_module.store.from_url.assert_called_once_with(results_url)
        mock_store.put_async.assert_called_once()
        call_args = mock_store.put_async.call_args
        assert call_args[0][0] == "result.json"
        assert json.loads(call_args[0][1].decode()) == error_details
        # Create-only: never replace a result an invoker already wrote.
        assert call_args[1]["mode"] == "create"


@pytest.mark.asyncio
async def test_upload_error_to_gcs_keeps_an_existing_result():
    """A result already written by the invoker survives the endpoint's generic one."""
    app_module = sys.modules["wt_runner.app"]

    with patch.object(app_module, "obstore") as mock_obstore_module:
        mock_store = AsyncMock()
        mock_store.put_async.side_effect = AlreadyExistsError("exists")
        mock_obstore_module.store.from_url.return_value = mock_store

        await upload_error_to_gcs({"error": "generic"}, "gs://test-bucket/results")


@pytest.mark.asyncio
async def test_get_metadata_attribute_success():
    """Test successful metadata attribute retrieval."""
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value='{"schema": "data"}')

    result = await _get_metadata_attribute("rjsf", mock_invoker)

    assert result == {"schema": "data"}
    mock_invoker.check_output.assert_called_once_with(["get", "rjsf"])


@pytest.mark.asyncio
async def test_get_metadata_attribute_no_output():
    """Test metadata attribute retrieval with no output raises."""
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value=None)

    with pytest.raises(RuntimeError, match="Failed to get rjsf"):
        await _get_metadata_attribute("rjsf", mock_invoker)


@pytest.mark.asyncio
async def test_get_metadata_attribute_invalid_json():
    """Test metadata attribute retrieval with invalid JSON raises."""
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value="not json")

    with pytest.raises(RuntimeError, match="Failed to parse rjsf"):
        await _get_metadata_attribute("rjsf", mock_invoker)


@pytest.mark.asyncio
async def test_convert_success():
    """Test successful conversion: envelope ``{"result": ...}`` is unwrapped."""
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value='{"result": {"converted": "data"}}')

    result = await _convert("formdata", "params", '{"input": "data"}', mock_invoker)

    assert result == {"converted": "data"}
    mock_invoker.check_output.assert_called_once_with(
        ["convert", "--from", "formdata", "--to", "params"], stdin='{"input": "data"}'
    )


@pytest.mark.asyncio
async def test_convert_validation_error_envelope():
    """Test ``{"validation_errors": [...]}`` envelope raises ValidationError."""
    payload = {
        "validation_errors": [
            {"message": "boom", "path": ["x"], "schema_path": [], "validator": "type"}
        ]
    }
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value=json.dumps(payload))

    with pytest.raises(ValidationError) as exc_info:
        await _convert("formdata", "params", '{"input": "data"}', mock_invoker)
    assert exc_info.value.errors == payload["validation_errors"]


@pytest.mark.asyncio
async def test_convert_no_output():
    """Test conversion with no output raises."""
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value=None)

    with pytest.raises(RuntimeError, match="Failed to convert"):
        await _convert("formdata", "params", '{"input": "data"}', mock_invoker)


@pytest.mark.asyncio
async def test_convert_invalid_json():
    """Test conversion with invalid JSON output raises."""
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value="not json")

    with pytest.raises(RuntimeError, match="Failed to parse"):
        await _convert("formdata", "params", '{"input": "data"}', mock_invoker)


@pytest.mark.asyncio
async def test_convert_unexpected_envelope():
    """Test envelope missing both keys raises."""
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value='{"unknown": "key"}')

    with pytest.raises(RuntimeError, match="Unexpected convert envelope"):
        await _convert("formdata", "params", '{"input": "data"}', mock_invoker)


@pytest.mark.parametrize(
    ("endpoint", "attr"),
    [("/rjsf", "rjsf"), ("/params", "params")],
)
def test_metadata_endpoint_returns_invoker_output(client: TestClient, endpoint: str, attr: str):
    """GET /rjsf and /params return the parsed CLI output and call ``get <attr>``."""
    expected = {"some": "schema"}
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(return_value=json.dumps(expected))

    app.dependency_overrides[resolve_invoker] = lambda: mock_invoker
    try:
        response = client.get(endpoint)
    finally:
        app.dependency_overrides.pop(resolve_invoker, None)

    assert response.status_code == 200
    assert response.json() == expected
    mock_invoker.check_output.assert_called_once_with(["get", attr])


@pytest.mark.parametrize("endpoint", ["/formdata-to-params", "/params-to-formdata"])
def test_convert_endpoint_422_body_matches_validation_error_response(
    client: TestClient, endpoint: str
):
    """422 body from convert endpoints conforms to ``ValidationErrorResponse``."""
    error_item = {
        "message": "'old' is not of type 'integer'",
        "path": ["age"],
        "schema_path": ["properties", "age", "type"],
        "validator": "type",
        "input": "old",
    }
    mock_invoker = AsyncMock()
    mock_invoker.check_output = AsyncMock(
        return_value=json.dumps({"validation_errors": [error_item]})
    )

    app.dependency_overrides[resolve_invoker] = lambda: mock_invoker
    try:
        response = client.post(endpoint, json={"any": "payload"})
    finally:
        app.dependency_overrides.pop(resolve_invoker, None)

    assert response.status_code == 422
    parsed = ValidationErrorResponse(**response.json())
    assert len(parsed.detail) == 1
    assert parsed.detail[0].model_dump() == error_item


_CONN = "ECOSCOPE_WORKFLOWS__CONNECTIONS__"

# (env, data_source.providers, data_source.earthranger_providers); shared with the
# wt-compiler CLI template parity test, which keeps its own copy of these cases.
PROVIDER_CASES = [
    ({}, "", ""),
    (
        {
            f"{_CONN}EARTHRANGER__MEP-DEV__TOKEN": "t",
            f"{_CONN}EARTHRANGER__MEP-DEV__SERVER": "s",
            f"{_CONN}EARTHENGINE__poc__PRIVATE_KEY": "k",
        },
        "earthranger:MEP-DEV,earthengine:poc",
        "",
    ),
    (
        {
            "USE_EARTHRANGER_WAREHOUSE_API": "true",
            "TRACEPARENT": "00-x",
            f"{_CONN}EARTHRANGER__MEP-DEV__TOKEN": "t",
        },
        "earthranger:MEP-DEV",
        "MEP-DEV:warehouse",
    ),
    (
        {
            f"{_CONN}EARTHRANGER__MEP-DEV__TOKEN": "t",
            f"{_CONN}EARTHRANGER__MEP-DEV__USE_WAREHOUSE": "true",
        },
        "earthranger:MEP-DEV",
        "MEP-DEV:warehouse",
    ),
    (
        {
            f"{_CONN}EARTHRANGER__MEP-DEV__TOKEN": "t",
            f"{_CONN}EARTHRANGER__MEP-DEV__USE_WAREHOUSE": "false",
            "USE_EARTHRANGER_WAREHOUSE_API": "true",
        },
        "earthranger:MEP-DEV",
        "MEP-DEV:api",
    ),
    (
        {
            f"{_CONN}EARTHRANGER__MEP-DEV__TOKEN": "t",
            f"{_CONN}EARTHRANGER__MEP-DEV__USE_WAREHOUSE": "true",
            f"{_CONN}EARTHRANGER__OTHER__TOKEN": "t",
            f"{_CONN}EARTHRANGER__OTHER__USE_WAREHOUSE": "false",
            "USE_EARTHRANGER_WAREHOUSE_API": "false",
        },
        "earthranger:MEP-DEV,earthranger:OTHER",
        "MEP-DEV:warehouse,OTHER:api",
    ),
    (
        {
            f"{_CONN}EARTHRANGER__MEP-DEV__TOKEN": "t",
            f"{_CONN}EARTHRANGER__OTHER__TOKEN": "t",
            "USE_EARTHRANGER_WAREHOUSE_API": "false",
        },
        "earthranger:MEP-DEV,earthranger:OTHER",
        "MEP-DEV:api,OTHER:api",
    ),
]


@pytest.mark.parametrize(("env", "providers", "er_providers"), PROVIDER_CASES)
def test_data_source_providers_from_keys(env, providers, er_providers):
    assert data_source_providers(env) == providers
    assert earthranger_providers(env) == er_providers


class _RecordingInvoker:
    is_waitable = False

    def __init__(self):
        self.run_calls = []

    async def run(self, **kwargs):
        self.run_calls.append(kwargs)


def _post_run(client, invoker, query="", body_extra=None):
    app.dependency_overrides[resolve_invoker] = lambda: invoker
    try:
        return client.post(
            f"/?execution_mode=sequential&mock_io=false&results_url=gs://b/r{query}",
            json={"params": {}, **(body_extra or {})},
        )
    finally:
        app.dependency_overrides.pop(resolve_invoker, None)


def test_run_span_records_providers_not_secrets(client):
    invoker = _RecordingInvoker()
    with patch("wt_runner.app.otel_trace.get_tracer") as get_tracer:
        response = _post_run(
            client,
            invoker,
            body_extra={
                "data_connections_env_vars": {
                    f"{_CONN}EARTHRANGER__MEP-DEV__TOKEN": "s3cret",
                    f"{_CONN}EARTHRANGER__MEP-DEV__USE_WAREHOUSE": "true",
                }
            },
        )
    assert response.status_code == 202, response.text
    (call,) = [
        c
        for c in get_tracer.return_value.start_as_current_span.call_args_list
        if c.args[0] == "run-endpoint"
    ]
    attributes = call.kwargs["attributes"]
    assert attributes["data_source.providers"] == "earthranger:MEP-DEV"
    assert attributes["data_source.earthranger_providers"] == "MEP-DEV:warehouse"
    assert not any("s3cret" in str(v) for v in attributes.values())


def test_run_passes_timeout_to_invoker(client):
    invoker = _RecordingInvoker()
    response = _post_run(client, invoker, query="&timeout=300")
    assert response.status_code == 202, response.text
    assert invoker.run_calls[0]["timeout"] == 300


@pytest.fixture
def root_logger():
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        yield root
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_configure_logging_without_gcp_logs_info_to_stdout(root_logger, capsys, monkeypatch):
    monkeypatch.setattr(app_module, "configure_gcp_logging", None)
    # pytest adds its capture handlers in the call phase, which would make basicConfig a no-op.
    root_logger.handlers.clear()
    app_module.configure_logging()
    logging.info("Skipping redelivered run %s", "r1")  # noqa: LOG015  # the root logger is under test
    assert "Skipping redelivered run r1" in capsys.readouterr().out
    assert root_logger.level == logging.INFO


def test_lifespan_configures_logging(monkeypatch):
    configure_logging = MagicMock()
    monkeypatch.setattr(app_module, "configure_logging", configure_logging)
    with TestClient(app):
        pass
    configure_logging.assert_called_once()
