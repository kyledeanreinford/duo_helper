from datetime import date

from duo_tracker.charts import build_history, path_index, score_chart, spot_chart
from duo_tracker.duo.models import CurrentCourse
from duo_tracker.web import compute_stats, project_path

from tests.test_web import SCORED_COURSE


def test_path_index_numbers_units_globally_and_reads_arrival_score():
    idx = path_index(CurrentCourse.model_validate(SCORED_COURSE))
    assert idx.section_starts == [(1, 1), (2, 3)]
    assert idx.unit_offset == {1: 0, 2: 2}
    assert idx.unit_start_score == {(1, 1): 10, (1, 2): 10, (2, 1): 12}
    assert idx.total_units == 3
    assert path_index(None) is None


def test_build_history_prefers_measured_score_and_falls_back_to_path():
    idx = path_index(CurrentCourse.model_validate(SCORED_COURSE))
    h = build_history([
        (date(2026, 7, 1), 1, 1, 0, None),      # old row: score from the path
        (date(2026, 7, 2), None, None, 1, None),  # backfill row: units_completed + 1
        (date(2026, 12, 5), 2, 1, 2, 13),       # measured score wins
    ], idx)
    assert [p.unit for p in h] == [1, 2, 3]
    assert [p.score for p in h] == [10, None, 13]
    assert [p.score_measured for p in h] == [False, False, True]
    assert h[2].label == "S2 · U1"


def test_charts_render_svg_with_projection():
    course = CurrentCourse.model_validate(SCORED_COURSE)
    idx = path_index(course)
    h = build_history([(date(2026, 7, 1), 1, 1, 0, None),
                       (date(2026, 12, 6), 1, 2, 1, 10)], idx)
    proj = project_path(course, 5)
    spot = str(spot_chart(h, idx, proj, date(2027, 6, 30)))
    score = str(score_chart(h, proj, date(2027, 6, 30)))
    assert spot.startswith("<svg") and "S2 · U1" in spot and "stroke-dasharray" in spot
    assert "score 12" in score and "Jan ’27" in score
    # no data -> nothing rendered
    assert str(spot_chart([], idx, proj, date(2027, 6, 30))) == ""


def test_compute_stats_without_history_has_no_charts():
    s = compute_stats("kyle", [(date(2026, 12, 6), 1, 10, 1, 1, 2, 1)], SCORED_COURSE,
                      today=date(2026, 12, 7))
    assert s.spot_svg == "" and s.score_svg == ""
    s = compute_stats("kyle", [(date(2026, 12, 6), 1, 10, 1, 1, 2, 1)], SCORED_COURSE,
                      today=date(2026, 12, 7),
                      history_rows=[(date(2026, 12, 5), 1, 2, 1, 10),
                                    (date(2026, 12, 6), 1, 2, 1, 10)])
    assert "<svg" in s.spot_svg and "<svg" in s.score_svg


def test_charts_draw_the_what_if_line():
    from duo_tracker.web import what_if
    course = CurrentCourse.model_validate(SCORED_COURSE)
    idx = path_index(course)
    h = build_history([(date(2026, 7, 1), 1, 1, 0, None),
                       (date(2026, 12, 6), 1, 2, 1, 10)], idx)
    w = what_if(course, date(2026, 12, 6), 1, 7, date(2027, 1, 31), idx, custom=True)
    spot = str(spot_chart(h, idx, None, date(2027, 6, 30), whatif=w))
    score = str(score_chart(h, None, date(2027, 6, 30), whatif=w))
    assert "#b3541e" in spot and "what-if 1/day" in spot
    assert "#b3541e" in score
    assert "#b3541e" not in str(spot_chart(h, idx, None, date(2027, 6, 30)))


def test_path_index_lesson_axis_matches_path_progress():
    from duo_tracker.web import path_progress
    course = CurrentCourse.model_validate(SCORED_COURSE)
    idx = path_index(course)
    done, total = path_progress(course, None)
    assert idx.done_lessons == done and idx.total_lessons == total
    assert idx.unit_start_lessons[0] == 0
    assert idx.section_start_lessons[0] == (1, 0)
    assert idx.unit_start_lessons == sorted(idx.unit_start_lessons)


def test_spot_what_if_is_straight_in_lessons_and_axis_stops_at_the_top():
    import re

    from duo_tracker.web import what_if
    course = CurrentCourse.model_validate(SCORED_COURSE)
    idx = path_index(course)
    h = build_history([(date(2026, 12, 1), 1, 1, 0, None),
                       (date(2026, 12, 6), 1, 2, 1, 10)], idx)
    w = what_if(course, date(2026, 12, 6), 1, 7, date(2026, 12, 9), idx, custom=True)
    svg = str(spot_chart(h, idx, None, date(2027, 6, 30), whatif=w))
    # whatif heights grow by exactly the lessons spent: linear in time
    assert [idx.done_lessons + pr.lessons for _, pr in w.curve] == [idx.done_lessons + 3]
    # no section gridline above the highest point drawn
    labels = re.findall(r'class="tick">(S\d)<', svg)
    top = max(idx.done_lessons + 3, idx.done_lessons)
    assert all(dict((f"S{n}", v) for n, v in idx.section_start_lessons)[lab] <= top
               for lab in labels)


def test_project_path_exact_score_is_smooth_between_levels():
    course = CurrentCourse.model_validate(SCORED_COURSE)
    exacts = [project_path(course, n).score_exact for n in range(0, 8)]
    known = [e for e in exacts if e is not None]
    assert known == sorted(known)
    for n in range(0, 8):
        pr = project_path(course, n)
        if pr.score is not None and pr.score_exact is not None:
            assert pr.score_exact >= pr.score - 1
