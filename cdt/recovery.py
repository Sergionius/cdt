"""Conservative, read-only recovery advice. No step or plugin execution."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Any, TypeGuard, cast

from . import __version__
from .pipeline.conditions import evaluate_condition
from .pipeline.config import load_pipeline_config, validate_pipeline_inputs
from .pipeline.context import PipelineContext
from .pipeline.resume import restore_resume_status
from .pipeline.specs import StepSpec
from .recovery_evidence import config_digest
from .redaction import SecretRedactor
from .runner import CommandRunner
from .runs import _git_value, read_json, resolve_run

# Explicit observations, not the broad risk="safe" label (which also includes
# notifications and arbitrary pytest code). Never infer repeatability from risk.
_REPEATABLE_OBSERVATIONS = frozenset({"python.ruff_check", "github.wait_release", "release.require_version_available"})


class _Blocked(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message


def _require(condition: bool, code: str, message: str) -> None:
    if not condition:
        raise _Blocked(code, message)


def _strings(value: Any) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _mapping(value: Any) -> TypeGuard[dict[str, str]]:
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


def diagnose_recovery(
    cwd: Path, env: dict[str, str], *, run_id: str | None = None, pipeline: str | None = None
) -> dict[str, Any]:
    """Return advice only. A blocked report deliberately contains no runnable argv."""
    report: dict[str, Any] = {
        "schema_version": 1,
        "status": "blocked",
        "run_id": run_id,
        "pipeline": pipeline,
        "run_status": None,
        "exit_code": None,
        "completed_steps": [],
        "failed_step": None,
        "error": None,
        "remaining_steps": [],
        "blockers": [],
        "command": None,
        "argv": None,
        "requires_confirmation": False,
        "warnings": [
            "Advice checks saved local state, not external services or arbitrary source/environment changes.",
            "Recheck immediately before continuing; remaining steps can have side effects.",
        ],
    }
    redactor = SecretRedactor.from_env(env)
    try:
        _diagnose(cwd, env, run_id, pipeline, report, redactor)
    except _Blocked as exc:
        report["blockers"].append({"code": exc.code, "message": exc.message})
    except Exception:
        # Do not expose parser errors containing configuration values or turn a
        # malformed historical record into a traceback / optimistic suggestion.
        report["blockers"].append(
            {"code": "invalid_record", "message": "Cannot validate this run; inspect it manually."}
        )
    if report["blockers"]:
        report.update(status="blocked", command=None, argv=None)
    return redactor.redact_data(report)


def _diagnose(
    cwd: Path,
    env: dict[str, str],
    run_id: str | None,
    pipeline: str | None,
    report: dict[str, Any],
    redactor: SecretRedactor,
) -> None:
    paths = resolve_run(cwd, run_id=run_id, pipeline=pipeline)
    if paths is None:
        raise _Blocked("run_not_found", "No matching recorded run was found.")
    _require(
        paths.root.resolve().parent == (cwd / ".cdt" / "runs").resolve()
        and not any(p.is_symlink() for p in (paths.root, paths.manifest, paths.status, paths.pid, paths.exit)),
        "unsafe_record_path",
        "Run record paths must stay inside this project's run directory without symlinks.",
    )
    manifest_bytes = paths.manifest.read_bytes()
    status_bytes = paths.status.read_bytes()
    manifest, saved = read_json(paths.manifest), read_json(paths.status)
    if not isinstance(manifest, dict) or not isinstance(saved, dict):
        raise _Blocked("invalid_record", "Missing or invalid run records.")
    name = manifest.get("pipeline")
    if not (
        isinstance(name, str)
        and bool(name)
        and saved.get("pipeline") == name
        and manifest.get("run_id") == saved.get("run_id") == paths.run_id
        and (pipeline is None or pipeline == name)
        and manifest.get("project_root") == str(cwd.resolve())
        and manifest.get("schema_version") == saved.get("schema_version") == 1
    ):
        raise _Blocked("record_mismatch", "Run identity, project or schema does not match.")
    report.update(
        run_id=paths.run_id,
        pipeline=name,
        run_status=saved.get("status"),
        failed_step=saved.get("failed_step"),
        error=saved.get("error"),
    )
    completed = saved.get("completed_steps")
    if not _strings(completed):
        raise _Blocked("invalid_progress", "Completed step IDs are missing or invalid.")
    report["completed_steps"] = completed
    # An exit file alone is insufficient: a supervisor may still be flushing
    # output or releasing resources. Missing/corrupt PIDs are also uncertain.
    try:
        pid = int(paths.pid.read_text().strip())
        _require(pid > 0, "unknown_liveness", "Recorded process identity is invalid.")
        os.kill(pid, 0)
    except ProcessLookupError:
        pass
    except (OSError, ValueError):
        raise _Blocked("unknown_liveness", "Cannot establish that the recorded owner process has stopped.") from None
    else:
        raise _Blocked("active_run", "The recorded owner process is still alive; do not resume it.")
    try:
        exit_code = int(paths.exit.read_text().strip())
    except (OSError, ValueError):
        raise _Blocked("unfinished_run", "Missing final exit code; reconcile interrupted work manually.") from None
    report["exit_code"] = exit_code
    if saved.get("status") == "success" and exit_code == 0:
        report["status"] = "complete"
        return
    _require(
        saved.get("status") == "failed" and exit_code != 0,
        "ambiguous_outcome",
        "Only a finalized failed run can receive continuation advice.",
    )
    evidence = saved.get("recovery_evidence")
    if not isinstance(evidence, dict) or evidence.get("version") != 1:
        raise _Blocked("missing_evidence", "This run has no supported recovery evidence; inspect it manually.")
    digest = config_digest(cwd)
    _require(
        digest is not None and evidence.get("config_sha256") == digest,
        "config_changed",
        "cdt.yaml changed or its original fingerprint is unavailable.",
    )
    _require(
        evidence.get("cdt_version") == manifest.get("cdt_version") == __version__,
        "version_changed",
        "The run used a different CDT version; manual compatibility review is required.",
    )
    _require(evidence.get("resumed") is False, "resumed_run", "A previously resumed run needs manual reconciliation.")
    _require(
        saved.get("rolled_back") is False,
        "rolled_back",
        "Release files were rolled back; completed steps are not reusable.",
    )
    original_commit = manifest.get("git_commit")
    _require(
        isinstance(original_commit, str)
        and bool(original_commit)
        and _git_value(cwd, ["rev-parse", "HEAD"]) == original_commit,
        "source_changed",
        "Original Git HEAD is unavailable or changed; review source compatibility manually.",
    )
    config = load_pipeline_config(cwd)
    _require(
        not config.plugins, "plugins_require_review", "User plugins are not imported by recovery; review them manually."
    )
    _require(name in config.pipelines, "pipeline_missing", "The recorded pipeline no longer exists.")
    spec = config.pipelines[name]
    if not all(isinstance(step, StepSpec) for step in spec.steps):
        raise _Blocked(
            "groups_require_review",
            "Parallel/sequence groups require manual checkpoint and side-effect reconciliation.",
        )
    steps = cast(list[StepSpec], spec.steps)
    inputs = saved.get("inputs")
    ids = manifest.get("ids")
    if not _mapping(inputs) or inputs != manifest.get("inputs") or not _strings(ids):
        raise _Blocked("invalid_inputs", "Original inputs or task IDs are missing, malformed or inconsistent.")
    _require(
        not any("***" in value for value in [*inputs.values(), *ids]),
        "redacted_inputs",
        "Original inputs or task IDs were redacted and cannot be reconstructed.",
    )
    validate_pipeline_inputs(spec, inputs)
    all_ids = {str(i) for i in range(len(steps))}
    _require(
        len(set(completed)) == len(completed) and set(completed) <= all_ids,
        "invalid_progress",
        "Completed step IDs do not match this pipeline.",
    )
    failed = saved.get("failed_step")
    if not isinstance(failed, str) or failed not in all_ids or failed in completed:
        raise _Blocked("invalid_failure", "The failed step is missing, unknown or already marked completed.")
    decisions = {str(i): evaluate_condition(step.when, inputs) for i, step in enumerate(steps)}
    _require(
        saved.get("step_decisions") == decisions, "decisions_changed", "Saved step decisions do not match the inputs."
    )
    expected = [str(i) for i in range(int(failed)) if decisions[str(i)] == "run"]
    _require(
        completed == expected and decisions[failed] == "run",
        "ambiguous_progress",
        "Progress is not a complete linear prefix; earlier side effects or missing state need manual review.",
    )
    _require(
        not saved.get("running_steps") and not saved.get("parallel_failed"),
        "ambiguous_progress",
        "The record still contains active or failed parallel work.",
    )
    checkpoint = saved.get("values_state")
    if not isinstance(checkpoint, dict) or checkpoint.get("groups") != {}:
        raise _Blocked("invalid_checkpoint", "A complete linear values checkpoint is required.")
    artifacts = saved.get("artifacts")
    if not isinstance(artifacts, list) or not all(
        isinstance(a, dict) and all(isinstance(a.get(k), str) and bool(a[k]) for k in ("name", "kind", "path"))
        for a in artifacts
    ):
        raise _Blocked("invalid_artifacts", "Saved artifacts are malformed.")
    _require(
        len({a["name"] for a in artifacts}) == len(artifacts), "invalid_artifacts", "Artifact names are duplicated."
    )
    _require(
        all(Path(a["path"]).is_absolute() and Path(a["path"]).exists() for a in artifacts),
        "missing_artifacts",
        "A saved artifact is missing or has an ambiguous relative path.",
    )
    # The existing restorer only mutates this in-memory context. With no status
    # destinations, no runner calls and no plugin imports it has no write effects.
    ctx = PipelineContext(cwd=cwd, env=env, runner=CommandRunner(), inputs=dict(inputs))
    try:
        restore_resume_status(ctx, paths.status)
    except Exception:
        raise _Blocked(
            "invalid_checkpoint", "Saved inputs, artifacts or values checkpoint cannot be restored."
        ) from None
    remaining = [
        {"step_id": str(i), "name": step.name}
        for i, step in enumerate(steps)
        if str(i) not in completed and decisions[str(i)] == "run"
    ]
    report["remaining_steps"] = remaining
    _require(
        steps[int(failed)].name in _REPEATABLE_OBSERVATIONS,
        "uncertain_side_effects",
        "The failed step may already have changed local or external state; verify its outcome manually.",
    )
    # Unknown future steps would require plugin imports or could fail only after
    # repeating the current step. Use built-in metadata without registration.
    from .pipeline.builtins import _BUILTIN_METADATA

    _require(
        all(step.name in _BUILTIN_METADATA for step in steps),
        "unknown_steps",
        "Unknown steps require manual review; recovery never loads project plugins.",
    )
    report["requires_confirmation"] = spec.risk == "production"
    argv = ["cdt", "run", "--resume-status-file", str(paths.status.resolve()), "--skip-completed"]
    for key, value in inputs.items():
        argv.extend(["--input", f"{key}={value}"])
    for task_id in ids:
        argv.extend(["--id", task_id])
    argv.extend(["--", name])
    _require(
        redactor.redact_data(argv) == argv,
        "secret_arguments",
        "A continuation command would expose or alter a secret; supply original values manually.",
    )
    _require(
        config_digest(cwd) == digest
        and paths.status.read_bytes() == status_bytes
        and paths.manifest.read_bytes() == manifest_bytes,
        "record_changed",
        "Configuration or run records changed during inspection; inspect again.",
    )
    report.update(status="ready", argv=argv, command=shlex.join(argv))
