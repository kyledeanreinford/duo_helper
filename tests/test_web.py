import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from duo_tracker.duo.models import CurrentCourse
from duo_tracker.web import (
    ASSUMED_LESSONS_PER_UNIT,
    compute_stats,
    eta_shift,
    needed_pace,
    path_progress,
    percent_done,
    project_path,
    remaining_a2_from_path,
    remaining_a2_lessons,
    units_from_path,
)

FIXTURES = Path(__file__).parent / "fixtures"


def test_remaining_a2_lessons_uses_assumption():
    assert remaining_a2_lessons(19) == (131 - 19) * ASSUMED_LESSONS_PER_UNIT
    assert remaining_a2_lessons(None) is None
    assert remaining_a2_lessons(131) == 0
    assert remaining_a2_lessons(200) == 0  # past the target never goes negative


def test_remaining_a2_from_path():
    course = CurrentCourse.model_validate({
        "pathSectioned": [
            {"type": "learning", "index": 0, "units": [
                # completed: contributes 0 (its leftover is the skipped optional)
                {"levels": [{"state": "passed", "finishedSessions": 21, "totalSessions": 22}]},
                # in progress: 22 - 9 declared, minus the optional = 12
                {"levels": [{"state": "active", "finishedSessions": 9, "totalSessions": 22}]},
                # untouched: 22 declared, minus the optional = 21
                {"levels": [{"state": "locked", "finishedSessions": 0, "totalSessions": 22}]},
            ]},
            # B1 section — outside the A2 target, ignored
            {"type": "learning", "index": 4, "units": [
                {"levels": [{"state": "locked", "finishedSessions": 0, "totalSessions": 6}]},
            ]},
            # daily refresh — ignored
            {"type": "daily_refresh", "units": [
                {"levels": [{"state": "locked", "finishedSessions": 0, "totalSessions": 5}]},
            ]},
        ],
    })
    assert remaining_a2_from_path(course) == 12 + 21
    assert remaining_a2_from_path(None) is None
    assert remaining_a2_from_path(CurrentCourse()) is None
    # done=21 (completed) + 9 (in-progress) + 0 (untouched) = 30; total=63
    assert percent_done(course, (0,)) == pytest.approx(100 * 30 / 63)


def test_remaining_a2_zero_is_real_not_missing():
    """A2 fully done (0 remaining) must not collapse to None — that would
    wrongly trigger the flat-24 fallback and report lessons still owed."""
    course = CurrentCourse.model_validate({
        "pathSectioned": [{"type": "learning", "index": 0, "units": [
            {"levels": [{"state": "passed", "finishedSessions": 21, "totalSessions": 22}]},
        ]}],
    })
    assert remaining_a2_from_path(course) == 0
    assert percent_done(course, (0,)) == pytest.approx(100.0)


def test_path_progress_no_data_vs_all_locked():
    # No pathSectioned at all -> genuinely unknown
    assert path_progress(CurrentCourse(), None) is None
    # Sections exist but units carry no levels (not yet loaded) -> unknown
    course = CurrentCourse.model_validate({
        "pathSectioned": [{"type": "learning", "index": 0, "units": [{"unitIndex": 0}]}],
    })
    assert path_progress(course, None) is None


def test_percent_overall_weighted_by_declared_sessions():
    # Two sections: one small (10 sessions, done), one huge (990, untouched).
    # Overall percent should be ~1%, not 50% (naive per-section average).
    course = CurrentCourse.model_validate({
        "pathSectioned": [
            {"type": "learning", "index": 0, "units": [
                {"levels": [{"state": "passed", "finishedSessions": 9, "totalSessions": 10}]},
            ]},
            {"type": "learning", "index": 1, "units": [
                {"levels": [{"state": "locked", "finishedSessions": 0, "totalSessions": 990}]},
            ]},
        ],
    })
    pct = percent_done(course, None)
    assert pct is not None and pct < 2.0


def test_remaining_a2_from_real_fixture():
    course = CurrentCourse.model_validate(
        json.loads((FIXTURES / "user_payload.json").read_text())["currentCourse"])
    # Fixture only carries units for S1-S3 (S4+ trimmed), so this is the
    # S2+S3 remainder at capture time; exactness matters, not magnitude.
    remaining = remaining_a2_from_path(course)
    assert remaining and 1000 < remaining < 1200
    # Fixture trims S4+ to metadata-only (no per-unit levels), so those
    # sections don't count toward "seen" — percent is S1-S3 only here, but
    # must still be well under 100 (S2/S3 barely started).
    pct = percent_done(course, (0, 1, 2))
    assert pct is not None and 0 < pct < 50


