"""The authoritative dynamic interest list (``InterestStore``).

``poll_all()`` calls ``fetch()`` on every configured source, isolating each
source's failure (logged, recorded in the returned :class:`PollResult`), and
merges the results: values are deduplicated case-insensitively *per source*,
new and re-seen interests get ``expires_at = discovered_at + retention_days``
(re-seeing refreshes retention), and everything is persisted through the
:class:`~local_bugle.persistence.StateStore`.

``expire_stale(now)`` removes every interest whose ``expires_at`` has passed and
returns the dropped set; the caller publishes
:class:`~local_bugle.models.InterestsDropped` so the Logger records each drop
(Req. 3.2, SRS-BU-EVT-03).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

import httpx

from local_bugle.interests.base import InterestSource, normalize_value, value_key
from local_bugle.interests.factory import SecretResolver, build_sources
from local_bugle.models import Interest, ensure_utc, utcnow
from local_bugle.persistence.state_store import StateStore

if TYPE_CHECKING:
    from local_bugle.config import Settings

__all__ = ["InterestStore", "PollResult"]

log = logging.getLogger(__name__)


@dataclass(slots=True)
class PollResult:
    """Outcome of one ``poll_all()``."""

    #: Interests stored or refreshed by this poll (as persisted).
    interests: list[Interest] = field(default_factory=list)
    #: ``source_id -> error message`` for sources whose fetch failed.
    failures: dict[str, str] = field(default_factory=dict)
    #: Source ids that were polled successfully.
    succeeded: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


class InterestStore:
    """Owns the interest list; sources are polled, merged and expired here."""

    def __init__(
        self,
        state_store: StateStore,
        sources: Iterable[InterestSource] = (),
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._state = state_store
        self._sources: dict[str, InterestSource] = {}
        self._lock = threading.RLock()
        self._now: Callable[[], datetime] = utcnow if clock is None else clock
        self.interests: dict[str, Interest] = {}
        for source in sources:
            self.add_source(source)
        self.reload()

    # -- construction ---------------------------------------------------------------

    @classmethod
    def from_state_store(
        cls,
        state_store: StateStore,
        *,
        settings: Settings | None = None,
        secret_resolver: SecretResolver | None = None,
        client: httpx.Client | None = None,
        errors: dict[str, str] | None = None,
    ) -> InterestStore:
        """Build sources from the ``interest_sources`` table (invalid rows skipped)."""
        sources = build_sources(
            state_store.list_interest_sources(),
            settings=settings,
            secret_resolver=secret_resolver,
            client=client,
            errors=errors,
        )
        return cls(state_store, sources)

    # -- sources ------------------------------------------------------------------

    @property
    def sources(self) -> list[InterestSource]:
        return list(self._sources.values())

    def add_source(self, source: InterestSource) -> None:
        with self._lock:
            self._sources[source.source_id] = source

    def remove_source(self, source_id: str) -> bool:
        with self._lock:
            return self._sources.pop(source_id, None) is not None

    # -- queries --------------------------------------------------------------------

    def reload(self) -> None:
        """Refresh the in-memory view from the StateStore."""
        with self._lock:
            self.interests = {i.interest_id: i for i in self._state.list_interests()}

    def active_interests(self, now: datetime | None = None) -> list[Interest]:
        """Interests not yet expired at ``now`` (default: current time)."""
        now = ensure_utc(now) if now is not None else self._now()
        return self._state.list_interests(active_at=now)

    # -- polling ---------------------------------------------------------------------

    def poll_all(self, now: datetime | None = None) -> PollResult:
        """Fetch every source, isolating failures, and merge the results."""
        result = PollResult()
        with self._lock:
            now = ensure_utc(now) if now is not None else self._now()
            for source in list(self._sources.values()):
                try:
                    fetched = source.fetch()
                except Exception as exc:  # one source must never block the others
                    message = str(exc) or type(exc).__name__
                    log.warning("interest source %s failed: %s", source.source_id, message)
                    result.failures[source.source_id] = message
                    continue
                try:
                    result.interests.extend(self._merge(source, fetched, now))
                except Exception as exc:
                    message = f"could not store interests: {exc}"
                    log.error("interest source %s: %s", source.source_id, message)
                    result.failures[source.source_id] = message
                    continue
                result.succeeded.append(source.source_id)
            self.reload()
        return result

    def _merge(
        self, source: InterestSource, fetched: Iterable[Interest], now: datetime
    ) -> list[Interest]:
        existing = {value_key(i.value): i for i in self._state.list_interests(source.source_id)}
        expires_at = source.expires_at(now)
        seen: set[str] = set()
        batch: list[Interest] = []
        for item in fetched:
            value = normalize_value(item.value)
            key = value.casefold()
            if not value or key in seen:
                continue
            seen.add(key)
            prior = existing.get(key)
            if prior is not None:
                # Re-seen (any casing): keep stored id/value/discovered_at, refresh expiry.
                batch.append(
                    Interest(
                        source_id=source.source_id,
                        value=prior.value,
                        discovered_at=prior.discovered_at,
                        expires_at=expires_at,
                        interest_id=prior.interest_id,
                    )
                )
            else:
                batch.append(
                    Interest(
                        source_id=source.source_id,
                        value=value,
                        discovered_at=now,
                        expires_at=expires_at,
                    )
                )
        return self._state.upsert_interests(batch) if batch else []

    # -- expiry -------------------------------------------------------------------------

    def expire_stale(self, now: datetime | None = None) -> list[Interest]:
        """Remove and return every interest whose ``expires_at`` has passed.

        The caller should publish ``InterestsDropped(interests=dropped)`` so each
        drop is logged (SRS-BU-EVT-03).
        """
        with self._lock:
            now = ensure_utc(now) if now is not None else self._now()
            dropped = [i for i in self._state.list_interests() if i.is_expired(now)]
            if dropped:
                self._state.delete_interests(i.interest_id for i in dropped)
                log.info("expired %d interest(s)", len(dropped))
            self.reload()
        return dropped
