"""Sandbox invoker: runs workflows from a pixi-pack tarball with results upload.

This invoker composes :class:`~wt_invokers.mixins.PixiUnpackMixin` and
:class:`~wt_invokers.mixins.UploadResultsArchiveMixin` on top of
:class:`~wt_invokers.abstract.AbstractInvoker` so that a single ``run()`` /
``wait()`` cycle downloads and activates a pixi-pack environment, executes
the workflow, and then uploads the results archive — all from Python.

The invoker itself is not sandboxed; its interface is just constrained enough
(two external URLs: environment in, results out) for downstream deployments
to enforce network and filesystem isolation via container sandboxing,
egress proxies, etc.

A ``[project.scripts]`` console entry point ``wt-invokers.sandbox`` calls
:func:`main` in this module, which is the ENTRYPOINT of the sandbox Docker
image.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from rattler import MatchSpec

from .abstract import AbstractInvoker
from .exceptions import InvocationTimeoutError
from .failure_result import write_failure_result_if_missing
from .mixins import PixiUnpackMixin, UploadResultsArchiveMixin
from .utils import validate_environment_tar_digest, yaml_to_json


@dataclass
class SandboxInvoker(PixiUnpackMixin, UploadResultsArchiveMixin, AbstractInvoker):
    """Invoker with a minimal network/filesystem interface for sandboxed deployments.

    This invoker is not itself sandboxed. Its interface is deliberately
    constrained to just two external URLs (``environment_tar_url`` for input,
    ``results_upload_url`` for output), which facilitates downstream
    deployments that enforce actual network and filesystem isolation (e.g.
    behind an egress proxy with restricted outbound access). Those
    deployments are responsible for enforcing the sandbox; this invoker just
    provides the minimal interface that simplifies sandboxing.

    Attributes:
        matchspec: Rattler MatchSpec specifying the workflow package
        work_dir: Working directory for unpacking the environment and running
            the workflow. Defaults to ``WT_INVOKERS__SANDBOX_INVOKER__WORK_DIR``
            env var or ``/work``.
        terminate_grace_seconds: How long a timed-out child gets between SIGTERM
            and SIGKILL to flush its spans. Defaults to
            ``WT_INVOKERS__SUBPROCESS__TERMINATE_GRACE_SECONDS`` or 10.

    Examples:
        Running a workflow locally against a file:// environment tarball:

        >>> from rattler import MatchSpec
        >>> invoker = SandboxInvoker(  # doctest: +SKIP
        ...     matchspec=MatchSpec("my-workflow>=1.0.0"),
        ...     work_dir="/tmp/sandbox",
        ... )
    """

    work_dir: str = field(
        default_factory=lambda: os.environ.get(
            "WT_INVOKERS__SANDBOX_INVOKER__WORK_DIR", "/work"
        )
    )
    terminate_grace_seconds: float = field(
        default_factory=lambda: float(
            os.environ.get("WT_INVOKERS__SUBPROCESS__TERMINATE_GRACE_SECONDS", "10")
        )
    )

    async def is_installed(self) -> bool:
        """Workflow is in the pixi-pack tarball, always effectively installed."""
        return True

    async def install(self) -> None:
        """Not supported — the workflow must ship inside the tarball."""
        raise NotImplementedError(
            "SandboxInvoker does not support dynamic install; the workflow "
            "must be bundled in the pixi-pack environment tarball."
        )

    @property
    def is_waitable(self) -> bool:
        """Sandbox subprocess can be waited on."""
        return True

    def _workflow_name(self) -> str:
        name = self.matchspec.name
        if name is None:
            raise ValueError("MatchSpec must have a package name")
        return str(name.normalized)

    async def _run(
        self,
        workflow_run_id: str,  # noqa: ARG002  # interface compatibility — sandbox doesn't use the run id
        config_text: str,
        results_url: str,
        execution_mode: str,
        mock_io: bool,
        otel_exporter: str | None = None,
        otel_console_exporter_dst: str | None = None,
        extra_env: dict[str, str] | None = None,
        lithops_config_text: str | None = None,  # noqa: ARG002  # interface compatibility — sandbox doesn't run lithops
        **kwargs: Any,  # noqa: ARG002, ANN401  # interface compatibility — abstract base passes through subclass-specific kwargs
    ) -> None:
        """Start the workflow subprocess after pixi-unpack has activated the env.

        The ``PixiUnpackMixin`` pre-run hook is responsible for populating
        ``self.run_state["activate_path"]``. This method sources that
        activation script then execs the bundled workflow binary using a
        POSIX-``sh`` wrapper with positional arguments so no field is ever
        interpolated into a shell string (no quoting / escaping concerns).
        """
        config_as_json = yaml_to_json(text=config_text)
        workflow_name = self._workflow_name()

        activate_path = self.run_state.get("activate_path")
        if not activate_path:
            raise RuntimeError(
                "activate_path not set in run_state; PixiUnpackMixin._pre_run "
                "must have run first"
            )

        mock_flag = "--mock-io" if mock_io else "--no-mock-io"
        # `sh -c` wrapper: trailing args bind to $1..$N so nothing is spliced
        # into a shell string. The literal "sh" is the conventional $0 placeholder;
        # it surfaces as the prefix on wrapper-level error messages.
        cmd = [
            "sh",
            "-c",
            '. "$1" && shift && exec "$@"',
            "sh",
            activate_path,
            workflow_name,
            "run",
            "--config-json",
            config_as_json,
            "--execution-mode",
            execution_mode,
            mock_flag,
        ]
        if otel_exporter:
            cmd += ["--otel-exporter", otel_exporter]
        if otel_console_exporter_dst:
            cmd += ["--otel-console-exporter-dst", otel_console_exporter_dst]

        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        env[self.results_env_var] = results_url

        self.run_state["process"] = subprocess.Popen(  # noqa: ASYNC220, S603  # static-shape argv; sandbox owns process lifetime
            cmd,
            shell=False,
            env=env,
            cwd=self.work_dir,
        )

    async def _wait(
        self,
        timeout: float | None = None,  # noqa: ASYNC109  # mirrors abstract _wait signature
        error_msg: str | None = None,
    ) -> int:
        process: subprocess.Popen[bytes] | None = self.run_state.get("process")
        if process is None:
            raise RuntimeError("Process not started. Call run() first.")
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as e:
            _terminate_then_kill(process, self.terminate_grace_seconds)
            raise InvocationTimeoutError(error_msg or str(e)) from e
        results_url = self.run_args.get("results_url")
        # Ahead of _post_run, so a results archive carries the result too.
        if returncode != 0 and results_url:
            await write_failure_result_if_missing(results_url, returncode)
        return returncode

    async def check_output(self, command: list[str], stdin: str | None = None) -> str:
        """Sandbox invocations do not support driver-side introspection."""
        raise NotImplementedError(
            "SandboxInvoker does not support check_output; the workflow "
            "runs inside a sandboxed container and its environment is not "
            "reachable from the driver process."
        )


def _terminate_then_kill(
    process: subprocess.Popen[bytes], grace_seconds: float
) -> None:
    # The `sh -c '. activate && exec …'` wrapper execs into the CLI, so SIGTERM
    # reaches its handler and span flush without needing a process group.
    process.terminate()
    try:
        process.wait(grace_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wt-invokers.sandbox",
        description=(
            "Run a workflow inside a sandboxed environment: download a pixi-pack "
            "tarball, execute the workflow, upload the results archive."
        ),
    )
    p.add_argument(
        "--matchspec",
        required=True,
        help="Rattler matchspec for the workflow",
    )
    p.add_argument("--workflow-run-id", required=True)
    p.add_argument("--environment-tar-url", required=True)
    p.add_argument(
        "--environment-tar-digest",
        required=True,
        help=(
            "Expected sha256 digest of the environment tarball, formatted as "
            "'sha256:<64 hex chars>'. The downloaded environment.tar is verified "
            "against this before unpacking; on mismatch the run fails before "
            "unpacking, raising and exiting non-zero (no result.json written)."
        ),
    )
    # Effectively required unless --dangerously-skip-results-archive-upload is
    # passed; requiredness is enforced post-parse in main() so the error
    # message can reference the skip flag.
    p.add_argument("--results-upload-url", default=None)
    p.add_argument(
        "--results-url",
        default="file:///results",
        help="Local directory URL for workflow outputs (file://)",
    )
    p.add_argument(
        "--dangerously-skip-results-archive-upload",
        dest="skip_results_archive_upload",
        action="store_true",
        default=False,
        help=(
            "Skip the post-run results archive upload. Requires --results-url "
            "to be set to a real destination (not the default file:///results) "
            "and is mutually exclusive with --results-upload-url."
        ),
    )
    p.add_argument("--config-json", required=True)
    p.add_argument(
        "--execution-mode",
        default="sequential",
        choices=["sequential", "parallel", "async"],
    )
    p.add_argument("--mock-io", dest="mock_io", action="store_true")
    p.add_argument("--no-mock-io", dest="mock_io", action="store_false")
    p.set_defaults(mock_io=False)
    p.add_argument("--otel-exporter", default=None)
    p.add_argument("--otel-console-exporter-dst", default=None)
    return p


async def _amain(args: argparse.Namespace) -> int:
    """Run the sandbox invoker end-to-end and return its exit code."""
    # Ensure the local results dir exists so the workflow can write into it.
    results_parsed = urlparse(args.results_url)
    if results_parsed.scheme in ("file", ""):
        Path(url2pathname(results_parsed.path)).mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240  # local mkdir; fast metadata op

    invoker = SandboxInvoker(matchspec=MatchSpec(args.matchspec))
    await invoker.run(
        workflow_run_id=args.workflow_run_id,
        config_text=args.config_json,
        results_url=args.results_url,
        execution_mode=args.execution_mode,
        mock_io=args.mock_io,
        otel_exporter=args.otel_exporter,
        otel_console_exporter_dst=args.otel_console_exporter_dst,
        environment_tar_url=args.environment_tar_url,
        environment_tar_digest=args.environment_tar_digest,
        results_upload_url=args.results_upload_url,
        skip_results_archive_upload=args.skip_results_archive_upload,
    )
    return await invoker.wait()


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: parse args, run the sandbox invoker, exit with its code."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        validate_environment_tar_digest(args.environment_tar_digest)
    except ValueError as e:
        parser.error(str(e))
    if not args.skip_results_archive_upload:
        if args.results_upload_url is None:
            parser.error(
                "--results-upload-url is required unless "
                "--dangerously-skip-results-archive-upload is passed"
            )
    else:
        if args.results_upload_url is not None:
            parser.error(
                "--results-upload-url is mutually exclusive with "
                "--dangerously-skip-results-archive-upload"
            )
        if args.results_url == "file:///results":
            parser.error(
                "--dangerously-skip-results-archive-upload requires --results-url "
                "to point at a real destination, not the staging default "
                "file:///results"
            )
    return asyncio.run(_amain(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