def test_units_from_real_fixture():
    course = CurrentCourse.model_validate(
        json.loads((FIXTURES / "user_payload.json").read_text())["currentCourse"])
    units = units_from_path(course)
    # 19 completed + the active unit at capture time (S2 · U9).
    assert sum(u.completed for u in units) == 19
    active = [u for u in units if not u.completed]
    assert len(active) == 1 and active[0].label == "S2 · U9"
    assert active[0].sessions_done < active[0].total_sessions
    # Ordinals are per-section, matching the Duolingo UI.
    assert units[0].label == "S1 · U1"
    assert units[11].label == "S2 · U1"
    # Every completed unit's counts are real session sums.
    assert all(u.sessions_done > 0 for u in units if u.completed)


def test_units_skipped_unit_visible():
    course = CurrentCourse.model_validate({
        "pathSectioned": [{
            "type": "learning", "index": 0,
            "units": [
                {"levels": [{"state": "passed", "finishedSessions": 4, "totalSessions": 4}]},
                # tested out: passed but barely any sessions done
                {"levels": [{"state": "passed", "finishedSessions": 1, "totalSessions": 8}]},
            ],
        }],
    })
    units = units_from_path(course)
    assert [u.sessions_done for u in units] == [4, 1]
    assert all(u.completed for u in units)


def test_units_untouched_units_excluded():
    course = CurrentCourse.model_validate({
        "pathSectioned": [{
            "type": "learning",
            "units": [
                {"levels": [{"state": "passed", "finishedSessions": 2, "totalSessions": 2}]},
                {"levels": [{"state": "locked", "finishedSessions": 0, "totalSessions": 5}]},
            ],
        }],
    })
    assert len(units_from_path(course)) == 1


def test_eta_shift():
    today = date(2026, 7, 11)
    # pace improved 4 -> 5: 1000 lessons goes from 250 to 200 days -> 50 sooner
    assert eta_shift(today, 1000, 5.0, 4.0) == -50
    assert eta_shift(today, 1000, 4.0, 5.0) == 50
    assert eta_shift(today, 1000, 5.0, 0.0) is None   # no prior pace -> no shift
    assert eta_shift(today, None, 5.0, 4.0) is None


def test_compute_stats_anchors_on_latest_snapshot():
    # Latest snapshot is yesterday; page viewed mid-day today.
    rows = [  # newest first: (date, lessons, xp, streak, section, unit, units_completed)
        (date(2026, 7, 10), 7, 350, 24, 2, 9, 19),
        (date(2026, 7, 9), 7, 350, 23, 2, 9, 19),
        (date(2026, 7, 8), 7, 350, 22, 2, 8, 18),
        (date(2026, 7, 7), 7, 350, 21, 2, 8, 18),
        (date(2026, 7, 6), 7, 350, 20, 2, 8, 18),
        (date(2026, 7, 5), 7, 350, 19, 2, 8, 18),
        (date(2026, 7, 4), 7, 350, 18, 2, 8, 18),
    ]
    s = compute_stats("kyle", rows, None, today=date(2026, 7, 11))
    assert s.anchor == date(2026, 7, 10)
    # The 7-day window ends at the anchor: all seven days have 7 lessons.
    assert s.avg7 == 7.0
    # The week table starts at the anchor, not the empty today.
    assert s.week[0].day == date(2026, 7, 10)
    assert s.week[0].lessons == 7
    assert s.units == []


def test_compute_stats_observed_average_ignores_skips():
    course_raw = {
        "pathSectioned": [{
            "type": "learning",
            "units": [
                # normal completions land at total-1 (one optional session)
                {"levels": [{"state": "passed", "finishedSessions": 23, "totalSessions": 24}]},
                {"levels": [{"state": "passed", "finishedSessions": 2, "totalSessions": 20}]},
                {"levels": [{"state": "passed", "finishedSessions": 25, "totalSessions": 26}]},
            ],
        }],
    }
    s = compute_stats("kyle", [(date(2026, 7, 10), 7, 350, 24, 1, 3, 2)], course_raw,
                      today=date(2026, 7, 11))
    assert s.observed_per_unit == 24.0  # (23 + 25) / 2; the test-out doesn't drag it down


