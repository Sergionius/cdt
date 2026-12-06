"""Release rollback boundary operations: snapshot, persistence and restore.

The context keeps the snapshots registry (``_rollback_snapshots``) as the
single source of truth: the in-memory copy stays authoritative and the
on-disk copy under ``<run_dir>/snapshots`` is best-effort only. This module
must not import runner, executor or CLI modules: the context import is
type-only.
"""

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

import typer

if TYPE_CHECKING:
    from .context import PipelineContext


def snapshot_name(path: Path) -> str:
    """Collision-resistant on-disk name for a snapshotted absolute path."""
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]
    return f"{digest}-{path.name}"


def capture_file_snapshot(path: Path) -> tuple[Path, bytes]:
    """Resolve a release file and read its exact current bytes for rollback."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise typer.BadParameter(f"Cannot snapshot missing release file: {path}")
    return resolved, resolved.read_bytes()


def persist_snapshot(run_dir: Path | None, resolved: Path, data: bytes) -> None:
    """Best-effort on-disk copy under <run_dir>/snapshots; never authoritative."""
    if run_dir is None:
        return
    snapshots_dir = run_dir / "snapshots"
    try:
        snapshots_dir.mkdir(parents=True, exist_ok=True)
        target = snapshots_dir / snapshot_name(resolved)
        if not target.exists():
            target.write_bytes(data)
    except OSError:
        # Snapshot persistence is best-effort; the in-memory copy stays authoritative.
        pass


def restore_snapshots(snapshots: dict[Path, bytes]) -> list[Path]:
    """Restore snapshotted bytes exactly, clear the registry and return restored paths."""
    restored: list[Path] = []
    for path, data in snapshots.items():
        path.write_bytes(data)
        restored.append(path)
    snapshots.clear()
    return restored


def close_rollback_boundary(ctx: "PipelineContext") -> None:
    """Close the pre-commit rollback boundary after the release commit succeeded."""
    ctx.rollback_closed = True
