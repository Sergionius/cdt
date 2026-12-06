"""Build timing operations for PipelineContext.

Mechanics of starting and finishing build-leaf measurements. The context
stays the single source of mutable state and coordinates its transitions;
this module receives the live context and touches only the timing fields.
It must not import runner, executor or CLI modules: the context import is
type-only.
"""

import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .context import PipelineContext


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _monotonic() -> float:
    return time.monotonic()


def begin_build_timing(ctx: "PipelineContext", step_id: str, name: str) -> None:
    """Start a build-leaf measurement; the monotonic start stays in memory only."""
    ctx._build_timer_starts[step_id] = _monotonic()
    ctx.build_timings[step_id] = {
        "name": name,
        "started_at": _now(),
        "finished_at": None,
        "duration_seconds": None,
        "outcome": None,
    }
    ctx.write_status("running")


def finish_build_timing(ctx: "PipelineContext", step_id: str, outcome: str) -> None:
    """Finalize a build-leaf measurement without changing the step result itself."""
    entry = ctx.build_timings.get(step_id)
    if entry is None or entry["finished_at"] is not None:
        return
    start = ctx._build_timer_starts.pop(step_id, None)
    if start is not None:
        entry["duration_seconds"] = max(0.0, _monotonic() - start)
    entry["finished_at"] = _now()
    entry["outcome"] = outcome
    ctx.write_status("running")
