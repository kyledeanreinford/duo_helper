"""`duo-tracker web` — the pace log, one server-rendered page, no JS.

Shows, per person: the last 7 days, 7- and 30-day rolling lesson averages
(calendar windows — days without activity count as zero), percent done for
both the A2 goal and the whole course, and an ETA for reaching the end of
Section 4 (end of A2, unit 131) at each pace, plus a projection of where
on the path (and at what Duolingo Score) each pace lands by PROJECTION_DATE.

Percent-done and the A2 remaining count both come from path_progress(): a
session-weighted sum over the course path (declared totalSessions minus the
one optional session per unit that ground-through units never do), not a
naive unit-count fraction — early sections have units ~20x smaller than
late ones, so counting units would badly understate real progress.
ASSUMED_LESSONS_PER_UNIT only kicks in as a fallback for rows with no
stored path payload (pre-payload backfilled days).
"""

from __future__ import annotations

import json
import logging
import math
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text

from duo_tracker.charts import build_history, path_index, score_chart, spot_chart
from duo_tracker.core.config import get_settings
from duo_tracker.core.db import get_engine
from duo_tracker.core.migrate import run_migrations
from duo_tracker.live import LiveToday, live_today
from duo_tracker.snapshot import local_today

log = logging.getLogger(__name__)

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@asynccontextmanager
async def lifespan(_app):
    # The history query reads course_score, so make sure the column exists
    # even if the pod comes up before the nightly CronJob's migrate has run.
    # Idempotent and cheap; a failure just logs and the page still tries.
    try:
        run_migrations()
    except Exception:
        log.exception("startup migrations failed")
    yield


app = FastAPI(lifespan=lifespan)

# End of A2 = everything through Section 4 (11 + 30 + 30 + 60 units).
A2_UNIT_TARGET = 131

# Fallback only, when no path payload is available. The real number comes
# from the path itself (remaining_a2_from_path): declared totalSessions per
# unit proved exact once units completed on-record — every ground-through
# unit finishes at total-1 (the optional session Kyle always skips).
ASSUMED_LESSONS_PER_UNIT = 24
A2_SECTION_INDEXES = (0, 1, 2, 3)

# "Where will I be by the end of June 2027?" — the projection horizon.
PROJECTION_DATE = date(2027, 6, 30)


@dataclass(frozen=True)
class DayRow:
    day: date
    lessons: int | None   # None = no data for that day (vs a real 0)
    xp: int | None
    streak: int | None
    position: str | None  # "S2 · U9" on days with a full snapshot


@dataclass(frozen=True)
class PersonStats:
    person: str
    anchor: date  # latest snapshot date — every window/table ends here, so a
                  # mid-day page view never shows an empty "today" as a zero
    streak: int | None
    position: str | None
    units_completed: int | None
    avg7: float
    avg30: float
    delta7: float          # change in 7-day pace vs one week earlier
    delta30: float         # change in 30-day pace vs one week earlier
    remaining_a2_lessons: int | None
    eta7: date | None
    eta30: date | None
    eta_shift_days: int | None  # ETA movement vs a week ago; negative = sooner
    percent_a2: float | None       # session-weighted, 0-100
    percent_overall: float | None  # session-weighted across the whole course
    week: list[DayRow]
    units: list["UnitSessions"]   # recent completed + in-progress units
    observed_per_unit: float | None
    score_now: int | None = None                 # current Duolingo Score
    projection_date: date = PROJECTION_DATE
    proj30: "Projection | None" = None           # at 30-day pace (headline)
    proj7: "Projection | None" = None            # at 7-day pace
    a2_needed_per_day: float | None = None       # pace that finishes A2 by PROJECTION_DATE
    spot_svg: str = ""                           # spot-over-time chart (inline SVG)
    score_svg: str = ""                          # score-over-time chart (inline SVG)
    whatif: "WhatIf | None" = None               # the adjustable scenario panel
    live: LiveToday | None = None                # lessons so far today, fetched at page load


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True})


