# wt-runner

`wt-runner` provides an HTTP API for executing compiled workflows using
wt-invokers. It supports multiple invoker backends and integrates with
OpenTelemetry for distributed tracing.

**Modules:** `app` · `tracing`

---

## HTTP API

### Common Query Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `matchspec` | `str` | *(required)* | Rattler matchspec identifying the workflow package |
| `invoker_type` | `str` | `"BlockingLocalSubprocessInvoker"` | Invoker backend to use |

### Invoker Registry

| `invoker_type` string | Invoker class |
|----------------------|---------------|
| `"BlockingLocalSubprocessInvoker"` | `LocalSubprocessInvoker` |
| `"AsyncLocalSubprocessInvoker"` | `LocalSubprocessInvoker` |
| `"CloudBatchInvoker"` | `CloudBatchInvoker` |

### Endpoints

#### `GET /`

Health check. Returns `200 OK`.

#### `POST /`

Run a workflow with configuration and parameters.

**Query parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `workflow_run_id` | `str` | `""` | Unique identifier for this run |
| `timeout` | `float \| None` | `None` | Maximum execution time in seconds |
| `docker_image_uri` | `str \| None` | `None` | Container image URI (Cloud Batch only) |

**Headers:**

| Header | Type | Default | Description |
|--------|------|---------|-------------|
| `traceparent` | `str \| None` | `None` | W3C trace context parent |
| `tracestate` | `str \| None` | `None` | W3C trace context state |

**JSON body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `params` | `dict[str, Any]` | yes | Task parameters keyed by task instance ID |
| `execution_mode` | `"async" \| "sequential"` | yes | Execution mode |
| `mock_io` | `bool` | yes | Use mock I/O for testing |
| `results_url` | `str` | yes | URL for results output (resolved via dependency) |
| `data_connections_env_vars` | `dict[str, SecretStr] \| None` | no | Environment variables for data connections |
| `lithops_config` | `LithopsConfig \| None` | no | Lithops configuration for serverless execution |

**Response:**

```json
{
  "result": { ... },
  "error": null,
  "trace": null
}
```

On failure, `error` contains the exception message and `trace` contains the
full traceback.

#### `POST /run-from-pubsub`

Process `RunWorkflow` messages from Google Cloud Pub/Sub. Used for
event-driven workflow execution in GCP deployments.

#### `GET /rjsf`

Retrieve the React JSON Schema Form configuration for a workflow. Used by
web UIs to render parameter forms.

#### `GET /data-connection-property-names`

Get data connection property names from workflow metadata.

#### `POST /formdata-to-params`

Convert hierarchical form data to flat workflow parameters.

On schema-validation failure, returns ``422`` with a
[`ValidationErrorResponse`](#validation-error-shape) body.

#### `POST /params-to-formdata`

Convert flat workflow parameters to hierarchical form data.

On schema-validation failure, returns ``422`` with a
[`ValidationErrorResponse`](#validation-error-shape) body.

#### Validation error shape

Both conversion endpoints surface ``jsonschema``-native error entries
directly (no FastAPI/pydantic-shape translation):

```python
class ValidationErrorItem(BaseModel):
    message: str
    path: list[str | int]
    schema_path: list[str | int]
    validator: str
    input: Any  # the failing instance value


class ValidationErrorResponse(BaseModel):
    detail: list[ValidationErrorItem]
```

Both models are exported from `wt_contracts`.

### Response Model

```python
class ResponseModel(BaseModel):
    result: dict[str, Any] | None = None
    error: str | None = None
    trace: str | None = None
```

### Middleware

- **CORS:** Allows all origins and credentials; methods restricted to POST.
- **GZip:** Compresses responses larger than 1000 bytes.

---

## Tracing

OpenTelemetry tracing for distributed observability across the workflow
execution chain.

### Environment Variables

| Variable | Values | Default | Description |
|----------|--------|---------|-------------|
| `ECOSCOPE_WORKFLOWS_OTEL_EXPORTER` | `"console"`, `"gcp"`, or unset | unset (disabled) | Exporter type |
| `ECOSCOPE_WORKFLOWS_OTEL_CONSOLE_EXPORTER_DST` | `"stdout"`, `"file"` | `"file"` | Console exporter destination |
| `ECOSCOPE_WORKFLOWS_OTEL_CONSOLE_EXPORTER_FILE_DST_TARGET_DIR` | directory path | — | Directory for trace files (required when using file destination) |

### Functions

| Function | Description |
|----------|-------------|
| `configure_tracer()` | Configure the global OpenTelemetry tracer provider |
| `attach_context()` | Attach trace context from W3C headers |
| `build_context_headers()` | Extract current trace context as W3C headers |
| `otel_span_formatter()` | Format a span as single-line JSON |

### Trace Propagation

Traces propagate through the execution chain using W3C trace context headers:

```
HTTP request → wt-runner → workflow subprocess → wt-task
```

When `opentelemetry-propagator-gcp` is installed (it ships with `wt-runner-gcp`
and `wt-task-gcp`), the global propagator also extracts Google's
`X-Cloud-Trace-Context`; if both it and `traceparent` are present,
`traceparent` wins. Context handed to the workflow subprocess is always W3C,
since a hyphenated header name can't be an env var.

### Span attributes

The `run-endpoint` and `run-from-pubsub-endpoint` spans, and the workflow's
`{release}.cli` span, record which data connections the run uses, read from
the `ECOSCOPE_WORKFLOWS__CONNECTIONS__*` env vars. Credential values are never
read; only the warehouse flags' values are. The runner spans see only the
request's connection env vars, while the `.cli` span also sees the process
env, so a runner-level `USE_EARTHRANGER_WAREHOUSE_API` shows up only on `.cli`,
and only for invokers that run the CLI with this process's env (local and
sandbox). Cloud Run Jobs forward only the request's env, and Cloud Batch the
request's env plus `WT_*` vars.

| Attribute | Example | Description |
|-----------|---------|-------------|
| `data_source.providers` | `earthranger:MEP-DEV,earthengine:poc` | `type:name` of each connection |
| `data_source.earthranger_providers` | `MEP-DEV:warehouse` | Whether each EarthRanger connection reads from the warehouse or the API, from its `USE_WAREHOUSE` flag or the global `USE_EARTHRANGER_WAREHOUSE_API`; connections with neither are left out |

### Span flushing in the workflow process

The generated workflow CLI flushes its tracer provider when the run ends,
including when it fails or receives SIGTERM, with a 5-second flush timeout.
Without this, spans still buffered by the batch processor, and the run's
still-open root span (`{release}.cli`), are lost whenever the process is
stopped. On timeout, the local invokers and `SandboxInvoker` send SIGTERM
before SIGKILL with a 10-second grace window
(`WT_INVOKERS__SUBPROCESS__TERMINATE_GRACE_SECONDS`), which leaves room for
the flush. A SIGKILL can't be caught, so a run killed outright still loses its
unflushed spans.

---

## Logging

On startup the runner sends INFO and above to stdout. On Cloud Run (`K_SERVICE`
set) with `wt-runner-gcp` installed, it sends them to Cloud Logging instead, as
structured entries joined to the active span's trace.

---

## Testing Utilities

| Name | Description |
|------|-------------|
| `Case` | Pydantic model describing a test case (parameters + expected output) |
| `CaseRunner` | Dataclass that executes a `Case` via FastAPI test client or CLI |
