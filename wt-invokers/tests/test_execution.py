"""The execution record a dispatching invoker writes beside a run's results."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from datetime import datetime

import pytest

from wt_invokers.execution import (
    CLOUD_BATCH_JOB,
    CLOUD_RUN_JOB_EXECUTION,
    EXECUTION_RECORD,
    write_execution_record,
)

NAME = "projects/p/locations/us-central1/jobs/j/executions/j-abc12"
BATCH_NAME = "projects/p/locations/r/jobs/j"


async def test_the_record_names_kind_and_resource(tmp_path):
    await write_execution_record(tmp_path.as_uri(), CLOUD_RUN_JOB_EXECUTION, NAME)
    record = json.loads((tmp_path / "execution.json").read_text())
    assert set(record) == {"kind", "name", "created"}
    assert record["kind"] == "cloud_run_job_execution"
    assert record["name"] == NAME
    assert datetime.fromisoformat(record["created"]).tzinfo is not None


def test_the_contract_literals_are_pinned():  # server#850 hard-codes these
    assert EXECUTION_RECORD == "execution.json"
    assert (CLOUD_RUN_JOB_EXECUTION, CLOUD_BATCH_JOB) == (
        "cloud_run_job_execution",
        "cloud_batch_job",
    )


async def test_a_plain_path_and_a_missing_dir_work(tmp_path):
    target = tmp_path / "not" / "yet"
    await write_execution_record(str(target), CLOUD_BATCH_JOB, BATCH_NAME)
    assert (
        json.loads((target / "execution.json").read_text())["kind"] == "cloud_batch_job"
    )


async def test_an_existing_record_is_kept(tmp_path):
    (tmp_path / "execution.json").write_text('{"kept": true}')
    await write_execution_record(tmp_path.as_uri(), CLOUD_BATCH_JOB, BATCH_NAME)
    assert json.loads((tmp_path / "execution.json").read_text()) == {"kept": True}


async def test_an_object_store_record_is_created_once(monkeypatch):
    obstore = pytest.importorskip("obstore")
    mem = obstore.store.MemoryStore()
    monkeypatch.setattr(obstore.store, "from_url", lambda url, **kw: mem)
    await write_execution_record("gs://b/user/run", CLOUD_RUN_JOB_EXECUTION, NAME)
    await write_execution_record(
        "gs://b/user/run",
        CLOUD_RUN_JOB_EXECUTION,
        "projects/x/locations/y/jobs/z/executions/second",
    )
    got = json.loads(
        bytes(await (await obstore.get_async(mem, "execution.json")).bytes_async())
    )
    assert got["name"] == NAME  # first write wins, the second is a silent no-op


async def test_without_obstore_a_remote_record_is_skipped(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "obstore", None)
    with caplog.at_level(logging.WARNING, logger="wt_invokers.execution"):
        await write_execution_record("gs://b/run", CLOUD_BATCH_JOB, BATCH_NAME)
    assert "obstore" in caplog.text


async def test_a_failing_store_is_logged_not_raised(monkeypatch, caplog):
    obstore = pytest.importorskip("obstore")

    async def boom(*a, **kw):
        raise PermissionError("403")

    monkeypatch.setattr(obstore, "put_async", boom)
    with caplog.at_level(logging.WARNING, logger="wt_invokers.execution"):
        await write_execution_record("memory:///run", CLOUD_BATCH_JOB, BATCH_NAME)
    assert "execution.json" in caplog.text


async def test_a_hung_store_gives_up_after_the_timeout(monkeypatch):
    obstore = pytest.importorskip("obstore")

    async def hang(*a, **kw):
        await asyncio.sleep(60)

    monkeypatch.setattr(obstore, "put_async", hang)
    started = time.monotonic()
    await write_execution_record(
        "memory:///run", CLOUD_BATCH_JOB, BATCH_NAME, timeout=0.1
    )
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("name", ["", None, 123])
async def test_an_empty_name_writes_nothing(tmp_path, name, caplog):
    with caplog.at_level(logging.WARNING, logger="wt_invokers.execution"):
        await write_execution_record(tmp_path.as_uri(), CLOUD_BATCH_JOB, name)
    assert not (tmp_path / "execution.json").exists()
    assert "execution.json" in caplog.text
