"""Read-only dashboard figures from a profile's history."""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from stealth.cases import deadlines
from stealth.cases.state import Case, Status
from stealth.core import clock
from stealth.profiles.store import Profile
from stealth_app import monthly, newest, snapshot, views
from stealth_app.monthly import MONTH_NAMES, _histories, _status_at, _tz, _when


@dataclass(frozen=True)
class Point:
    day: date
    written: int
    deleted: int
    held_nothing: int


def _indices(size: int, limit: int) -> list[int]:
    if size <= max(2, limit):
        return list(range(size))
    intervals = max(1, limit - 1)
    return [round(i * (size - 1) / intervals) for i in range(intervals + 1)]


def _first_requests(profile: Profile) -> list[datetime]:
    """When each company was first written to: by letter, or by the person filling in its form."""
    return snapshot.of(profile).once(_read_first_requests)


def _read_first_requests(profile: snapshot.Snapshot) -> list[datetime]:
    first: dict[int, datetime] = {}
    for row in profile.conn.execute(
        "SELECT case_id, occurred_at FROM message WHERE case_id IS NOT NULL "
        "AND direction = 'out' AND kind = 'request'"
    ):
        key, at = row["case_id"], _when(row["occurred_at"])
        first[key] = min(at, first.get(key, at))
    for key, history in _histories(profile).items():
        for at, _before, after in history.changes:
            if after == Status.SENT:
                first[key] = min(at, first.get(key, at))
                break
    return list(first.values())


def progress(profile: Profile, today: date, max_points: int = 60) -> list[Point]:
    profile = snapshot.of(profile)
    histories = _histories(profile)
    if not histories:
        return []
    zone = ZoneInfo(_tz(profile))
    first = min(h.created for h in histories.values()).astimezone(zone).date()
    requests = _first_requests(profile)
    points = []
    for offset in _indices((today - first).days + 1, max_points):
        day = first + timedelta(days=offset)
        end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
        counts = Counter(_status_at(h, end) for h in histories.values())
        points.append(
            Point(
                day,
                sum(at < end for at in requests),
                counts[Status.REMOVED],
                counts[Status.NO_DATA],
            )
        )
    return points


@dataclass(frozen=True)
class Totals:
    written: int
    in_progress: int
    deleted: int
    held_nothing: int
    needs_you: int
    problems: int
    scheduled: int


def totals(profile: Profile, today: date) -> Totals:
    profile = snapshot.of(profile)
    rows = views.rows(profile)
    summary = views.summary(views.grouped(rows))
    counts = Counter(row.case.status for row in rows)
    repeats = sum(
        1
        for row in rows
        if row.case.status in (Status.REMOVED, Status.NO_DATA)
        and row.case.next_action_on is not None
        and row.case.next_action_on > today
    )
    now = clock.now()
    return Totals(
        sum(at <= now for at in _first_requests(profile)),
        summary.progress,
        counts[Status.REMOVED],
        counts[Status.NO_DATA],
        summary.needs,
        summary.problems,
        counts[Status.QUEUED] + repeats,
    )


@dataclass(frozen=True)
class Activity:
    at: datetime
    company: str
    broker_id: str
    text: str
    detail: str
    tone: str
    message_id: int | None
    day: str = ""
    time: str = ""
    glyph: str = "clock"


def recent(profile: Profile, limit: int = 8) -> list[Activity]:
    """The newest things that happened, across every company, in each company page's words."""
    return [
        Activity(
            step.at if step.at.tzinfo else step.at.replace(tzinfo=UTC),
            case.broker_name,
            case.broker_id,
            step.text,
            step.detail,
            step.tone,
            step.message_id,
            step.day,
            step.time,
            step.glyph,
        )
        for case, step in newest.steps(profile, limit)
    ]


@dataclass(frozen=True)
class Record:
    requests: int
    answered: int
    on_time: int
    missed: int
    average_days: int | None
    label: str
    explanation: str
    refused: int = 0  # answers that were a refusal

    @property
    def tone(self) -> str:
        """ "none" until there's history, "late" for a refusal or a missed deadline, else "good"."""
        if not (self.on_time or self.missed):
            return "none"
        return "late" if self.missed or self.refused else "good"


# What counts as the company answering. An automatic "we've got it" changes no status, so it
# doesn't count, and neither does a letter that bounced.
_ANSWERS = {
    Status.REPLIED,
    Status.ID_REQUESTED,
    Status.EXTENDED,
    Status.REMOVED,
    Status.NO_DATA,
    Status.CANT_FIND,
    Status.REFUSED,
    Status.NEEDS_YOU,
}


