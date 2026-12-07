"""FastAPI application for workflow execution."""

import base64
import binascii
import json
import logging
import os
import sys
import traceback
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from io import StringIO
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import ruamel.yaml
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from opentelemetry import trace as otel_trace
from pydantic import BaseModel, Field, SecretStr
from rattler import MatchSpec
from wt_contracts import ValidationError, ValidationErrorResponse
from wt_invokers import (
    AbstractInvoker,
    CloudBatchInvoker,
    CloudRunJobsSandboxInvoker,
    LocalSubprocessInvoker,
    SandboxInvoker,
)

from wt_runner.tracing import (
    TraceContextHeaders,
    attach_context,
    build_context_headers,
    configure_tracer,
    make_otel_console_exporter_file_dst_kws,
)

# Optional imports for ecoscope integration
try:
    from ecoscope_eda_core.messages.commands import (  # type: ignore[import-untyped,import-not-found,unused-ignore]
        InvokerType as EcoscopeInvokerType,
    )
    from ecoscope_eda_core.messages.commands import (
        RunWorkflow,
        RunWorkflowParams,
    )
    from ecoscope_eda_core.workflows import (  # type: ignore[import-untyped,import-not-found,unused-ignore]
        get_results_json as ecoscope_get_results_json,
    )

    HAS_ECOSCOPE = True
    InvokerType = EcoscopeInvokerType
except ImportError:
    HAS_ECOSCOPE = False
    # Define InvokerType locally when ecoscope_eda_core is not available
    InvokerType = Literal[
        "BlockingLocalSubprocessInvoker",
        "AsyncLocalSubprocessInvoker",
        "CloudBatchInvoker",
    ]
    RunWorkflow = None
    RunWorkflowParams = None
    ecoscope_get_results_json = None

try:
    from wt_runner_gcp.logging_setup import (  # type: ignore[import-not-found,unused-ignore]
        configure_logging as configure_gcp_logging,
    )
except ImportError:
    configure_gcp_logging = None

import obstore
from obstore.exceptions import AlreadyExistsError

# Invoker registry mapping invoker names to classes
INVOKERS: dict[str, type[AbstractInvoker]] = {
    "BlockingLocalSubprocessInvoker": LocalSubprocessInvoker,
    "AsyncLocalSubprocessInvoker": LocalSubprocessInvoker,
    "CloudBatchInvoker": CloudBatchInvoker,
    "SandboxInvoker": SandboxInvoker,
    "CloudRunJobsSandboxInvoker": CloudRunJobsSandboxInvoker,
}

TITLE = "wt-runner"
TIMEOUT_EXPIRED_ERROR_MSG = (
    "The workflow timed out. Consider reducing the amount of data being processed."
)
PUBSUB_ACK_MAX_TIMEOUT = 570  # seconds
RUN_LOCK_FILENAME = "lock.json"


async def get_results_json(results_url: str) -> dict[str, Any]:
    """Get workflow results from results URL.

    Args:
        results_url: URL or path to results

    Returns:
        Results dictionary

    Raises:
        RuntimeError: If results cannot be retrieved
    """
    if HAS_ECOSCOPE and ecoscope_get_results_json is not None:
        result: dict[str, Any] = await ecoscope_get_results_json(results_url)
        return result

    # Fallback: use obstore directly
    store = obstore.store.from_url(results_url)
    get_result = await store.get_async("result.json")
    result_bytes = bytes(await get_result.bytes_async())
    result_json: dict[str, Any] = json.loads(result_bytes)
    return result_json


def get_otel_exporter() -> Literal["console", "gcp"] | None:
    """Get OpenTelemetry exporter type from environment.

    Returns:
        Exporter type or None
    """
    value = os.environ.get("ECOSCOPE_WORKFLOWS_OTEL_EXPORTER")
    if value == "console":
        return "console"
    if value == "gcp":
        return "gcp"
    return None


def get_otel_console_exporter_dst() -> Literal["stdout", "file"]:
    """Get console exporter destination from environment.

    Returns:
        Destination type (stdout or file)
    """
    value = os.environ.get("ECOSCOPE_WORKFLOWS_OTEL_CONSOLE_EXPORTER_DST", "file")
    if value == "stdout":
        return "stdout"
    return "file"


