"""Template time range metadata is validated by the task's own registry."""

import ast
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from wt_compiler.compiler import DagCompiler, compile_workflow_from_yaml
from wt_compiler.discovery import registry_executable
from wt_compiler.spec import KnownTask, Spec, known_tasks

CUSTOM = {"type": "custom", "since": "2001-01-01", "until": "2026-12-31"}
REGISTRATION = "demo._tasks.set_time_range"


@pytest.fixture(autouse=True)
def register_task(monkeypatch):
    task = KnownTask(
        importable_reference="demo.tasks.set_time_range",
        registry_key=REGISTRATION,
        json_schema={
            "properties": {key: {"type": "string"} for key in ("since", "until", "timezone")}
        },
    )
    monkeypatch.setitem(known_tasks, "set_time_range", {"demo.tasks": task})


def compiler(partial, overrides=None, task_id="time_range", task_name="set_time_range"):
    spec = Spec.model_validate(
        {
            "id": "demo",
            "requirements": [{"name": "python", "version": ">=3.12"}],
            "workflow": [{"id": task_id, "task": task_name, "partial": partial}],
            "rjsf-overrides": {"properties": overrides or {}},
        }
    )
    return DagCompiler(spec=spec, registry_executable=Path("bin/wt-registry"))


def test_legacy_workflow_preserves_overrides_without_validation():
    dc = compiler({}, {"time_range.properties.since.default": "2020-01-01"})
    with patch("wt_compiler.discovery.subprocess.run") as run:
        section = dc.get_rjsf().properties["time_range"]
    run.assert_not_called()
    assert section["properties"]["since"]["default"] == "2020-01-01"
    assert "ecoscope:time_range" not in section
    assert "registry_key" not in dc.spec.model_dump_json()


@pytest.mark.parametrize(
    "options",
    [
        {"default": {"type": "yesterday"}},
        {"default": CUSTOM, "alternatives": []},
        {"default": {"type": "last_week"}, "alternatives": [CUSTOM, {"type": "last_month"}]},
    ],
)
def test_isolated_validation_and_form_only_metadata(options):
    dc = compiler({"time_range_options": options})
    with patch("wt_compiler.discovery.subprocess.run") as run:
        run.return_value = CompletedProcess([], 0, stdout=json.dumps(options))
        section = dc.get_rjsf().properties["time_range"]
    assert run.call_args.args[0] == [
        str(dc.registry_executable),
        "--validate-argument",
        REGISTRATION,
        "time_range_options",
    ]
    assert json.loads(run.call_args.kwargs["input"]) == options
    assert section["ecoscope:time_range"] == options
    assert "time_range_options" not in section["properties"]
    flat = dc.get_params_jsonschema().model_dump_json()
    assert "ecoscope:time_range" not in flat
    assert "time_range_options" not in flat


def test_use_in_process_registry_when_compiling_from_env(monkeypatch):
    options = {"default": CUSTOM}
    validate = Mock(return_value=json.dumps(options))
    monkeypatch.setitem(
        sys.modules, "wt_registry.registry", SimpleNamespace(validate_argument=validate)
    )
    dc = compiler({"time_range_options": options})
    dc.registry_executable = None
    assert dc.get_rjsf().properties["time_range"]["ecoscope:time_range"] == options
    validate.assert_called_once_with(REGISTRATION, "time_range_options", json.dumps(options))


def test_older_in_process_registry_only_needs_upgrade_when_using_options(monkeypatch):
    monkeypatch.setitem(sys.modules, "wt_registry.registry", SimpleNamespace())
    dc = compiler({"time_range_options": {"default": CUSTOM}})
    dc.registry_executable = None
    with pytest.raises(ValueError, match="requires wt-registry"):
        dc.get_rjsf()


@pytest.mark.parametrize(
    ("partial", "error"),
    [
        ({"time_range_options": None}, "must be an object"),
        ({"time_range_options": {"default": {"type": "${{ env.MODE }}"}}}, "literals"),
        ({"time_range_options": {"default": CUSTOM}, "since": "2001-01-01"}, "editable"),
    ],
)
def test_invalid_bindings(partial, error):
    with pytest.raises(ValueError, match=error):
        compiler(partial).get_rjsf()


