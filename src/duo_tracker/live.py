"""Lessons done so far today, fetched live when the dashboard loads.

The nightly snapshot only lands at 23:59, so the stored rows can't say
anything about today until the day is over. This does the snapshot's own
fetch + delta (snapshot.day_metrics) against the latest stored snapshot
before today, without writing anything, so the live count and the number
tonight's row will hold are computed the same way.

Best-effort by design: a missing JWT, a slow or rejected Duolingo call, or
any parse failure just means the page renders without the live figure.
A short per-person cache keeps reloads from hammering Duolingo.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from duo_tracker.core.config import get_settings
from duo_tracker.duo.auth import decode_user_id
from duo_tracker.duo.client import DuoClient
from duo_tracker.snapshot import _prev_totals, day_metrics

log = logging.getLogger(__name__)

# Page load waits on Duolingo, so keep it short; the page still renders on timeout.
FETCH_TIMEOUT_S = 6.0
CACHE_TTL_S = 60.0

_cache: dict[tuple[str, date], tuple[float, "LiveToday | None"]] = {}


@dataclass(frozen=True)
class LiveToday:
    lessons: int
    xp: int | None
    checked_at: datetime        # local time of the fetch
    estimated: bool = False     # True = account-wide xp_summaries, not the
                                # course delta (no baseline, or a reshape)


def live_today(person: str, today: date, engine) -> LiveToday | None:
    key = (person, today)
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    result = _fetch(person, today, engine)
    _cache[key] = (now, result)
    return result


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