@app.get("/lisboa.apkg")
def anki_deck():
    """Always-current Anki deck, downloadable straight into AnkiMobile."""
    import tempfile

    from fastapi.responses import FileResponse

    from duo_tracker.anki_export import build_deck

    out = tempfile.NamedTemporaryFile(suffix=".apkg", delete=False)
    out.close()
    build_deck(out.name)
    return FileResponse(out.name, filename="lisboa.apkg",
                        media_type="application/octet-stream")


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    who: str | None = None,
    pace: str | None = None,
    days: str | None = None,
    until: str | None = None,
):
    """The what-if form submits back here as plain GET params (no JS), so a
    scenario is just a URL: /?who=kyle&pace=10&days=6&until=2027-09-01.
    Params are parsed leniently: a cleared field means "use the default",
    never a 422 page."""
    engine = get_engine()
    today = local_today(get_settings().timezone)
    with engine.connect() as conn:
        persons = [
            r[0] for r in conn.execute(text(
                "SELECT DISTINCT person FROM duolingo_daily_snapshot ORDER BY person"
            ))
        ]
        stats = [
            person_stats(conn, p, today,
                         scenario=parse_scenario(pace, days, until) if who == p else None)
            for p in persons
        ]
    # Cache read only: the Duolingo fetch itself runs in the background.
    stats = [replace(s, live=live_today(s.person, today, engine)) for s in stats]
    return templates.TemplateResponse(
        request=request, name="index.html",
        context={"stats": stats, "today": today},
    )


def person_stats(conn, person: str, today: date, scenario=None) -> PersonStats:
    rows = conn.execute(text("""
        SELECT snapshot_date, lessons_completed_today, xp_today, streak_days,
               current_section, current_unit, units_completed
        FROM duolingo_daily_snapshot
        WHERE person = :person AND snapshot_date > :floor
        ORDER BY snapshot_date DESC
    """), {"person": person, "floor": today - timedelta(days=39)}).fetchall()
    course_raw = latest_course(conn, person)
    # Whole history, slim: columns only, never the payload.
    history = conn.execute(text("""
        SELECT snapshot_date, current_section, current_unit, units_completed,
               course_score
        FROM duolingo_daily_snapshot
        WHERE person = :person
        ORDER BY snapshot_date
    """), {"person": person}).fetchall()
    return compute_stats(person, [tuple(r) for r in rows], course_raw, today,
                         history_rows=[tuple(r) for r in history], scenario=scenario)


# person -> (table version, latest currentCourse payload). The payload is
# ~1.3 MB and only changes when a snapshot is written, so it is fetched once
# per snapshot rather than once per page load.
_course_cache: dict[str, tuple[tuple, object]] = {}
_course_lock = threading.Lock()


def latest_course(conn, person: str):
    version = tuple(conn.execute(text("""
        SELECT max(updated_at), count(*)
        FROM duolingo_daily_snapshot WHERE person = :person
    """), {"person": person}).one())
    with _course_lock:
        hit = _course_cache.get(person)
    if hit and hit[0] == version:
        return hit[1]
    course_raw = conn.execute(text("""
        SELECT raw_response->'user'->'currentCourse'
        FROM duolingo_daily_snapshot
        WHERE person = :person
          AND raw_response->'user'->'currentCourse' ? 'pathSectioned'
        ORDER BY snapshot_date DESC
        LIMIT 1
    """), {"person": person}).scalar()
    with _course_lock:
        _course_cache[person] = (version, course_raw)
    return course_raw


