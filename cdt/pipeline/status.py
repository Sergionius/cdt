"""Status payload assembly, secret redaction and atomic persistence.

Builds the legacy status payload from PipelineContext data, applies secret
redaction (including recursive checkpoint-key redaction with the
``restorable=False`` rule) and writes main and mirror status files atomically.
The context stays the single source of state: the payload snapshot must be
built while the caller holds the context status lock. This module must not
import runner, executor or CLI modules: the context import is type-only.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..redaction import SecretRedactor
from .timing import _now

if TYPE_CHECKING:
    from .context import PipelineContext


def build_status_payload(ctx: "PipelineContext", status: str) -> dict[str, Any]:
    """Snapshot context fields into the legacy status payload shape."""
    return {
        "schema_version": 1,
        "recovery_evidence": dict(ctx.recovery_evidence),
        "values_state": ctx.values_checkpoint(),
        "run_id": ctx.run_id,
        "status": status,
        "pipeline": ctx.pipeline_name,
        "current_step": ctx.current_step,
        "completed_steps": list(ctx.completed_steps),
        "skipped_steps": list(ctx.skipped_steps),
        "step_decisions": dict(ctx.step_decisions),
        "step_attempts": {step_id: dict(entry) for step_id, entry in ctx.step_attempts.items()},
        "build_timings": {step_id: dict(entry) for step_id, entry in ctx.build_timings.items()},
        "failed_step": ctx.failed_step,
        "error": ctx.error,
        "running_steps": list(ctx.running_steps),
        "parallel_completed": list(ctx.parallel_completed),
        "parallel_failed": list(ctx.parallel_failed),
        "artifacts": [artifact.to_json(name) for name, artifact in sorted(ctx.artifacts.items())],
        "inputs": dict(ctx.inputs),
        "old_version": ctx.old_version,
        "new_version": ctx.new_version,
        "release_results": dict(ctx.release_results),
        "rolled_back": ctx.rolled_back,
        "started_at": ctx.started_at,
        "finished_at": ctx.finished_at,
        "updated_at": _now(),
    }


def _redact_checkpoint(redactor: SecretRedactor, value: Any) -> Any:
    """Recursively redact checkpoint keys and values: plugin keys can carry secrets."""
    if isinstance(value, dict):
        return {redactor.redact(key): _redact_checkpoint(redactor, item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_checkpoint(redactor, item) for item in value]
    return redactor.redact_data(value)


def sanitize_status_payload(payload: dict[str, Any], redactor: SecretRedactor) -> dict[str, Any]:
    """Return a secret-safe copy of the payload with a redacted values checkpoint."""
    sanitized = redactor.redact_data(payload)
    checkpoint = payload["values_state"]
    safe_checkpoint = _redact_checkpoint(redactor, checkpoint)
    # Checkpoint keys are redacted too; content changed by redaction is no
    # longer restorable and must not be presented as such on resume.
    safe_checkpoint["restorable"] = safe_checkpoint == checkpoint
    sanitized["values_state"] = safe_checkpoint
    return sanitized


def write_status_files(
    payload: dict[str, Any],
    redactor: SecretRedactor,
    status_file: Path,
    mirror_status_file: Path | None,
) -> None:
    """Serialize once and atomically write the main and mirror status files."""
    sanitized = sanitize_status_payload(payload, redactor)
    serialized = json.dumps(sanitized, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    paths = [status_file]
    if mirror_status_file is not None and mirror_status_file != status_file:
        paths.append(mirror_status_file)
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(serialized, encoding="utf-8")
        tmp.replace(path)
