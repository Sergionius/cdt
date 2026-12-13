"""Run record lifecycle and direct-run resource ownership.

This module owns the run record itself (creation and reuse) and the resources
of a direct run: the PID file, the per-run lifecycle lock, the output
recorder, the exit code file and the follow-up auto-prune. The pipeline
runner stays the sequential coordinator and is never imported from here.
Child modes — the detached worker child and the supervised capture child —
take none of these resources: their owning process already holds them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import filelock
import typer

from ..redaction import SecretRedactor
from ..retention import auto_prune_after_run
from ..runs import (
    RunOutputRecorder,
    RunPaths,
    acquire_run_lock,
    ensure_run,
    project_lock,
    release_run_lock,
    run_paths,
    write_exit_code,
    write_text_atomic,
)


def prepare_run_record(
    cwd: Path,
    pipeline: str,
    *,
    record_run: bool,
    ids: list[str] | None = None,
    run_id: str | None = None,
    command: list[str] | None = None,
    detached: bool = False,
    capture_child: bool = False,
    inputs: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
) -> RunPaths | None:
    """Create or reuse the run record; ``None`` for unrecorded runs.

    The supervised capture child must reuse the record created by the capture
    supervisor, never create a second one for the same run.
    """
    if not record_run:
        return None
    if capture_child:
        if run_id is None:
            raise typer.BadParameter("Foreground capture child requires a run record id")
        paths = run_paths(cwd, run_id)
        if not paths.root.exists():
            raise typer.BadParameter(f"Foreground capture child requires an existing run record: {run_id}")
        return paths
    return ensure_run(
        cwd,
        pipeline,
        ids=ids,
        run_id=run_id,
        command=command,
        detached=detached,
        inputs=inputs,
        env=env,
    )


def finalize_exit_code(paths: RunPaths | None, exit_code: int, *, capture_child: bool) -> None:
    """Write the exit code of a run record whose process this call finalizes.

    The direct owner and the detached worker child write the exit code; the
    supervised capture child does not — the exit file stays owned by its
    foreground supervisor.
    """
    if paths is not None and not capture_child:
        write_exit_code(paths.exit, exit_code)


@dataclass(frozen=True)
class RunOwnership:
    """Resources owned by the direct execution owner of a run record.

    The direct owner writes the PID file, holds the per-run lifecycle lock
    until the status, exit code and log are final, tees its own output into
    the run log through the recorder and triggers the follow-up auto-prune.
    Detached worker children and supervised capture children never receive
    this object: the record is finalized by the process that owns it.
    """

    cwd: Path
    paths: RunPaths
    # ``None`` means another owner still holds the lifecycle lock; the run
    # proceeds, but pruning protection stays with the current holder.
    lock: filelock.FileLock | None
    recorder: RunOutputRecorder

    def record_log_line(self, line: str) -> None:
        """Append one complete line to the redacted run log; best-effort."""
        self.recorder.record_line(line)

    def release(self) -> None:
        """Release the owned resources once the run outcome is final.

        The order is part of the contract: first the recorder is closed
        (restoring the terminal streams and flushing the redaction remainder,
        so the log is final), then the lifecycle lock is released, then the
        experimental auto-prune runs exactly once. Every step is best-effort
        and must never replace the original run outcome with a cleanup error.
        """
        self.recorder.close()
        release_run_lock(self.lock)
        auto_prune_after_run(self.cwd, self.paths.run_id)


def acquire_ownership(
    cwd: Path,
    paths: RunPaths | None,
    *,
    env: dict[str, str],
    detached: bool = False,
    capture_child: bool = False,
) -> RunOwnership | None:
    """Take the resources owned by a direct run; ``None`` leaves the record untouched.

    Direct runs tee CDT-owned output into the run log. Detached workers already
    capture the combined subprocess stream, and the supervised capture child is
    streamed by its foreground supervisor, so no recorder is installed there:
    recorder, pid and exit files belong to the caller that owns the process.
    """
    if paths is None or detached or capture_child:
        return None
    write_text_atomic(paths.pid, f"{os.getpid()}\n")
    with project_lock(cwd):
        # The direct owner holds the run lifecycle lock until the exit code
        # is written and the log is closed, so pruning cannot race the run.
        # The supervised capture child and the detached worker child never
        # acquire it themselves: their owning process already holds it.
        lock = acquire_run_lock(paths, timeout=0.0)
    recorder = RunOutputRecorder(paths.log, SecretRedactor.from_env(env))
    recorder.install()
    return RunOwnership(cwd=cwd, paths=paths, lock=lock, recorder=recorder)
