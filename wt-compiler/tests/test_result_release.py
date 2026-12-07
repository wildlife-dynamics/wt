"""Tests for releasing each task result after its last use in sequential DAGs."""

from typing import Any

from wt_compiler import spec as wt_spec
from wt_compiler.compiler import _release_table

REF = "${{{{ workflow.{}.return }}}}".format


def _register(*names: str) -> None:
    for name in names:
        wt_spec.known_tasks[name] = {
            "demo.tasks": wt_spec.KnownTask(
                importable_reference=f"demo.tasks.{name}",
                tags=[],
                json_schema={"properties": {}},
            )
        }


def _step(id: str, **kws: Any) -> dict[str, Any]:
    _register(f"t_{id}")
    return {"id": id, "task": f"t_{id}", **kws}


def _spec(*steps: dict[str, Any]) -> wt_spec.Spec:
    return wt_spec.Spec.model_validate(
        {
            "id": "demo",
            "requirements": [{"name": "python", "version": ">=3.10"}],
            "workflow": list(steps),
        }
    )


def _chain() -> wt_spec.Spec:
    return _spec(
        _step("a"),
        _step("b", partial={"x": REF("a")}),
        _step("c", partial={"x": REF("b")}),
    )


# --- the release table -------------------------------------------------------


def test_a_chain_releases_each_result_after_its_consumer():
    assert _release_table(_chain()) == {"a": [], "b": ["a"], "c": ["b"]}


def test_an_unconsumed_result_is_released_right_after_it_is_made():
    spec = _spec(_step("a"), _step("s"), _step("b", partial={"x": REF("a")}))
    assert _release_table(spec) == {"a": [], "s": ["s"], "b": ["a"]}


def test_the_last_consumer_wins():
    spec = _spec(
        _step("a"),
        _step("b", partial={"x": REF("a")}),
        _step("c", partial={"x": REF("a")}),
        _step("d", partial={"x": REF("b"), "y": REF("c")}),
    )
    assert _release_table(spec) == {"a": [], "b": [], "c": ["a"], "d": ["b", "c"]}


def test_map_and_mapvalues_argvalues_are_consumers():
    spec = _spec(
        _step("a"),
        _step("m", map={"argnames": "x", "argvalues": REF("a")}),
        _step("v", mapvalues={"argnames": "x", "argvalues": REF("m")}),
        _step("f", partial={"data": REF("v")}),
    )
    assert _release_table(spec) == {"a": [], "m": ["a"], "v": ["m"], "f": ["v"]}


def test_nested_and_repeated_references_release_once():
    spec = _spec(
        _step("a"),
        _step("b"),
        _step(
            "c",
            partial={"d": {"x": REF("a"), "y": [REF("a"), REF("b")]}},
            map={"argnames": "z", "argvalues": REF("a")},
        ),
    )
    assert _release_table(spec)["c"] == ["a", "b"]


def test_env_references_are_not_results():
    spec = _spec(
        _step("a", partial={"root": "${{ env.WT_RESULTS }}"}),
        _step("b", partial={"x": REF("a")}),
    )
    assert _release_table(spec) == {"a": [], "b": ["a"]}


def test_tasks_inside_groups_are_released():
    spec = _spec(
        {
            "type": "task-group",
            "title": "Group",
            "description": "Grouped steps",
            "tasks": [_step("a"), _step("b", partial={"x": REF("a")})],
        },
        _step("c", partial={"x": REF("b")}),
    )
    assert _release_table(spec) == {"a": [], "b": ["a"], "c": ["b"]}


def test_the_final_result_is_never_released():
    spec = _spec(_step("a"), _step("s"), _step("f", partial={"x": REF("a")}))
    table = _release_table(spec)
    assert table["f"] == ["a"]
    assert "f" not in {i for ids in table.values() for i in ids}


def test_a_single_task_releases_nothing():
    assert _release_table(_spec(_step("only"))) == {"only": []}


def test_the_spec_fingerprint_is_untouched():
    spec = _chain()
    before = spec.sha256
    _release_table(spec)
    assert spec.sha256 == before
    assert "release" not in spec.model_dump_json()
