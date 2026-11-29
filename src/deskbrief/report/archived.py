"""The briefs that actually ran, read from the report archive (PR #104 review).

"New since the previous brief" (P-024) is measured from the brief readers last received: the
latest brief archived before this report. The scheduled morning job skips XNYS holidays, so a
holiday brief exists only when a manual run archived one; the next session follows it then, and
otherwise follows the last session's brief. The morning job and the dashboard both read it here.

Briefs are archived at ``reports/date=YYYY-MM-DD/v{n}/model.json`` (``notify.archive_report``);
each day's newest version is the brief that day ran last. Reads never raise: an unreadable
archive falls back to the scheduled previous brief (``query.previous_brief_of``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from datetime import date, datetime, timedelta

from deskbrief.logging import get_logger
from deskbrief.query import PreviousBrief
from deskbrief.store.backend import REPORTS_PREFIX, StorageBackend
from deskbrief.timeutil import ensure_utc

#: how many days back the previous brief is looked for: a long weekend plus a holiday. Past
#: that, the scheduled previous brief is used.
ARCHIVE_LOOKBACK_DAYS = 5


def newest_models(store: StorageBackend, days: Collection[date]) -> dict[date, str]:
    """Each of ``days``' newest archived ``model.json`` key, from one listing per month the days
    touch. A day with none is absent. Raises what the store raises."""
    wanted = set(days)
    newest: dict[date, tuple[int, str]] = {}
    for month in dict.fromkeys(f"{d:%Y-%m}" for d in sorted(wanted, reverse=True)):
        prefix = f"{REPORTS_PREFIX}/date={month}"
        for key in store.list(prefix):
            m = re.match(r"-(\d\d)/v(\d+)/model\.json$", key[len(prefix) :])
            if m is None:
                continue
            day = date.fromisoformat(f"{month}-{m[1]}")
            if day in wanted and (day not in newest or int(m[2]) > newest[day][0]):
                newest[day] = (int(m[2]), key)
    return {d: key for d, (_, key) in newest.items()}


def report_time_of(doc: object) -> datetime | None:
    """An archived ``model.json``'s report time (aware UTC); None when it has none."""
    written = doc.get("report_time") if isinstance(doc, dict) else None
    if not isinstance(written, str):
        return None
    return ensure_utc(datetime.fromisoformat(written))


def previous_brief(
    store: StorageBackend,
    report_date: date,
    before: datetime,
    lookback_days: int = ARCHIVE_LOOKBACK_DAYS,
) -> PreviousBrief | None:
    """The newest brief archived for an ET date before ``report_date`` (up to ``lookback_days``
    days back) and written at or before ``before``; None when there is none. A day whose newest
    brief cannot be read, has no report time or was written after ``before`` is skipped. Never
    raises: an unreadable archive is None, and the caller uses the scheduled previous brief."""
    days = [report_date - timedelta(days=back) for back in range(1, lookback_days + 1)]
    try:
        keys = newest_models(store, days)
    except Exception as exc:  # the type only: a message may hold a path or an endpoint
        get_logger().warning("report.archive_unreadable", error=type(exc).__name__)
        return None
    cut = ensure_utc(before)
    for day in days:
        if day not in keys:
            continue
        try:
            at = report_time_of(json.loads(store.get_bytes(keys[day])))
        except Exception as exc:  # the type only, as above
            get_logger().warning("report.archive_unreadable", error=type(exc).__name__)
            continue
        if at is not None and at <= cut:
            return PreviousBrief(day, at)
    return None