def record(profile: Profile, case: Case) -> Record:
    """How this company has treated this person's requests, from the case's own history.

    A request starts each time the case becomes "sent". It's answered when the company's reply
    moves the case on, missed when the deadline passes first, and left out when it bounced, unless
    the company answered it after all.
    """
    snap = snapshot.of(profile)
    jurisdiction, today = snap.jurisdiction, snap.today
    history = _histories(snap).get(case.id)
    changes = history.changes if history else []
    starts = [
        i
        for i, (_at, before, after) in enumerate(changes)
        if after == Status.SENT and before not in (Status.SENT, Status.BOUNCED)
    ]

    requests = on_time = missed = refused = 0
    days = []
    for n, index in enumerate(starts):
        sent_on = clock.to_local_date(changes[index][0], jurisdiction.tz)
        due = deadlines.response_deadline(sent_on, jurisdiction)
        until = starts[n + 1] if n + 1 < len(starts) else len(changes)
        answered_on = None
        bounced = False
        for at, _before, after in changes[index + 1 : until]:
            if after == Status.BOUNCED:
                bounced = answered_on is None
                continue
            if after == Status.SENT:  # it arrived after all
                bounced = False
            # A reply is often filed first and read as a refusal a moment later, so keep looking.
            if after == Status.REFUSED:
                answered_on = answered_on or clock.to_local_date(at, jurisdiction.tz)
                refused += 1
                break
            if after in _ANSWERS:
                answered_on = answered_on or clock.to_local_date(at, jurisdiction.tz)
            elif after == Status.COMPLAINT_SENT and answered_on is None:
                break
        if bounced:
            continue
        requests += 1
        if answered_on is None:
            missed += today > due
        else:
            days.append((answered_on - sent_on).days)
            if answered_on <= due:
                on_time += 1
            else:
                missed += 1
    average = round(sum(days) / len(days)) if days else None
    if not (on_time or missed):
        label = "Not enough history yet"
        text = "Stealth rates a company once it has answered a request or missed a deadline"
    else:
        if refused and missed:
            label = "Has refused and missed a deadline"
        elif refused:
            label = "Refused your request" if requests == 1 else "Has refused a request"
        else:
            label = "Has missed a deadline" if missed else "Answers on time"
        noun = "request" if requests == 1 else "requests"
        text = f"Answered {on_time} of {requests} {noun} by the legal deadline"
        if average is not None:
            unit = "day" if average == 1 else "days"
            text += f", in {average} {unit} on average"
        if refused:
            if requests == 1:
                text += ". The answer was a refusal"
            else:
                were = "was a refusal" if refused == 1 else "were refusals"
                text += f". {refused} of its answers {were}"
    return Record(
        requests,
        len(days),
        on_time,
        missed,
        average,
        label,
        text + ". Based only on your own requests.",
        refused,
    )


def headline(figures: Totals) -> tuple[str, str]:
    """The chart's heading: how far the requests have got. What needs doing is said elsewhere."""
    written, deleted, held = figures.written, figures.deleted, figures.held_nothing
    done = deleted + held
    if not (written or done):
        return "No requests sent yet", "Once Stealth sends its first letters, they show here."
    parts = [f"{deleted} deleted your data"] if deleted else []
    parts += [f"{held} held nothing"] if held else []
    if not done:
        noun = "company" if written == 1 else "companies"
        return f"{written} {noun} written to", "None has deleted your data or held nothing yet."
    text = f"{' and '.join(parts)}."
    if done > written:  # settled without a letter on record, such as a form marked by hand
        return f"{done} {'company' if done == 1 else 'companies'} done", text
    return f"{done} of {written} companies done", text


@dataclass(frozen=True)
class Risk:
    level: str
    reason: str


def risk(category: str | None) -> Risk:
    if category in ("people-search", "public-records"):
        return Risk(
            "Higher", "Anyone can look you up by name and see your address or phone number."
        )
    if category in ("marketing-list", "social-scraper", "location-tracking"):
        return Risk(
            "Medium",
            "Your details are sold on or used to contact or follow you, "
            "but aren't shown to the public.",
        )
    if category in ("data-aggregator", "other"):
        return Risk(
            "Lower",
            "It links you to adverts and online behaviour, not usually to your name and address.",
        )
    return Risk("Not rated", "Stealth doesn't know what kind of company this is.")


@dataclass(frozen=True)
class Chart:
    width: int
    height: int
    deleted_area: str
    held_area: str
    written_line: str
    y_max: int
    y_ticks: list[tuple[int, float]]
    x_labels: list[tuple[str, float]]
    last: Point | None


_PAD_X = 12
_PAD_Y = 8


