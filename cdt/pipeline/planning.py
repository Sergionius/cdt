from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .conditions import evaluate_condition
from .registry import StepMetadata, get_step_metadata
from .specs import ParallelSpec, PipelineConfig, PipelineItemSpec, SequenceSpec, StepSpec
from .validation import declared_inputs_payload, pipeline_names, validate_pipeline

_RISK_ORDER = {
    "safe": 0,
    "artifact": 1,
    "build": 2,
    "hook": 3,
    "upload": 4,
    "deploy": 5,
    "push": 6,
    "custom": 7,
}


@dataclass
class _PlanState:
    available_names: set[str] = field(default_factory=set)
    inputs: dict[str, str] | None = None

    def copy(self) -> "_PlanState":
        return _PlanState(set(self.available_names), self.inputs)

    def add_flow(self, flow: dict[str, Any]) -> None:
        self.available_names.update(flow["produces_names"])


def plan_payload(
    config: PipelineConfig,
    name: str,
    *,
    errors: list[dict[str, str]] | None = None,
    inputs: dict[str, str] | None = None,
) -> dict[str, Any]:
    validation_errors = errors if errors is not None else validate_pipeline(config, name)
    pipeline = config.pipelines.get(name)
    warnings: list[dict[str, str]] = []
    steps = (
        [] if pipeline is None else _plan_sequence(pipeline.steps, warnings, f"pipelines.{pipeline.name}.steps", inputs)
    )
    return {
        "schema_version": 1,
        "pipeline": name,
        "pipelines": pipeline_names(config),
        "plugins": list(config.plugins),
        "declared_risk": pipeline.risk if pipeline is not None else None,
        "inputs": declared_inputs_payload(pipeline),
        "overall_risk": _aggregate_risks([_node_risk(step) for step in steps]),
        "steps": steps,
        "warnings": warnings,
        "errors": validation_errors,
    }


def _plan_sequence(
    items: list[PipelineItemSpec],
    warnings: list[dict[str, str]],
    path_prefix: str,
    inputs: dict[str, str] | None,
) -> list[dict[str, Any]]:
    state = _PlanState(inputs=inputs)
    return [
        _plan_node(item, warnings, state, f"{path_prefix}[{index}]", str(index)) for index, item in enumerate(items)
    ]


def _plan_node(
    item: PipelineItemSpec,
    warnings: list[dict[str, str]],
    state: _PlanState,
    path: str,
    step_id: str,
    *,
    sibling_produced_names: set[str] | None = None,
) -> dict[str, Any]:
    if isinstance(item, ParallelSpec):
        before_group = state.copy()
        branch_outputs = [_declared_produced_names(child, state.inputs) for child in item.steps]
        planned_steps: list[dict[str, Any]] = []
        for index, child in enumerate(item.steps):
            produced_by_other_branches = set().union(
                *(outputs for other_index, outputs in enumerate(branch_outputs) if other_index != index)
            )
            planned_steps.append(
                _plan_node(
                    child,
                    warnings,
                    before_group.copy(),
                    f"{path}.parallel.steps[{index}]",
                    f"{step_id}/{index}",
                    sibling_produced_names=produced_by_other_branches,
                )
            )
        state.available_names.update(set().union(*branch_outputs))
        return {
            "type": "parallel",
            "step_id": step_id,
            "risk": _aggregate_risks([_node_risk(step) for step in planned_steps]),
            "steps": planned_steps,
        }
    if isinstance(item, SequenceSpec):
        planned_steps = [
            _plan_node(
                child,
                warnings,
                state,
                f"{path}.sequence.steps[{index}]",
                f"{step_id}/{index}",
                sibling_produced_names=sibling_produced_names,
            )
            for index, child in enumerate(item.steps)
        ]
        return {
            "type": "sequence",
            "step_id": step_id,
            "risk": _aggregate_risks([_node_risk(step) for step in planned_steps]),
            "steps": planned_steps,
        }
    node = _plan_step(item, warnings, path, step_id)
    node["when"] = item.when
    node["decision"] = evaluate_condition(item.when, state.inputs)
    if node["decision"] != "skip":
        _warn_for_missing_artifacts(
            item.name,
            node["artifact_flow"],
            state,
            warnings,
            path,
            sibling_produced_names=sibling_produced_names,
        )
    if node["decision"] == "run":
        state.add_flow(node["artifact_flow"])
    return _strip_internal_path(node)


def _declared_produced_names(item: PipelineItemSpec, inputs: dict[str, str] | None) -> set[str]:
    if isinstance(item, (ParallelSpec, SequenceSpec)):
        return set().union(*(_declared_produced_names(child, inputs) for child in item.steps))
    if evaluate_condition(item.when, inputs) != "run":
        return set()
    try:
        metadata = get_step_metadata(item.name)
    except Exception:
        metadata = StepMetadata(name=item.name)
    return set(_artifact_flow(item, metadata)["produces_names"])


