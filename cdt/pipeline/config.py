"""YAML parsing of cdt.yaml and pipeline input handling.

Owns the user-facing config surface: loading, validation of the YAML shape,
retry/timeout policy parsing, plugin loading and ``--input`` handling. Static
models live in ``specs.py``, conditions in ``conditions.py`` and the runtime
configured steps in ``configured.py``; the previous names stay importable from
here via explicit re-exports for backwards compatibility.
"""

from __future__ import annotations

import importlib
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import typer

from .conditions import _INPUT_NAME_RE, evaluate_condition, validate_condition
from .configured import ConfiguredStep, configured_steps, resolve_value
from .policy import MAX_ATTEMPTS_LIMIT, MAX_DELAY_SECONDS, RetryPolicy
from .specs import (
    InputSpec,
    ParallelSpec,
    PipelineConfig,
    PipelineItemSpec,
    PipelineSpec,
    SequenceSpec,
    StepSpec,
)

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - exercised only without dependency installed.
    yaml = None

__all__ = [
    "ConfiguredStep",
    "InputSpec",
    "MAX_ATTEMPTS_LIMIT",
    "MAX_DELAY_SECONDS",
    "ParallelSpec",
    "PipelineConfig",
    "PipelineItemSpec",
    "PipelineSpec",
    "RetryPolicy",
    "SequenceSpec",
    "StepSpec",
    "configured_steps",
    "evaluate_condition",
    "load_pipeline_config",
    "load_plugins",
    "parse_pipeline_inputs",
    "parse_retry_policy",
    "parse_timeout_seconds",
    "resolve_value",
    "validate_condition",
    "validate_pipeline_inputs",
]

_INPUT_FIELDS = {"required", "pattern"}


def load_pipeline_config(cwd: Path, filename: str = "cdt.yaml") -> PipelineConfig:
    path = cwd / filename
    if not path.exists():
        raise typer.BadParameter(f"Pipeline config not found: {path}. See examples/cdt.yaml.")
    if yaml is None:
        raise typer.BadParameter("PyYAML is required to read cdt.yaml. Install package dependency: PyYAML")

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:  # type: ignore[attr-defined]
        mark = getattr(exc, "problem_mark", None)
        location = f" line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        example = (
            "Example: version: 1\\npipelines:\\n  test:\\n    steps:\\n"
            "      - hook.python_script: {script: scripts/test.py}"
        )
        raise typer.BadParameter(f"YAML parse error in {path}{location}: {exc}. {example}") from exc
    if not isinstance(data, dict):
        raise typer.BadParameter("cdt.yaml must contain a mapping")

    allowed_top_level = {"version", "plugins", "pipelines"}
    unknown_top_level = sorted(set(data) - allowed_top_level)
    if unknown_top_level:
        raise typer.BadParameter("Unsupported top-level cdt.yaml fields: " + ", ".join(unknown_top_level))

    version = data.get("version")
    if version != 1:
        raise typer.BadParameter("cdt.yaml version must be 1")

    raw_plugins = data.get("plugins", [])
    if raw_plugins is None:
        raw_plugins = []
    if not isinstance(raw_plugins, list) or not all(isinstance(item, str) for item in raw_plugins):
        raise typer.BadParameter("cdt.yaml plugins must be a list of module names")

    raw_pipelines = data.get("pipelines")
    if not isinstance(raw_pipelines, dict) or not raw_pipelines:
        raise typer.BadParameter("cdt.yaml pipelines must be a non-empty mapping")

    pipelines: dict[str, PipelineSpec] = {}
    for pipeline_name, pipeline_data in raw_pipelines.items():
        if not isinstance(pipeline_name, str) or not pipeline_name.strip():
            raise typer.BadParameter("Pipeline names must be non-empty strings")
        if not isinstance(pipeline_data, dict):
            raise typer.BadParameter(f"Pipeline '{pipeline_name}' must be a mapping")
        unknown_pipeline_fields = sorted(set(pipeline_data) - {"steps", "risk", "inputs"})
        if unknown_pipeline_fields:
            raise typer.BadParameter(
                f"Pipeline '{pipeline_name}' has unsupported fields: " + ", ".join(unknown_pipeline_fields)
            )
        risk = pipeline_data.get("risk", "standard")
        if risk not in {"standard", "production"}:
            raise typer.BadParameter(f"Pipeline '{pipeline_name}' risk must be 'standard' or 'production'")
        raw_steps = pipeline_data.get("steps")
        if not isinstance(raw_steps, list):
            raise typer.BadParameter(f"Pipeline '{pipeline_name}' steps must be a list")
        raw_inputs = pipeline_data.get("inputs") or {}
        if not isinstance(raw_inputs, dict):
            raise typer.BadParameter(f"Pipeline '{pipeline_name}' inputs must be a mapping")
        pipelines[pipeline_name] = PipelineSpec(
            name=pipeline_name,
            steps=[_parse_step_spec(pipeline_name, index, item) for index, item in enumerate(raw_steps, start=1)],
            risk=risk,
            inputs={
                input_name: _parse_input_spec(pipeline_name, input_name, input_data)
                for input_name, input_data in raw_inputs.items()
            },
        )

    return PipelineConfig(path=path, plugins=list(raw_plugins), pipelines=pipelines)


