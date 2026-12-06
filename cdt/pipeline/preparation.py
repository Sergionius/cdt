"""Pipeline preparation: config loading, plugin imports and runtime tree.

Owns everything that must exist before a run record does: loading
``cdt.yaml``, registering built-in steps, importing the plugins explicitly
listed in the config, selecting a pipeline, static validation, ``--input``
validation and building the configured runtime tree. Preparation never
creates run records, never executes steps and never discovers plugins beyond
the explicit ``plugins:`` list; the runner owns everything after that.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from .builtins import register_builtin_steps
from .config import configured_steps, load_pipeline_config, load_plugins, validate_pipeline_inputs
from .validation import validate_pipeline

if TYPE_CHECKING:
    from .configured import ConfiguredStep
    from .executor import ParallelStepGroup, SequentialStepGroup


@dataclass(frozen=True)
class PreparedPipeline:
    """Small typed result with the data the runner needs after preparation.

    Carries the normalized inputs and the configured runtime tree. It holds
    no run record, no execution state and no plugin registry beyond the
    imports performed during preparation.
    """

    inputs: dict[str, str]
    steps: list[ConfiguredStep | ParallelStepGroup | SequentialStepGroup]


def prepare_pipeline(cwd: Path, name: str, inputs: Mapping[str, str] | None) -> PreparedPipeline:
    """Load and validate everything a run needs before any run record exists."""
    config = load_pipeline_config(cwd)
    register_builtin_steps()
    load_plugins(config.plugins)
    try:
        pipeline = config.pipelines[name]
    except KeyError as exc:
        available = ", ".join(sorted(config.pipelines)) or "none"
        raise typer.BadParameter(f"Unknown pipeline: {name}. Available pipelines: {available}") from exc
    errors = validate_pipeline(config, name)
    if errors:
        raise typer.BadParameter("Invalid pipeline config: " + "; ".join(error["message"] for error in errors))
    normalized_inputs = dict(inputs or {})
    validate_pipeline_inputs(pipeline, normalized_inputs)
    return PreparedPipeline(inputs=normalized_inputs, steps=configured_steps(pipeline))
