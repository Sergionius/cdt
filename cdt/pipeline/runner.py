"""Pipeline run orchestration: preparation, resume, lifecycle and execution.

``run_configured_pipeline`` coordinates the phases of a run: preparation
(``preparation.py``), run record and lifecycle resources, context creation,
resume restoration (``resume.py``), executor execution and rollback. The
resume selector is resolved before any run record exists; status restoration
runs afterwards, so resume failures still produce a current failed status.
"""

import os
from pathlib import Path

import typer

from ..redaction import SecretRedactor
from ..retention import auto_prune_after_run
from ..runner import CommandRunner
from ..runs import (
    RunOutputRecorder,
    acquire_run_lock,
    ensure_run,
    now,
    project_lock,
    release_run_lock,
    write_exit_code,
    write_text_atomic,
)
from ..runs import run_paths as run_paths_for_id
from .context import PipelineContext
from .executor import PipelineExecutionError, PipelineExecutor
from .preparation import PreparedPipeline, prepare_pipeline
from .resume import resolve_resume_selector, restore_resume_status


def run_configured_pipeline(
    cwd: Path,
    env: dict[str, str],
    name: str,
    ids: list[str] | None = None,
    runner: CommandRunner | None = None,
    status_file: Path | None = None,
    resume_from: str | None = None,
    skip_completed: bool = False,
    resume_status_file: Path | None = None,
    run_id: str | None = None,
    detached: bool = False,
    record_run: bool = True,
    capture_child: bool = False,
    inputs: dict[str, str] | None = None,
) -> str | None:
    if capture_child and run_id is None:
        raise typer.BadParameter("Foreground capture child runs require an existing run id")
    prepared: PreparedPipeline = prepare_pipeline(cwd, name, inputs)
    inputs = prepared.inputs
    steps = prepared.steps
    # The selector is resolved before any run record exists: an invalid
    # selector is a preflight error, not a failed run with a status file.
    resume_step_id = resolve_resume_selector(steps, resume_from) if resume_from is not None else None
    run_paths = None
    if record_run:
        command = ["cdt", "run", name]
        for input_name, input_value in inputs.items():
            command.extend(["--input", f"{input_name}={input_value}"])
        for task_id in ids or []:
            command.extend(["--id", task_id])
        if capture_child:
            # The supervised child must reuse the record created by the capture
            # supervisor, never create a second one for the same run.
            paths = run_paths_for_id(cwd, run_id)
            if not paths.root.exists():
                raise typer.BadParameter(f"Foreground capture child requires an existing run record: {run_id}")
            run_paths = paths
        else:
            run_paths = ensure_run(
                cwd,
                name,
                ids=ids,
                run_id=run_id,
                command=command,
                detached=detached,
                inputs=inputs,
                env=env,
            )
    # Direct runs tee CDT-owned output into the run log. Detached workers already
    # capture the combined subprocess stream, and the supervised capture child is
    # streamed by its foreground supervisor, so no recorder is installed there:
    # recorder, pid and exit files belong to the caller that owns the process.
    lifecycle_lock = None
    recorder: RunOutputRecorder | None = None
    if run_paths is not None and not detached and not capture_child:
        write_text_atomic(run_paths.pid, f"{os.getpid()}\n")
        with project_lock(cwd):
            # The direct owner holds the run lifecycle lock until the exit code
            # is written and the log is closed, so pruning cannot race the run.
            # The supervised capture child and the detached worker child never
            # acquire it themselves: their owning process already holds it.
            lifecycle_lock = acquire_run_lock(run_paths, timeout=0.0)
        recorder = RunOutputRecorder(run_paths.log, SecretRedactor.from_env(env))
        recorder.install()
    primary_status = run_paths.status if run_paths is not None else status_file
    mirror_status = status_file if run_paths is not None and status_file != primary_status else None
    ctx = PipelineContext(
        cwd=cwd,
        env=env,
        runner=runner or CommandRunner(),
        ids=ids or [],
        pipeline_name=name,
        inputs=inputs,
        status_file=primary_status,
        mirror_status_file=mirror_status,
        run_dir=run_paths.root if run_paths is not None else None,
        run_id=run_paths.run_id if run_paths is not None else run_id,
        skip_completed=skip_completed,
    )
    try:
        try:
            if resume_from or skip_completed:
                restore_resume_status(ctx, resume_status_file)
            # Recompute all conditions in the executor after resume input matching.
            # Saved decisions/skips are informational, never execution authority;
            # older status files need neither field.
            PipelineExecutor().run(steps, ctx, resume_from=resume_step_id)
        except BaseException as exc:
            if run_paths is not None and not capture_child:
                write_exit_code(run_paths.exit, 1)
            if recorder is not None:
                recorder.record_line(_terminal_failure_summary(exc))
            if ctx.finished_at is None:
                # Resume validation can fail before the executor writes a status.
                ctx.error = ctx.redact(_terminal_failure_summary(exc))
                ctx.finished_at = now()
                ctx.write_status("failed")
            _rollback_release_files(ctx)
            raise
        else:
            if run_paths is not None and not capture_child:
                write_exit_code(run_paths.exit, 0)
    finally:
        if recorder is not None:
            recorder.close()
        release_run_lock(lifecycle_lock)
        if run_paths is not None and not detached and not capture_child:
            # The direct owner is the only pipeline execution that triggers the
            # experimental auto-prune. It runs exactly once, after the status,
            # exit code and log are final, on success and on failure, and never
            # changes the run's own outcome; supervised capture children and
            # detached worker children finalize records their owners prune.
            auto_prune_after_run(cwd, run_paths.run_id)
    return run_paths.run_id if run_paths is not None else None


def _rollback_release_files(ctx: PipelineContext) -> None:
    """Restore snapshotted release files when a run fails before the release commit."""
    if not ctx.rollback_pending:
        return
    restored = ctx.perform_rollback()
    typer.echo(
        f"==> Rolled back {len(restored)} release file(s) to their pre-release state before the release commit",
        err=True,
    )
    ctx.write_status("failed")


def _terminal_failure_summary(exc: BaseException) -> str:
    """Readable terminal summary recorded into the run log before re-raising."""
    if isinstance(exc, PipelineExecutionError):
        return exc.message
    detail = str(exc).strip()
    if not detail:
        return f"CDT run failed: {type(exc).__name__}"
    return f"CDT run failed: {type(exc).__name__}: {detail}"


def _restore_resume_status(ctx: PipelineContext, status_file: Path | None) -> None:
    """Compatible wrapper for tests; the implementation lives in ``resume.py``."""
    restore_resume_status(ctx, status_file)
