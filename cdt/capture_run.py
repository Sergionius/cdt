"""Foreground capture orchestration: the supervisor side of ``--capture-output``.

This module owns the captured run itself: creating the capture run record,
building the manifest command and the child argv, starting the supervised
child through :mod:`cdt.foreground_run` and finalizing the record once the
child can no longer write. It never raises ``typer.Exit``: the caller
receives a :class:`CapturedRunOutcome` with the run id, the exit code and
capture-side diagnostics, and keeps user presentation, Orca notifications,
flag validation and production confirmation on the CLI side.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .foreground_run import ForegroundCaptureError, ForegroundCaptureResult, build_child_command, run_captured_child
from .redaction import SecretRedactor
from .retention import auto_prune_after_run
from .runs import (
    RUN_SCHEMA_VERSION,
    RunPaths,
    acquire_run_lock,
    create_run,
    now,
    project_lock,
    read_json,
    release_run_lock,
    write_exit_code,
    write_json_atomic,
    write_text_atomic,
)

_CAPTURE_CHILD_FLAG = "--capture-child"
_TERMINAL_RUN_STATUSES = {"success", "failed", "cancelled", "blocked"}
_INCOMPLETE_CAPTURE_WARNING = "foreground capture was incomplete; the run is not reported as a success"


@dataclass(frozen=True)
class CapturedRunOutcome:
    """Outcome of one supervised capture run, for the caller to present.

    ``run_id`` is the finalized record; ``error`` carries a startup failure
    diagnostic and ``warning`` a capture-side problem that must be shown
    even when the pipeline itself succeeded. ``exit_code`` is the finalized
    exit code of the run.
    """

    run_id: str | None
    exit_code: int
    error: str | None = None
    warning: str | None = None


def run_captured_pipeline(
    cwd: Path,
    env: dict[str, str],
    name: str,
    *,
    ids: list[str],
    inputs: dict[str, str],
    status_file: Path | None,
    resume_from: str | None,
    skip_completed: bool,
    resume_status_file: Path | None,
    confirm: str | None,
) -> CapturedRunOutcome:
    """Supervise one captured foreground child CDT run and finalize its record.

    The caller has already validated the flag combination, the pipeline
    inputs and the production confirmation, and owns every user-facing
    notification; this function creates the record, supervises the child and
    finalizes the record, then reports the outcome.
    """
    lifecycle = None
    captured_run_id: str | None = None
    try:
        paths = create_run(
            cwd,
            name,
            ids=ids,
            command=_capture_manifest_command(
                name,
                ids=ids,
                inputs=inputs,
                status_file=status_file,
                resume_from=resume_from,
                skip_completed=skip_completed,
                resume_status_file=resume_status_file,
                confirm=confirm,
            ),
            detached=False,
            inputs=inputs,
            env=env,
            capture_output=True,
        )
        # The supervisor owns the live pid and the final exit code; the child
        # writes only the pipeline status and artifacts.
        write_text_atomic(paths.pid, f"{os.getpid()}\n")
        with project_lock(cwd):
            # The supervisor keeps the lifecycle lock until the final status and
            # exit code are written, so pruning cannot race the capture; the
            # supervised child never acquires it itself.
            lifecycle = acquire_run_lock(paths, timeout=0.0)
        captured_run_id = paths.run_id
        child_args = _capture_child_args(
            name,
            paths.run_id,
            ids=ids,
            inputs=inputs,
            status_file=status_file,
            resume_from=resume_from,
            skip_completed=skip_completed,
            resume_status_file=resume_status_file,
            confirm=confirm,
        )
        # Forced verbose transport lives only in the child environment: external
        # commands inherit stdout/stderr instead of pretty temp logs, so the
        # supervisor sees and saves their output. The parent keeps its own mode.
        child_env = {**env, "CDT_UI": "verbose"}
        try:
            result = run_captured_child(build_child_command(child_args), cwd=cwd, log_path=paths.log, env=child_env)
        except ForegroundCaptureError as exc:
            # Startup failure: the pipeline never executed; record a safe error.
            exit_code = _finalize_captured_run(env, paths, name, status_file, 1, str(exc))
            return CapturedRunOutcome(paths.run_id, exit_code, error=str(exc))
        # An incomplete capture never counts as a clean success: the whole
        # point of --capture-output is the saved, redacted combined output.
        exit_code = _finalize_captured_run(
            env, paths, name, status_file, _terminal_exit_code(result), None, capture_problems=result.capture_errors
        )
        warning = None if result.capture_ok else _INCOMPLETE_CAPTURE_WARNING
        return CapturedRunOutcome(paths.run_id, exit_code, warning=warning)
    finally:
        release_run_lock(lifecycle)
        if captured_run_id is not None:
            # The supervisor is the capture owner: after finalizing status, exit
            # code and log it runs the experimental auto-prune exactly once,
            # excluding the just-finished record from its own cleanup pass.
            auto_prune_after_run(cwd, captured_run_id)


def _capture_flags(
    *,
    inputs: dict[str, str],
    ids: list[str],
    status_file: Path | None,
    resume_from: str | None,
    skip_completed: bool,
    resume_status_file: Path | None,
    confirm: str | None,
) -> list[str]:
    """User-facing run options shared by the manifest command and the child argv."""
    flags: list[str] = []
    for input_name, input_value in inputs.items():
        flags.extend(["--input", f"{input_name}={input_value}"])
    for task_id in ids or []:
        flags.extend(["--id", task_id])
    if resume_from is not None:
        flags.extend(["--resume-from", resume_from])
    if skip_completed:
        flags.append("--skip-completed")
    if resume_status_file is not None:
        flags.extend(["--resume-status-file", str(resume_status_file)])
    if status_file is not None:
        flags.extend(["--status-file", str(status_file)])
    if confirm is not None:
        flags.extend(["--confirm", confirm])
    return flags


def _capture_manifest_command(
    name, *, ids, inputs, status_file, resume_from, skip_completed, resume_status_file, confirm
):
    command = ["cdt", "run", name, "--capture-output"]
    command.extend(
        _capture_flags(
            inputs=inputs,
            ids=ids,
            status_file=status_file,
            resume_from=resume_from,
            skip_completed=skip_completed,
            resume_status_file=resume_status_file,
            confirm=confirm,
        )
    )
    return command


def _capture_child_args(
    name, run_id, *, ids, inputs, status_file, resume_from, skip_completed, resume_status_file, confirm
):
    """Child argv tail: never --capture-output, always the hidden service flag."""
    args = ["run", name, "--run-id", run_id, _CAPTURE_CHILD_FLAG]
    args.extend(
        _capture_flags(
            inputs=inputs,
            ids=ids,
            status_file=status_file,
            resume_from=resume_from,
            skip_completed=skip_completed,
            resume_status_file=resume_status_file,
            confirm=confirm,
        )
    )
    return args


def _terminal_exit_code(result: ForegroundCaptureResult) -> int:
    """Report signal terminations using the conventional 128+signal exit code."""
    if result.exit_code < 0:
        return 128 - result.exit_code
    return result.exit_code


def _finalize_captured_run(
    env: dict[str, str],
    paths: RunPaths,
    name: str,
    status_file: Path | None,
    exit_code: int,
    startup_error: str | None,
    capture_problems: Sequence[str] = (),
) -> int:
    """Record a safe terminal outcome once the child can no longer write the files.

    The child is reaped at this point, so nothing competes for the run status
    or the user's mirror status file. A missing terminal status is recorded as
    a failure with a readable error instead of a fake success; already saved
    artifacts, completed steps and checkpoints are preserved untouched.

    ``capture_problems`` are the supervisor's capture-side failures. They never
    upgrade an existing failure and never let a child success stand: an
    incomplete capture fails the run with a safe error while keeping the
    child's progress, artifacts and non-success status untouched.
    """
    payload = read_json(paths.status) or {}
    if capture_problems:
        if exit_code == 0:
            exit_code = 1
        if payload.get("status") == "success":
            payload.update(
                {
                    "status": "failed",
                    "error": "Foreground capture was incomplete: " + "; ".join(capture_problems),
                    "finished_at": now(),
                    "updated_at": now(),
                }
            )
            sanitized = SecretRedactor.from_env(env).redact_data(payload)
            write_json_atomic(paths.status, sanitized)
            if status_file is not None and status_file != paths.status:
                write_json_atomic(status_file, sanitized)
    elif payload.get("status") not in _TERMINAL_RUN_STATUSES:
        if startup_error:
            message = startup_error
        elif exit_code == 0:
            exit_code = 1
            message = "CDT subprocess exited without writing a terminal status"
        else:
            message = f"CDT subprocess exited with code {exit_code} before writing a terminal status"
        payload.update(
            {
                "schema_version": RUN_SCHEMA_VERSION,
                "run_id": paths.run_id,
                "pipeline": payload.get("pipeline") or name,
                "status": "failed",
                "error": message,
                "finished_at": now(),
                "updated_at": now(),
            }
        )
        sanitized = SecretRedactor.from_env(env).redact_data(payload)
        write_json_atomic(paths.status, sanitized)
        if status_file is not None and status_file != paths.status:
            write_json_atomic(status_file, sanitized)
    write_exit_code(paths.exit, exit_code)
    return exit_code
