"""Configured-step execution: interpolation, retries, timeouts, runtime tree.

Bridges static specs (``specs.py``) to executable steps. Building the runtime
tree reuses the executor's group types, and ``PipelineContext`` is referenced
type-only — configured steps receive the live context at call time. Stable
step ids come from the spec tree; each retry attempt gets a fresh runtime step
instance; build timing wraps the whole configured call, not single attempts.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import typer

from ..runner import supports_process_groups
from ..versioning import _current_flutter_version
from .executor import ParallelStepGroup, SequentialStepGroup
from .policy import RetryableStepError, RetryPolicy, run_with_retry_policy
from .registry import get_step_factory, get_step_metadata
from .specs import ParallelSpec, PipelineItemSpec, PipelineSpec, SequenceSpec

if TYPE_CHECKING:
    from .context import PipelineContext

_INTERPOLATION_RE = re.compile(r"\$\{([^}]+)\}")


@dataclass
class ConfiguredStep:
    name: str
    options: dict[str, Any]
    step_id: str | None = None
    when: dict[str, Any] | None = None
    retry: RetryPolicy | None = None
    timeout_seconds: float | None = None

    def run(self, ctx: PipelineContext) -> None:
        metadata = get_step_metadata(self.name)
        attempt_id = self.step_id or self.name
        # Build leaves are measured around the whole configured call — option
        # resolution, retries, retry delays and artifact registration — never
        # around individual retry attempts.
        timed = metadata.risk == "build"
        if timed:
            ctx.begin_build_timing(attempt_id, self.name)
        outcome = "success"
        try:
            resolved_options = resolve_value(self.options, ctx)
            self._inject_timeout_option(resolved_options)
            policy = self.retry or RetryPolicy()
            if policy.enabled:
                # Defense in depth: validation already rejects retries for steps
                # without the explicit retry_safe capability.
                if not metadata.retry_safe:
                    raise typer.BadParameter(
                        f"Step {self.name} is not declared retry_safe; "
                        "retry.max_attempts > 1 requires an explicit retry-safe step"
                    )

            def attempt() -> None:
                # A fresh runtime instance per attempt: the previous instance may
                # keep state mutated by the failed attempt.
                step = get_step_factory(self.name)(**resolved_options)
                step.run(ctx)

            def on_retryable_failure(count: int, exc: RetryableStepError) -> None:
                ctx.mark_step_retry(attempt_id, count, str(exc))

            try:
                run_with_retry_policy(policy, attempt, on_retryable_failure=on_retryable_failure, sleep=time.sleep)
            except RetryableStepError as exc:
                if policy.enabled:
                    # Exhaustion is terminal: keep the final attempts count recorded.
                    ctx.mark_step_retry(attempt_id, policy.max_attempts, str(exc))
                raise
        except KeyboardInterrupt:
            outcome = "cancelled"
            raise
        except BaseException:
            outcome = "failed"
            raise
        finally:
            if timed:
                ctx.finish_build_timing(attempt_id, outcome)

    def _inject_timeout_option(self, resolved_options: dict[str, Any]) -> None:
        """Deliver the envelope timeout into the declared native option.

        Validation already rejects missing capabilities, ambiguous settings and
        unsupported platforms; these runtime checks are defense in depth.
        """
        if self.timeout_seconds is None:
            return
        timeout_option = get_step_metadata(self.name).timeout_option
        if not timeout_option:
            raise typer.BadParameter(
                f"Step {self.name} does not declare a native timeout parameter (timeout_option); "
                "timeout_seconds requires an explicit step capability"
            )
        if timeout_option in resolved_options:
            raise typer.BadParameter(
                f"Step {self.name} received both timeout_seconds and with.{timeout_option}; "
                "remove one to make the timeout unambiguous"
            )
        if not supports_process_groups():
            raise typer.BadParameter(
                f"timeout_seconds requires a platform with POSIX process groups; this platform ({os.name}) "
                f"cannot guarantee process-tree termination for {self.name}"
            )
        resolved_options[timeout_option] = self.timeout_seconds


def configured_steps(pipeline: PipelineSpec) -> list[ConfiguredStep | ParallelStepGroup | SequentialStepGroup]:
    return [_configured_item(item, str(index)) for index, item in enumerate(pipeline.steps)]


def _configured_item(
    item: PipelineItemSpec,
    step_id: str,
) -> ConfiguredStep | ParallelStepGroup | SequentialStepGroup:
    if isinstance(item, ParallelSpec):
        children = [_configured_item(child, f"{step_id}/{index}") for index, child in enumerate(item.steps)]
        return ParallelStepGroup(children, step_id=step_id)
    if isinstance(item, SequenceSpec):
        children = [
            ConfiguredStep(step.name, step.options, f"{step_id}/{index}", step.when, step.retry, step.timeout_seconds)
            for index, step in enumerate(item.steps)
        ]
        return SequentialStepGroup(children, step_id=step_id)
    return ConfiguredStep(item.name, item.options, step_id, item.when, item.retry, item.timeout_seconds)


def resolve_value(value: Any, ctx: PipelineContext) -> Any:
    if isinstance(value, str):
        return _INTERPOLATION_RE.sub(lambda match: str(_resolve_expression(match.group(1), ctx)), value)
    if isinstance(value, list):
        return [resolve_value(item, ctx) for item in value]
    if isinstance(value, dict):
        return {key: resolve_value(item, ctx) for key, item in value.items()}
    return value


def _resolve_expression(expression: str, ctx: PipelineContext) -> str:
    key = expression.strip()
    if key == "ids":
        return ", ".join(ctx.ids)
    if key == "flutter.version":
        return ctx.values.get("flutter.version") or _current_flutter_version(ctx.cwd)
    if key.startswith("inputs."):
        input_key = key.removeprefix("inputs.")
        try:
            return ctx.inputs[input_key]
        except KeyError as exc:
            raise typer.BadParameter(f"Missing pipeline input: {input_key}") from exc
    if key.startswith("values."):
        value_key = key.removeprefix("values.")
        try:
            return ctx.values[value_key]
        except KeyError as exc:
            raise typer.BadParameter(f"Missing pipeline value: {value_key}") from exc
    if key.startswith("artifact."):
        parts = key.split(".")
        if len(parts) != 3:
            raise typer.BadParameter(f"Invalid artifact interpolation: ${{{key}}}")
        artifact = ctx.artifact(parts[1])
        attr = parts[2]
        if attr == "path":
            return str(artifact.path)
        if attr == "kind":
            return str(artifact.kind.value)
        if attr == "label":
            return artifact.label
        raise typer.BadParameter(f"Unknown artifact interpolation attribute: {attr}")
    return ctx.require_env(key)