def _parse_input_spec(pipeline_name: str, input_name: Any, input_data: Any) -> InputSpec:
    prefix = f"Pipeline '{pipeline_name}' input"
    if not isinstance(input_name, str) or _INPUT_NAME_RE.fullmatch(input_name) is None:
        raise typer.BadParameter(
            f"{prefix} name {input_name!r} is invalid; use letters, digits, '-' and '_' starting with a letter"
        )
    if input_data is None:
        return InputSpec(name=input_name)
    if not isinstance(input_data, dict):
        raise typer.BadParameter(f"{prefix} '{input_name}' must be a mapping")
    unknown_fields = sorted(set(input_data) - _INPUT_FIELDS)
    if unknown_fields:
        raise typer.BadParameter(f"{prefix} '{input_name}' has unsupported fields: " + ", ".join(unknown_fields))
    required = input_data.get("required", False)
    if not isinstance(required, bool):
        raise typer.BadParameter(f"{prefix} '{input_name}' required must be a boolean")
    pattern = input_data.get("pattern")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern.strip():
            raise typer.BadParameter(f"{prefix} '{input_name}' pattern must be a non-empty string")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise typer.BadParameter(f"{prefix} '{input_name}' pattern is not a valid regex: {exc}") from exc
    return InputSpec(name=input_name, required=required, pattern=pattern)


def parse_pipeline_inputs(entries: Sequence[str]) -> dict[str, str]:
    """Parse repeatable ``--input KEY=VALUE`` entries preserving order."""
    inputs: dict[str, str] = {}
    for entry in entries:
        if "=" not in entry:
            raise typer.BadParameter(f"Invalid --input entry '{entry}'. Use --input KEY=VALUE")
        key, value = entry.split("=", 1)
        if not key.strip():
            raise typer.BadParameter(f"Invalid --input entry '{entry}': key must not be empty")
        if key in inputs:
            raise typer.BadParameter(f"Duplicate --input key: {key}")
        inputs[key] = value
    return inputs


def validate_pipeline_inputs(pipeline: PipelineSpec, inputs: Mapping[str, str]) -> None:
    """Reject unknown, missing required, or pattern-violating pipeline inputs."""
    declared = pipeline.inputs
    unknown = sorted(set(inputs) - set(declared))
    if unknown:
        available = ", ".join(sorted(declared)) or "none"
        raise typer.BadParameter(
            f"Unknown pipeline input for '{pipeline.name}': {', '.join(unknown)}. Declared inputs: {available}"
        )
    missing = [name for name, spec in declared.items() if spec.required and not inputs.get(name, "").strip()]
    if missing:
        raise typer.BadParameter(f"Missing required pipeline input(s) for '{pipeline.name}': {', '.join(missing)}")
    for name, spec in declared.items():
        value = inputs.get(name)
        if value is None or spec.pattern is None:
            continue
        if re.fullmatch(spec.pattern, value) is None:
            raise typer.BadParameter(f"Pipeline input '{name}' does not match pattern '{spec.pattern}': {value!r}")


def load_plugins(plugins: list[str]) -> None:
    for plugin in plugins:
        try:
            importlib.import_module(plugin)
        except Exception as exc:
            raise typer.BadParameter(f"Failed to import pipeline plugin '{plugin}': {exc}") from exc


