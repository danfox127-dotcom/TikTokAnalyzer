"""A rough time-zone guess from when an account's public posts go out.

People sleep, and the hours they don't post give their time zone away. Count
an account's public posts by hour of the day (in UTC), find the quietest five
hours in a row, and assume the middle of that stretch is about 4 am local
time. The difference is the UTC offset.

It is a guess, and it is presented as one:

- It needs at least 30 posts; fewer, and it says so instead of guessing.
- It is given as a band of plus or minus two hours, never narrower, and never
  as a place -- only examples of regions in that band.
- An account that posts around the clock (a scheduler, a team, a bot) has no
  quiet stretch, and the hint says the rhythm is unclear.

Only post times the platforms publish to anyone are used (GitHub, Bluesky,
Mastodon, Reddit -- see :mod:`footprint.profile`). For a brand, the same chart
answers a more useful question: when do our accounts actually post?

Three more things can be read from the same times:

- **work or free time** (:attr:`Hint.rhythm`), once there is an offset to turn
  UTC into local hours. For brand reports only: a search for a person never
  shows when they work (see :meth:`Hint.for_a_person`).
- **a scheduler** (:attr:`Hint.automation`): people don't post on the dot.
- **quiet stretches** (:func:`quiet_gaps`), days without a post. Two accounts
  that go quiet together (:func:`shared_silences`) may be one person's. This
  only feeds the same-person score; the stretches are never shown.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import mean, pstdev
from typing import Iterable, Optional

MIN_POSTS = 30
WINDOW = 5
ASSUMED_QUIET_CENTRE = 4.0  # local time, middle of the night

WORK_DAY = range(9, 17)     # 9:00 to 16:59, Monday to Friday
MOSTLY = 0.65               # of posts, to call an account work or free time

QUIET_HOURS = 72
SHIFTS = 60                 # rearrangements a shared silence has to beat

EXAMPLES = {
    -10: "Hawaii", -9: "Alaska", -8: "US Pacific", -7: "US Mountain",
    -6: "US Central, Mexico City", -5: "US Eastern, Bogotá, Lima", -4: "Atlantic Canada, Santiago",
    -3: "Brazil, Buenos Aires", -2: "mid-Atlantic", -1: "Azores, Cape Verde",
    0: "UK, Ireland, Portugal, West Africa", 1: "Central Europe, Nigeria",
    2: "Eastern Europe, South Africa, Egypt", 3: "Moscow, Istanbul, East Africa, Saudi Arabia",
    4: "Gulf states", 5: "Pakistan, India (UTC+5:30)", 6: "Bangladesh, India (UTC+5:30)",
    7: "Thailand, Vietnam, Jakarta", 8: "China, Singapore, Philippines, Perth", 9: "Japan, Korea",
    10: "Eastern Australia", 11: "Solomon Islands", 12: "New Zealand",
}


@dataclass
class Hint:
    posts: int
    platforms: list[str]
    histogram: list[int] = field(default_factory=lambda: [0] * 24)  # posts per UTC hour
    offset: Optional[int] = None
    low: Optional[int] = None
    high: Optional[int] = None
    strength: str = "none"            # clear | some | unclear | none
    summary: str = ""
    summary_without_hours: str = ""
    examples: str = ""
    quiet_utc: Optional[tuple[int, int]] = None
    rhythm: str = ""                  # work_hours | personal_offhours | mixed
    rhythm_note: str = ""
    weekday_work_share: Optional[float] = None
    evening_weekend_share: Optional[float] = None
    automation: str = ""              # likely_scheduled | possible_scheduled | organic
    automation_note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def for_a_person(self) -> dict:
        """Only the guess itself. When somebody works, sleeps or posts through the day is
        fine to tell a brand about itself, but not to work out about a person."""
        return dict(posts=self.posts, platforms=self.platforms, offset=self.offset, low=self.low, high=self.high,
                    strength=self.strength, examples=self.examples,
                    summary=self.summary_without_hours or self.summary,
                    automation=self.automation, automation_note=self.automation_note)


def _offset_label(offset: int) -> str:
    return "UTC" if offset == 0 else f"UTC{'+' if offset > 0 else '−'}{abs(offset)}"


def _wrap(offset: float) -> int:
    o = round(offset)
    while o < -11:
        o += 24
    while o > 12:
        o -= 24
    return o


def moments(times: Iterable[str | datetime]) -> list[datetime]:
    """Post times as UTC datetimes, in order. Ones without a zone are dropped."""
    out = []
    for t in times:
        try:
            dt = t if isinstance(t, datetime) else datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is not None:
            out.append(dt.astimezone(timezone.utc))
    return sorted(out)


def _read_rhythm(h: Hint, when: list[datetime]) -> None:
    """Weekday working hours against evenings and weekends, in the guessed local time."""
    local = [t + timedelta(hours=h.offset) for t in when]
    work = sum(t.weekday() < 5 and t.hour in WORK_DAY for t in local) / len(local)
    # Early mornings on weekdays are neither.
    free = sum(t.weekday() >= 5 or t.hour >= WORK_DAY.stop for t in local) / len(local)
    h.weekday_work_share, h.evening_weekend_share = round(work, 2), round(free, 2)
    if work >= MOSTLY:
        h.rhythm, words = "work_hours", f"Mostly in working hours: {work:.0%} of posts go out 9 to 5, Monday to Friday"
    elif free >= MOSTLY:
        h.rhythm, words = "personal_offhours", f"Mostly in free time: {free:.0%} of posts go out in the evening or at weekends"
    else:
        h.rhythm, words = "mixed", f"A mix: {work:.0%} of posts in working hours, {free:.0%} in the evening or at weekends"
    h.rhythm_note = words + " (local time, going by the guess above)."


def _read_automation(h: Hint, when: list[datetime]) -> None:
    """People don't post on the dot. Chance alone puts 20% of posts within a
    minute of a quarter hour, and posts by hand are spaced very unevenly."""
    on_the_dot = sum(min(t.minute % 15, 15 - t.minute % 15) <= 1 for t in when) / len(when)
    gaps = [(b - a).total_seconds() for a, b in zip(when, when[1:]) if b > a]
    evenness = pstdev(gaps) / mean(gaps) if len(gaps) >= MIN_POSTS - 1 else None
    if on_the_dot >= 0.6 or (evenness is not None and evenness <= 0.25):
        h.automation = "likely_scheduled"
    elif on_the_dot >= 0.4:
        h.automation = "possible_scheduled"
    else:
        h.automation = "organic"
    said = f"{on_the_dot:.0%} of posts go out within a minute of :00, :15, :30 or :45 (chance would be 20%)"
    if evenness is not None and evenness <= 0.25:
        said = "Posts are spaced almost evenly" if on_the_dot < 0.4 else said + ", and they are spaced almost evenly"
    h.automation_note = {
        "likely_scheduled": f"Probably posted by a scheduler: {said[0].lower() + said[1:]}.",
        "possible_scheduled": f"Possibly some scheduled posts: {said}.",
        "organic": "No sign of a scheduler: posts don't cluster on the quarter hour."}[h.automation]


# ---------------------------------------------------------- quiet stretches --

def quiet_gaps(times: Iterable[str | datetime], min_hours: float = QUIET_HOURS) -> list[tuple[datetime, datetime]]:
    """``(last post before, first post after)`` for every silence that long."""
    when = moments(times)
    return [(a, b) for a, b in zip(when, when[1:]) if (b - a).total_seconds() >= min_hours * 3600]


def _holidays(start: datetime, end: datetime) -> bool:
    """Over Christmas and New Year, when half the internet goes quiet together."""
    return any(start <= datetime(year, 12, 27, tzinfo=timezone.utc) <= end or
               start <= datetime(year, 1, 1, tzinfo=timezone.utc) <= end for year in {start.year, end.year})


def _together(one: list[tuple[float, float]], two: list[tuple[float, float]]) -> int:
    """How many silences coincide: three days in common, and mostly the same days."""
    count = 0
    for a0, a1 in one:
        for b0, b1 in two:
            both = min(a1, b1) - max(a0, b0)
            if both >= QUIET_HOURS * 3600 and both >= 0.6 * (max(a1, b1) - min(a0, b0)):
                count += 1
                break
    return count


def shared_silences(a: Iterable[str | datetime], b: Iterable[str | datetime]) -> int:
    """How many multi-day silences two accounts share, or 0 when that could
    easily be chance.

    Only the time both were posting counts, and each needs 30 posts in it. An
    account that is often quiet coincides with anybody, so the count has to beat
    what sliding one account's silences along the calendar gives.
    """
    one, two = moments(a), moments(b)
    if not one or not two:
        return 0
    start, end = max(one[0], two[0]), min(one[-1], two[-1])
    one, two = ([t for t in when if start <= t <= end] for when in (one, two))
    if min(len(one), len(two)) < MIN_POSTS:
        return 0

    def spans(when: list[datetime]) -> list[tuple[float, float]]:
        return [((x - start).total_seconds(), (y - start).total_seconds())
                for x, y in quiet_gaps(when) if not _holidays(x, y)]

    first, second = spans(one), spans(two)
    found = _together(first, second)
    if found < 2:
        return 0
    length = (end - start).total_seconds()
    lucky = 0
    for i in range(1, SHIFTS):
        by = length * i / SHIFTS
        moved = [((x + by) % length, (x + by) % length + (y - x)) for x, y in second]
        lucky += _together(first, moved) >= found
    return found if lucky / (SHIFTS - 1) <= 0.05 else 0


# ---------------------------------------------------------------- the guess --

def apart(a: Hint, b: Hint) -> int:
    """Hours between two guesses, the short way round the clock."""
    return min((a.offset - b.offset) % 24, (b.offset - a.offset) % 24)


def hint(times: Iterable[str | datetime], platforms: Iterable[str] = ()) -> Hint:
    """The time-zone guess for a set of post times (ISO 8601 or datetimes, any zone)."""
    when = moments(times)
    hours = [t.hour for t in when]
    h = Hint(posts=len(hours), platforms=sorted(set(platforms)))
    for hour in hours:
        h.histogram[hour] += 1
    if len(hours) < MIN_POSTS:
        h.summary = (f"Not enough public posts to guess a time zone ({len(hours)} found; "
                     f"needs {MIN_POSTS}).")
        return h

    sums = [sum(h.histogram[(start + i) % 24] for i in range(WINDOW)) for start in range(24)]
    start = min(range(24), key=lambda s: (sums[s], s))
    quiet_share = sums[start] / len(hours)
    h.quiet_utc = (start, (start + WINDOW) % 24)
    centre = start + WINDOW / 2
    h.offset = _wrap(ASSUMED_QUIET_CENTRE - centre)
    h.low, h.high = h.offset - 2, h.offset + 2
    h.examples = EXAMPLES.get(h.offset, "")
    if quiet_share <= 0.04:
        h.strength = "clear"
    elif quiet_share <= 0.10:
        h.strength = "some"
    else:
        h.strength = "unclear"
    where = f" — for example {h.examples}" if h.examples else ""
    if h.strength == "unclear":
        h.summary = (f"Posts go out at all hours, so there's no clear daily rhythm to read "
                     f"(the quietest hours would suggest around {_offset_label(h.offset)}).")
    else:
        guess = f"Around {_offset_label(h.offset)} (±2 hours){where}. A guess from {len(hours)} public posts"
        h.summary = (f"{guess}: the account is quietest between "
                     f"{start:02d}:00 and {(start + WINDOW) % 24:02d}:00 UTC.")
        h.summary_without_hours = f"{guess}, going by when the account goes quiet each day."
        _read_rhythm(h, when)
    _read_automation(h, when)
    return h
