# wt-task

`wt-task` provides the `@task` decorator that wraps plain Python functions with
a chainable, composable execution API. Used in generated DAG code to execute
registered functions with validation, error handling, and tracing.

**Modules:** `decorator` · `base` · `sync_task` · `async_task` · `exceptions` ·
`skip` · `executors` · `testing` · `tracing` · `cache`

**Public API:**

```python
from wt_task import task, SyncTask, AsyncTask
```

---

## `@task` Decorator

```python
def task(
    func: Callable[P, R] | None = None,
    *,
    description: str | None = None,
    tags: list[str] | None = None,
) -> SyncTask[P, R, K, V] | Callable[[Callable[P, R]], SyncTask[P, R, K, V]]
```

Works as both a decorator and a wrapper function. Creates a `SyncTask` instance.

### Usage forms

```python
# Bare decorator
@task
def my_func(x: int) -> int:
    return x * 2

# With arguments
@task(description="...", tags=["io"])
def my_func(x: int) -> int:
    return x * 2

# Wrapper function (used in generated DAG code)
result = task(registered_func).partial(x=5).call()
```

### `SyncTask` fields

| Field | Type | Description |
|-------|------|-------------|
| `func` | `Callable` | The wrapped function |
| `tags` | `list[str]` | Categorization tags |
| `description` | `str \| None` | Task description |
| `task_instance_id` | `str \| None` | Unique identifier for this instance |
| `executor` | `Executor \| None` | Custom executor backend |

---

## Execution Methods

### `.call(*args, **kwargs) -> R`

Execute the task directly with the given arguments.

### `.map(argnames, argvalues) -> Sequence[R]`

Map the task over a sequence. `argnames` is the parameter name (or list of
names) to bind each element to; `argvalues` is the iterable.

```python
results = task(process_item).map("item", items)
# Equivalent to: [process_item(item=x) for x in items]
```

### `.mapvalues(argnames, argvalues) -> Sequence[tuple[K, R]]`

Map over key-value pairs, preserving the keys. Input must be a sequence of
`(key, value)` tuples.

```python
results = task(transform).mapvalues("data", grouped_data)
# Input:  [("group_a", data_a), ("group_b", data_b)]
# Output: [("group_a", result_a), ("group_b", result_b)]
```

---

## Transformation Methods

All transformation methods return a **new task instance** (immutable — the
original is unchanged), enabling method chaining:

```python
result = (
    task(my_func)
    .set_task_instance_id("step_one")
    .partial(x=5)
    .validate()
    .handle_errors()
    .call()
)
```

| Method | Signature | Description |
|--------|-----------|-------------|
| `.partial(**kwargs)` | `-> Self` | Bind keyword arguments |
| `.validate()` | `-> Self` | Enable Pydantic validation (coerces string inputs to correct types) |
| `.set_task_instance_id(id)` | `-> Self` | Assign a unique identifier for error reporting |
| `.handle_errors()` | `-> Self` | Wrap exceptions as `TaskInstanceError` with instance ID |
| `.skipif(conditions, unpack_depth=1)` | `-> Self` | Conditionally skip based on boolean condition functions |
| `.with_tracing()` | `-> Self` | Enable OpenTelemetry tracing |
| `.set_executor(name_or_executor)` | `-> SyncTask \| AsyncTask` | Switch executor backend |

### Tracing

A traced step's span gets `skipped=true` when the step returns `SkipSentinel`.
A traced `.map()` or `.mapvalues()` over more than `WT_TRACING__MAX_ITEM_SPANS`
items (default 50; an invalid value falls back to 50) emits no per-item spans.
Its outer span instead carries `items.spans_suppressed`, `items.count`,
`items.skipped`, `items.duration_ms.sum` and `items.duration_ms.max`.

If `configure_tracer(exporter=...)` (the generated CLI's `--otel-exporter`,
which `wt-runner` sets from `ECOSCOPE_WORKFLOWS_OTEL_EXPORTER`) names an
exporter whose dependencies are not installed, the run logs a WARNING and
continues untraced. The `gcp`
exporter needs `wt-task-gcp` (for a compiled workflow, `wt-compiler compile --variant=gcp`).

