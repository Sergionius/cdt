"""Static validation and evaluation of ``when`` input conditions.

Depends only on static specs: executor, planner and validation import from
here directly instead of going through the YAML-parsing config module. The
``typer.BadParameter`` error type is kept intentionally — it is the existing
user-facing error representation.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import typer

from .specs import InputSpec

_INPUT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def evaluate_condition(when: dict[str, Any] | None, inputs: Mapping[str, str] | None) -> str:
    """Evaluate literal input conditions; None denotes an unknown input set."""
    if when is None:
        return "run"
    if inputs is None:
        return "unknown"
    value = inputs.get(when["input"])
    if "present" in when:
        matches = bool(value) == when["present"]
    elif "equals" in when:
        matches = value is not None and value == when["equals"]
    else:
        matches = value is None or value != when["not_equals"]
    return "run" if matches else "skip"


def validate_condition(when: Any, inputs: Mapping[str, InputSpec] | None = None) -> None:
    if not isinstance(when, dict):
        raise typer.BadParameter("when must be a mapping")
    operators = set(when) - {"input"}
    if len(operators) != 1 or not operators <= {"equals", "not_equals", "present"}:
        raise typer.BadParameter("when requires exactly one operator: equals, not_equals or present")
    name = when.get("input")
    if not isinstance(name, str) or _INPUT_NAME_RE.fullmatch(name) is None:
        raise typer.BadParameter("when input must be an input name, without interpolation")
    if inputs is not None and name not in inputs:
        raise typer.BadParameter(f"when references undeclared input: {name}")
    operator = next(iter(operators))
    value = when[operator]
    if operator == "present":
        if not isinstance(value, bool):
            raise typer.BadParameter("when present must be a boolean")
    elif not isinstance(value, str) or "${" in value:
        raise typer.BadParameter(f"when {operator} must be a string without interpolation")