def _plan_step(step: StepSpec, warnings: list[dict[str, str]], path: str, step_id: str) -> dict[str, Any]:
    try:
        metadata = get_step_metadata(step.name)
    except Exception:
        metadata = StepMetadata(name=step.name)
    if metadata.risk == "custom":
        warnings.append(
            {
                "code": "custom_step_risk",
                "message": f"Step {step.name} has custom or incomplete metadata.",
                "path": path,
            }
        )
    artifact_flow = _artifact_flow(step, metadata)
    return {
        "type": "step",
        "step_id": step_id,
        "name": step.name,
        "category": metadata.category,
        "risk": metadata.risk,
        "options": step.options,
        "metadata": _compact_metadata(metadata),
        "artifact_flow": artifact_flow,
        **({"retry": step.retry.to_dict()} if step.retry is not None else {}),
        **({"timeout_seconds": step.timeout_seconds} if step.timeout_seconds is not None else {}),
        "path": path,
    }


def _compact_metadata(metadata: StepMetadata) -> dict[str, Any]:
    payload = metadata.to_dict()
    for duplicated_key in ("name", "category", "risk"):
        payload.pop(duplicated_key, None)
    return payload


def _artifact_flow(step: StepSpec, metadata: StepMetadata) -> dict[str, Any]:
    produces_names: list[str] = []
    produces_types: list[str] = []
    for production in metadata.produces:
        produces_types.append(production.result_type)
        produces_names.extend(_static_names_from_options(step.options, production.name_options))

    requires: list[dict[str, Any]] = []
    requires_names: list[str] = []
    for requirement in metadata.requires:
        names = _static_names_from_options(step.options, requirement.name_options)
        requires_names.extend(names)
        requires.append(
            {
                "types": list(requirement.result_types),
                "mode": requirement.mode,
                "names": names,
            }
        )

    return {
        "requires": requires,
        "requires_names": requires_names,
        "produces_names": produces_names,
        "produces_types": produces_types,
    }


def _static_names_from_options(options: dict[str, Any], name_options: tuple[str, ...]) -> list[str]:
    names: list[str] = []
    for option_name in name_options:
        value = options.get(option_name)
        if isinstance(value, str) and "${" not in value:
            names.append(value)
    return names


def _warn_for_missing_artifacts(
    step_name: str,
    artifact_flow: dict[str, Any],
    state: _PlanState,
    warnings: list[dict[str, str]],
    path: str,
    *,
    sibling_produced_names: set[str] | None = None,
) -> None:
    sibling_produced_names = sibling_produced_names or set()
    for requirement in artifact_flow["requires"]:
        names = requirement["names"]
        if not names:
            continue
        if requirement["mode"] == "any":
            _warn_for_any_artifact_requirement(step_name, names, state, warnings, path, sibling_produced_names)
            continue
        _warn_for_all_artifact_requirement(step_name, names, state, warnings, path, sibling_produced_names)


def _warn_for_all_artifact_requirement(
    step_name: str,
    artifact_names: list[str],
    state: _PlanState,
    warnings: list[dict[str, str]],
    path: str,
    sibling_produced_names: set[str],
) -> None:
    for artifact_name in artifact_names:
        if artifact_name in state.available_names:
            continue
        if artifact_name in sibling_produced_names:
            warnings.append(
                {
                    "code": "parallel_artifact_dependency",
                    "message": (
                        f"Step {step_name} requires artifact name {artifact_name} from the same parallel group; "
                        "parallel branches start together."
                    ),
                    "path": path,
                }
            )
            continue
        warnings.append(
            {
                "code": "missing_required_artifact",
                "message": (
                    f"Step {step_name} requires artifact name {artifact_name}, but no previous step declares it."
                ),
                "path": path,
            }
        )


def _warn_for_any_artifact_requirement(
    step_name: str,
    artifact_names: list[str],
    state: _PlanState,
    warnings: list[dict[str, str]],
    path: str,
    sibling_produced_names: set[str],
) -> None:
    if any(artifact_name in state.available_names for artifact_name in artifact_names):
        return

    joined_names = ", ".join(artifact_names)
    sibling_names = [artifact_name for artifact_name in artifact_names if artifact_name in sibling_produced_names]
    if sibling_names:
        warnings.append(
            {
                "code": "parallel_artifact_dependency",
                "message": (
                    f"Step {step_name} requires one of artifact names: {joined_names}, "
                    "but matching artifacts are produced in the same parallel group; parallel branches start together."
                ),
                "path": path,
            }
        )
        return

    warnings.append(
        {
            "code": "missing_required_artifact",
            "message": (
                f"Step {step_name} requires one of artifact names: {joined_names}, "
                "but no previous step declares any of them."
            ),
            "path": path,
        }
    )


def _strip_internal_path(node: dict[str, Any]) -> dict[str, Any]:
    node.pop("path", None)
    return node


def _node_risk(node: dict[str, Any]) -> str:
    return str(node.get("risk", "custom"))


def _aggregate_risks(risks: list[str]) -> str:
    if not risks:
        return "safe"
    return max(risks, key=lambda risk: _RISK_ORDER.get(risk, _RISK_ORDER["custom"]))