def get_otel_console_exporter_file_dst_target_dir() -> str | None:
    """Get console exporter file destination directory from environment.

    Returns:
        Target directory path or None
    """
    return os.environ.get("ECOSCOPE_WORKFLOWS_OTEL_CONSOLE_EXPORTER_FILE_DST_TARGET_DIR")


CONNECTIONS_ENV_PREFIX = "ECOSCOPE_WORKFLOWS__CONNECTIONS__"
_EARTHRANGER_CONNECTION_PREFIX = f"{CONNECTIONS_ENV_PREFIX}EARTHRANGER__"


def data_source_providers(keys: Iterable[str]) -> str:
    """Name the data connections a run uses, from its env var keys only.

    Args:
        keys: Env var names; values are never read, since they hold credentials.

    Returns:
        Comma-joined ``type:name`` pairs in first-seen order (type lowercased, as
        ecoscope-server records them), e.g. ``"earthranger:MEP-DEV,earthengine:poc"``.
    """
    pairs: dict[str, None] = {}
    for key in keys:
        if not key.startswith(CONNECTIONS_ENV_PREFIX):
            continue
        parts = key.removeprefix(CONNECTIONS_ENV_PREFIX).split("__")
        if len(parts) >= 3:
            pairs[f"{parts[0].lower()}:{parts[1]}"] = None
    return ",".join(pairs)


def earthranger_providers(env: Mapping[str, str]) -> str:
    """Say whether each EarthRanger connection reads from the warehouse or the API.

    Reads only the ``…__EARTHRANGER__<name>__USE_WAREHOUSE`` flags, falling back to
    the global ``USE_EARTHRANGER_WAREHOUSE_API``; a connection with neither is left out.

    Args:
        env: The run's env vars.

    Returns:
        Comma-joined ``<name>:warehouse`` / ``<name>:api`` in first-seen order.
    """
    global_flag = env.get("USE_EARTHRANGER_WAREHOUSE_API")
    names: dict[str, None] = {}
    for key in env:
        parts = key.removeprefix(_EARTHRANGER_CONNECTION_PREFIX).split("__")
        if key.startswith(_EARTHRANGER_CONNECTION_PREFIX) and len(parts) >= 2:
            names[parts[0]] = None
    providers = []
    for name in names:
        flag = env.get(f"{_EARTHRANGER_CONNECTION_PREFIX}{name}__USE_WAREHOUSE", global_flag)
        if flag is not None:
            providers.append(f"{name}:{'warehouse' if flag.lower() == 'true' else 'api'}")
    return ",".join(providers)


@dataclass
class SpanAttributes:
    """Attributes for tracing spans."""

    workflow_run_id: str
    invoker_type: str
    data_source_providers: str = ""
    earthranger_providers: str = ""

    def as_attributes(self) -> dict[str, str]:
        """Return the OTel span attributes.

        Returns:
            Attribute name to value
        """
        return {
            "workflow_run_id": self.workflow_run_id,
            "invoker_type": self.invoker_type,
            "data_source.providers": self.data_source_providers,
            "data_source.earthranger_providers": self.earthranger_providers,
        }


def configure_logging() -> None:
    """Send INFO and above to Cloud Logging on Cloud Run, otherwise to stdout."""
    if configure_gcp_logging is not None and configure_gcp_logging():
        return
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """FastAPI lifespan context manager for startup/shutdown.

    Configures logging and the OpenTelemetry tracer on startup.

    Args:
        app: FastAPI application instance
    """
    # on app startup
    configure_logging()
    otel_exporter_kws: dict[str, Any] = {}
    otel_exporter = get_otel_exporter()
    if otel_exporter == "console" and get_otel_console_exporter_dst() == "file":
        if not (file_dst_target_dir := get_otel_console_exporter_file_dst_target_dir()):
            raise RuntimeError(
                "If OTEL_EXPORTER is 'console' with the destination as 'file', "
                "then OTEL_CONSOLE_EXPORTER_FILE_DST_TARGET_DIR must be set via the "
                "env var 'ECOSCOPE_WORKFLOWS_OTEL_CONSOLE_EXPORTER_FILE_DST_TARGET_DIR'."
            )
        otel_exporter_kws |= make_otel_console_exporter_file_dst_kws(Path(file_dst_target_dir))
    configure_tracer(
        name=app.title,
        version=app.version,
        exporter=otel_exporter,
        exporter_kws=otel_exporter_kws,
    )
    yield
    # on app shutdown


