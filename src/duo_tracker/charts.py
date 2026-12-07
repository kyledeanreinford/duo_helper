"""History charts for the pace log: where on the path, and what Duolingo
Score, day by day — with the dashed 30-day-pace projection out to
PROJECTION_DATE.

Server-rendered inline SVG, no JS (same as the rest of the page). Each data
point carries an SVG <title>, so hovering shows the exact day and value.

Spot is plotted as a global unit number along the path (S2 · U1 = unit 12,
since Section 1 has 11 units), so sections stack on one axis; section starts
are the gridlines. Score before the first snapshot that stored it
(2026-12-05) is read off today's course path: every level carries the score
you hold while on it, so the score at a past spot is the reachedScore of the
first level of that day's unit. Measured scores win where they exist.
"""

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from html import escape

from markupsafe import Markup


@dataclass(frozen=True)
class HistoryPoint:
    day: date
    unit: int | None          # global unit number along the path (1-based)
    label: str | None         # "S2 · U9"
    score: int | None
    score_measured: bool      # False = read off the course path at that spot
    lessons: int | None = None  # lessons along the path at the start of that unit


@dataclass(frozen=True)
class PathIndex:
    """Lookups derived from the latest course path."""
    section_starts: list[tuple[int, int]]       # (section number, first global unit)
    unit_offset: dict[int, int]                 # section number -> units before it
    unit_start_score: dict[tuple[int, int], int]  # (section, unit) -> score on arrival
    total_units: int
    # Lesson-weighted axis: same "effective" accounting as path_progress()
    # (declared sessions minus the one skipped optional per unit).
    unit_start_lessons: list[int] = field(default_factory=list)  # by global unit - 1
    section_start_lessons: list[tuple[int, int]] = field(default_factory=list)
    total_lessons: int = 0
    done_lessons: int = 0      # where you are right now, in lessons along the path
    current_unit: int | None = None  # global unit holding done_lessons


def path_index(course) -> PathIndex | None:
    if course is None or not course.pathSectioned:
        return None
    starts: list[tuple[int, int]] = []
    offset: dict[int, int] = {}
    scores: dict[tuple[int, int], int] = {}
    unit_lessons: list[int] = []
    section_lessons: list[tuple[int, int]] = []
    cum = done = 0
    current = None
    before = 0
    sections = [s for s in course.pathSectioned if s.type in (None, "learning")]
    for s_idx, section in enumerate(sections):
        s_num = (section.index + 1) if section.index is not None else s_idx + 1
        units = section.units or []
        offset[s_num] = before
        starts.append((s_num, before + 1))
        section_lessons.append((s_num, cum))
        for u_idx, unit in enumerate(units):
            levels = unit.levels or []
            for lv in levels:
                info = lv.levelScoreInfo
                if info is not None and info.reachedScore is not None:
                    scores[(s_num, u_idx + 1)] = info.reachedScore
                    break
            target = max(sum(lv.totalSessions or 0 for lv in levels) - 1, 0)
            finished = min(sum(lv.finishedSessions or 0 for lv in levels), target)
            unit_lessons.append(cum)
            if current is None and finished < target:
                current = before + u_idx + 1
            cum += target
            done += finished
        before += len(units)
    return PathIndex(starts, offset, scores, before, unit_lessons, section_lessons,
                     cum, done, current)


def build_history(rows: list, idx: PathIndex | None) -> list[HistoryPoint]:
    """rows: (date, section, unit, units_completed, measured_score) oldest-first."""
    out: list[HistoryPoint] = []
    for day, section, unit, units_completed, measured in rows:
        g = label = None
        if section is not None and unit is not None:
            label = f"S{section} · U{unit}"
            if idx is not None and section in idx.unit_offset:
                g = idx.unit_offset[section] + unit
        if g is None and units_completed is not None:
            g = units_completed + 1  # backfill rows: the unit after the last finished
        score, is_measured = None, False
        if measured is not None:
            score, is_measured = int(measured), True
        elif idx is not None and section is not None and unit is not None:
            score = idx.unit_start_score.get((section, unit))
        lessons = None
        if idx is not None and g is not None and 0 < g <= len(idx.unit_start_lessons):
            lessons = idx.unit_start_lessons[g - 1]
            if g == idx.current_unit and day == rows[-1][0]:
                lessons = idx.done_lessons  # today: partway into the unit
        out.append(HistoryPoint(day, g, label, score, is_measured, lessons))
    return out


# --- rendering ---------------------------------------------------------------

