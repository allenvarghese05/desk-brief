"""T69 (P-026): a future's daily bar on a holiday half day is kept.

After Thanksgiving 2026 the stored Yahoo history for equity futures ended at the Wednesday
close. ``_final_bar_filter`` dropped any futures bar dated today, even after the session had
ended, so Friday's half-day bar waited for Monday's run. A future's bar dated today is now final
from CME Globex's 17:00 ET halt to its 18:00 ET reopen, and all weekend after a Friday.

No network. Bars are SYNTHETIC: invented prices on real dates, in the payload shape ``fetch``
writes (``{"symbols": {sym: {"tz": ..., "bars": [...]}}}``).
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from deskbrief.config import Config, load_config
from deskbrief.models import FetchRequest, RawResponse
from deskbrief.sources.yahoo import YahooSource, _future_settled_today

WED, HALF_DAY = "2026-11-25", "2026-11-27"  # Thanksgiving (Thu 26) has no Yahoo bar


@pytest.fixture
def config() -> Config:
    return load_config()


def payload(symbol: str, days: list[str], tz: str = "America/New_York") -> dict[str, Any]:
    bars = [
        {"date": d, "open": 10.0 + i, "high": 11.0 + i, "low": 9.0 + i, "close": 10.5 + i}
        for i, d in enumerate(days)
    ]
    return {"symbols": {symbol: {"tz": tz, "bars": bars}}}


def parse_at(config: Config, body: dict[str, Any], at: datetime) -> set[date]:
    """The bar dates ``parse`` keeps when the fetch answered at ``at``."""
    raw = RawResponse(
        request=FetchRequest(source="yahoo", dataset="history", symbols=tuple(body["symbols"])),
        fetch_id="f1",
        requested_at=at,
        responded_at=at,
        http_status=200,
        content_type="application/json",
        body=json.dumps(body).encode(),
    )
    df = YahooSource(config, sleep=lambda _: None, now=lambda: at).parse(raw)
    if df.empty:
        return set()
    closes = df[df["field"] == "close"]
    return {ts.tz_convert("America/New_York").date() for ts in closes["as_of"]}


def d(text: str) -> date:
    return date.fromisoformat(text)


def test_futures_history_across_a_holiday_keeps_the_half_day_bar(config: Config) -> None:
    """Friday's eod run (22:30 UTC = 17:30 EST) stores the half-day bar, not only Wednesday's."""
    eod = datetime(2026, 11, 27, 22, 30, tzinfo=UTC)
    for symbol in ("ES=F", "CL=F", "BZ=F", "GC=F"):
        assert parse_at(config, payload(symbol, [WED, HALF_DAY]), eod) == {d(WED), d(HALF_DAY)}


def test_half_day_bar_is_kept_all_weekend(config: Config) -> None:
    """No CME session until Sunday 18:00 ET: a Friday-evening or Saturday fetch keeps it too."""
    body = payload("ES=F", [WED, HALF_DAY])
    for at in (
        datetime(2026, 11, 28, 1, 0, tzinfo=UTC),  # Fri 20:00 EST, after the 18:00 hour
        datetime(2026, 11, 28, 15, 0, tzinfo=UTC),  # Saturday
    ):
        assert parse_at(config, body, at) == {d(WED), d(HALF_DAY)}


def test_half_day_bar_is_not_final_before_the_halt(config: Config) -> None:
    """Fri 14:00 EST: the equity futures halted at 13:15 ET, but the bar is judged only from
    17:00 ET (CME holiday hours are not modelled); a later run stores it."""
    at = datetime(2026, 11, 27, 19, 0, tzinfo=UTC)
    assert parse_at(config, payload("ES=F", [WED, HALF_DAY]), at) == {d(WED)}


@pytest.mark.parametrize(
    ("at", "kept_today"),
    [
        (datetime(2026, 11, 17, 11, 15, tzinfo=UTC), False),  # Tue 06:15 EST: session running
        (datetime(2026, 11, 17, 21, 59, tzinfo=UTC), False),  # Tue 16:59 EST
        (datetime(2026, 11, 17, 22, 30, tzinfo=UTC), True),  # Tue 17:30 EST: in the halt
        (datetime(2026, 11, 17, 23, 30, tzinfo=UTC), False),  # Tue 18:30 EST: reopened
        (datetime(2026, 7, 10, 22, 30, tzinfo=UTC), True),  # Fri 18:30 EDT: weekend halt
        (datetime(2026, 7, 9, 22, 30, tzinfo=UTC), False),  # Thu 18:30 EDT: reopened
    ],
)
def test_futures_bar_dated_today_is_final_only_while_globex_is_halted(
    config: Config, at: datetime, kept_today: bool
) -> None:
    day = at.astimezone(ZoneInfo("America/New_York")).date()
    yesterday = date.fromordinal(day.toordinal() - 1).isoformat()
    kept = parse_at(config, payload("ES=F", [yesterday, day.isoformat()]), at)
    assert (day in kept) is kept_today
    assert date.fromisoformat(yesterday) in kept  # an earlier weekday bar is always final
    assert (_future_settled_today(at) == day) is kept_today


def test_ordinary_monday_morning_is_unchanged(config: Config) -> None:
    """Monday 06:15 EST: Friday's bar is kept, Monday's running bar and Sunday's are not."""
    at = datetime(2026, 11, 16, 11, 15, tzinfo=UTC)
    body = payload("ES=F", ["2026-11-13", "2026-11-15", "2026-11-16"])
    assert parse_at(config, body, at) == {d("2026-11-13")}


def test_an_index_bar_dated_today_is_still_dropped_in_the_halt_hour(config: Config) -> None:
    """Only futures follow the Globex halt; indices keep the documented next-day rule."""
    at = datetime(2026, 11, 17, 22, 30, tzinfo=UTC)
    assert parse_at(config, payload("^VIX", ["2026-11-17"]), at) == set()
