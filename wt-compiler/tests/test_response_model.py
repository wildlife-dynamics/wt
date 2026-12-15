"""Tests for the generalized ResponseModel and dispatch template changes."""
# ruff: noqa: S701, BLE001  # rendering Python code (not HTML); broad except is acceptable here

from __future__ import annotations

import importlib
import json
import pathlib
import sys
import traceback
from typing import Any

from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent.parent / "src" / "wt_compiler" / "templates"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _render_template(name: str) -> str:
    """Render a pkg/ template with an empty file_header."""
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        keep_trailing_newline=True,
    )
    tmpl = env.get_template(f"pkg/{name}")
    return tmpl.render(file_header="# auto-generated")


class ResponseModel(BaseModel):
    """Mirror of the rendered response.jinja2 — used for behavioural tests."""

    result: Any = None
    error: str | None = None
    trace: str | None = None


# ---------------------------------------------------------------------------
# ResponseModel serialization tests
# ---------------------------------------------------------------------------


class TestResponseModelSerialization:
    """Verify ResponseModel accepts various result types."""

    def test_response_model_with_int_result(self) -> None:
        data = json.loads(ResponseModel(result=42).model_dump_json())
        assert data["result"] == 42

    def test_response_model_with_string_result(self) -> None:
        data = json.loads(ResponseModel(result="hello").model_dump_json())
        assert data["result"] == "hello"

    def test_response_model_with_dict_result(self) -> None:
        data = json.loads(ResponseModel(result={"key": "val"}).model_dump_json())
        assert data["result"] == {"key": "val"}

    def test_response_model_with_basemodel_result(self) -> None:
        """Backward compat: BaseModel subclass result serializes as nested dict."""

        class Inner(BaseModel):
            x: int = 1
            y: str = "two"

        data = json.loads(ResponseModel(result=Inner()).model_dump_json())
        assert data["result"] == {"x": 1, "y": "two"}

    def test_response_model_error_response(self) -> None:
        resp = ResponseModel(error="something broke", trace="Traceback ...")
        data = json.loads(resp.model_dump_json())
        assert data["error"] == "something broke"
        assert data["trace"] == "Traceback ..."
        assert data["result"] is None


# ---------------------------------------------------------------------------
# Dispatch behavior tests
# ---------------------------------------------------------------------------


class TestDispatchBehavior:
    """Test dispatch logic with different result types."""

    @staticmethod
    def _build_dispatch(dispatcher_fn):
        """Build a minimal dispatch function mirroring the rendered template logic."""

        def dispatch(params):
            try:
                result = dispatcher_fn(params=params)
                response = ResponseModel(result=result)
                response.model_dump_json()  # eagerly validate JSON-serializability
            except Exception as e:
                trace = traceback.format_exc()
                response = ResponseModel(error=str(e), trace=trace)
            return response

        return dispatch

    def test_dispatch_primitive_result_serializes(self) -> None:
        dispatch = self._build_dispatch(lambda params: 42)
        resp = dispatch(params={})
        data = json.loads(resp.model_dump_json())
        assert data == {"result": 42, "error": None, "trace": None}

    def test_dispatch_basemodel_result_serializes(self) -> None:
        class MyModel(BaseModel):
            value: str = "ok"

        dispatch = self._build_dispatch(lambda params: MyModel())
        resp = dispatch(params={})
        data = json.loads(resp.model_dump_json())
        assert data["result"] == {"value": "ok"}
        assert data["error"] is None

    def test_dispatch_non_serializable_returns_error(self) -> None:
        dispatch = self._build_dispatch(lambda params: object())
        resp = dispatch(params={})
        data = json.loads(resp.model_dump_json())
        assert data["result"] is None
        assert data["error"] is not None
        assert data["trace"] is not None


def test_rendered_dispatch_logs_the_error_and_returns_it(
    tmp_path: pathlib.Path, monkeypatch: Any, caplog: Any, request: Any
) -> None:
    """A failing run is logged with its traceback, and still returned as an error response."""
    request.addfinalizer(
        lambda: [sys.modules.pop(m) for m in list(sys.modules) if m.split(".")[0] == "failing_pkg"]
    )
    pkg = tmp_path / "failing_pkg"
    (pkg / "dags").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "response.py").write_text(_render_template("response.jinja2"))
    (pkg / "dispatch.py").write_text(_render_template("dispatch.jinja2"))
    (pkg / "dags" / "__init__.py").write_text("")
    (pkg / "dags" / "run_sequential.py").write_text(
        "def main(params, validate_params_schema=True):\n    raise RuntimeError('boom')\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    dispatch = importlib.import_module("failing_pkg.dispatch").dispatch

    with caplog.at_level("ERROR", logger="failing_pkg.dispatch"):
        response = dispatch(execution_mode="sequential", mock_io=False, params={})

    assert response.error == "boom"
    [record] = caplog.records
    assert record.getMessage() == "Workflow run failed: boom"
    assert record.exc_info is not None