def compute_stats(person: str, rows: list, course_raw, today: date,
                  history_rows: list | None = None,
                  scenario: tuple | None = None) -> PersonStats:
    """rows: snapshot tuples newest-first (see person_stats query).
    history_rows: (date, section, unit, units_completed, score) oldest-first,
    the full history for the charts."""
    by_day = {r[0]: r for r in rows}
    # Anchor on the latest snapshot, not the calendar day: the nightly row
    # for "today" only exists after 23:59, and counting a not-yet-snapshotted
    # day as zero would drag every pace down all day long.
    anchor = rows[0][0] if rows else today

    def lessons_on(d: date) -> int:
        row = by_day.get(d)
        return (row[1] or 0) if row else 0

    def pace(window: int, end: date) -> float:
        return sum(lessons_on(end - timedelta(days=i)) for i in range(window)) / window

    week_ago = anchor - timedelta(days=7)
    avg7 = pace(7, anchor)
    avg30 = pace(30, anchor)
    delta7 = avg7 - pace(7, week_ago)
    delta30 = avg30 - pace(30, week_ago)

    week: list[DayRow] = []
    for i in range(7):
        d = anchor - timedelta(days=i)
        row = by_day.get(d)
        position = None
        if row and row[4] is not None and row[5] is not None:
            position = f"S{row[4]} · U{row[5]}"
        week.append(DayRow(
            day=d,
            lessons=row[1] if row else None,
            xp=row[2] if row else None,
            streak=row[3] if row else None,
            position=position,
        ))

    latest = rows[0] if rows else None

    units: list[UnitSessions] = []
    remaining = None
    percent_a2 = percent_overall = None
    score_now = proj30 = proj7 = None
    horizon = (PROJECTION_DATE - anchor).days
    idx = course = None
    if course_raw is not None:
        try:
            from duo_tracker.duo.models import CurrentCourse
            course = CurrentCourse.model_validate(
                course_raw if isinstance(course_raw, dict) else json.loads(course_raw))
            units = units_from_path(course)
            idx = path_index(course)
            remaining = remaining_a2_from_path(course)
            percent_a2 = percent_done(course, A2_SECTION_INDEXES)
            percent_overall = percent_done(course, None)
            meta = course.scoreMetadata
            score_now = meta.reachedScore if meta and meta.reachedScore is not None \
                else project_path(course, 0).score
            if horizon > 0:
                proj30 = project_path(course, int(avg30 * horizon))
                proj7 = project_path(course, int(avg7 * horizon))
        except Exception:
            log.exception("could not derive per-unit sessions from stored payload")
    if remaining is None:
        remaining = remaining_a2_lessons(latest[6] if latest else None)
    # Ground-through units only: a tested-out unit (well under half its
    # sessions done) says nothing about how long a unit takes. Note that
    # normally-completed units finish at total-1 (one optional session per
    # unit), so the threshold must sit well below that.
    grind = [u for u in units if u.completed and u.total_sessions
             and u.sessions_done >= u.total_sessions * 0.5]
    observed_per_unit = (
        sum(u.sessions_done for u in grind) / len(grind) if grind else None
    )
    whatif = None
    if course is not None:
        pace, days, until = scenario or (None, None, None)
        try:
            whatif = what_if(course, anchor, avg30 if pace is None else pace,
                             days or 7, until or PROJECTION_DATE, idx,
                             custom=scenario is not None and any(
                                 v is not None for v in scenario))
        except Exception:
            log.exception("could not run what-if")
    spot_svg = score_svg = ""
    if history_rows:
        try:
            history = build_history(history_rows, idx)
            wi = whatif if whatif and whatif.custom else None
            spot_svg = spot_chart(history, idx, proj30, PROJECTION_DATE, whatif=wi)
            score_svg = score_chart(history, proj30, PROJECTION_DATE, whatif=wi)
        except Exception:
            log.exception("could not build history charts")
    return PersonStats(
        person=person,
        anchor=anchor,
        streak=latest[3] if latest else None,
        position=f"Section {latest[4]}, Unit {latest[5]}" if latest and latest[4] else None,
        units_completed=latest[6] if latest else None,
        avg7=avg7,
        avg30=avg30,
        delta7=delta7,
        delta30=delta30,
        remaining_a2_lessons=remaining,
        eta7=eta(anchor, remaining, avg7),
        eta30=eta(anchor, remaining, avg30),
        eta_shift_days=eta_shift(anchor, remaining, avg7, avg7 - delta7),
        percent_a2=percent_a2,
        percent_overall=percent_overall,
        week=week,
        units=units[-8:],
        observed_per_unit=observed_per_unit,
        score_now=score_now,
        proj30=proj30,
        proj7=proj7,
        a2_needed_per_day=needed_pace(remaining, horizon),
        spot_svg=spot_svg,
        score_svg=score_svg,
        whatif=whatif,
    )