def test_compute_stats_empty_history():
    s = compute_stats("kyle", [], None, today=date(2026, 7, 11))
    assert s.anchor == date(2026, 7, 11)
    assert s.avg7 == 0.0
    assert s.eta7 is None
    assert s.percent_a2 is None
    assert s.percent_overall is None


def _lv(state, done, total, score, progress, type_="skill"):
    return {"state": state, "finishedSessions": done, "totalSessions": total,
            "type": type_,
            "levelScoreInfo": {"reachedScore": score, "completedProgress": progress}}


SCORED_COURSE = {
    "scoreMetadata": {"reachedScore": 10},
    "pathSectioned": [
        {"type": "learning", "index": 0, "cefr": {"level": "A1"}, "units": [
            {"levels": [
                _lv("passed", 4, 4, 10, 0.5),
                # the optional, skipped but passed
                _lv("passed", 0, 1, 10, 0.75, "unit_review"),
            ]},
            {"levels": [
                _lv("active", 1, 4, 10, 1.0),     # 3 left; finishing -> 11
                _lv("locked", 0, 2, 11, 0.5),     # 2 left
                _lv("locked", 0, 1, 11, 1.0, "unit_review"),  # free -> 12
            ]},
        ]},
        {"type": "learning", "index": 1, "cefr": {"level": "A2"}, "units": [
            {"levels": [
                _lv("locked", 0, 6, 12, 0.5),
                _lv("locked", 0, 1, 12, 1.0, "unit_review"),
            ]},
        ]},
    ],
}


def test_project_path_walks_forward_and_reads_score():
    course = CurrentCourse.model_validate(SCORED_COURSE)
    now = project_path(course, 0)
    assert (now.section, now.unit, now.score, now.cefr) == (1, 2, 10, "A1")
    # 3 lessons finishes the active level: score ticks to 11, still S1 U2
    p = project_path(course, 3)
    assert (p.section, p.unit, p.score) == (1, 2, 11)
    # 5 finishes the unit; its unit_review costs nothing and lands 12
    p = project_path(course, 5)
    assert (p.section, p.unit, p.score, p.cefr) == (2, 1, 12, "A2")
    assert p.label == "S2 · U1"
    # 11 finishes everything (the last unit_review is free too)
    p = project_path(course, 11)
    assert p.section is None and p.label == "Done" and p.score == 13


def test_project_path_without_score_data_still_projects_spot():
    # Pre-score payloads (untyped levels, no levelScoreInfo): unit target is
    # declared-1, same as path_progress.
    course = CurrentCourse.model_validate({
        "pathSectioned": [{"type": "learning", "index": 0, "units": [
            {"levels": [{"state": "active", "finishedSessions": 9, "totalSessions": 22}]},
            {"levels": [{"state": "locked", "finishedSessions": 0, "totalSessions": 22}]},
        ]}],
    })
    assert remaining_a2_from_path(course) == 12 + 21
    assert project_path(course, 11).unit == 1
    assert project_path(course, 12).unit == 2
    assert project_path(course, 12 + 21).section is None
    assert project_path(course, 12).score is None


def test_compute_stats_projects_to_june_2027():
    rows = [(date(2027, 6, 25) - timedelta(days=i), 1, 10, 1, 1, 2, 1)
            for i in range(30)]
    s = compute_stats("kyle", rows, SCORED_COURSE, today=date(2027, 6, 26))
    assert s.score_now == 10
    # 1 lesson/day x 5 days to 30 Jun = 5 lessons -> S2 U1 at score 12
    assert s.proj30.lessons == 5
    assert (s.proj30.section, s.proj30.unit, s.proj30.score) == (2, 1, 12)
    assert s.proj7.lessons == 5


def test_compute_stats_no_projection_past_horizon():
    s = compute_stats("kyle", [(date(2027, 7, 1), 1, 10, 1, 1, 2, 1)], SCORED_COURSE,
                      today=date(2027, 7, 1))
    assert s.proj30 is None and s.proj7 is None


def test_needed_pace():
    assert needed_pace(100, 50) == 2.0
    assert needed_pace(0, 50) is None      # A2 done: nothing to pace
    assert needed_pace(None, 50) is None
    assert needed_pace(100, 0) is None     # deadline reached
    assert needed_pace(100, -3) is None    # deadline passed