def _parse_step_spec(pipeline_name: str, index: int, item: Any) -> PipelineItemSpec:
    prefix = f"Pipeline '{pipeline_name}' step #{index}"
    if isinstance(item, str):
        return StepSpec(name=item)
    if isinstance(item, dict) and "step" in item:
        if set(item) - {"step", "with", "when", "retry", "timeout_seconds"}:
            raise typer.BadParameter(f"{prefix} has unsupported extended step fields")
        name = item["step"]
        if not isinstance(name, str) or not name.strip() or name in {"parallel", "sequence"}:
            raise typer.BadParameter(f"{prefix} step must be a leaf step name")
        options = item.get("with", {})
        if not isinstance(options, dict):
            raise typer.BadParameter(f"{prefix} with must be a mapping")
        if "when" in item:
            validate_condition(item["when"])
        retry = parse_retry_policy(item["retry"], prefix) if "retry" in item else None
        timeout_seconds = parse_timeout_seconds(item["timeout_seconds"], prefix) if "timeout_seconds" in item else None
        return StepSpec(name=name, options=options, when=item.get("when"), retry=retry, timeout_seconds=timeout_seconds)
    if isinstance(item, dict) and len(item) == 1:
        name, options = next(iter(item.items()))
        if not isinstance(name, str) or not name.strip():
            raise typer.BadParameter(f"{prefix} name must be a non-empty string")
        if name == "parallel":
            return _parse_parallel_spec(pipeline_name, index, options)
        if name == "sequence":
            return _parse_sequence_spec(pipeline_name, index, options)
        if options is None:
            options = {}
        if not isinstance(options, dict):
            raise typer.BadParameter(f"{prefix} options must be a mapping")
        return StepSpec(name=name, options=options)
    raise typer.BadParameter(f"{prefix} must be a step name or a single-key mapping")


def parse_retry_policy(raw: Any, prefix: str) -> RetryPolicy:
    """Parse the extended-record ``retry`` block; constructor options never see it."""
    label = f"{prefix} retry"
    if not isinstance(raw, dict):
        raise typer.BadParameter(f"{label} must be a mapping")
    unknown_fields = sorted(set(raw) - {"max_attempts", "delay_seconds"})
    if unknown_fields:
        raise typer.BadParameter(f"{label} has unsupported fields: " + ", ".join(unknown_fields))
    max_attempts = raw.get("max_attempts", 1)
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
        raise typer.BadParameter(f"{label} max_attempts must be an integer, not a boolean or string")
    if not 1 <= max_attempts <= MAX_ATTEMPTS_LIMIT:
        raise typer.BadParameter(f"{label} max_attempts must be between 1 and {MAX_ATTEMPTS_LIMIT}")
    delay_seconds = raw.get("delay_seconds", 0)
    if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, (int, float)):
        raise typer.BadParameter(f"{label} delay_seconds must be a number, not a boolean or string")
    if not math.isfinite(delay_seconds):
        raise typer.BadParameter(f"{label} delay_seconds must be a finite number")
    if not 0 <= delay_seconds <= MAX_DELAY_SECONDS:
        raise typer.BadParameter(f"{label} delay_seconds must be between 0 and {MAX_DELAY_SECONDS} seconds")
    return RetryPolicy(max_attempts=max_attempts, delay_seconds=float(delay_seconds))


def parse_timeout_seconds(raw: Any, prefix: str) -> float:
    """Parse the extended-record ``timeout_seconds``; constructor options never see it."""
    label = f"{prefix} timeout_seconds"
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise typer.BadParameter(f"{label} must be a number, not a boolean or string")
    if not math.isfinite(raw):
        raise typer.BadParameter(f"{label} must be a finite number")
    if raw <= 0:
        raise typer.BadParameter(f"{label} must be a positive number of seconds")
    return float(raw)


def _parse_parallel_spec(pipeline_name: str, index: int, options: Any) -> ParallelSpec:
    prefix = f"Pipeline '{pipeline_name}' step #{index} parallel"
    raw_steps = _group_steps(prefix, options)
    steps: list[StepSpec | SequenceSpec] = []
    for child_index, child in enumerate(raw_steps, start=1):
        child_prefix = f"{prefix}.steps #{child_index}"
        parsed = _parse_step_spec(pipeline_name, index, child)
        if isinstance(parsed, ParallelSpec):
            raise typer.BadParameter(f"{child_prefix} cannot be a nested parallel group in YAML v1")
        steps.append(parsed)
    return ParallelSpec(steps=steps)


def _parse_sequence_spec(pipeline_name: str, index: int, options: Any) -> SequenceSpec:
    prefix = f"Pipeline '{pipeline_name}' step #{index} sequence"
    raw_steps = _group_steps(prefix, options)
    steps: list[StepSpec] = []
    for child_index, child in enumerate(raw_steps, start=1):
        child_prefix = f"{prefix}.steps #{child_index}"
        parsed = _parse_step_spec(pipeline_name, index, child)
        if isinstance(parsed, (ParallelSpec, SequenceSpec)):
            raise typer.BadParameter(f"{child_prefix} cannot contain a nested group in YAML v1")
        steps.append(parsed)
    return SequenceSpec(steps=steps)


def _group_steps(prefix: str, options: Any) -> list[Any]:
    if not isinstance(options, dict):
        raise typer.BadParameter(f"{prefix} must be a mapping with a non-empty steps list")
    if set(options) != {"steps"}:
        raise typer.BadParameter(f"{prefix} must contain only the steps key")
    raw_steps = options.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise typer.BadParameter(f"{prefix}.steps must be a non-empty list")
    return raw_steps
