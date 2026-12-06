from __future__ import annotations

import inspect
import os
from difflib import get_close_matches
from typing import Any

from ..runner import supports_process_groups
from .conditions import validate_condition
from .registry import get_step_factory, get_step_metadata, list_step_metadata, list_steps
from .specs import (
    ParallelSpec,
    PipelineConfig,
    PipelineItemSpec,
    PipelineSpec,
    SequenceSpec,
    StepSpec,
)


# Retries beyond a single attempt are an explicit capability declared by the
# step author (StepMetadata.retry_safe); risk labels never imply it.
def _retry_capability_error(step_name: str, path: str) -> dict[str, str]:
    return {
        "code": "retry_requires_capability",
        "message": (
            f"Step {step_name} is not declared retry_safe; retry.max_attempts > 1 "
            "requires an explicit retry-safe step and cannot be inferred from risk."
        ),
        "path": f"{path}.retry",
    }


# The envelope timeout is an explicit capability naming an existing native
# constructor parameter (StepMetadata.timeout_option); it is never inferred.
def _timeout_capability_error(step_name: str, path: str) -> dict[str, str]:
    return {
        "code": "timeout_requires_capability",
        "message": (
            f"Step {step_name} does not declare a native timeout parameter "
            "(timeout_option); timeout_seconds requires an explicit step capability."
        ),
        "path": f"{path}.timeout_seconds",
    }


def _timeout_ambiguity_error(step_name: str, path: str, option: str) -> dict[str, str]:
    return {
        "code": "ambiguous_step_timeout",
        "message": (
            f"Step {step_name} received both timeout_seconds and with.{option}; "
            "remove one to make the timeout unambiguous."
        ),
        "path": f"{path}.timeout_seconds",
    }


def _timeout_platform_error(step_name: str, path: str) -> dict[str, str]:
    return {
        "code": "timeout_unsupported_platform",
        "message": (
            f"Step {step_name} declares timeout_seconds, but this platform ({os.name}) has no POSIX "
            "process groups; CDT rejects the envelope timeout instead of promising a process-tree "
            "guarantee it cannot keep."
        ),
        "path": f"{path}.timeout_seconds",
    }


def pipeline_names(config: PipelineConfig) -> list[str]:
    return sorted(config.pipelines)


def step_tree(items: list[PipelineItemSpec]) -> list[dict[str, Any]]:
    return [_step_node(item, str(index)) for index, item in enumerate(items)]


def validate_pipeline(config: PipelineConfig, name: str | None = None) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    if name is not None:
        try:
            pipelines = [config.pipelines[name]]
        except KeyError:
            return [
                {
                    "code": "unknown_pipeline",
                    "message": f"Unknown pipeline: {name}",
                    "path": f"pipelines.{name}",
                }
            ]
    else:
        pipelines = [config.pipelines[pipeline_name] for pipeline_name in pipeline_names(config)]

    for pipeline in pipelines:
        errors.extend(_validate_steps(pipeline))
    return errors


def _google_play_risk_error(step_name: str, pipeline_risk: str, path: str) -> dict[str, str]:
    return _production_risk_error(step_name, pipeline_risk, path, "publishes to Google Play")


def _production_risk_error(step_name: str, pipeline_risk: str, path: str, reason: str) -> dict[str, str]:
    return {
        "code": "production_risk_required",
        "message": (
            f"Step {step_name} {reason} and requires pipeline risk: production (declared risk: {pipeline_risk!r})."
        ),
        "path": path,
    }


def _appstore_review_risk_error(step_name: str, pipeline_risk: str, path: str) -> dict[str, str]:
    return _production_risk_error(step_name, pipeline_risk, path, "submits an app for App Store review")


def _appstore_metadata_risk_error(step_name: str, pipeline_risk: str, path: str) -> dict[str, str]:
    return _production_risk_error(step_name, pipeline_risk, path, "updates localized App Store metadata texts")


# Submitting a version for App Store review is a production action on its own;
# plain TestFlight upload/completion steps stay usable under any declared risk.
# Mutating localized App Store metadata texts of a real version is equally
# production-only. Both requirements are validated recursively through
# sequence/parallel groups and apply to conditionally skipped steps as well.
_APPSTORE_REVIEW_STEPS = frozenset({"appstore.submit_review"})
_APPSTORE_METADATA_STEPS = frozenset({"appstore.update_metadata"})


def declared_inputs_payload(pipeline: PipelineSpec | None) -> dict[str, dict[str, Any]]:
    """Declarations only: never include runtime input values."""
    if pipeline is None:
        return {}
    return {
        name: ({"required": spec.required, "pattern": spec.pattern} if spec.pattern else {"required": spec.required})
        for name, spec in pipeline.inputs.items()
    }


