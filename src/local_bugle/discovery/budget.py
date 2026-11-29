"""AIBudgetTracker: per-run and per-period AI spend ceilings (Req. §9, design §8.1).

Both ceilings are optional and independent. Reaching either one triggers the
same Scenario 3 behaviour — remaining articles are skipped for the rest of the
run (no cheaper fallback, no shortened chapters) and the run continues to
assembly — never a harder failure.

* per-run: total cost recorded by this tracker's run (seeded from the ledger,
  so a re-created tracker for the same run keeps its total).
* per-period: ``StateStore.sum_cost(since=period_start)`` over a rolling window
  of ``period_days`` ending now.

Once a ceiling is hit the tracker latches: :meth:`check_ceiling` keeps
returning ``True`` for the rest of the run even if the window moves on.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from local_bugle.config import BudgetSettings, Settings
from local_bugle.models import CostEntry, ensure_utc, utcnow
from local_bugle.persistence import StateStore

__all__ = ["AIBudgetTracker", "BudgetExhausted"]

log = logging.getLogger(__name__)


class BudgetExhausted(Exception):
    """Signal that the AI budget ceiling is reached; skip remaining articles (Scenario 3)."""

    def __init__(self, reason: str = "AI budget ceiling reached") -> None:
        super().__init__(reason)
        self.reason = reason


class AIBudgetTracker:
    """Records AI usage to the cost ledger and enforces spend ceilings."""

    def __init__(
        self,
        store: StateStore,
        *,
        run_id: str | None = None,
        per_run_usd: float | None = None,
        per_period_usd: float | None = None,
        period_days: int = 30,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        if per_run_usd is not None and per_run_usd < 0:
            raise ValueError("per_run_usd must be >= 0")
        if per_period_usd is not None and per_period_usd < 0:
            raise ValueError("per_period_usd must be >= 0")
        if period_days < 1:
            raise ValueError("period_days must be >= 1")
        self.store = store
        self.run_id = run_id
        self.per_run_usd = per_run_usd
        self.per_period_usd = per_period_usd
        self.period_days = int(period_days)
        self._clock = clock
        self._lock = threading.RLock()
        self._spent = store.sum_cost(run_id=run_id) if run_id is not None else 0.0
        self._tokens = 0
        self._exhausted_reason: str | None = None

    @classmethod
    def from_settings(
        cls,
        store: StateStore,
        settings: Settings | BudgetSettings,
        *,
        run_id: str | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> AIBudgetTracker:
        budget = settings.budget if isinstance(settings, Settings) else settings
        return cls(
            store,
            run_id=run_id,
            per_run_usd=budget.per_run_usd,
            per_period_usd=budget.per_period_usd,
            period_days=budget.period_days,
            clock=clock,
        )

    # -- accounting ----------------------------------------------------------------

    @property
    def spent(self) -> float:
        """USD spent by this run so far."""
        return self._spent

    @property
    def tokens_used(self) -> int:
        """Tokens recorded through this tracker instance."""
        return self._tokens

    def period_start(self) -> datetime:
        return ensure_utc(self._clock()) - timedelta(days=self.period_days)

    def period_spent(self) -> float:
        """USD spent across all runs in the current rolling period."""
        return self.store.sum_cost(since=self.period_start())

    def record_usage(self, tokens: int, cost_usd: float) -> None:
        """Append one entry to ``cost_ledger`` and update the run's running total."""
        tokens = max(0, int(tokens))
        cost_usd = max(0.0, float(cost_usd))
        with self._lock:
            self.store.append_cost_entry(
                CostEntry(
                    tokens=tokens,
                    cost_usd=cost_usd,
                    run_id=self.run_id,
                    recorded_at=ensure_utc(self._clock()),
                )
            )
            self._spent += cost_usd
            self._tokens += tokens

    # -- ceilings --------------------------------------------------------------------

    @property
    def exhausted(self) -> bool:
        return self._exhausted_reason is not None

    @property
    def exhausted_reason(self) -> str | None:
        return self._exhausted_reason

    def check_ceiling(self) -> bool:
        """``True`` if either ceiling is reached (and from then on, for the whole run).

        Call before every LLM call; ``True`` means *do not call the LLM*.
        """
        with self._lock:
            if self._exhausted_reason is not None:
                return True
            reason: str | None = None
            if self.per_run_usd is not None and self._spent >= self.per_run_usd:
                reason = (
                    f"per-run AI budget reached (${self._spent:.4f} of ${self.per_run_usd:.4f})"
                )
            elif self.per_period_usd is not None:
                period_total = self.period_spent()
                if period_total >= self.per_period_usd:
                    reason = (
                        f"{self.period_days}-day AI budget reached "
                        f"(${period_total:.4f} of ${self.per_period_usd:.4f})"
                    )
            if reason is not None:
                self._exhausted_reason = reason
                log.info("budget exhausted for run %s: %s", self.run_id or "-", reason)
                return True
            return False

    def ensure_available(self) -> None:
        """Raise :class:`BudgetExhausted` if :meth:`check_ceiling` is ``True``."""
        if self.check_ceiling():
            raise BudgetExhausted(self._exhausted_reason or "AI budget ceiling reached")
