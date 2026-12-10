"""Pipeline run orchestration: preparation, resume, lifecycle and execution.

``run_configured_pipeline`` coordinates the phases of a run in order:
preparation (``preparation.py``), run record and lifecycle ownership
(``lifecycle.py``), context creation, resume restoration (``resume.py``),
executor execution and rollback. The resume selector is resolved before any
run record exists; status restoration runs afterwards, so resume failures
still produce a current failed status.
"""

from pathlib import Path

import typer

from ..recovery_evidence import config_digest, recovery_evidence
from ..runner import CommandRunner
from ..runs import now
from .context import PipelineContext
from .executor import PipelineExecutionError, PipelineExecutor
from .lifecycle import acquire_ownership, finalize_exit_code, prepare_run_record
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
    before = config_digest(cwd)
    prepared: PreparedPipeline = prepare_pipeline(cwd, name, inputs)
    evidence = recovery_evidence(cwd, before, resumed=bool(resume_from or skip_completed))
    inputs = prepared.inputs
    steps = prepared.steps
    # The selector is resolved before any run record exists: an invalid
    # selector is a preflight error, not a failed run with a status file.
    resume_step_id = resolve_resume_selector(steps, resume_from) if resume_from is not None else None
    command = None
    if record_run:
        command = ["cdt", "run", name]
        for input_name, input_value in inputs.items():
            command.extend(["--input", f"{input_name}={input_value}"])
        for task_id in ids or []:
            command.extend(["--id", task_id])
    run_paths = prepare_run_record(
        cwd,
        name,
        record_run=record_run,
        ids=ids,
        run_id=run_id,
        command=command,
        detached=detached,
        capture_child=capture_child,
        inputs=inputs,
        env=env,
    )
    ownership = acquire_ownership(cwd, run_paths, env=env, detached=detached, capture_child=capture_child)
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
        recovery_evidence=evidence,
    )
    try:
        if resume_from or skip_completed:
            restore_resume_status(ctx, resume_status_file)
        # Recompute all conditions in the executor after resume input matching.
        # Saved decisions/skips are informational, never execution authority;
        # older status files need neither field.
        PipelineExecutor().run(steps, ctx, resume_from=resume_step_id)
    except BaseException as exc:
        finalize_exit_code(run_paths, 1, capture_child=capture_child)
        if ownership is not None:
            ownership.record_log_line(_terminal_failure_summary(exc))
        if ctx.finished_at is None:
            # Resume validation can fail before the executor writes a status.
            ctx.error = ctx.redact(_terminal_failure_summary(exc))
            ctx.finished_at = now()
            ctx.write_status("failed")
        _rollback_release_files(ctx)
        raise
    else:
        finalize_exit_code(run_paths, 0, capture_child=capture_child)
    finally:
        # The owner releases its resources only after the status, exit code and
        # log are final; retention runs last and never changes the outcome.
        if ownership is not None:
            ownership.release()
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