---

## Exceptions and Skip

| Name | Description |
|------|-------------|
| `TaskInstanceError` | Wraps an exception with the task instance ID for debugging |
| `SkipSentinel` | Returned when a task is skipped via `.skipif()` |
| `SKIP_SENTINEL` | Singleton instance of `SkipSentinel` |

---

## Caching

!!! warning "Unstable"
    Codec declarations and key derivation may change between releases.
    See [Caching](../caching.md).

```python
from wt_task.cache import CacheSpec, Codec, Tree, run_scope, run_report
```

`wt_task.cache` is the runtime half of the step cache. The compiler emits
`.cached(CacheSpec(...))` into generated DAGs; nothing here is needed to write
a task. See [Caching](../caching.md) for the behaviour.

### `.cached(spec)`

Returns a new task that resolves its result through the cache. Unlike the other
builders it sets a field rather than wrapping `func`, so that `map` and
`mapvalues` key once per step rather than once per item.

It also works out, from the wrapped function, where the task lives and how its
result encodes — so it must be applied **before** `.partial()`, which replaces
that function with a `functools.partial`.

### Public API

| Name | Description |
|------|-------------|
| `CacheSpec` | What the compiler knows: `signature`, `fixed_inputs`, `upstream_inputs`, `env`, `servable`, `io` |
| `TaskEncoding` | What `.cached()` works out from the function: anchor, name, a tree and a structure digest per method |
| `Codec` | One leaf type's `encode` / `decode` / `digest`, plus the types it accepts and whether it accepts their subclasses (`accepts_subclasses`) |
| `Tree` | The codec for a whole step, built from a declared structure |
| `Undigestible` | Raised by a codec declining a value; the step runs and is not cached |
| `StructureMismatch` | A stored payload no longer matches the declaration — read as a miss |
| `CacheCorruptionError` | A payload is present and unreadable; raised under `WT_CACHE__STRICT`, otherwise warned and recomputed (or, for a lazy hit, `CacheEvictedError`) |
| `CacheEvictedError` | Under `WT_CACHE__LAZY`, a hit's payload could not be read when a dependent needed it; raised wrapped in the consuming step's `TaskInstanceError` |
| `LazyCachedValue` | A hit served under `WT_CACHE__LAZY` without reading its payload; `.get()` reads it once |
| `materialize(value)` | Replaces `LazyCachedValue`s in a value, through builtin lists, tuples and dicts, with their values |
| `CacheMismatchWarning` | Warned under `WT_CACHE__VERIFY` when a step did not reproduce |
| `run_scope(params=..., settings=...)` | Scopes one DAG execution's record table, parameters and settings |
| `CacheSettings` | The run's knobs — `store`, `epoch`, `scope`, `io_ttl`, `verify`, `strict`, `lazy` — from `WT_CACHE__*`, a `.env` file or `[tool.wt.cache]` |
| `load_settings()` | Builds them, degrading a value that will not parse unless `strict` |
| `run_report()` | Per-step outcomes for the run, as JSON-able rows: `digest`, `outcome`, `reason`, `ms`, `loaded` |
| `cache_report(error=None)` | The whole `cache-report.json` document: status, failure, summary, redacted settings, rows |
| `put_cache_report(store, error=None)` | Writes it to a results store as `cache-report.json`; warns rather than raises |
| `resolve_task` / `resolve_structure` | Build a `TaskEncoding` / a `Tree` |
| `open_store` | Opens the `WT_CACHE__STORE` store, or returns `None` |

Builtin leaf codecs: `JSON`, `BYTES`, `PATH`, `URL`, `SKIP`, and
`enum_codec(cls)`.

---

## Testing

```python
from wt_task.testing import create_func_magicmock
```

`create_func_magicmock` creates a `MagicMock` with the same signature as the
original function, useful for testing DAG code without executing real tasks.
