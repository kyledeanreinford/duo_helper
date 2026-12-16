from datetime import date, datetime, timezone

from duo_tracker import live
from duo_tracker.live import LiveToday, from_metrics
from duo_tracker.snapshot import day_metrics

DAY = date(2026, 12, 14)
MIDNIGHT_UTC = int(datetime(2026, 12, 14, tzinfo=timezone.utc).timestamp())


def user(finished: int, declared: int, xp: int) -> dict:
    return {"streak": 300, "currentCourse": {
        "id": "DUOLINGO_PT_EN", "learningLanguage": "pt", "xp": xp,
        "pathSectioned": [{"type": "learning", "index": 0, "units": [
            {"levels": [{"state": "active", "finishedSessions": finished,
                         "totalSessions": declared}]},
        ]}],
    }}


XP = {"summaries": [{"date": MIDNIGHT_UTC, "gainedXp": 999, "numSessions": 11}]}


def test_day_metrics_counts_course_delta_since_last_snapshot():
    m = day_metrics("kyle", user(48, 60, 1300), XP, DAY, lambda cid: (1200, 41, 60))
    assert (m.lessons_today, m.xp_today) == (7, 100)
    assert not m.account_wide and not m.reshape_fallback


def test_day_metrics_reshape_falls_back_to_account_wide():
    m = day_metrics("kyle", user(48, 104, 1300), XP, DAY, lambda cid: (1200, 41, 60))
    assert (m.lessons_today, m.xp_today) == (11, 999)
    assert m.account_wide and m.reshape_fallback


def test_day_metrics_no_baseline_is_account_wide():
    m = day_metrics("kyle", user(48, 60, 1300), XP, DAY, lambda cid: None)
    assert m.lessons_today == 11 and m.account_wide


def test_from_metrics_flags_estimate_and_clamps():
    now = datetime(2026, 12, 14, 9, 30)
    m = day_metrics("kyle", user(48, 60, 1300), XP, DAY, lambda cid: (1200, 41, 60))
    assert from_metrics(m, now) == LiveToday(7, 100, now, estimated=False)
    est = day_metrics("kyle", user(48, 60, 1300), XP, DAY, lambda cid: None)
    assert from_metrics(est, now).estimated


def test_live_today_without_jwt_is_none(monkeypatch):
    monkeypatch.setattr(live, "_cache", {})
    monkeypatch.setattr(live, "_inflight", set())
    monkeypatch.setattr(live, "_spawn", lambda fn: fn())
    monkeypatch.delenv("DUO_JWT_NOBODY", raising=False)
    assert live.live_today("nobody", DAY, engine=None) is None


def test_live_today_caches(monkeypatch):
    calls = []
    monkeypatch.setattr(live, "_cache", {})
    monkeypatch.setattr(live, "_inflight", set())
    monkeypatch.setattr(live, "_spawn", lambda fn: fn())
    monkeypatch.setattr(live, "_fetch",
                        lambda p, d, e: calls.append(p) or LiveToday(3, 40, datetime.now()))
    assert live.live_today("kyle", DAY, None).lessons == 3
    assert live.live_today("kyle", DAY, None).lessons == 3
    assert calls == ["kyle"]


def test_live_today_never_waits_on_duolingo(monkeypatch):
    """A cold or stale cache starts one background refresh and returns what
    is cached now, instead of blocking the page on the fetch."""
    pending = []
    monkeypatch.setattr(live, "_cache", {})
    monkeypatch.setattr(live, "_inflight", set())
    monkeypatch.setattr(live, "_spawn", pending.append)
    monkeypatch.setattr(live, "_fetch", lambda p, d, e: LiveToday(5, 60, datetime.now()))
    assert live.live_today("kyle", DAY, None) is None
    assert live.live_today("kyle", DAY, None) is None   # already in flight
    assert len(pending) == 1
    pending[0]()
    assert live.live_today("kyle", DAY, None).lessons == 5


def test_failed_refresh_keeps_last_good_figure(monkeypatch):
    good = LiveToday(4, 50, datetime.now())
    monkeypatch.setattr(live, "_cache", {("kyle", DAY): (-1e9, good)})
    monkeypatch.setattr(live, "_inflight", set())
    monkeypatch.setattr(live, "_spawn", lambda fn: fn())
    monkeypatch.setattr(live, "_fetch", lambda p, d, e: None)
    assert live.live_today("kyle", DAY, None) == good