def chart(points: list[Point], width: int = 720, height: int = 220) -> Chart:
    last = points[-1] if points else None
    if len(points) < 2:
        return Chart(width, height, "", "", "", 4, [], [], last)
    step = 1
    peak = max(p.written for p in points)
    while 4 * step < peak:
        step *= 2
    top = 4 * step
    px, py = min(_PAD_X, width / 4), min(_PAD_Y, height / 4)

    def x(i: int) -> float:
        return round(px + i * (width - 2 * px) / (len(points) - 1), 1)

    def y(value: int) -> float:
        return round(height - py - value * (height - 2 * py) / top, 1)

    def path(values: list[int], base: list[int] | None = None) -> str:
        coords = [f"{x(i):.1f} {y(v):.1f}" for i, v in enumerate(values)]
        if base is not None:
            coords.extend(f"{x(i):.1f} {y(base[i]):.1f}" for i in reversed(range(len(base))))
        return "M " + " L ".join(coords) + (" Z" if base is not None else "")

    deleted = [p.deleted for p in points]
    ticks = [(v, y(v)) for v in range(0, top + 1, step)]
    labels = []
    for i in _indices(len(points), 5):
        day = points[i].day
        labels.append((f"{day.day} {MONTH_NAMES[day.month - 1][:3]}", x(i)))
    return Chart(
        width,
        height,
        path(deleted, [0] * len(points)),
        path([p.deleted + p.held_nothing for p in points], deleted),
        path([p.written for p in points]),
        top,
        ticks,
        labels,
        last,
    )


# Month by month, for the Reports page ---------------------------------------------------------


@dataclass(frozen=True)
class MonthFigures:
    key: str
    label: str
    short: str  # "Nov 26"
    letters: int
    replies: int
    deleted: int  # companies that confirmed, that month, that they deleted the data
    held: int  # companies that said, that month, that they held nothing
    so_far: bool

    @property
    def settled(self) -> int:
        return self.deleted + self.held


def outcomes(profile: Profile, month: monthly.Month) -> tuple[int, int]:
    """Companies that became "deleted" and "held nothing" during a month, counted apart."""
    tz = _tz(profile)
    start, end = month.start(tz), month.next().start(tz)
    deleted = held = 0
    for history in _histories(profile).values():
        reached = {after for at, _before, after in history.changes if start <= at < end}
        deleted += Status.REMOVED in reached
        held += Status.NO_DATA in reached
    return deleted, held


def by_month(profile: Profile, limit: int = 12) -> list[MonthFigures]:
    """What happened in each month Stealth has records for, oldest first."""
    profile = snapshot.of(profile)
    figures = []
    for month in monthly.available(profile)[:limit][::-1]:
        report = monthly.build(profile, month)
        deleted, held = outcomes(profile, month)
        figures.append(
            MonthFigures(
                month.key,
                month.label,
                f"{month.name[:3]} {month.year % 100:02d}",
                report.letters + report.complaints,
                report.replies,
                deleted,
                held,
                report.so_far,
            )
        )
    return figures


@dataclass(frozen=True)
class Bar:
    series: str  # letters, replies, deleted or held
    value: int
    x: float
    y: float
    width: float
    height: float
    label: str = ""  # the figure above the bar; empty on the lower half of a stack

    @property
    def middle(self) -> float:
        return round(self.x + self.width / 2, 1)

    @property
    def above(self) -> float:
        return round(self.y - 6, 1)


@dataclass(frozen=True)
class Bars:
    width: int
    height: int
    baseline: float
    bars: list[Bar]
    labels: list[tuple[str, float]]  # the month, and the middle of its group
    grid: list[tuple[int, float]]
    summary: str  # the same figures in words, for screen readers


def bars(months: list[MonthFigures], width: int = 720, height: int = 220) -> Bars:
    """Three bars a month: letters, replies, and deleted with held nothing stacked on it."""
    peak = max((max(m.letters, m.replies, m.settled) for m in months), default=0)
    if not peak:
        return Bars(width, height, 0, [], [], [], "")
    step = 1
    while 4 * step < peak:
        step *= 2
    top = 4 * step
    left, right, head, foot = 34.0, 8.0, 22.0, 28.0
    plot = height - head - foot
    base = round(head + plot, 1)
    slot = (width - left - right) / max(len(months), 4)
    bar = round(min(slot * 0.2, 30.0), 1)
    gap = min(bar * 0.2, 5.0)

    def y(value: int) -> float:
        return round(head + plot - value * plot / top, 1)

    drawn, labels, words = [], [], []
    for i, month in enumerate(months):
        start = left + i * slot + (slot - 3 * bar - 2 * gap) / 2
        xs = [round(start + j * (bar + gap), 1) for j in range(3)]
        for x, series, value in (
            (xs[0], "letters", month.letters),
            (xs[1], "replies", month.replies),
        ):
            drawn.append(
                Bar(series, value, x, y(value), bar, round(base - y(value), 1), str(value))
            )
        split = y(month.deleted)
        peak_y = y(month.settled)
        drawn.append(Bar("deleted", month.deleted, xs[2], split, bar, round(base - split, 1)))
        drawn.append(
            Bar(
                "held", month.held, xs[2], peak_y, bar, round(split - peak_y, 1), str(month.settled)
            )
        )
        labels.append((month.short, round(left + i * slot + slot / 2, 1)))
        words.append(
            f"{month.label}: {month.letters} letters sent, {month.replies} replies, "
            f"{month.deleted} deleted, {month.held} held nothing"
        )
    grid = [(v, y(v)) for v in range(0, top + 1, step)]
    return Bars(width, height, base, drawn, labels, grid, ". ".join(words) + ".")