def test_compute_stats_a2_needed_per_day():
    rows = [(date(2027, 6, 25) - timedelta(days=i), 1, 10, 1, 1, 2, 1)
            for i in range(30)]
    s = compute_stats("kyle", rows, SCORED_COURSE, today=date(2027, 6, 26))
    assert s.remaining_a2_lessons
    assert s.a2_needed_per_day == pytest.approx(s.remaining_a2_lessons / 5)


def test_compute_stats_a2_needed_none_past_horizon():
    s = compute_stats("kyle", [(date(2027, 7, 1), 1, 10, 1, 1, 2, 1)], SCORED_COURSE,
                      today=date(2027, 7, 1))
    assert s.a2_needed_per_day is None


def test_what_if_lands_where_project_path_says_and_dates_milestones():
    from duo_tracker.web import lessons_by, what_if
    course = CurrentCourse.model_validate(SCORED_COURSE)
    anchor = date(2027, 1, 1)
    w = what_if(course, anchor, pace=2, days_per_week=7, until=date(2027, 1, 3))
    assert w.lessons == 4
    assert w.landing == project_path(course, 4)
    assert w.curve[-1] == (date(2027, 1, 3), w.landing)
    assert w.milestones and all(m.lessons > 0 for m in w.milestones)
    # need / per_day days later, rounded up
    m = w.milestones[0]
    assert m.reached == anchor + timedelta(days=-(-m.lessons // 2))
    # 3.5 a day on 2 days a week = 1/day averaged
    assert lessons_by(anchor, anchor + timedelta(days=14), 3.5, 2) == 14
    assert lessons_by(anchor, anchor, 10, 7) == 0


def test_what_if_zero_pace_never_reaches_anything():
    from duo_tracker.web import what_if
    course = CurrentCourse.model_validate(SCORED_COURSE)
    w = what_if(course, date(2027, 1, 1), 0, 7, date(2027, 2, 1))
    assert w.lessons == 0
    assert all(m.reached is None and not m.by_until for m in w.milestones)


def test_compute_stats_scenario_defaults_and_custom():
    rows = [(date(2027, 1, 1), 3, 10, 1, 1, 2, 1)]
    s = compute_stats("kyle", rows, SCORED_COURSE, today=date(2027, 1, 1))
    assert s.whatif is not None and not s.whatif.custom
    assert s.whatif.days_per_week == 7 and s.whatif.until == date(2027, 6, 30)
    s = compute_stats("kyle", rows, SCORED_COURSE, today=date(2027, 1, 1),
                      scenario=(5.0, 3, date(2027, 2, 1)))
    assert s.whatif.custom and s.whatif.pace == 5.0 and s.whatif.days_per_week == 3
    # no course path -> no panel, and nothing breaks
    assert compute_stats("kyle", rows, None, today=date(2027, 1, 1)).whatif is None


def test_parse_scenario_is_lenient():
    from duo_tracker.web import parse_scenario
    assert parse_scenario("10", "6", "2027-09-01") == (10.0, 6, date(2027, 9, 1))
    assert parse_scenario("", "", "") == (None, None, None)
    assert parse_scenario("abc", "9", "nope") == (None, None, None)
    assert parse_scenario("-1", "0", None) == (None, None, None)


def test_what_if_a2_eta_follows_the_scenario_pace():
    from duo_tracker.web import what_if
    course = CurrentCourse.model_validate(SCORED_COURSE)
    anchor = date(2027, 1, 1)
    slow = what_if(course, anchor, 1, 7, date(2027, 6, 30))
    fast = what_if(course, anchor, 10, 7, date(2027, 6, 30))
    rem = remaining_a2_from_path(course)
    if rem:
        assert fast.a2_eta < slow.a2_eta
    assert what_if(course, anchor, 0, 7, date(2027, 6, 30)).a2_eta in (None, anchor)


def test_index_template_forecast_tiles_follow_a_custom_what_if():
    from duo_tracker.web import templates
    rows = [(date(2027, 1, 1), 3, 10, 1, 1, 2, 1)]
    plain = compute_stats("kyle", rows, SCORED_COURSE, today=date(2027, 1, 1))
    custom = compute_stats("kyle", rows, SCORED_COURSE, today=date(2027, 1, 1),
                           scenario=(5.0, 7, date(2027, 2, 1)))
    render = templates.env.get_template("index.html").render
    assert 'class="tile eta wi"' not in render(stats=[plain], today=date(2027, 1, 1),
                                               request=None)
    html = render(stats=[custom], today=date(2027, 1, 1), request=None)
    assert html.count('class="tile eta wi"') == 3
    assert "Spot by 01 Feb 2027" in html
