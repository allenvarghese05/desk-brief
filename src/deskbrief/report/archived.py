"""The briefs that actually ran, read from the report archive (PR #104 review).

"New since the previous brief" (P-024, P-025) is measured from the latest brief archived before
this report. The scheduled morning job skips XNYS holidays, so a holiday brief exists only when a
manual run archived one; the next session follows it then, and otherwise follows the last
session's brief. The morning job and the dashboard both read it here.

Briefs are archived at ``reports/date=YYYY-MM-DD/v{n}/model.json`` (``notify.archive_report``).
The most recent day with an archived brief decides (review round 2): its newest version written
by the cut is the previous brief, and a day whose versions were all written after the cut has no
brief yet. The cut is the start of the report's own ET date, or the report's time if earlier
(review round 3), so a re-run of a day reproduces that day's original ranking. If that day's
brief cannot be read (a failed read, malformed JSON, no report time; any version it reads,
even one written after the cut) or the archive cannot be listed, there is no previous brief
here and the caller uses the scheduled one (``query.previous_brief_of``): an older brief is
never used instead, since everything since it would be ranked again.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date, datetime, timedelta

from deskbrief.logging import get_logger
from deskbrief.query import PreviousBrief
from deskbrief.store.backend import REPORTS_PREFIX, StorageBackend
from deskbrief.timeutil import ensure_utc, et_to_utc

#: how many days back the previous brief is looked for: a long weekend plus a holiday. Past
#: that, the scheduled previous brief is used.
ARCHIVE_LOOKBACK_DAYS = 5

#: reads one archived ``model.json`` by key and parses it; raises when it cannot
Reader = Callable[[str], object]


def list_models(store: StorageBackend, days: Collection[date]) -> dict[date, list[str]]:
    """Each of ``days``' archived ``model.json`` keys, newest version first, from one listing per
    month the days touch. A day with none is absent. Raises what the store raises."""
    wanted = set(days)
    found: dict[date, list[tuple[int, str]]] = {}
    for month in dict.fromkeys(f"{d:%Y-%m}" for d in sorted(wanted, reverse=True)):
        prefix = f"{REPORTS_PREFIX}/date={month}"
        for key in store.list(prefix):
            m = re.match(r"-(\d\d)/v(\d+)/model\.json$", key[len(prefix) :])
            if m is None:
                continue
            day = date.fromisoformat(f"{month}-{m[1]}")
            if day in wanted:
                found.setdefault(day, []).append((int(m[2]), key))
    return {d: [k for _, k in sorted(v, reverse=True)] for d, v in found.items()}


def json_reader(store: StorageBackend) -> Reader:
    """A :data:`Reader` that reads each key at most once (PR #102 review round 3)."""
    cache: dict[str, object] = {}

    def read(key: str) -> object:
        if key not in cache:
            cache[key] = json.loads(store.get_bytes(key))
        return cache[key]

    return read


def report_time_of(doc: object) -> datetime | None:
    """An archived ``model.json``'s report time (aware UTC); None when it has none."""
    written = doc.get("report_time") if isinstance(doc, dict) else None
    if not isinstance(written, str):
        return None
    return ensure_utc(datetime.fromisoformat(written))


def brief_of_day(read: Reader, keys: Sequence[str], cut: datetime) -> datetime | None:
    """The report time of a day's newest version written at or before ``cut`` (``keys`` newest
    first); None when every version was written after it (no brief that day yet). Raises when a
    version it must read cannot be read or has no report time."""
    for key in keys:
        at = report_time_of(read(key))
        if at is None:
            raise ValueError("archived brief has no report time")
        if at <= ensure_utc(cut):
            return at
    return None


def previous_from(
    read: Reader,
    listed: Mapping[date, Sequence[str]],
    report_date: date,
    before: datetime,
    lookback_days: int = ARCHIVE_LOOKBACK_DAYS,
) -> PreviousBrief | None:
    """The previous brief from an archive listing (:func:`list_models`): the most recent day
    before ``report_date`` (up to ``lookback_days`` back) with a brief written before
    ``report_date`` began in ET and by ``before`` (round-3 review: a re-run of any day then
    reproduces that day's original ranking, whatever was re-run since). Raises when that day's
    brief cannot be read; never walks past it to an older day."""
    cut = min(ensure_utc(before), et_to_utc(report_date, "00:00") - timedelta(microseconds=1))
    for back in range(1, lookback_days + 1):
        day = report_date - timedelta(days=back)
        if day not in listed:
            continue
        at = brief_of_day(read, listed[day], cut)
        if at is not None:
            return PreviousBrief(day, at)
    return None


def previous_brief(
    store: StorageBackend,
    report_date: date,
    before: datetime,
    lookback_days: int = ARCHIVE_LOOKBACK_DAYS,
) -> PreviousBrief | None:
    """:func:`previous_from` over ``store``'s archive. Never raises: an archive that cannot be
    listed, or a most recent brief that cannot be read, is None, and the caller uses the
    scheduled previous brief."""
    days = [report_date - timedelta(days=back) for back in range(1, lookback_days + 1)]
    try:
        return previous_from(
            json_reader(store), list_models(store, days), report_date, before, lookback_days
        )
    except Exception as exc:  # the type only: a message may hold a path or an endpoint
        get_logger().warning("report.archive_unreadable", error=type(exc).__name__)
        return None
