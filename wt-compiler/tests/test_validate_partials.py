"""Compile-time validation of opt-in literal arguments."""

import ast
import json
import math
import sys
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import patch

import pytest
from pydantic import Field
from wt_contracts.registry import BoundPartial
from wt_registry import ValidatePartial, register

from wt_compiler.compiler import DagCompiler, compile_workflow_from_yaml
from wt_compiler.discovery import (
    populate_known_tasks_in_process,
    registry_executable,
    validate_registry_partials,
)
from wt_compiler.pixi_toml_fragment import FeatureSection
from wt_compiler.spec import Spec, known_tasks


def sample(
    limit: Annotated[int, Field(gt=0), ValidatePartial()],
    options: Annotated[dict | None, Field(exclude=True), ValidatePartial()] = None,
    unmarked: int = 1,
) -> str:
    raise AssertionError("Validation must not call the task")


@pytest.fixture(autouse=True)
def register_task():
    with patch.dict(known_tasks), patch.dict("wt_registry.registry._GLOBAL_REGISTRY", clear=True):
        register()(sample)
        populate_known_tasks_in_process()
        yield


def compiler(partial):
    spec = Spec.model_validate(
        {
            "id": "demo",
            "requirements": [{"name": "python", "version": ">=3.12"}],
            "workflow": [
                {"id": "previous", "task": "sample"},
                {"id": "preview", "task": "sample", "partial": partial},
            ],
        }
    )
    return DagCompiler(spec=spec)


def test_invalid_literal_fails_hot_compilation():
    dc = compiler({"limit": 0})
    with pytest.raises(ValueError, match=r"preview.*partial[.]limit.*greater_than"):
        dc.compile("spec.yaml", merged_default_feature=FeatureSection())


@pytest.mark.parametrize("value", [None, False, 0, "", [], {}, {"items": [[], {}, None, False]}])
def test_literal_values_and_hidden_arguments(value):
    dc = compiler({"options": value, "unmarked": "ignored"})
    items = dc.spec.flat_workflow[-1].bound_partials()
    assert len(items) == 1
    assert items[0].argument == "options"
    assert json.dumps(items[0].value) == json.dumps(value)
    assert "options" not in dc.get_params_jsonschema(flat=False).properties["preview"]["properties"]


@pytest.mark.parametrize(
    "value",
    [
        "${{ env.LIMIT }}",
        "${{ workflow.previous.return }}",
        {"key": [1, {"item": "${{ env.LIMIT }}"}]},
        [1, {"item": ["${{ workflow.previous.return }}"]}],
    ],
)
def test_defer_entire_argument_with_nested_reference(value):
    dc = compiler({"limit": 2, "options": value})
    items = dc.spec.flat_workflow[-1].bound_partials()
    assert [item.argument for item in items] == ["limit"]
    validate_registry_partials(None, items)


def test_legacy_discovery_does_not_request_validation_or_change_fingerprint():
    dc = compiler({"limit": 1})
    task = dc.spec.flat_workflow[-1]
    fingerprint = dc.spec.sha256
    assert task.bound_partials()
    task.known_task.validate_partials = []
    task.known_task.registry_key = None
    assert dc.spec.sha256 == fingerprint
    assert task.bound_partials() == []
    with patch("wt_compiler.discovery.subprocess.run") as run:
        validate_registry_partials(Path("old-registry"), task.bound_partials())
    run.assert_not_called()


@pytest.mark.parametrize("mode", ["sequential", "async"])
def test_empty_containers_reach_the_task(mode):
    options = {"items": [[], {}], "empty": [], "mapping": {}}
    dag = compiler({"options": options}).render_dag(mode)
    assert any(
        ast.literal_eval(node) == options
        for node in ast.walk(ast.parse(dag))
        if isinstance(node, ast.Dict)
        and "items" in [key.value for key in node.keys if isinstance(key, ast.Constant)]
    )