W, H = 960, 280
PAD_L, PAD_R, PAD_T, PAD_B = 56, 132, 16, 30
INK, GLAZE, MUTED, FADED, PAPER = "#16355c", "#1d5bb8", "#5e7190", "#5e719049", "#f6f1e5"
ACCENT = "#b3541e"  # terracotta: the what-if scenario
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _nice_step(span: float, target: int = 5) -> int:
    raw = max(span / target, 1)
    mag = 10 ** (len(str(int(raw))) - 1)
    for m in (1, 2, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def line_chart(
    points: list[tuple[date, float, str]],    # (day, value, hover text)
    *,
    title: str,
    projection: tuple[date, float, str, str] | None = None,  # (day, value, label, hover)
    y_ticks: list[tuple[float, str]] | None = None,
    y_floor: float | None = None,
    whatif: list[tuple[date, float, str]] | None = None,  # (day, value, hover) curve
    whatif_label: str | None = None,
) -> Markup:
    """One series, solid through the data, dashed out to the projection."""
    if not points:
        return Markup("")
    x0 = points[0][0]
    x1 = max([points[-1][0]] + ([projection[0]] if projection else [])
             + ([whatif[-1][0]] if whatif else []))
    if x1 == x0:
        x1 = x0 + timedelta(days=1)
    vals = ([v for _, v, _ in points] + ([projection[1]] if projection else [])
            + [v for _, v, _ in whatif or []])
    lo = min(vals) if y_floor is None else min(y_floor, min(vals))
    hi = max(vals)
    if y_ticks is None:
        step = _nice_step(hi - lo or 1)
        lo = (int(lo) // step) * step
        hi = -(-math.ceil(hi) // step) * step
        if hi == lo:
            hi = lo + step
        y_ticks = [(v, f"{v:,}") for v in range(int(lo), int(hi) + 1, step)]
    else:
        lo = min(lo, min(t for t, _ in y_ticks))
        hi = max(hi, max(t for t, _ in y_ticks))
        if hi == lo:
            hi = lo + 1
    pw, ph = W - PAD_L - PAD_R, H - PAD_T - PAD_B

    def X(d: date) -> float:
        return PAD_L + pw * (d - x0).days / (x1 - x0).days

    def Y(v: float) -> float:
        return PAD_T + ph * (1 - (v - lo) / (hi - lo))

    p: list[str] = [
        f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" '
        f'aria-label="{escape(title)}">'
    ]
    last_label_y = None
    for v, text in y_ticks:
        y = Y(v)
        if last_label_y is not None and abs(last_label_y - y) < 14:
            text = ""  # too close to the previous label: keep the gridline only
        else:
            last_label_y = y
        p.append(f'<line x1="{PAD_L}" x2="{W - PAD_R}" y1="{y:.1f}" y2="{y:.1f}" '
                 f'stroke="{FADED}" stroke-width="1"/>')
        p.append(f'<text x="{PAD_L - 8}" y="{y + 4:.1f}" text-anchor="end" '
                 f'class="tick">{escape(text)}</text>')
    # month ticks along the bottom
    m = date(x0.year, x0.month, 1)
    while m <= x1:
        if m >= x0:
            x = X(m)
            label = MONTHS[m.month - 1] + (f" ’{m.year % 100}" if m.month == 1 else "")
            p.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{H - PAD_B}" y2="{H - PAD_B + 4}" '
                     f'stroke="{MUTED}"/>')
            p.append(f'<text x="{x:.1f}" y="{H - PAD_B + 18}" text-anchor="middle" '
                     f'class="tick">{label}</text>')
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    p.append(f'<line x1="{PAD_L}" x2="{W - PAD_R}" y1="{H - PAD_B}" y2="{H - PAD_B}" '
             f'stroke="{INK}" stroke-width="1"/>')

    last_d, last_v, _ = points[-1]
    if projection:
        pd, pv, plabel, phover = projection
        p.append(f'<line x1="{X(last_d):.1f}" y1="{Y(last_v):.1f}" x2="{X(pd):.1f}" '
                 f'y2="{Y(pv):.1f}" stroke="{MUTED}" stroke-width="2" '
                 f'stroke-dasharray="6 5" stroke-linecap="round"/>')
        p.append(f'<circle cx="{X(pd):.1f}" cy="{Y(pv):.1f}" r="5" fill="{PAPER}" '
                 f'stroke="{MUTED}" stroke-width="2"><title>{escape(phover)}</title></circle>')
        p.append(f'<text x="{X(pd) + 10:.1f}" y="{Y(pv) + 4:.1f}" class="dlabel">'
                 f'{escape(plabel)}</text>')

    if whatif:
        wpts = [points[-1]] + whatif
        wpath = " ".join(f"{'M' if i == 0 else 'L'}{X(d):.1f},{Y(v):.1f}"
                         for i, (d, v, _) in enumerate(wpts))
        p.append(f'<path d="{wpath}" fill="none" stroke="{ACCENT}" stroke-width="2.5" '
                 f'stroke-linejoin="round" stroke-linecap="round"/>')
        wd, wv, whover = whatif[-1]
        p.append(f'<circle cx="{X(wd):.1f}" cy="{Y(wv):.1f}" r="5" fill="{ACCENT}" '
                 f'stroke="{PAPER}" stroke-width="2"><title>{escape(whover)}</title></circle>')
        if whatif_label:
            p.append(f'<text x="{X(wd) + 10:.1f}" y="{Y(wv) + 4:.1f}" class="dlabel" '
                     f'fill="{ACCENT}" style="fill:{ACCENT}">{escape(whatif_label)}</text>')
        for d, v, hover in whatif[:-1]:
            p.append(f'<circle cx="{X(d):.1f}" cy="{Y(v):.1f}" r="7" fill="transparent">'
                     f'<title>{escape(hover)}</title></circle>')

    path = " ".join(f"{'M' if i == 0 else 'L'}{X(d):.1f},{Y(v):.1f}"
                    for i, (d, v, _) in enumerate(points))
    p.append(f'<path d="{path}" fill="none" stroke="{GLAZE}" stroke-width="2" '
             f'stroke-linejoin="round" stroke-linecap="round"/>')
    p.append(f'<circle cx="{X(last_d):.1f}" cy="{Y(last_v):.1f}" r="4" fill="{GLAZE}" '
             f'stroke="{PAPER}" stroke-width="2"/>')
    # hover targets, bigger than the line
    for d, v, hover in points:
        p.append(f'<circle cx="{X(d):.1f}" cy="{Y(v):.1f}" r="7" fill="transparent">'
                 f'<title>{escape(hover)}</title></circle>')
    p.append("</svg>")
    return Markup("".join(p))


def _whatif_tag(w) -> str:
    days = "" if w.days_per_week == 7 else f" × {w.days_per_week} days/wk"
    return f"what-if {w.pace:g}/day{days}"


def spot_chart(history: list[HistoryPoint], idx: PathIndex | None, proj,
               proj_date: date, whatif=None) -> Markup:
    """Height is lessons along the path, not unit count: later units are many
    times bigger than early ones, so a unit axis squashes the sections you've
    done and makes a steady pace look like it speeds up. In lessons, a steady
    pace is a straight line and each section band is as tall as it is long."""
    if idx is None or not idx.unit_start_lessons:
        return Markup("")
    pts = [(h.day, h.lessons, f"{h.day:%a %d %b %Y} · {h.label or f'unit {h.unit}'}")
           for h in history if h.lessons is not None]
    if not pts:
        return Markup("")

    def along(pr) -> int:
        return min(idx.done_lessons + pr.lessons, idx.total_lessons)

    projection = None
    if proj is not None:
        projection = (proj_date, along(proj), proj.label,
                      f"{proj_date:%d %b %Y} at 30-day pace · {proj.label}"
                      + (f" ({proj.cefr})" if proj.cefr else ""))
    wpts = None
    if whatif is not None and whatif.curve:
        wpts = [(d, along(pr), f"{d:%d %b %Y} · {_whatif_tag(whatif)} · {pr.label}")
                for d, pr in whatif.curve]
    vals = ([v for _, v, _ in pts] + ([projection[1]] if projection else [])
            + [v for _, v, _ in wpts or []])
    lo, top = min(vals), max(vals)
    # Gridlines at section starts: the one at or below the lowest point, up to
    # the highest point — nothing above it, so no empty band on top.
    ticks = [(start, f"S{s_num}") for s_num, start in idx.section_start_lessons
             if start <= top]
    below = [t for t in ticks if t[0] <= lo]
    ticks = below[-1:] + [t for t in ticks if t[0] > lo]
    return line_chart(pts, title="Spot on the path over time", projection=projection,
                      y_ticks=ticks, whatif=wpts,
                      whatif_label=whatif.landing.label if wpts else None)


def score_chart(history: list[HistoryPoint], proj, proj_date: date,
                whatif=None) -> Markup:
    pts = [(h.day, h.score,
            f"{h.day:%a %d %b %Y} · score {h.score}"
            + ("" if h.score_measured else " (from path)"))
           for h in history if h.score is not None]
    if not pts:
        return Markup("")
    projection = None
    if proj is not None and proj.score is not None:
        projection = (proj_date,
                      proj.score_exact if proj.score_exact is not None else proj.score,
                      f"{proj.score}",
                      f"{proj_date:%d %b %Y} at 30-day pace · score {proj.score}")
    wpts = None
    if whatif is not None:
        wpts = [(d, pr.score_exact if pr.score_exact is not None else pr.score,
                 f"{d:%d %b %Y} · {_whatif_tag(whatif)} · score {pr.score}")
                for d, pr in whatif.curve if pr.score is not None] or None
    return line_chart(pts, title="Duolingo Score over time", projection=projection,
                      whatif=wpts,
                      whatif_label=str(whatif.landing.score) if wpts else None)
