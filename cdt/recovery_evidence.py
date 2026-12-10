"""Read-only evidence for advisory recovery; never stores configuration contents."""

import hashlib
from pathlib import Path

from . import __version__


def config_digest(cwd: Path) -> str | None:
    try:
        return hashlib.sha256((cwd / "cdt.yaml").read_bytes()).hexdigest()
    except OSError:
        return None


def recovery_evidence(cwd: Path, before: str | None, *, resumed: bool) -> dict:
    after = config_digest(cwd)
    return {
        "version": 1,
        "config_sha256": before if before == after else None,
        "cdt_version": __version__,
        "resumed": resumed,
    }
