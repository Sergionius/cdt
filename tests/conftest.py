"""Shared fixtures for deterministic time in unit tests.

Time-dependent unit tests must not read real clocks: pass a fixed moment
through the production ``now``/``now_value`` parameters, or patch the clock
of the consumer module when it has no injection point. The fixtures here are
opt-in (never ``autouse``); integration checks that drive real processes keep
their real monotonic timers and waits.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import ModuleType

import pytest

# A fixed UTC moment shared by calendar-sensitive unit tests. Any other year
# or day would do: retention decisions must depend only on the relative age
# of the records, never on the absolute calendar date.
FIXED_NOW = datetime(2026, 10, 22, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def fixed_now() -> datetime:
    """Fixed UTC moment to pass through ``now``/``now_value`` parameters."""
    return FIXED_NOW


class ManagedMonotonicClock:
    """Monotonic clock that moves only when the test advances it."""

    def __init__(self, start: float = 1000.0) -> None:
        self._value = float(start)

    def __call__(self) -> float:
        return self._value

    def advance(self, seconds: float) -> None:
        """Move the clock forward without real waiting."""
        self._value += float(seconds)


@pytest.fixture
def managed_clock() -> ManagedMonotonicClock:
    """Controllable monotonic clock: advance it instead of real waiting."""
    return ManagedMonotonicClock()


@pytest.fixture
def freeze_datetime(monkeypatch):
    """Patch ``datetime`` in a consumer module so ``datetime.now()`` is fixed.

    For production paths without a ``now``/``now_value`` injection point, for
    example the pre-deletion recheck and the default planning clock in
    ``cdt.retention``, record creation in ``cdt.runs`` and the ``history
    prune`` CLI. The replacement is a ``datetime`` subclass, so
    ``fromisoformat``, ``timedelta`` arithmetic and ``astimezone`` keep
    working; only ``now`` returns the fixed moment.
    """

    def _freeze(module: ModuleType, moment: datetime = FIXED_NOW) -> datetime:
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: ARG003 - None means "no timezone conversion"
                if tz is None:
                    return moment
                return moment.astimezone(tz)

        monkeypatch.setattr(module, "datetime", FrozenDatetime)
        return moment

    return _freeze