@pytest.mark.asyncio
async def test_one_batch_in_discovered_environment_then_cleanup(tmp_path, monkeypatch):
    spec_path = tmp_path / "spec.yaml"
    spec_path.write_text(
        """id: demo
requirements:
  - name: python
    version: ">=3.12"
workflow:
  - id: first
    task: sample
    partial:
      options: {values: []}
      unmarked: ignored
  - id: second
    task: sample
    partial:
      limit: 0
      options: null
"""
    )
    entry = {
        "metadata": {},
        "module_path": "demo._tasks",
        "public_module_path": "demo.tasks",
        "function_name": "sample",
        "import_statement": "from demo.tasks import sample",
        "json_schema": {"properties": {"limit": {"type": "integer"}}},
        "validate_partials": ["limit", "options"],
    }
    executables = []

    async def install(env_path, *args, **kwargs):
        exe = registry_executable(env_path)
        exe.parent.mkdir(parents=True)
        exe.touch()
        return []

    def invoke(args, **kwargs):
        executable = Path(args[0])
        assert executable.exists()
        executables.append(executable)
        function = "demo._tasks.sample"
        if args[1] == "--format":
            result = {"entries": {function: entry}, "version": "1.0.0"}
            return CompletedProcess(args, 0, stdout=json.dumps(result))
        assert args[1:] == ["--validate-partials"]
        assert json.loads(kwargs["input"]) == [
            {
                "task_id": "first",
                "function": function,
                "argument": "options",
                "value": {"values": []},
            },
            {"task_id": "second", "function": function, "argument": "limit", "value": 0},
            {"task_id": "second", "function": function, "argument": "options", "value": None},
        ]
        return CompletedProcess(
            args,
            1,
            stdout=json.dumps({"index": 1, "code": "greater_than"}),
            stderr="private-output",
        )

    monkeypatch.setattr("wt_compiler.discovery._create_environment", install)
    monkeypatch.setattr("wt_compiler.discovery.subprocess", SimpleNamespace(run=invoke))
    with pytest.raises(ValueError, match=r"second.*partial[.]limit.*greater_than") as exc:
        await compile_workflow_from_yaml(spec_path)
    assert "private" not in str(exc.value)
    assert len(executables) == 2
    assert executables[0] == executables[1]
    assert not executables[0].exists()


def numeric(
    number: Annotated[float, ValidatePartial()],
    positive: Annotated[float, Field(gt=0), ValidatePartial()],
    nullable: Annotated[int | None, ValidatePartial()],
    finite: Annotated[float, Field(allow_inf_nan=False), ValidatePartial()],
) -> None:
    raise AssertionError("Validation must not call the task")


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("isolated", [False, True])
def test_non_finite_values_are_never_rewritten_as_null(number, isolated, tmp_path):
    register()(numeric)
    populate_known_tasks_in_process()
    executable = None
    if isolated:
        executable = tmp_path / "registry"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
            "from test_validate_partials import numeric\n"
            "from wt_registry import register\n"
            "from wt_registry.cli import main\n"
            f"numeric.__module__ = {__name__!r}\n"
            "register()(numeric)\n"
            "main()\n"
        )
        executable.chmod(0o755)

    task = compiler({}).spec.flat_workflow[-1]

    def validate(argument, value):
        validate_registry_partials(
            executable,
            [
                BoundPartial(
                    task_id=task.id, function=f"{__name__}.numeric", argument=argument, value=value
                )
            ],
        )

    # The registry accepts non-finite floats, but rejects them for nullable ints.
    # Rewriting to null would reverse both outcomes.
    validate("number", number)
    validate("nullable", None)
    validate("positive", 1.5)
    validate("finite", 1.5)
    with pytest.raises(ValueError, match="finite_number"):
        validate("nullable", number)
    with pytest.raises(ValueError, match="finite_number"):
        validate("finite", number)
    if number > 0:
        validate("positive", number)
    else:
        with pytest.raises(ValueError, match="greater_than"):
            validate("positive", number)

    # Also verify the nested, unconstrained transport retains each exact float.
    values = compiler({"options": {"numbers": [number]}}).spec.flat_workflow[-1].bound_partials()
    with patch("wt_compiler.discovery.subprocess.run") as run:
        run.return_value = CompletedProcess([], 0)
        validate_registry_partials(Path("registry"), values)
    transported = json.loads(run.call_args.kwargs["input"])[0]["value"]["numbers"][0]
    assert math.isnan(transported) if math.isnan(number) else transported == number
    assert compiler({"unmarked": number}).spec.flat_workflow[-1].bound_partials() == []


def test_missing_hot_registry_explains_supported_entry_points():
    items = compiler({"limit": 1}).spec.flat_workflow[-1].bound_partials()
    with (
        patch.dict(sys.modules, {"wt_registry.registry": None}),
        pytest.raises(ValueError, match=r"pass registry_executable.*compile_workflow_from_yaml"),
    ):
        validate_registry_partials(None, items)


@pytest.mark.parametrize(
    "output",
    [
        "private-text",
        '{"index": 0, "code": "private-code"}',
        '{"index": 999, "code": "value_error"}',
    ],
)
def test_isolated_validation_never_forwards_arbitrary_output(output):
    items = compiler({"limit": 0}).spec.flat_workflow[-1].bound_partials()
    with patch("wt_compiler.discovery.subprocess.run") as run:
        run.return_value = CompletedProcess([], 1, stdout=output, stderr="private-message")
        with pytest.raises(ValueError, match=r"preview.*partial[.]limit") as error:
            validate_registry_partials(Path("isolated-registry"), items)
    assert "private" not in str(error.value)
