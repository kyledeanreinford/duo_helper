"""Lessons done so far today, fetched live when the dashboard loads.

The nightly snapshot only lands at 23:59, so the stored rows can't say
anything about today until the day is over. This does the snapshot's own
fetch + delta (snapshot.day_metrics) against the latest stored snapshot
before today, without writing anything, so the live count and the number
tonight's row will hold are computed the same way.

Best-effort by design: a missing JWT, a slow or rejected Duolingo call, or
any parse failure just means the page renders without the live figure.

Never on the request path: the user fetch is the untrimmed ~14 MB payload,
so the page only ever reads the cache (stale-while-revalidate). A stale or
missing entry kicks off one background refresh and the page renders with
whatever is cached, stamped with its "checked HH:MM" time; the next load
picks up the fresh figure.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from duo_tracker.core.config import get_settings
from duo_tracker.duo.auth import decode_user_id
from duo_tracker.duo.client import DuoClient
from duo_tracker.snapshot import _prev_totals, day_metrics

log = logging.getLogger(__name__)

# Runs in the background, so it can afford to wait for the big payload.
FETCH_TIMEOUT_S = 20.0
CACHE_TTL_S = 60.0

_cache: dict[tuple[str, date], tuple[float, "LiveToday | None"]] = {}
_inflight: set[tuple[str, date]] = set()
_lock = threading.Lock()


def _spawn(fn) -> None:
    threading.Thread(target=fn, daemon=True).start()


@dataclass(frozen=True)
class LiveToday:
    lessons: int
    xp: int | None
    checked_at: datetime        # local time of the fetch
    estimated: bool = False     # True = account-wide xp_summaries, not the
                                # course delta (no baseline, or a reshape)


def live_today(person: str, today: date, engine) -> LiveToday | None:
    """The cached figure for today (None until the first fetch lands).
    Never waits on Duolingo: a stale or missing entry starts one background
    refresh, and the page renders with what is cached right now."""
    key = (person, today)
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
            return hit[1]
        start = key not in _inflight
        if start:
            _inflight.add(key)
    if start:
        _spawn(lambda: _refresh(key, engine))
    hit = _cache.get(key)
    return hit[1] if hit else None


def _refresh(key: tuple[str, date], engine) -> None:
    person, today = key
    try:
        result = _fetch(person, today, engine)
        prev = _cache.get(key)
        # A failed refresh keeps the last good figure rather than hiding it.
        if result is None and prev is not None and prev[1] is not None:
            result = prev[1]
        with _lock:
            _cache[key] = (time.monotonic(), result)
    finally:
        with _lock:
            _inflight.discard(key)


def _fetch(person: str, today: date, engine) -> LiveToday | None:
    settings = get_settings()
    try:
        account = next((a for a in settings.accounts() if a.person == person), None)
    except RuntimeError:
        account = None  # no JWT in this environment
    if account is None:
        return None
    try:
        user_id = decode_user_id(account.jwt, person)
        with DuoClient(account.jwt, person, timeout=FETCH_TIMEOUT_S) as client:
            user_raw = client.get_user(user_id)
            xp_raw = client.get_xp_summaries(user_id, today - timedelta(days=7))
        m = day_metrics(person, user_raw, xp_raw, today,
                        lambda cid: _prev_totals(engine, person, cid, today))
    except Exception:
        log.warning("live today fetch failed for %s", person, exc_info=True)
        return None
    return from_metrics(m, datetime.now(tz=ZoneInfo(settings.timezone)))


def from_metrics(m, checked_at: datetime) -> LiveToday | None:
    if m.lessons_today is None:
        return None
    return LiveToday(
        lessons=max(m.lessons_today, 0),
        xp=m.xp_today,
        checked_at=checked_at,
        estimated=m.account_wide,
    )
