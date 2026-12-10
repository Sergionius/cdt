"""Read-only recovery diagnostics and presentation."""

from pathlib import Path

import typer

from ..config import _load_project_env
from ..recovery import diagnose_recovery
from .common import _echo_json


def recover_run(
    run_id: str | None = typer.Argument(None, help="Recorded run id; defaults to the newest run"),
    pipeline: str | None = typer.Option(None, "--pipeline", help="Select the newest run of this pipeline"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable recovery advice"),
):
    """Explain a failed run and suggest continuation only when evidence permits. Never execute it."""
    cwd = Path.cwd()
    payload = diagnose_recovery(cwd, _load_project_env(cwd), run_id=run_id, pipeline=pipeline)
    if json_output:
        _echo_json(payload)
    else:
        typer.echo(f"Recovery: {payload['status']}")
        typer.echo(f"Run: {payload['run_id'] or 'not found'} | Pipeline: {payload['pipeline'] or 'unknown'}")
        typer.echo(f"Run status: {payload['run_status'] or 'unknown'} | Exit code: {payload['exit_code']}")
        typer.echo(f"Completed: {', '.join(payload['completed_steps']) or 'none'}")
        if payload["failed_step"] is not None:
            typer.echo(f"Failed step: {payload['failed_step']}")
        if payload["error"]:
            typer.echo(f"Error: {payload['error']}")
        for blocker in payload["blockers"]:
            typer.echo(f"Blocked [{blocker['code']}]: {blocker['message']}")
        for step in payload["remaining_steps"]:
            typer.echo(f"Remaining: {step['step_id']} {step['name']}")
        if payload["command"]:
            typer.echo(f"Suggested command (not executed):\n{payload['command']}")
        if payload["requires_confirmation"]:
            typer.echo("Production confirmation is still required; no --confirm flag was added.")
        for warning in payload["warnings"]:
            typer.echo(f"Note: {warning}")
    if payload["status"] == "blocked":
        raise typer.Exit(code=1)
