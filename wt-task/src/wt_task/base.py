"""Base task class with shared functionality.

This module defines the _Task base class that provides shared functionality
for SyncTask and AsyncTask implementations.
"""

from __future__ import annotations

import functools
import inspect
import sys
import warnings
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Generic, Literal, ParamSpec, TypeVar, cast, overload

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

if TYPE_CHECKING:
    from collections.abc import Callable

    from .async_task import AsyncTask
    from .cache import CacheSpec, TaskEncoding
    from .sync_task import SyncTask

from pydantic import validate_call

from .cache import (
    CacheCorruptionError,
    CacheEvictedError,
    cached_call,
    materialize,
    normalized_params,
    resolve_task,
    step_params,
)
from .exceptions import TaskInstanceError
from .exceptions import handle_errors as handle_errors_fn
from .executors import AsyncExecutor, SyncExecutor
from .executors.python import PythonExecutor
from .skip import skipif as skipif_fn
from .tracing import with_tracing as with_tracing_fn

P = ParamSpec("P")
R = TypeVar("R")
K = TypeVar("K")
V = TypeVar("V")
# Scoped to `_through_cache`, not a class parameter: it passes through call's R
# and map's Sequence[R] alike. Module-level only for <3.12, which lacks
# per-function type parameters.
T = TypeVar("T")


