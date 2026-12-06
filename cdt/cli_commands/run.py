"""Root run command: flag and input validation, confirmation, capture preflight and presentation."""

from pathlib import Path

import typer

from ..capture_run import _CAPTURE_CHILD_FLAG, run_captured_pipeline
from ..config import _load_project_env, _set_ui_mode
from ..foreground_run import ForegroundCaptureError, require_posix_capture
from ..orca_status import report as report_orca_status
from ..pipeline.config import load_pipeline_config, parse_pipeline_inputs, validate_pipeline_inputs
from ..pipeline.executor import PipelineExecutionError
from ..pipeline.runner import run_configured_pipeline
from .common import _confirmation_required
from .pipeline import _pipeline_plan


def run_pipeline(
    name: str = typer.Argument(..., help="Pipeline name from cdt.yaml"),
    id: list[str] = typer.Option([], "--id", help="Repeatable: --id A --id B"),
    input: list[str] = typer.Option([], "--input", help="Repeatable pipeline input: --input KEY=VALUE"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show pipeline plan without executing steps"),
    status_file: Path | None = typer.Option(None, "--status-file", help="Write machine-readable run status JSON"),
    resume_from: str | None = typer.Option(None, "--resume-from", help="Resume execution from this top-level step"),
    skip_completed: bool = typer.Option(
        False,
        "--skip-completed",
        help="Skip steps already completed in a status file",
    ),
    resume_status_file: Path | None = typer.Option(
        None,
        "--resume-status-file",
        help="Read previous run status JSON for --resume-from or --skip-completed",
    ),
    confirm: str | None = typer.Option(None, "--confirm", help="Exact pipeline name required for production"),
    run_id: str | None = typer.Option(None, "--run-id", help="Use an existing CDT run id", hidden=True),
    capture_output: bool = typer.Option(
        False,
        "--capture-output",
        help="Foreground run that shows and saves the redacted combined output (POSIX only, no stdin)",
    ),
    capture_child: bool = typer.Option(False, "--capture-child", hidden=True),
):
    """Run a pipeline from cdt.yaml."""
    cwd = Path.cwd()
    inputs = parse_pipeline_inputs(input)
    if dry_run:
        _pipeline_plan(cwd, name, json_output=False, inputs=inputs)
        return
    _validate_capture_flags(capture_output, capture_child, run_id)
    config = load_pipeline_config(cwd)
    _validate_inputs(config, name, inputs)
    if capture_output and confirm is None and _confirmation_required(config, name, confirm):
        raise typer.BadParameter(f"Captured runs cannot prompt: production pipeline '{name}' requires --confirm {name}")
    _confirm_pipeline_risk(config, name, confirm)
    env = _load_project_env(cwd)
    _set_ui_mode(env)
    if capture_output:
        try:
            require_posix_capture()
        except ForegroundCaptureError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        report_orca_status("working", name)
        succeeded = False
        try:
            outcome = run_captured_pipeline(
                cwd,
                env,
                name,
                ids=id,
                inputs=inputs,
                status_file=status_file,
                resume_from=resume_from,
                skip_completed=skip_completed,
                resume_status_file=resume_status_file,
                confirm=confirm,
            )
            succeeded = outcome.exit_code == 0
            if outcome.error is not None:
                typer.echo(f"Error: {outcome.error}", err=True)
            if outcome.warning is not None:
                typer.echo(f"Warning: {outcome.warning}", err=True)
            if outcome.run_id is not None:
                typer.echo(f"Run: {outcome.run_id}")
            if outcome.exit_code != 0:
                raise typer.Exit(code=outcome.exit_code)
            return
        finally:
            report_orca_status("done", name, failed=not succeeded)
    # The mode is decided by explicit flags: --capture-child marks the supervised
    # capture child, --run-id alone marks the detached worker child, and neither
    # means an ordinary direct run. Run-id presence alone is never the source.
    direct_run = run_id is None and not capture_child
    if direct_run:
        report_orca_status("working", name)
    succeeded = False
    try:
        completed_run_id = run_configured_pipeline(
            cwd,
            env,
            name,
            ids=id,
            inputs=inputs,
            status_file=status_file,
            resume_from=resume_from,
            skip_completed=skip_completed,
            resume_status_file=resume_status_file,
            run_id=run_id,
            detached=run_id is not None,
            capture_child=capture_child,
        )
        succeeded = True
    except PipelineExecutionError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    finally:
        if direct_run:
            report_orca_status("done", name, failed=not succeeded)
    if completed_run_id is not None and direct_run:
        typer.echo(f"Run: {completed_run_id}")


def _validate_capture_flags(capture_output: bool, capture_child: bool, run_id: str | None) -> None:
    """Reject impossible capture flag combinations before any run record exists."""
    if capture_child:
        if capture_output:
            raise typer.BadParameter(
                "Recursive foreground capture is not supported: "
                f"{_CAPTURE_CHILD_FLAG} cannot be combined with --capture-output"
            )
        if run_id is None:
            raise typer.BadParameter(f"Internal {_CAPTURE_CHILD_FLAG} requires an existing --run-id")
        return
    if capture_output and run_id is not None:
        raise typer.BadParameter(
            "--capture-output creates its own foreground run record and cannot be combined with --run-id"
        )


def _validate_inputs(config, name: str, inputs: dict[str, str]) -> None:
    pipeline = config.pipelines.get(name)
    if pipeline is not None:
        validate_pipeline_inputs(pipeline, inputs)


def _confirm_pipeline_risk(config, name: str, confirm: str | None) -> None:
    if not _confirmation_required(config, name, confirm):
        return
    if confirm is not None:
        raise typer.BadParameter(f"Production pipeline '{name}' requires --confirm {name}")
    entered = typer.prompt(f"Pipeline '{name}' is production. Enter the pipeline name to continue")
    if entered != name:
        raise typer.BadParameter(f"Production pipeline '{name}' was not confirmed")