# --- what-if -----------------------------------------------------------------

def parse_scenario(pace: str | None, days: str | None, until: str | None) -> tuple:
    """(pace, days_per_week, until), each None when blank or nonsense."""
    def num(v, cast, lo, hi):
        try:
            x = cast(v)
        except (TypeError, ValueError):
            return None
        return x if lo <= x <= hi else None
    try:
        end = date.fromisoformat(until) if until else None
    except ValueError:
        end = None
    return (num(pace, float, 0, 200), num(days, int, 1, 7), end)

@dataclass(frozen=True)
class Milestone:
    label: str            # "End of A2 (S4)"
    lessons: int          # lessons still needed to get there
    reached: date | None  # None = never at this pace (pace 0)
    by_until: bool        # reached on or before the scenario's end date


@dataclass(frozen=True)
class WhatIf:
    pace: float            # lessons on each practice day
    days_per_week: int
    until: date
    custom: bool           # False = the defaults (30-day pace, every day, June)
    lessons: int           # lessons done between the anchor and `until`
    landing: Projection
    curve: list[tuple[date, Projection]]  # weekly points for the chart line
    milestones: list[Milestone]
    a2_eta: date | None = None  # end of A2 at this scenario's pace

    @property
    def per_day(self) -> float:
        """Average over calendar days, practice days or not."""
        return self.pace * self.days_per_week / 7


def lessons_by(start: date, end: date, pace: float, days_per_week: int) -> int:
    if end <= start:
        return 0
    return int(pace * days_per_week / 7 * (end - start).days)