try:
    _version = version(TITLE)
except PackageNotFoundError:
    _version = "unknown"

app = FastAPI(title=TITLE, version=_version, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["POST"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)


class Lithops(BaseModel):
    """Lithops configuration."""

    backend: Literal["localhost", "gcp_cloudrun"] = "localhost"
    storage: Literal["localhost", "gcp_storage"] = "localhost"
    log_level: str = "DEBUG"
    data_limit: int = 256


class GCP(BaseModel):
    """Google Cloud Platform configuration."""

    region: str = "us-central1"
    credentials_path: str = "placeholder"  # os.environ["GOOGLE_APPLICATION_CREDENTIALS"]


class GCPCloudRun(BaseModel):
    """Google Cloud Run configuration."""

    runtime: str = "placeholder"  # os.environ["LITHOPS_GCP_CLOUDRUN_RUNTIME"]
    runtime_cpu: int = 2
    runtime_memory: int = 1000


class LithopsConfig(BaseModel):
    """Complete Lithops configuration."""

    lithops: Lithops = Field(default_factory=Lithops)
    gcp: GCP | None = None
    gcp_cloudrun: GCPCloudRun | None = None


class ResponseModel(BaseModel):
    """Standard response model for workflow execution."""

    result: dict[str, Any] | None = None
    error: str | None = None
    trace: str | None = None


@app.get("/", status_code=200)
def health_check() -> dict[str, str]:
    """Health check endpoint.

    Returns:
        Status dictionary
    """
    return {"status": "ok"}


def resolve_matchspec(
    matchspec: str | None = Query(None, description="Matchspec for the workflow."),
) -> MatchSpec:
    """Get the matchspec for the workflow.

    Args:
        matchspec: Rattler matchspec string

    Returns:
        Parsed MatchSpec object

    Raises:
        ValueError: If matchspec is not provided
    """
    matchspec_override = os.environ.get("ECOSCOPE_WORKFLOWS_MATCHSPEC_OVERRIDE")
    matchspec_str = matchspec_override or matchspec
    if not matchspec_str:
        raise ValueError("Query param `matchspec` is required.")
    return MatchSpec(matchspec_str)


async def resolve_invoker(
    invoker_type: str = Query("BlockingLocalSubprocessInvoker"),
    matchspec: MatchSpec = Depends(resolve_matchspec),
) -> AbstractInvoker:
    """Resolves the invoker name to the corresponding invoker class.

    Args:
        invoker_type: Type of invoker to use
        matchspec: Workflow matchspec

    Returns:
        Configured and installed invoker instance

    Raises:
        ValueError: If unknown invoker type specified
    """
    if invoker_type not in INVOKERS:
        raise ValueError(f"Unknown invoker name: {invoker_type}")

    invoker = INVOKERS[invoker_type](matchspec=matchspec)
    is_installed = await invoker.is_installed()
    if not is_installed:
        await invoker.install()

    return invoker


def resolve_results_url(
    results_url: str = Query(..., description="Results URL for the workflow."),
) -> str:
    """Get the results URL for the workflow.

    Args:
        results_url: URL or local path for results

    Returns:
        Normalized results URL

    Raises:
        ValueError: If URL is invalid
    """
    if not urlparse(results_url).scheme:
        p = Path(results_url)
        if not p.is_absolute():
            raise ValueError("Results URL must be an absolute local path or a URL with scheme.")
        return p.as_uri()
    return results_url


@app.post("/", status_code=200, response_model=ResponseModel)
async def run(
    # service response
    response: Response,
    # user (http) inputs
    params: dict[str, Any],
    execution_mode: Literal["async", "sequential"],
    mock_io: bool,
    results_url: str = Depends(resolve_results_url),
    data_connections_env_vars: dict[str, SecretStr] | None = None,
    lithops_config: LithopsConfig | None = None,
    invoker: AbstractInvoker = Depends(resolve_invoker),
    workflow_run_id: str = Query("", description="Unique ID for the workflow run."),
    timeout: float | None = Query(  # noqa: ASYNC109  # FastAPI request param, not asyncio.timeout
        None,
        description="Timeout for the workflow in seconds. Defaults to null; i.e., no timeout.",
    ),
    docker_image_uri: str | None = Query(None, description="Docker image URI for the workflow."),
    traceparent: str | None = Header(
        None,
        description="Traceparent header; Cf. https://www.w3.org/TR/trace-context/.",
    ),
    tracestate: str | None = Header(
        None, description="Tracestate header; Cf. https://www.w3.org/TR/trace-context/."
    ),
) -> dict[str, Any] | JSONResponse:
    """Run a workflow with the specified parameters.

    Args:
        response: FastAPI response object
        params: Workflow parameters
        execution_mode: Execution mode (async or sequential)
        mock_io: Whether to mock I/O operations
        results_url: URL for storing results
        data_connections_env_vars: Environment variables for data connections
        lithops_config: Lithops configuration for async execution
        invoker: Workflow invoker instance
        workflow_run_id: Unique run identifier
        timeout: Timeout in seconds
        docker_image_uri: Docker image URI
        traceparent: W3C traceparent header
        tracestate: W3C tracestate header

    Returns:
        Workflow execution result
    """
    tracer = otel_trace.get_tracer(__name__)
    if traceparent:
        attach_context(traceparent, tracestate)
    extra_env: dict[str, str] = {
        k: v.get_secret_value() for k, v in (data_connections_env_vars or {}).items()
    }
    span_attributes = SpanAttributes(
        workflow_run_id=workflow_run_id,
        invoker_type=type(invoker).__name__,
        data_source_providers=data_source_providers(extra_env),
        earthranger_providers=earthranger_providers(extra_env),
    )
    with tracer.start_as_current_span(
        "run-endpoint",
        attributes=span_attributes.as_attributes(),
    ):
        yaml = ruamel.yaml.YAML(typ="safe")
        trace_context = build_context_headers()
        for k, v in trace_context.items():
            extra_env[k.upper()] = str(v)
        config_text_stream = StringIO()
        yaml.dump(params, config_text_stream)
        lithops_kws = {}
        if execution_mode == "async":
            lithops_config = lithops_config or LithopsConfig()
            lithops_text_stream = StringIO()
            yaml.dump(lithops_config.model_dump(), lithops_text_stream)
            lithops_kws = {"lithops_config_text": lithops_text_stream.getvalue()}
        try:
            await invoker.run(
                workflow_run_id=workflow_run_id,
                config_text=config_text_stream.getvalue(),
                results_url=results_url,
                execution_mode=execution_mode,
                mock_io=mock_io,
                extra_env=extra_env,
                otel_exporter=get_otel_exporter(),
                otel_console_exporter_dst=get_otel_console_exporter_dst(),
                **lithops_kws,
                docker_image_uri=docker_image_uri,
                # Remote (non-waitable) invokers enforce it as the execution deadline.
                timeout=timeout,
            )
            if invoker.is_waitable:
                await invoker.wait(timeout=timeout, error_msg=TIMEOUT_EXPIRED_ERROR_MSG)
                result = await get_results_json(results_url)
            else:
                result = {"result": {}, "error": None, "trace": None}
                return JSONResponse(content=result, status_code=status.HTTP_202_ACCEPTED)
        except Exception as e:  # noqa: BLE001  # surface any error as JSON to the API caller
            trace = traceback.format_exc()
            result = {"error": str(e), "trace": trace}

        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected {result = }. Expected dict.")

        if result.get("result") is None and result.get("error") is not None:
            response.status_code = status.HTTP_500_INTERNAL_SERVER_ERROR

        return result


@app.post(
    "/run-from-pubsub",
    summary="Processes RunWorkflow messages from Pub/Sub",
    status_code=200,
)
async def run_from_pubsub(
    request: Request,
) -> dict[str, Any]:
    """Process RunWorkflow messages from Google Cloud Pub/Sub.

    Note: Requires ecoscope_eda_core to be installed.

    Args:
        request: FastAPI request object containing Pub/Sub message

    Returns:
        Status dictionary

    Raises:
        HTTPException: If ecoscope_eda_core is not available
    """
    if not HAS_ECOSCOPE:
        raise HTTPException(
            status_code=501,
            detail="Pub/Sub endpoint requires ecoscope_eda_core to be installed",
        )

    try:  # Extract the payload from the PubSub message
        command_payload = await extract_payload_from_pubsub_request(request)
        invoker_params, trace_context = prepare_invoker_parameters(command_payload)
    except (binascii.Error, json.JSONDecodeError, ValueError) as e:
        # handle invalid payload errors to avoid 500 errors,
        # since it doesn't make sense to let GCP retry those
        trace = traceback.format_exc()
        error_msg = f"Error extracting data from PubSub message: {type(e).__name__}: {e}"
        logging.exception(error_msg)  # noqa: LOG015  # routed through root logger by design
        return {
            "status": "error",
            "error": error_msg,
            "trace": trace,
        }  # Error details are returned for local debugging

    tracer = otel_trace.get_tracer(__name__)
    if trace_context and (traceparent := trace_context.get("traceparent")) is not None:
        attach_context(traceparent, tracestate=trace_context.get("tracestate"))
    span_attributes = SpanAttributes(
        workflow_run_id=invoker_params.get("workflow_run_id", ""),
        invoker_type=command_payload.invoker_type,
        data_source_providers=data_source_providers(invoker_params["extra_env"]),
        earthranger_providers=earthranger_providers(invoker_params["extra_env"]),
    )
    with tracer.start_as_current_span(
        "run-from-pubsub-endpoint",
        attributes=span_attributes.as_attributes(),
    ):
        if not await claim_run(invoker_params["results_url"]):
            logging.info(  # noqa: LOG015  # routed through root logger by design
                "Skipping redelivered run %s: it already has a claim or a result.",
                span_attributes.workflow_run_id,
            )
            return {"status": "skipped"}
        trace_context = build_context_headers()
        invoker_params["extra_env"] |= {k.upper(): v for k, v in trace_context.items()}
        invoker_params["otel_exporter"] = get_otel_exporter()
        invoker_params["otel_console_exporter_dst"] = get_otel_console_exporter_dst()
        try:  # Resolve the invoker
            match_spec_obj = resolve_matchspec(matchspec=command_payload.match_spec)
            invoker = await resolve_invoker(
                invoker_type=command_payload.invoker_type, matchspec=match_spec_obj
            )
        except ValueError as e:
            trace = traceback.format_exc()
            error = {"error": str(e), "trace": trace}
            await upload_error_to_gcs(
                error_details=error, results_url=invoker_params["results_url"]
            )
            return {"status": "error", **error}

        try:
            await invoker.run(**invoker_params)
            if invoker.is_waitable:
                timeout = command_payload.invoker_kwargs.get("timeout", PUBSUB_ACK_MAX_TIMEOUT)
                # Maximum timeout when running from PubSub is 10 minutes.
                # It's set to a little bit less to have time to cancel and handle the error
                timeout = min(timeout, PUBSUB_ACK_MAX_TIMEOUT)
                exit_code = await invoker.wait(timeout=timeout, error_msg=TIMEOUT_EXPIRED_ERROR_MSG)
                if exit_code != 0:
                    raise RuntimeError(f"Workflow invoker failed with exit code {exit_code}.")
        except Exception as e:  # noqa: BLE001  # surface any error to PubSub for retry/dead-letter handling
            trace = traceback.format_exc()
            error = {"error": f"{type(e).__name__}: {e}", "trace": trace}
            await upload_error_to_gcs(
                error_details=error, results_url=invoker_params["results_url"]
            )
            return {"status": "error", **error}

        return {"status": "processed"}


async def extract_payload_from_pubsub_request(
    request: Request,
) -> RunWorkflowParams:
    """Extract the payload from the PubSub request.

    Args:
        request: FastAPI request object

    Returns:
        Parsed workflow parameters

    Raises:
        json.JSONDecodeError: If JSON is invalid
        base64.binascii.Error: If base64 decoding fails
    """
    request_data = await request.json()
    message = request_data.get("message", {})
    payload = base64.b64decode(message.get("data", "{}").encode("utf-8"))
    json_payload = json.loads(payload)
    command = RunWorkflow.model_validate(json_payload)
    return command.payload


def prepare_invoker_parameters(
    command_payload: RunWorkflowParams,
) -> tuple[dict[str, Any], TraceContextHeaders]:
    """Prepare parameters for the invoker from the command payload.

    Args:
        command_payload: Workflow parameters from Pub/Sub message

    Returns:
        Tuple of (invoker_params, trace_context)
    """
    invoker_kwargs = command_payload.invoker_kwargs
    workflow_run_id = invoker_kwargs.pop("workflow_run_id", "")
    results_url = invoker_kwargs.pop("results_url", None)
    params = invoker_kwargs.pop("params", {})
    data_connections_env_vars = invoker_kwargs.pop("data_connections_env_vars", {})
    # at minimum, should contain `traceparent`, optionally `tracestate`
    trace_context = invoker_kwargs.pop("trace_context", None)
    execution_mode = invoker_kwargs.pop("execution_mode", "sequential")
    mock_io = invoker_kwargs.pop("mock_io", False)
    # Build extra params needed for the invoker
    yaml = ruamel.yaml.YAML(typ="safe")
    config_text_stream = StringIO()
    yaml.dump(params, config_text_stream)
    lithops_kws = {}
    if execution_mode == "async":
        lithops_config = LithopsConfig()
        lithops_text_stream = StringIO()
        yaml.dump(lithops_config.model_dump(), lithops_text_stream)
        lithops_kws = {"lithops_config_text": lithops_text_stream.getvalue()}
    return (
        {
            "workflow_run_id": workflow_run_id,
            "config_text": config_text_stream.getvalue(),
            "results_url": results_url,
            "execution_mode": execution_mode,
            "mock_io": mock_io,
            "extra_env": data_connections_env_vars,
        }
        | lithops_kws
        | invoker_kwargs,
        trace_context,
    )  # Extra kwargs are passed to the invoker


async def claim_run(results_url: str) -> bool:
    """Claim a run for this delivery, or return False if it was already claimed or finished.

    Pub/Sub push delivers at least once, so a run can arrive again after a deploy or a lost ack.
    A create-only put (GCS ``ifGenerationMatch=0``) lets exactly one delivery win without
    needing delete permission on the results bucket. A claim is never released, so a delivery
    whose attempt died is not retried; the server's run timeout covers that case.
    """
    store = obstore.store.from_url(results_url)
    try:
        await store.head_async("result.json")
    except FileNotFoundError:
        pass
    else:
        return False  # finished before claims existed, or the claim's attempt wrote it
    try:
        await store.put_async(RUN_LOCK_FILENAME, b"{}", mode="create")
    except AlreadyExistsError:
        return False
    return True


async def upload_error_to_gcs(error_details: dict[str, Any], results_url: str) -> None:
    """Upload error details to Google Cloud Storage.

    Create-only: an invoker that saw the workflow die writes a result naming the
    cause, and this endpoint's view of it ("exit code -9") must not replace it.

    Args:
        error_details: Error information dictionary
        results_url: URL for storing results
    """
    # Save error in result.json and upload to GCS
    result_store = obstore.store.from_url(results_url)
    result_bytes = json.dumps(error_details).encode("utf-8")
    try:
        await result_store.put_async("result.json", result_bytes, mode="create")
    except AlreadyExistsError:
        logging.info(  # noqa: LOG015  # routed through root logger by design
            "Keeping the existing result.json at %s over %s",
            results_url,
            error_details.get("error"),
        )


async def _get_metadata_attribute(
    attr: str,
    invoker: AbstractInvoker,
) -> dict[str, Any]:
    """Get a metadata attribute for the workflow.

    Args:
        attr: Attribute name to retrieve
        invoker: Invoker instance

    Returns:
        Metadata as dictionary

    Raises:
        RuntimeError: If attribute retrieval or parsing fails
    """
    out = await invoker.check_output(f"get {attr}".split())
    if not out:
        raise RuntimeError(f"Failed to get {attr}.")
    try:
        as_json: dict[str, Any] = json.loads(out)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse rjsf from str: {out}") from e
    return as_json


@app.get("/rjsf", status_code=200)
async def rjsf(invoker: AbstractInvoker = Depends(resolve_invoker)) -> dict[str, Any]:
    """Get the React JSON Schema Form schema for the workflow.

    Args:
        invoker: Invoker instance

    Returns:
        RJSF schema dictionary
    """
    return await _get_metadata_attribute("rjsf", invoker)


@app.get("/params", status_code=200)
async def params(invoker: AbstractInvoker = Depends(resolve_invoker)) -> dict[str, Any]:
    """Get the params json for the workflow.

    Args:
        invoker: Invoker instance

    Returns:
        Workflow's params.json
    """
    return await _get_metadata_attribute("params", invoker)


@app.get("/data-connection-property-names", status_code=200)
async def data_connection_property_names(
    invoker: AbstractInvoker = Depends(resolve_invoker),
) -> dict[str, Any]:
    """Get the data connection property names for the workflow.

    Args:
        invoker: Invoker instance

    Returns:
        Data connection property names
    """
    return await _get_metadata_attribute("data-connection-property-names", invoker)


async def _convert(
    from_: str,
    to: str,
    json_: str,
    invoker: AbstractInvoker,
) -> dict[str, Any]:
    """Convert between params and formdata via the compiled CLI.

    The CLI emits a single-key envelope: either ``{"result": ...}`` on success
    or ``{"validation_errors": [...]}`` on schema-validation failure. Exit
    code is ``0`` for both — the discriminator is the envelope key.

    Args:
        from_: Source format
        to: Target format
        json_: JSON string to convert
        invoker: Invoker instance

    Returns:
        Converted data dictionary (the ``result`` payload).

    Raises:
        RuntimeError: If conversion or parsing fails.
        ValidationError: If the CLI returned ``validation_errors``.
    """
    cmd = f"convert --from {from_} --to {to}"
    out = await invoker.check_output(cmd.split(), stdin=json_)
    if not out:
        raise RuntimeError(f"Failed to convert {from_} to {to} for '{json_}'.")
    try:
        envelope: dict[str, Any] = json.loads(out)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse convert envelope from str: {out}") from e
    if "validation_errors" in envelope:
        raise ValidationError(errors=envelope["validation_errors"])
    if "result" in envelope:
        result: dict[str, Any] = envelope["result"]
        return result
    raise RuntimeError(f"Unexpected convert envelope (missing result/validation_errors): {out}")


@app.post(
    "/formdata-to-params",
    status_code=200,
    responses={422: {"model": ValidationErrorResponse}},
)
async def validate_formdata(
    formdata: dict[str, Any], invoker: AbstractInvoker = Depends(resolve_invoker)
) -> dict[str, Any]:
    """Convert and validate form data to workflow parameters.

    Args:
        formdata: Form data dictionary
        invoker: Invoker instance

    Returns:
        Validated parameters dictionary

    Raises:
        HTTPException: 422 with a :class:`ValidationErrorResponse` body if the
            compiled CLI rejects ``formdata`` against the rjsf schema.
    """
    try:
        return await _convert(
            from_="formdata",
            to="params",
            json_=json.dumps(formdata),
            invoker=invoker,
        )
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors) from e


@app.post(
    "/params-to-formdata",
    status_code=200,
    responses={422: {"model": ValidationErrorResponse}},
)
async def generate_nested_params(
    params: dict[str, Any], invoker: AbstractInvoker = Depends(resolve_invoker)
) -> dict[str, Any]:
    """Convert workflow parameters to form data format.

    Args:
        params: Parameters dictionary
        invoker: Invoker instance

    Returns:
        Form data dictionary

    Raises:
        HTTPException: 422 with a :class:`ValidationErrorResponse` body if the
            compiled CLI rejects ``params`` against the params schema.
    """
    try:
        return await _convert(
            from_="params",
            to="formdata",
            json_=json.dumps(params),
            invoker=invoker,
        )
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors) from e
