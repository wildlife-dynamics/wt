"""Tests for releasing each task result after its last use in sequential DAGs."""

import ast
from typing import Any

import pytest

from wt_compiler import spec as wt_spec
from wt_compiler.compiler import DagCompiler, _release_table

REF = "${{{{ workflow.{}.return }}}}".format


def _register(name: str, io: bool = False) -> None:
    wt_spec.known_tasks[name] = {
        "demo.tasks": wt_spec.KnownTask(
            importable_reference=f"demo.tasks.{name}",
            tags=[wt_spec.TaskTag.io] if io else [],
            json_schema={"properties": {}},
        )
    }


def _step(id: str, io: bool = False, **kws: Any) -> dict[str, Any]:
    _register(f"t_{id}", io=io)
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


# --- the rendered sequential DAG ---------------------------------------------


@pytest.fixture
def rich_spec():
    return _spec(
        _step("events", io=True, partial={"kind": "immobility"}),
        _step("stamp"),
        _step("figure", partial={"data": REF("events")}),
        _step("pieces", map={"argnames": "x", "argvalues": REF("events")}),
        _step("named", mapvalues={"argnames": "x", "argvalues": REF("pieces")}),
        _step(
            "combined",
            partial={
                "d": {"a": REF("figure"), "b": [REF("named"), REF("named")]},
                "root": "${{ env.WT_RESULTS }}",
            },
        ),
        _step("saved", partial={"text": REF("combined"), "extra": REF("events")}),
    )


@pytest.fixture
def long_ids_spec():
    ids = [f"a_rather_long_step_identifier_{i}" for i in range(7)]
    return _spec(
        *(_step(i) for i in ids),
        _step("final", partial={i: REF(i) for i in ids}),
    )


def _entry_body(dag: str, entry: str) -> list[ast.stmt]:
    fn = next(n for n in ast.parse(dag).body if isinstance(n, ast.FunctionDef) and n.name == entry)
    return fn.body


def _assigns(stmt: ast.stmt) -> str | None:
    if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name):
        return stmt.targets[0].id
    return None


def _deleted(stmt: ast.stmt) -> list[str]:
    if not isinstance(stmt, ast.Delete):
        return []
    targets = stmt.targets
    if len(targets) == 1 and isinstance(targets[0], ast.Tuple):
        targets = targets[0].elts
    return [t.id for t in targets if isinstance(t, ast.Name)]


def _check_releases(dag: str, entry: str) -> None:
    deleted: set[str] = set()
    assigned: set[str] = set()
    returned = None
    for stmt in _entry_body(dag, entry):
        loads = {
            n.id for n in ast.walk(stmt) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        assert not loads & deleted, f"read after release: {loads & deleted}"
        if isinstance(stmt, ast.Delete):
            names = _deleted(stmt)
            assert not set(names) & deleted
            deleted |= set(names)
        elif isinstance(stmt, ast.Return):
            assert isinstance(stmt.value, ast.Name)
            returned = stmt.value.id
            assert returned not in deleted
        elif (name := _assigns(stmt)) is not None:
            assigned.add(name)
    assert returned is not None
    assert deleted == assigned - {returned}


@pytest.mark.parametrize("mock_io", [False, True])
@pytest.mark.parametrize("caching", ["off", "report"])
def test_no_result_is_read_after_its_release(rich_spec, mock_io, caching):
    dag = DagCompiler(spec=rich_spec, caching=caching).render_dag("sequential", mock_io=mock_io)
    _check_releases(dag, "_main" if caching != "off" else "main")


def test_an_unconsumed_result_is_released_on_the_next_line(rich_spec):
    body = _entry_body(DagCompiler(spec=rich_spec).render_dag("sequential"), "main")
    i = next(i for i, s in enumerate(body) if _assigns(s) == "stamp")
    assert _deleted(body[i + 1]) == ["stamp"]


def test_results_last_used_by_the_final_task_go_before_the_return(rich_spec):
    body = _entry_body(DagCompiler(spec=rich_spec).render_dag("sequential"), "main")
    assert _deleted(body[-2]) == ["events", "combined"]
    assert isinstance(body[-1], ast.Return)


def test_mock_and_real_dags_release_the_same_results(rich_spec):
    def dels(mock_io: bool) -> list[list[str]]:
        dag = DagCompiler(spec=rich_spec).render_dag("sequential", mock_io=mock_io)
        return [_deleted(s) for s in _entry_body(dag, "main") if isinstance(s, ast.Delete)]

    assert dels(True) == dels(False)
    assert dels(False)


def test_a_long_release_list_still_compiles(long_ids_spec):
    dag = DagCompiler(spec=long_ids_spec).render_dag("sequential")
    assert "del (" in dag
    _check_releases(dag, "main")


def test_a_single_task_dag_has_no_del():
    dag = DagCompiler(spec=_spec(_step("only"))).render_dag("sequential")
    assert not any(isinstance(n, ast.Delete) for n in ast.walk(ast.parse(dag)))
    assert "return only" in dag


def test_the_async_dag_is_left_alone(rich_spec):
    dag = DagCompiler(spec=rich_spec).render_dag("async")
    assert not any(isinstance(n, ast.Delete) for n in ast.walk(ast.parse(dag)))