def what_if(course, anchor: date, pace: float, days_per_week: int, until: date,
            idx=None, custom: bool = False) -> WhatIf:
    """Retirement-calculator style: N lessons on D days a week until a date —
    where on the path, what score, and when each section end comes up.
    Same path walk as the June projection, so the two always agree."""
    pace = max(pace, 0.0)
    lessons = lessons_by(anchor, until, pace, days_per_week)
    curve: list[tuple[date, Projection]] = []
    # Weekly points, thinned for far-off dates so a 10-year what-if stays
    # ~60 path walks.
    step = max(7, (until - anchor).days // 60)
    d = anchor
    while d < until:
        d = min(d + timedelta(days=step), until)
        curve.append((d, project_path(course, lessons_by(anchor, d, pace, days_per_week))))
    per_day = pace * days_per_week / 7
    milestones: list[Milestone] = []
    sections = [s for s in (course.pathSectioned or []) if s.type in (None, "learning")]
    through: list[int] = []
    for s_idx, section in enumerate(sections):
        if section.index is None:
            continue
        through.append(section.index)
        prog = path_progress(course, tuple(through))
        if prog is None:
            continue
        need = max(prog[1] - prog[0], 0)
        if need == 0:
            continue  # already past it
        cefr = (section.cefr or {}).get("level")
        label = f"End of S{section.index + 1}" + (f" ({cefr})" if cefr else "")
        if section.index == max(A2_SECTION_INDEXES):
            label = "End of A2 (S4)"
        reached = anchor + timedelta(days=math.ceil(need / per_day)) if per_day > 0 else None
        milestones.append(Milestone(label, need, reached,
                                    reached is not None and reached <= until))
        if len(milestones) >= 4:
            break
    remaining = remaining_a2_from_path(course)
    a2_eta = None
    if remaining == 0:
        a2_eta = anchor
    elif remaining and per_day > 0:
        a2_eta = anchor + timedelta(days=math.ceil(remaining / per_day))
    return WhatIf(pace=pace, days_per_week=days_per_week, until=until, custom=custom,
                  lessons=lessons, landing=project_path(course, lessons),
                  curve=curve, milestones=milestones, a2_eta=a2_eta)


def needed_pace(remaining: int | None, days: int) -> float | None:
    """Lessons/day needed to clear `remaining` within `days`. None when there is
    no data, nothing left (A2 done), or the deadline has passed."""
    if not remaining or days <= 0:
        return None
    return remaining / days


def eta(today: date, remaining: int | None, rate: float) -> date | None:
    if remaining is None or rate <= 0:
        return None
    return today + timedelta(days=round(remaining / rate))


def eta_shift(today: date, remaining: int | None, rate_now: float, rate_prev: float) -> int | None:
    """How the 7-day-pace ETA moved vs a week ago, in days (negative = sooner)."""
    now, prev = eta(today, remaining, rate_now), eta(today, remaining, rate_prev)
    if now is None or prev is None:
        return None
    return (now - prev).days


def remaining_a2_lessons(units_completed: int | None) -> int | None:
    """Fallback estimate when no path payload exists (backfill-only rows)."""
    if units_completed is None:
        return None
    return max(A2_UNIT_TARGET - units_completed, 0) * ASSUMED_LESSONS_PER_UNIT


def path_progress(course, section_indexes: tuple[int, ...] | None) -> tuple[int, int] | None:
    """(effective sessions done, effective sessions total) over the given
    sections (None = the whole course). "Effective" excludes one optional
    session per unit — the one Kyle's completed units show he never does —
    so a fully-ground unit reads as 100% rather than capping just under it.

    This is the shared core for both the exact A2-remaining count and the
    session-weighted percent-done figures: unit *count* badly understates
    progress once later sections have units 20x the size of early ones.
    """
    if course is None or not course.pathSectioned:
        return None
    done = total = 0
    saw_any = False
    for section in course.pathSectioned:
        if section.type not in (None, "learning"):
            continue
        if section_indexes is not None and section.index not in section_indexes:
            continue
        for unit in section.units or []:
            levels = unit.levels or []
            if not levels:
                continue
            saw_any = True
            declared = sum(lv.totalSessions or 0 for lv in levels)
            finished = sum(lv.finishedSessions or 0 for lv in levels)
            target = max(declared - 1, 0)  # the skipped optional never counts
            total += target
            done += min(finished, target)
    return (done, total) if saw_any else None


def percent_done(course, section_indexes: tuple[int, ...] | None) -> float | None:
    progress = path_progress(course, section_indexes)
    if progress is None or progress[1] == 0:
        return None
    done, total = progress
    return 100.0 * done / total


def remaining_a2_from_path(course) -> int | None:
    """Exact remaining lessons through Section 4, from the course path.
    0 is a real, meaningful answer (A2 finished) — only None means no data.
    """
    progress = path_progress(course, A2_SECTION_INDEXES)
    if progress is None:
        return None
    done, total = progress
    return max(total - done, 0)


@dataclass(frozen=True)
class Projection:
    lessons: int          # lessons budgeted (pace x days to the horizon)
    section: int | None   # 1-based, matching the UI; None = course complete
    unit: int | None      # 1-based within the section
    cefr: str | None      # CEFR band of that section ("B1"), when known
    score: int | None     # Duolingo Score after those lessons; None = the
                          # stored payload predates per-level score data
    score_exact: float | None = None  # unrounded, for drawing smooth lines

    @property
    def label(self) -> str:
        return f"S{self.section} · U{self.unit}" if self.section else "Done"


def project_path(course, lessons: int) -> Projection:
    """Walk the course path forward from today's position, spending
    `lessons` sessions, and report where that lands and the Duolingo Score
    there.

    Same accounting as path_progress(): each unit's one optional session
    (its unit_review level) is never done, so it costs nothing — Duolingo
    still marks it passed once the rest of the unit is. Score is read off
    the last level finished along the way: Duolingo gives every level a
    reachedScore plus a completedProgress fraction toward the next point,
    so the score after a level is floor(reachedScore + completedProgress).
    """
    budget = lessons
    score = None
    exact: float | None = None
    sections = [s for s in (course.pathSectioned or []) if s.type in (None, "learning")]
    for s_idx, section in enumerate(sections):
        s_num = (section.index + 1) if section.index is not None else s_idx + 1
        cefr = (section.cefr or {}).get("level")
        for u_idx, unit in enumerate(section.units or []):
            levels = unit.levels or []
            if not levels:
                continue
            needs = [max((lv.totalSessions or 0) - (lv.finishedSessions or 0), 0)
                     for lv in levels]
            reviews = [i for i, lv in enumerate(levels) if lv.type == "unit_review"]
            # The skipped optional: the unit_review level when typed, else
            # one session off the end (mirrors path_progress's declared-1).
            if reviews:
                for i in reviews:
                    needs[i] = 0
            elif needs[-1] > 0 and not all(lv.state == "passed" for lv in levels):
                needs[-1] -= 1
            for lv, need in zip(levels, needs):
                done = lv.state == "passed" or need == 0
                if not done:
                    if need > budget:
                        # Mid-level: slide the exact score along this level's
                        # span in proportion to its sessions done, so charts
                        # get a smooth line instead of integer stair-steps.
                        info = lv.levelScoreInfo
                        if info is not None and info.reachedScore is not None:
                            total = max(lv.totalSessions or 0, 1)
                            frac = min(max(1 - (need - budget) / total, 0.0), 1.0)
                            exact = info.reachedScore + frac * (info.completedProgress or 0)
                        return Projection(lessons=lessons, section=s_num,
                                          unit=u_idx + 1, cefr=cefr, score=score,
                                          score_exact=exact)
                    budget -= need
                info = lv.levelScoreInfo
                if info is not None and info.reachedScore is not None:
                    exact = info.reachedScore + (info.completedProgress or 0)
                    score = int(exact + 1e-9)
    return Projection(lessons=lessons, section=None, unit=None, cefr=None, score=score,
                      score_exact=exact)


@dataclass(frozen=True)
class UnitSessions:
    label: str           # "S2 · U9" — matches the Duolingo UI
    objective: str | None
    sessions_done: int
    total_sessions: int
    completed: bool      # False = the currently-active unit, in progress


def units_from_path(course) -> list[UnitSessions]:
    """Per-unit session counts straight from the course path.

    finishedSessions is per-level and course-scoped, so this can't be
    polluted by other courses (chess...) or by how lessons fall across
    days. A completed unit with sessions_done well under its total was
    skipped / tested out of, not ground through — visible, not corrupting.
    """
    out: list[UnitSessions] = []
    sections = [s for s in (course.pathSectioned or []) if s.type in (None, "learning")]
    for s_idx, section in enumerate(sections):
        for u_idx, unit in enumerate(section.units or []):
            levels = unit.levels or []
            states = [lv.state for lv in levels if lv.state is not None]
            completed = bool(states) and all(st == "passed" for st in states)
            started = any(st in ("passed", "active") for st in states)
            if not started:
                continue
            out.append(UnitSessions(
                label=f"S{(section.index + 1) if section.index is not None else s_idx + 1}"
                      f" · U{u_idx + 1}",
                objective=unit.teachingObjective,
                sessions_done=sum(lv.finishedSessions or 0 for lv in levels),
                total_sessions=sum(lv.totalSessions or 0 for lv in levels),
                completed=completed,
            ))
    return out


def serve(host: str = "0.0.0.0", port: int = 8000) -> int:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0
