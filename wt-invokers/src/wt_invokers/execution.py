"""Record which platform job a dispatched run is executing in.

A container that dies whole writes nothing, so the invoker that dispatched it writes
:data:`EXECUTION_RECORD` beside the run's results, naming the Cloud Run Job execution
or Cloud Batch job it started; a reader can then ask the platform how the run ended.
The write is create-only because dispatching service accounts hold object-create
rights only, and best-effort because the job is already running.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlparse
from urllib.request import url2pathname

logger = logging.getLogger(__name__)

ExecutionKind = Literal["cloud_run_job_execution", "cloud_batch_job"]

EXECUTION_RECORD: Final = "execution.json"
CLOUD_RUN_JOB_EXECUTION: Final[ExecutionKind] = "cloud_run_job_execution"
CLOUD_BATCH_JOB: Final[ExecutionKind] = "cloud_batch_job"
WRITE_TIMEOUT_SECONDS: Final = 10.0


async def write_execution_record(
    results_url: str,
    kind: ExecutionKind,
    name: str,
    *,
    timeout: float = WRITE_TIMEOUT_SECONDS,  # noqa: ASYNC109  # bounds a stalled store
) -> None:
    """Write ``{"kind", "name", "created"}`` to :data:`EXECUTION_RECORD` under `results_url`.

    Never raises: failures are logged. An existing record is kept unchanged.

    Args:
        results_url: The run's results location (a local path, ``file://`` or
            object-store URL).
        kind: Which platform resource `name` is.
        name: The resource's full name, e.g.
            ``projects/<p>/locations/<r>/jobs/<job>/executions/<exec>``.
        timeout: Seconds to wait for the store before giving up.
    """
    if not isinstance(name, str) or not name:
        logger.warning(
            "No resource name to write to %s for %s", EXECUTION_RECORD, results_url
        )
        return
    payload = json.dumps(
        {"kind": kind, "name": name, "created": datetime.now(UTC).isoformat()}
    ).encode()
    try:
        async with asyncio.timeout(timeout):
            await _put_create_only(results_url, payload)
    except Exception:
        logger.warning(
            "Could not write %s to %s", EXECUTION_RECORD, results_url, exc_info=True
        )


async def _put_create_only(results_url: str, payload: bytes) -> None:
    parsed = urlparse(results_url)
    if parsed.scheme in ("", "file"):
        local = Path(url2pathname(parsed.path) if parsed.scheme else results_url)
        _write_local(local, payload)  # one small file, not worth a thread
        return
    try:
        import obstore  # noqa: PLC0415  # optional: only object-store URLs need it
        import obstore.exceptions  # noqa: PLC0415
    except ImportError:
        logger.warning(
            "obstore is not installed, so %s can't be written to %s; "
            "install wt-invokers[gcp] or wt-invokers-gcp.",
            EXECUTION_RECORD,
            results_url,
        )
        return
    with contextlib.suppress(obstore.exceptions.AlreadyExistsError):
        await obstore.put_async(
            obstore.store.from_url(results_url),
            EXECUTION_RECORD,
            payload,
            mode="create",
        )


def _write_local(results_dir: Path, payload: bytes) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    with (
        contextlib.suppress(FileExistsError),
        (results_dir / EXECUTION_RECORD).open("xb") as f,
    ):
        f.write(payload)
