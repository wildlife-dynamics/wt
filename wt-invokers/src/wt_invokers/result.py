"""Stand in a failure ``result.json`` for a workflow process that wrote none.

A workflow writes its own ``result.json`` for anything it can catch, including
its own errors. A process killed outright — the kernel OOM killer, typically —
never reaches that code, and whoever watches the results location then sees a
run that merely stops, and waits out its timeout. Invokers that can observe the
exit call :func:`write_failure_result_if_missing` to turn that into a prompt
failure.

Local results directories are written with the standard library. Object-store
URLs need ``obstore``, from the ``gcp`` extra or the ``wt-invokers-gcp``
metapackage; without it a remote failure goes unrecorded and the message is only
logged.
"""

from __future__ import annotations

import contextlib
import json
import logging
import signal
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

logger = logging.getLogger(__name__)

RESULT_FILENAME = "result.json"


def describe_exit(returncode: int) -> str:
    """Why the workflow process exited, phrased for whoever reads the run.

    Examples:
        >>> describe_exit(1)
        'workflow process exited with code 1'
        >>> describe_exit(-9)
        'workflow process was killed by SIGKILL (signal 9), most likely out of memory'
    """
    if returncode >= 0:
        return f"workflow process exited with code {returncode}"
    signum = -returncode
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = "an unrecognized signal"
    message = f"workflow process was killed by {name} (signal {signum})"
    if name == "SIGKILL":
        message += ", most likely out of memory"
    return message


def _local_results_dir(results_url: str) -> Path | None:
    """The local directory *results_url* names, or None if it is an object store."""
    parsed = urlparse(results_url)
    if parsed.scheme in ("", "file"):
        return Path(url2pathname(parsed.path) if parsed.scheme else results_url)
    return None


async def _result_exists(results_url: str) -> bool:
    """Whether the workflow already wrote its own result.

    A failed check reads as "missing": the create-only write it gates cannot
    clobber a real result, so guessing wrong here is cheap.
    """
    local = _local_results_dir(results_url)
    if local is not None:
        return (local / RESULT_FILENAME).is_file()  # one stat, not worth a thread
    try:
        import obstore  # noqa: PLC0415  # optional: only object-store URLs need it
        import obstore.exceptions  # noqa: PLC0415
    except ImportError:
        return False
    try:
        await obstore.head_async(obstore.store.from_url(results_url), RESULT_FILENAME)
    except (FileNotFoundError, obstore.exceptions.NotFoundError):
        return False  # obstore raises the built-in for a missing object
    except Exception:
        logger.warning(
            "Could not check for %s at %s",
            RESULT_FILENAME,
            results_url,
            exc_info=True,
        )
        return False
    return True


async def _put_result(results_url: str, payload: bytes) -> None:
    """Write *payload* as the run's result, never replacing an existing one."""
    local = _local_results_dir(results_url)
    if local is not None:
        local.mkdir(parents=True, exist_ok=True)
        with (
            contextlib.suppress(FileExistsError),
            (local / RESULT_FILENAME).open("xb") as f,
        ):
            f.write(payload)
        return
    import obstore  # noqa: PLC0415  # optional: only object-store URLs need it
    import obstore.exceptions  # noqa: PLC0415

    # Create-only: a sandbox service account may create objects beside the
    # results but not overwrite them, and a real result must always win.
    with contextlib.suppress(obstore.exceptions.AlreadyExistsError):
        await obstore.put_async(
            obstore.store.from_url(results_url),
            RESULT_FILENAME,
            payload,
            mode="create",
        )


async def write_failure_result_if_missing(results_url: str, returncode: int) -> None:
    """Record a workflow process that died without writing its own result.

    Best-effort: the caller still needs the process's exit code, so nothing
    raised along the way may escape.
    """
    try:
        if await _result_exists(results_url):
            return
    except Exception:
        # An unreadable location gets no guess written on top of it.
        logger.exception(
            "%s; failed to check for %s at %s",
            describe_exit(returncode),
            RESULT_FILENAME,
            results_url,
        )
        return
    message = describe_exit(returncode)
    # Logged before the write, so the container log carries the reason even when
    # the results location turns out to be unwritable. The sandbox CLI installs no
    # handlers, so logging's lastResort handler is what puts this on stderr.
    logger.error(
        "%s; writing a failure %s to %s", message, RESULT_FILENAME, results_url
    )
    payload = json.dumps(
        {
            "result": None,
            "error": message,
            "trace": (
                f"No traceback: the workflow process did not write {RESULT_FILENAME}, "
                "so this result was written by the wt-invokers invoker that ran it."
            ),
        }
    ).encode("utf-8")
    try:
        await _put_result(results_url, payload)
    except Exception:
        logger.exception("Failed to write %s to %s", RESULT_FILENAME, results_url)