@pytest.mark.parametrize("field", ["since", "until", "timezone"])
def test_an_override_cannot_make_a_bound_argument_editable(field):
    dc = compiler(
        {"time_range_options": {"default": CUSTOM}, field: "bound"},
        {f"time_range.properties.{field}.description": "Display label"},
    )
    with pytest.raises(ValueError, match="editable"):
        dc.get_rjsf()


def test_unrelated_task_can_bind_its_own_time_range_options(monkeypatch):
    task = KnownTask(
        importable_reference="demo.tasks.export",
        json_schema={"properties": {"time_range_options": {}, "name": {"type": "string"}}},
    )
    monkeypatch.setitem(known_tasks, "export", {"demo.tasks": task})
    dc = compiler({"time_range_options": "all"}, task_id="report", task_name="export")
    with patch("wt_compiler.discovery.subprocess.run") as run:
        section = dc.get_rjsf().properties["report"]
    run.assert_not_called()
    assert "ecoscope:time_range" not in section
    assert list(section["properties"]) == ["name"]


def test_no_metadata_injection_through_overrides():
    with pytest.raises(ValueError, match=r"partial\.time_range_options"):
        compiler({}, {"time_range.ecoscope:time_range": {}}).get_rjsf()


def test_reject_unrecognized_task_id():
    with pytest.raises(ValueError, match="top-level"):
        compiler({"time_range_options": {"default": CUSTOM}}, task_id="other").get_rjsf()


@pytest.mark.parametrize(
    "key",
    [
        "time_range.properties.since.default",
        "time_range.default.since",
        "time_range.default.until",
        "time_range.properties.time_range_options.type",
        "time_range.default.time_range_options",
        "time_range.ecoscope:time_range",
    ],
)
def test_reject_conflicting_form_overrides(key):
    with pytest.raises(ValueError, match="conflicting"):
        compiler({"time_range_options": {"default": CUSTOM}}, {key: "conflict"}).get_rjsf()


@pytest.mark.parametrize("mode", ["sequential", "async"])
def test_empty_alternatives_reach_the_task(mode):
    options = {"default": CUSTOM, "alternatives": []}
    dag = compiler({"time_range_options": options}).render_dag(mode)
    assert any(
        ast.literal_eval(node) == options
        for node in ast.walk(ast.parse(dag))
        if isinstance(node, ast.Dict)
        and "alternatives" in [key.value for key in node.keys if isinstance(key, ast.Constant)]
    )


@pytest.mark.asyncio
async def test_invalid_options_fail_compilation_and_clean_up_the_discovered_registry(
    tmp_path, monkeypatch
):
    spec_path = tmp_path / "spec.yaml"
    spec_path.write_text(
        """id: demo
requirements:
  - name: python
    version: ">=3.12"
workflow:
  - id: time_range
    task: set_time_range
    partial:
      time_range_options:
        default: {type: custom, since: '2001-01-01'}
        alternatives: []
"""
    )
    options = {"default": {"type": "custom", "since": "2001-01-01"}, "alternatives": []}
    entry = {
        "metadata": {"title": "Time range", "description": "", "tags": []},
        "module_path": "demo._tasks",
        "public_module_path": "demo.tasks",
        "function_name": "set_time_range",
        "import_statement": "from demo.tasks import set_time_range",
        "json_schema": known_tasks["set_time_range"]["demo.tasks"].json_schema,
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
        if args[1] == "--format":
            result = {"entries": {REGISTRATION: entry}, "version": "1.0.0"}
            return CompletedProcess(args, 0, stdout=json.dumps(result))
        assert args[1:] == ["--validate-argument", REGISTRATION, "time_range_options"]
        assert json.loads(kwargs["input"]) == options
        return CompletedProcess(args, 1, stderr="until is required")

    monkeypatch.setattr("wt_compiler.discovery._create_environment", install)
    monkeypatch.setattr("wt_compiler.discovery.subprocess", SimpleNamespace(run=invoke))
    with (
        patch.dict(known_tasks),
        pytest.raises(ValueError, match="time_range_options: until is required"),
    ):
        await compile_workflow_from_yaml(spec_path)
    assert len(executables) == 2
    assert executables[0] == executables[1]
    assert not executables[0].exists()
