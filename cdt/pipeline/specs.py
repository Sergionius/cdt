"""Static pipeline description models parsed from cdt.yaml.

Pure data: spec dataclasses and union types shared by YAML parsing
(``config.py``), planning, validation, preflight and configured-step building
(``configured.py``). Static specs must not import runtime modules (executor,
context) or the CLI; the only dependency is the retry policy value object.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .policy import RetryPolicy


@dataclass(frozen=True)
class StepSpec:
    name: str
    options: dict[str, Any] = field(default_factory=dict)
    when: dict[str, Any] | None = None
    retry: RetryPolicy | None = None
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class SequenceSpec:
    steps: list[StepSpec]


@dataclass(frozen=True)
class ParallelSpec:
    steps: list[StepSpec | SequenceSpec]


PipelineItemSpec = StepSpec | ParallelSpec | SequenceSpec


@dataclass(frozen=True)
class InputSpec:
    name: str
    required: bool = False
    pattern: str | None = None


@dataclass(frozen=True)
class PipelineSpec:
    name: str
    steps: list[PipelineItemSpec]
    risk: str = "standard"
    inputs: dict[str, InputSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class PipelineConfig:
    path: Path
    plugins: list[str]
    pipelines: dict[str, PipelineSpec]
