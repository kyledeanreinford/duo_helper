import json
from pathlib import Path

from duo_tracker.duo.models import CurrentCourse, UserPayload
from duo_tracker.snapshot import _delta_metrics, _is_reshape, course_totals

FIXTURES = Path(__file__).parent / "fixtures"


def test_totals_from_real_fixture():
    user = UserPayload.model_validate(json.loads((FIXTURES / "user_payload.json").read_text()))
    xp, sessions, declared = course_totals(user.currentCourse)
    assert xp == 16035  # currentCourse.xp at capture time
    # Fixture keeps units for the first three sections; all of section 1's
    # 11 units were passed, plus 8+ units into section 2 — a real number.
    assert sessions and sessions > 100
    assert declared and declared >= sessions  # declared can't be less than finished


def test_totals_exclude_daily_refresh():
    course = CurrentCourse.model_validate({
        "xp": 500,
        "pathSectioned": [
            {"type": "learning", "units": [
                {"levels": [{"finishedSessions": 3, "totalSessions": 5}]}]},
            {"type": "daily_refresh", "units": [
                {"levels": [{"finishedSessions": 9, "totalSessions": 9}]}]},
        ],
    })
    assert course_totals(course) == (500, 3, 5)


def test_totals_missing_path():
    assert course_totals(None) == (None, None, None)
    assert course_totals(CurrentCourse(xp=42)) == (42, None, None)


def test_delta_metrics_chess_immune():
    # Chess XP moves account-wide numbers but not the course totals.
    assert _delta_metrics("kyle", xp_total=17066, sessions_total=210, prev=(16035, 193)) == (1031, 17)


def test_delta_metrics_clamps_xp_but_passes_through_negative_lessons():
    # xp is cumulative and clamped defensively; a negative lessons delta is
    # passed through as-is — the caller (snapshot_one) decides whether that
    # means a course reshape and needs the xp_summaries fallback.
    assert _delta_metrics("kyle", xp_total=100, sessions_total=5, prev=(16035, 193)) == (0, -188)


def test_delta_metrics_no_sessions_total():
    assert _delta_metrics("kyle", xp_total=17066, sessions_total=None, prev=(16035, 193)) == (1031, None)


def test_is_reshape_detects_either_direction():
    # Confirmed live: -44 declared on 2026-07-31, then +44 (the same 44
    # reappearing pre-completed) on 2026-08-12. Both must be caught.
    assert _is_reshape(declared_total=136, prev_declared=180, lessons_today=-44) is True
    assert _is_reshape(declared_total=180, prev_declared=136, lessons_today=51) is True


def test_is_reshape_false_on_real_progress():
    # Declared total unchanged, finished sessions moved up normally.
    assert _is_reshape(declared_total=690, prev_declared=690, lessons_today=7) is False


def test_is_reshape_falls_back_to_negative_heuristic_without_declared_baseline():
    # Pre-migration rows have no declared_total on either side.
    assert _is_reshape(declared_total=None, prev_declared=None, lessons_today=-5) is True
    assert _is_reshape(declared_total=None, prev_declared=None, lessons_today=5) is False
    # Only one side known -> can't compare, falls back the same way.
    assert _is_reshape(declared_total=180, prev_declared=None, lessons_today=5) is False
