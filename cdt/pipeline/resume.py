"""Resume support: selector resolution and saved-status restoration.

Owns the resume pieces that live outside the executor: resolving a
``--resume-from`` selector against the configured runtime tree (flattening,
ambiguous names, ``name@id`` selectors) and restoring a resume JSON status
file with validation of restored inputs, step ids, artifacts and the values
checkpoint. Errors keep raising ``typer.BadParameter``; the runner calls
status restoration after the run record is created, so resume failures still
produce a current status file and diagnostics.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

from ..artifacts import BuildArtifact

if TYPE_CHECKING:
    from .context import PipelineContext


def resolve_resume_selector(steps: Sequence[Any], selector: str) -> str:
    """Resolve a ``--resume-from`` selector to a stable step id."""
    all_steps = list(_flatten_steps(steps))
    by_id = {_step_id(step): step for step in all_steps}
    if selector in by_id:
        return selector

    if _is_step_id(selector):
        raise typer.BadParameter(f"Unknown resume step id: {selector}")

    if "@" in selector:
        name, step_id = selector.rsplit("@", 1)
        try:
            step = by_id[step_id]
        except KeyError as exc:
            raise typer.BadParameter(f"Unknown resume step id: {step_id}") from exc
        actual_name = _step_name(step)
        if actual_name != name:
            raise typer.BadParameter(f"Resume selector {selector} does not match step {step_id} {actual_name}.")
        return step_id

    matches = [_step_id(step) for step in all_steps if _step_name(step) == selector]
    if not matches:
        raise typer.BadParameter(f"Unknown resume step: {selector}")
    if len(matches) > 1:
        joined = ", ".join(matches)
        qualified = ", ".join(f"{selector}@{step_id}" for step_id in matches)
        raise typer.BadParameter(
            f"Ambiguous resume step: {selector} matches step ids {joined}. Use {joined}, {qualified}."
        )
    return matches[0]


def restore_resume_status(ctx: PipelineContext, status_file: Path | None) -> None:
    """Load a resume status file into the context, validating compatibility."""
    if status_file is None:
        raise typer.BadParameter("Resume requires --resume-status-file. --status-file only writes the new run status.")
    if not status_file.exists():
        raise typer.BadParameter(f"Resume status file not found: {status_file}")
    try:
        payload = json.loads(status_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"Invalid resume status JSON: {status_file}") from exc
    if not isinstance(payload, dict):
        raise typer.BadParameter(f"Invalid resume status JSON: {status_file}")

    raw_completed_steps = payload.get("completed_steps", [])
    if not isinstance(raw_completed_steps, list):
        raise typer.BadParameter("Resume status completed_steps must be a list")
    completed_steps = [step for step in raw_completed_steps if isinstance(step, str)]
    _validate_resume_step_ids(completed_steps)
    ctx.completed_steps = completed_steps
    if "values_state" in payload:
        ctx.restore_values(payload["values_state"])
    raw_inputs = payload.get("inputs")
    saved_inputs = _validate_resume_inputs(raw_inputs)
    if saved_inputs != ctx.inputs:
        raise typer.BadParameter(
            "Resume inputs do not match the original run: "
            f"original inputs: {saved_inputs or {}}, current inputs: {ctx.inputs or {}}. "
            "A release cannot be continued with different inputs."
        )
    ctx.old_version = payload.get("old_version") if isinstance(payload.get("old_version"), str) else None
    ctx.new_version = payload.get("new_version") if isinstance(payload.get("new_version"), str) else None
    artifacts = payload.get("artifacts", [])
    if not isinstance(artifacts, list):
        raise typer.BadParameter("Resume status artifacts must be a list")
    for artifact_payload in artifacts:
        if not isinstance(artifact_payload, dict) or not isinstance(artifact_payload.get("name"), str):
            continue
        artifact = BuildArtifact.from_json(artifact_payload)
        if not artifact.path.exists():
            raise typer.BadParameter(f"Resume artifact does not exist: {artifact.path}")
        ctx.artifacts[artifact_payload["name"]] = artifact


def _validate_resume_inputs(raw_inputs: Any) -> dict[str, str]:
    if raw_inputs is None:
        return {}
    if not isinstance(raw_inputs, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in raw_inputs.items()
    ):
        raise typer.BadParameter("Resume status inputs must be a mapping of strings")
    return dict(raw_inputs)


def _validate_resume_step_ids(step_ids: list[str]) -> None:
    if all(_is_step_id(step_id) for step_id in step_ids):
        return
    raise typer.BadParameter(
        "Resume status file uses step names from an older CDT version. "
        "Current CDT requires step ids because duplicate names are ambiguous. "
        "Rerun without --skip-completed or recreate the status file."
    )


def _is_step_id(value: str) -> bool:
    return re.fullmatch(r"\d+(?:/\d+)*", value) is not None


def _flatten_steps(steps: Sequence[Any]):
    for step in steps:
        yield step
        children = getattr(step, "steps", None)
        if isinstance(children, Sequence):
            yield from _flatten_steps(children)


def _step_id(step: Any) -> str:
    return str(getattr(step, "step_id", None) or _step_name(step))


def _step_name(step: Any) -> str:
    return str(getattr(step, "name", step.__class__.__name__))