@dataclass(frozen=True)
class _Task(Generic[P, R, K, V]):
    """Base class for task wrappers providing common functionality.

    This class provides shared methods for task manipulation including partial
    application, validation, tracing, error handling, and conditional skipping.
    Subclasses (SyncTask, AsyncTask) implement the actual execution methods.

    Type parameters:
        P: Parameter specification for the wrapped function
        R: Return type of the wrapped function
        K: Key type for mapvalues operations
        V: Value type for mapvalues operations

    Attributes:
        func: The wrapped function
        tags: List of tags for categorization
        description: Optional description of the task
        task_instance_id: Optional unique identifier for this task instance
        cache_spec: Optional cache identity for this step, set by the compiler when
            the workflow is compiled with caching enabled
        encoding: What `.cached()` worked out from the wrapped function
    """

    func: Callable[P, R]
    tags: list[str]
    description: str | None
    task_instance_id: str | None
    # kw_only so that a default here does not force one onto `AsyncTask.executor`,
    # which has no sensible default.
    cache_spec: CacheSpec | None = field(default=None, kw_only=True)
    # Set by `validate`: the function then receives validated arguments, so the
    # cache can key on them instead of on their raw spelling.
    validated: bool = field(default=False, kw_only=True)
    encoding: TaskEncoding | None = field(default=None, kw_only=True, repr=False, compare=False)

    def set_task_instance_id(self, task_instance_id: str, /) -> Self:
        """Return a new Task with the task_instance_id set.

        Args:
            task_instance_id: Unique identifier for this task instance

        Returns:
            New task with task_instance_id set

        Examples:
            >>> from wt_task import task
            >>> @task
            ... def add(a: int, b: int) -> int:
            ...     return a + b
            >>> task_with_id = add.set_task_instance_id("task-1")
            >>> task_with_id.task_instance_id
            'task-1'
        """
        return replace(self, task_instance_id=task_instance_id)

    @property
    def display_name(self) -> str:
        """The instance id, else the wrapped function's name.

        A task called from inside another task has no instance id, and its span still needs a
        name: Cloud Trace rejects an unnamed span along with every other span in its export batch.
        """
        if self.task_instance_id:
            return self.task_instance_id
        func: Any = self.func
        while True:
            try:
                func = inspect.unwrap(func)
            except ValueError:  # a __wrapped__ cycle; name the object we reached
                break
            if not isinstance(func, functools.partial):
                break
            func = func.func
        return getattr(func, "__name__", None) or type(func).__name__

    def partial(
        self,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> Self:
        """Return a new Task with partial function application.

        This method creates a new task with some arguments bound to fixed values.
        This is useful for mapping a function over an iterable where some of the
        function's arguments are constant across all calls.

        Args:
            *args: Positional arguments (not supported, will raise ValueError)
            **kwargs: Keyword arguments to bind

        Returns:
            New task with arguments partially applied

        Raises:
            ValueError: If positional arguments are provided

        Examples:
            >>> from wt_task import task
            >>> @task
            ... def add(a: int, b: int) -> int:
            ...     return a + b
            >>> add.partial(a=1).call(b=2)
            3
            >>> add.partial(a=1).map("b", [2, 3])
            [3, 4]
            >>> add.partial(a=1).mapvalues("b", [("x", 2), ("y", 3)])
            [('x', 3), ('y', 4)]
        """
        if args:
            raise ValueError("Positional arguments are not supported in `partial`.")
        return replace(self, func=functools.partial(self.func, **kwargs))

    def validate(self) -> Self:
        """Return a new Task with Pydantic validation enabled.

        This method wraps the function with Pydantic's `validate_call`, which
        validates and parses input parameters and return values. This is required
        when input parameters are given as strings that need to be parsed into
        the correct Python type.

        Returns:
            New task with validation enabled

        Examples:
            >>> from wt_task import task
            >>> @task
            ... def add(a: int) -> int:
            ...     return a
            >>> add("1")  # no parsing without validate
            '1'
            >>> add.validate().call("1")  # with validate, input is parsed
            1
        """
        return replace(
            self,
            func=validate_call(  # type: ignore[call-overload]
                self.func,
                validate_return=True,
                config={"arbitrary_types_allowed": True},
            ),
            validated=True,
        )

    def with_tracing(self) -> Self:
        """Return a new Task with OpenTelemetry tracing enabled.

        This method wraps the function invocation with the `with_tracing`
        decorator, which creates a tracing span for the function call. Apply it
        after `.skipif()` so skipped calls are traced and labelled `skipped`.

        Returns:
            New task with tracing enabled

        Examples:
            >>> from wt_task import task
            >>> @task
            ... def compute(x: int) -> int:
            ...     return x * 2
            >>> traced_task = compute.with_tracing()
            >>> traced_task.call(5)  # Creates a tracing span
            10
        """
        return replace(self, func=with_tracing_fn(self.func))

    def handle_errors(self) -> Self:
        """Return a new Task with error handling enabled.

        This method wraps the function invocation with error handling that
        catches any exceptions and raises a `TaskInstanceError` with the
        task_instance_id. This ensures that exceptions in workflow DAGs are
        surfaced with the correct context for debugging.

        Returns:
            New task with error handling enabled

        Warnings:
            Warns if task_instance_id is not set

        Examples:
            >>> from wt_task import task
            >>> from wt_task.exceptions import TaskInstanceError
            >>> @task
            ... def divide(a: int, b: int) -> float:
            ...     return a / b
            >>> task_with_id = divide.set_task_instance_id("task-1")
            >>> try:
            ...     task_with_id.handle_errors().call(10, 0)
            ... except TaskInstanceError as e:
            ...     print(str(e))
            Task instance 'task-1' raised ZeroDivisionError('division by zero')
        """
        if not self.task_instance_id:
            warnings.warn(
                "Task instance ID is unset. Wrapped errors will not include task instance IDs in their messages. "
                "Set task instance ID with `set_task_instance_id` method before calling this method.",
                stacklevel=2,
            )
        return replace(
            self,
            func=handle_errors_fn(self.func, task_instance_id=self.task_instance_id or ""),
        )

    def skipif(self, conditions: list[Callable[..., bool]], unpack_depth: int = 1) -> Self:
        """Return a new Task with conditional skipping enabled.

        This method wraps the function with skip logic that checks conditions
        before execution. If any condition returns True, the function is skipped
        and a SkipSentinel is returned.

        Args:
            conditions: List of condition functions that return bool
            unpack_depth: Depth for unpacking nested list-like arguments

        Returns:
            New task with skip conditions applied

        Examples:
            >>> from wt_task import task
            >>> from wt_task.skip import SkipSentinel
            >>> @task
            ... def process(x: int) -> int:
            ...     return x * 2
            >>> def is_negative(x: int) -> bool:
            ...     return x < 0
            >>> conditional_task = process.skipif([is_negative])
            >>> result = conditional_task.call(-5)
            >>> isinstance(result, SkipSentinel)
            True
            >>> conditional_task.call(5)
            10
        """
        return replace(
            self,
            func=skipif_fn(self.func, conditions=conditions, unpack_depth=unpack_depth),
        )

    def cached(self, spec: CacheSpec) -> Self:
        """Return a new Task that resolves its result through the step cache.

        Unlike the other builders this sets a field rather than wrapping `func`:
        `map` and `mapvalues` call `func` once per item, so a wrapper would key
        per item, and every item of one mapped step shares a single upstream
        identity. Caching at the method level keeps one entry per step.

        The rest of the step's identity — where the task lives, and how its
        result encodes — is worked out here from the wrapped function, which
        is why this runs before `.partial()` erases it.

        Args:
            spec: Compile-time cache identity for this task instance

        Returns:
            New task carrying the cache spec

        Examples:
            >>> from wt_task import task
            >>> from wt_task.cache import CacheSpec
            >>> @task
            ... def add(a: int, b: int) -> int:
            ...     return a + b
            >>> cached = add.cached(CacheSpec(signature="abc123"))
            >>> cached.encoding.function
            'add'
            >>> cached.call(1, 2)  # inert with WT_CACHE__STORE unset
            3
        """
        return replace(self, cache_spec=spec, encoding=resolve_task(inspect.unwrap(self.func)))

    def _read(self, value: T) -> T:
        """`materialize(value)`, failing as this step if an upstream payload will not read."""
        try:
            return cast("T", materialize(value))
        except (CacheEvictedError, CacheCorruptionError) as e:
            raise TaskInstanceError(self.task_instance_id or "", e) from e

    def _loaded_func(self) -> Callable[P, R]:
        """`func` with the upstream results `.partial()` bound to it read.

        Called inside the cached `run()`, so a step that hits never reads them.
        Chained `.partial()` calls flatten into one `functools.partial`, which is
        always the outermost wrapper in a compiled DAG.
        """
        func = self.func
        if not isinstance(func, functools.partial):
            return func
        return functools.partial(func.func, *self._read(func.args), **self._read(func.keywords))

    def _through_cache(
        self,
        run: Callable[[], T],
        span: Any = None,  # noqa: ANN401  # an OTel span, or None when tracing is unavailable
        method: str = "call",
    ) -> T:
        """Resolve `run()` through the cache when one is configured.

        Shared by every execution method so that `call`, `map` and `mapvalues`
        agree on what one cache entry covers: the whole step. The method is
        passed in rather than stored, because it is the call that picks it.
        """
        if self.cache_spec is None or self.encoding is None:
            return run()
        task_instance_id = self.task_instance_id or ""
        params = step_params(task_instance_id)
        if self.validated:
            # Only then is the validated value what the function receives; an
            # unvalidated task may behave differently for "2" and 2.
            params = normalized_params(self.func, params, self.cache_spec.upstream_inputs)
        result, hit = cached_call(
            self.cache_spec, run, self.encoding, task_instance_id, method, params
        )
        if span is not None:
            span.set_attribute("cache.hit", hit)
        return result

    @overload
    def set_executor(
        self,
        name_or_executor: Literal["python"],
    ) -> SyncTask[P, R, K, V]: ...

    @overload
    def set_executor(
        self,
        name_or_executor: SyncExecutor,  # type: ignore[type-arg]
    ) -> SyncTask[P, R, K, V]: ...

    @overload
    def set_executor(
        self,
        name_or_executor: AsyncExecutor,  # type: ignore[type-arg]
    ) -> AsyncTask[P, R, K, V]: ...

    def set_executor(
        self,
        name_or_executor: Literal["python"] | AsyncExecutor | SyncExecutor,  # type: ignore[type-arg]
    ) -> AsyncTask[P, R, K, V] | SyncTask[P, R, K, V]:
        """Return a new Task with a different executor.

        This method allows changing the executor for a task function after it
        has been defined. Useful for switching between synchronous and
        asynchronous execution or using custom executors.

        Args:
            name_or_executor: Either "python" for PythonExecutor, or an executor instance

        Returns:
            New task with specified executor (SyncTask or AsyncTask depending on executor type)

        Raises:
            ValueError: If name_or_executor is not a valid executor name or instance

        Examples:
            >>> from wt_task import task
            >>> from wt_task.executors import PythonExecutor
            >>> @task
            ... def add(a: int, b: int) -> int:
            ...     return a + b
            >>> type(add.executor).__name__
            'PythonExecutor'
            >>> custom = add.set_executor(PythonExecutor())
            >>> type(custom.executor).__name__
            'PythonExecutor'
        """
        # circular import: AsyncTask/SyncTask subclass _Task defined here
        from .async_task import AsyncTask  # noqa: PLC0415
        from .sync_task import SyncTask  # noqa: PLC0415

        match name_or_executor:
            case "python":
                return SyncTask(
                    self.func,
                    tags=self.tags,
                    description=self.description,
                    task_instance_id=self.task_instance_id,
                    cache_spec=self.cache_spec,
                    encoding=self.encoding,
                    executor=PythonExecutor(),
                )
            case AsyncExecutor():
                # An async method hands back a future, which has no stored
                # form, so the cache spec is not carried over.
                return AsyncTask(
                    self.func,
                    tags=self.tags,
                    description=self.description,
                    task_instance_id=self.task_instance_id,
                    executor=name_or_executor,
                )
            case SyncExecutor():
                return SyncTask(
                    self.func,
                    tags=self.tags,
                    description=self.description,
                    task_instance_id=self.task_instance_id,
                    cache_spec=self.cache_spec,
                    encoding=self.encoding,
                    executor=name_or_executor,
                )
            case _:
                raise ValueError(
                    "Executor must be 'python' or an instance of `AsyncExecutor` or "
                    f"`SyncExecutor`, not {name_or_executor}."
                )