def inspect_payload(
    config: PipelineConfig,
    name: str,
    *,
    errors: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    pipeline = config.pipelines.get(name)
    return {
        "schema_version": 1,
        "pipeline": name,
        "pipelines": pipeline_names(config),
        "plugins": list(config.plugins),
        "declared_risk": pipeline.risk if pipeline is not None else None,
        "inputs": declared_inputs_payload(pipeline),
        "steps": step_tree(pipeline.steps) if pipeline is not None else [],
        "registered_steps": list_steps(),
        "errors": errors or [],
    }


def validate_payload(
    config: PipelineConfig,
    name: str | None,
    *,
    errors: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "pipeline": name,
        "pipelines": pipeline_names(config),
        "plugins": list(config.plugins),
        "registered_steps": list_steps(),
        "errors": errors or [],
    }


def steps_payload(config: PipelineConfig | None, *, errors: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "pipelines": pipeline_names(config) if config is not None else [],
        "plugins": list(config.plugins) if config is not None else [],
        "registered_steps": list_steps(),
        "steps": [metadata.to_dict() for metadata in list_step_metadata()],
        "errors": errors or [],
    }


def _validate_steps(pipeline: PipelineSpec) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    for index, item in enumerate(pipeline.steps):
        path = f"pipelines.{pipeline.name}.steps[{index}]"
        errors.extend(_validate_item(item, path, pipeline))
    return errors


def _validate_item(item: PipelineItemSpec, path: str, pipeline: PipelineSpec) -> list[dict[str, str]]:
    if isinstance(item, (ParallelSpec, SequenceSpec)):
        group_name = "parallel" if isinstance(item, ParallelSpec) else "sequence"
        errors: list[dict[str, str]] = []
        for child_index, child in enumerate(item.steps):
            errors.extend(_validate_item(child, f"{path}.{group_name}.steps[{child_index}]", pipeline))
        return errors
    errors = _validate_step(item, path, pipeline.risk)
    if item.when is not None:
        try:
            validate_condition(item.when, pipeline.inputs)
        except Exception as exc:
            errors.append({"code": "invalid_condition", "message": str(exc), "path": f"{path}.when"})
    return errors


def _validate_step(step: StepSpec, path: str, pipeline_risk: str) -> list[dict[str, str]]:
    try:
        factory = get_step_factory(step.name)
    except Exception as exc:
        return [{"code": "unknown_step", "message": str(exc), "path": path}]
    errors: list[dict[str, str]] = []
    metadata = get_step_metadata(step.name)
    # Any Google Play step demands a production pipeline, recursively through
    # sequence/parallel groups; a dynamic track cannot bypass this protection.
    # The same protection covers App Store review submission, while TestFlight
    # upload/completion steps are intentionally not affected.
    if pipeline_risk != "production":
        if metadata.category == "google_play":
            errors.append(_google_play_risk_error(step.name, pipeline_risk, path))
        if step.name in _APPSTORE_REVIEW_STEPS:
            errors.append(_appstore_review_risk_error(step.name, pipeline_risk, path))
        if step.name in _APPSTORE_METADATA_STEPS:
            errors.append(_appstore_metadata_risk_error(step.name, pipeline_risk, path))
    if step.retry is not None and step.retry.max_attempts > 1 and not metadata.retry_safe:
        errors.append(_retry_capability_error(step.name, path))
    if step.timeout_seconds is not None:
        if not metadata.timeout_option:
            errors.append(_timeout_capability_error(step.name, path))
        else:
            if metadata.timeout_option in step.options:
                errors.append(_timeout_ambiguity_error(step.name, path, metadata.timeout_option))
            if not supports_process_groups():
                errors.append(_timeout_platform_error(step.name, path))
    errors.extend(_validate_step_options(step, factory, path))
    return errors


def _validate_step_options(step: StepSpec, factory: Any, path: str) -> list[dict[str, str]]:
    try:
        signature = inspect.signature(factory)
    except (TypeError, ValueError):
        return []

    parameters = signature.parameters
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return []

    allowed_options = {
        name
        for name, parameter in parameters.items()
        if parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    errors: list[dict[str, str]] = []
    for option in sorted(set(step.options) - allowed_options):
        message = f"Unknown option '{option}' for step {step.name}."
        if option == "env" and "profile" in allowed_options:
            message += " Use 'profile' instead."
        else:
            matches = get_close_matches(option, sorted(allowed_options), n=1)
            if matches:
                message += f" Did you mean '{matches[0]}'?"
        errors.append({"code": "unknown_step_option", "message": message, "path": f"{path}.{option}"})
    return errors


def _step_node(item: PipelineItemSpec, step_id: str) -> dict[str, Any]:
    if isinstance(item, (ParallelSpec, SequenceSpec)):
        return {
            "type": "parallel" if isinstance(item, ParallelSpec) else "sequence",
            "step_id": step_id,
            "steps": [_step_node(step, f"{step_id}/{child_index}") for child_index, step in enumerate(item.steps)],
        }
    return {
        "type": "step",
        "step_id": step_id,
        "name": item.name,
        "options": item.options,
        **({"when": item.when} if item.when is not None else {}),
        **({"retry": item.retry.to_dict()} if item.retry is not None else {}),
        **({"timeout_seconds": item.timeout_seconds} if item.timeout_seconds is not None else {}),
    }
