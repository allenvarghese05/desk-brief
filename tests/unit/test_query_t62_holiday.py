"""Each close is ranked once across an XNYS holiday (``query.overnight_changes``, card T62).

Thanksgiving, Thu 26 Nov 2026: the NYSE and SIFMA are shut, the morning brief of that day (the
dashboard's, or a manual ``--date`` run) is the holiday brief, and Fri 27 Nov is the next
session. Friday's brief must rank only what is new since the holiday brief: never the holiday
brief's movers again. Markets that traded on the holiday keep their own sessions (a future's
Thursday close, an FX pair's quotes, Tokyo's Thursday session).

SYNTHETIC FIXTURE: every value is made up (``brief_synth`` builders).
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from brief_synth import World, daily, et, tick
from deskbrief.calendars import is_business_day
from deskbrief.query import ChangeRow, overnight_changes, previous_brief_time
from deskbrief.report.model import BriefModel

TUE, WED, THU, FRI = (date(2026, 11, d) for d in (24, 25, 26, 27))
YH = {"source": "yahoo", "dataset": "history", "tier": 2}
TSY = {"source": "treasury", "dataset": "par_curve", "field": "yield", "unit": "pct"}
FX = {"unit": "fx_rate"}


def change(w: World, iid: str, d: date, hhmm: str = "06:15") -> ChangeRow:
    out = overnight_changes(w.connect(), d, et(d, hhmm))
    return next(c for c in out if c.last.instrument_id == iid)


def assert_not_new_since_the_holiday_brief(ch: ChangeRow) -> None:
    assert not ch.rankable
    assert ch.unranked_reason is not None
    assert "not new since the previous brief (26 Nov 06:15 ET)" in ch.unranked_reason


def test_the_brief_after_an_xnys_holiday_follows_the_holiday_brief() -> None:
    # the holiday brief still follows Wednesday's; Friday's follows the holiday brief, not
    # Wednesday's (a weekday holiday has a brief of its own: the dashboard's, or a manual run)
    assert previous_brief_time(THU, et(THU, "06:15")) == et(WED, "06:15")
    assert previous_brief_time(FRI, et(FRI, "06:15")) == et(THU, "06:15")
    # a weekend is not a brief: Monday still follows Friday
    assert previous_brief_time(date(2026, 11, 30), et(date(2026, 11, 30), "06:15")) == et(
        FRI, "06:15"
    )


def test_an_official_yield_ranked_on_the_holiday_is_not_ranked_again_the_next_session(
    tmp_path: Path,
) -> None:
    # SIFMA is shut on Thanksgiving: Wednesday's par yield (stored Wed 20:00) is the last value
    # on both mornings. The holiday brief ranks it; Friday's must not rank it a second time
    w = World(tmp_path)
    w.observations([daily("UST_10Y", TUE, 4.05, **TSY), daily("UST_10Y", WED, 4.15, **TSY)])
    assert change(w, "UST_10Y", THU).rankable
    assert_not_new_since_the_holiday_brief(change(w, "UST_10Y", FRI))


def test_a_quoted_yields_close_ranked_on_the_holiday_is_not_ranked_again(tmp_path: Path) -> None:
    # Wednesday's Yahoo close (after Wednesday's pre-market print, stored Wed 18:00 and again on
    # Thursday's EOD run) supersedes Wednesday's afternoon quote on both mornings
    w = World(tmp_path)
    w.observations(
        [
            daily("UST_10Y", TUE, 4.05, unit="pct", **YH),
            tick("UST_10Y", et(WED, "06:10"), 4.06, unit="pct"),
            tick("UST_10Y", et(WED, "14:50"), 4.14, unit="pct"),
            *(
                daily("UST_10Y", WED, 4.15, unit="pct", ingested_at=at, **YH)
                for at in (et(WED, "18:00"), et(THU, "18:00"))
            ),
        ]
    )
    first = change(w, "UST_10Y", THU)
    assert (first.last.interval, first.rankable) == ("1d", True)
    again = change(w, "UST_10Y", FRI)
    assert again.last.interval == "1d"
    assert_not_new_since_the_holiday_brief(again)


def test_a_value_first_stored_after_the_holiday_brief_is_new_the_next_session(
    tmp_path: Path,
) -> None:
    # a day-late official value published on the holiday afternoon: the holiday brief could not
    # show it, so Friday's ranks it, once
    w = World(tmp_path)
    w.observations(
        [
            daily("UST_10Y", TUE, 4.05, **TSY),
            daily("UST_10Y", WED, 4.15, ingested_at=et(THU, "15:00"), **TSY),
        ]
    )
    holiday = change(w, "UST_10Y", THU)
    assert holiday.last.as_of == et(TUE)  # Wednesday's value was not stored yet
    friday = change(w, "UST_10Y", FRI)
    assert (friday.last.as_of, friday.rankable) == (et(WED), True)


def _es(*, thursday_close: bool) -> list[dict[str, Any]]:
    """ES futures trade Thanksgiving: Wednesday's close, the holiday brief's Thursday quote,
    optionally Thursday's own daily close, then Friday's pre-market quote."""
    rows = [
        daily("ES_F", TUE, 5950.0, unit="index_pts", **YH),
        daily("ES_F", WED, 6000.0, unit="index_pts", **YH),
        tick("ES_F", et(THU, "06:00"), 6090.0, unit="index_pts"),  # in the holiday brief
        tick("ES_F", et(FRI, "06:00"), 6110.0, unit="index_pts"),
    ]
    if thursday_close:
        rows.append(daily("ES_F", THU, 6100.0, unit="index_pts", **YH))
    return rows


def test_a_future_after_the_holiday_moves_from_its_own_holiday_close(tmp_path: Path) -> None:
    # the holiday brief ranked Wed close -> Thu 06:00; Friday's measures from the future's own
    # Thursday close, so the holiday move is never ranked a second time inside Friday's
    w = World(tmp_path)
    w.observations(_es(thursday_close=True))
    holiday = change(w, "ES_F", THU)
    assert holiday.previous is not None
    assert (holiday.previous.as_of, holiday.basis, holiday.rankable) == (et(WED), "Wed close", True)
    friday = change(w, "ES_F", FRI)
    assert friday.previous is not None
    assert friday.previous.as_of == et(THU)
    assert friday.previous.value == 6100.0
    assert friday.basis == "Thu close"
    assert (friday.rankable, friday.unranked_reason) == (True, None)


def test_a_future_without_a_holiday_close_still_moves_from_the_last_nyse_close(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    w.observations(_es(thursday_close=False))
    friday = change(w, "ES_F", FRI)
    assert friday.previous is not None
    assert friday.previous.as_of == et(WED)
    assert friday.rankable  # a later quote than the holiday brief's, so new


def test_a_futures_close_seen_on_the_saturday_after_the_holiday_moves_from_thursday(
    tmp_path: Path,
) -> None:
    sat = date(2026, 11, 28)
    w = World(tmp_path)
    w.observations([*_es(thursday_close=True), daily("ES_F", FRI, 6120.0, unit="index_pts", **YH)])
    ch = change(w, "ES_F", sat, "10:00")
    assert ch.last.as_of == et(FRI)
    assert ch.previous is not None
    assert (ch.previous.as_of, ch.basis) == (et(THU), "Thu close")


def test_tokyos_holiday_session_is_new_the_next_session(tmp_path: Path) -> None:
    # Tokyo trades on Thanksgiving. The holiday brief shows Wednesday's Tokyo session (Thursday's
    # bar is stored about 10:00 ET); Friday's shows Thursday's, scored once
    w = World(tmp_path)
    w.observations(
        [
            daily("N225", d, v, unit="index_pts", ingested_at=et(d, "10:00"), **YH)
            for d, v in ((TUE, 38000.0), (WED, 38100.0), (THU, 38300.0))
        ]
    )
    holiday = change(w, "N225", THU)
    assert (holiday.last.as_of, holiday.rankable) == (et(WED), True)
    friday = change(w, "N225", FRI)
    assert (friday.last.as_of, friday.rankable) == (et(THU), True)
    assert friday.previous is not None
    assert friday.previous.as_of == et(WED)


def test_an_fx_pair_keeps_its_own_new_york_closes_across_the_holiday(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.observations(
        [
            tick("EURUSD", et(WED, "17:00"), 1.0800, **FX),
            tick("EURUSD", et(THU, "06:00"), 1.0850, **FX),  # in the holiday brief
            tick("EURUSD", et(THU, "17:00"), 1.0860, **FX),
            tick("EURUSD", et(FRI, "06:00"), 1.0870, **FX),
        ]
    )
    holiday = change(w, "EURUSD", THU)
    assert holiday.previous is not None
    assert (holiday.previous.as_of, holiday.rankable) == (et(WED, "17:00"), True)
    friday = change(w, "EURUSD", FRI)
    assert friday.previous is not None
    assert (friday.previous.as_of, friday.rankable) == (et(THU, "17:00"), True)


# ---------------------------------------------------------------------------
# the briefs: the holiday's movers are not Friday's movers again
# ---------------------------------------------------------------------------

CYCLE = (1, 2, 3, 4, 5)
STEP = 0.002


def _history(iid: str, base: float, end: date, **kw: Any) -> list[dict[str, Any]]:
    """Daily rows on XNYS days from 1 Sep to ``end``, moving by a repeating 1-5 step cycle of
    alternating sign (as ``report/test_brief_t62.py``): a final move of 8 steps or more is a
    mover, 1 step is nothing."""
    rows, v, d, n = [], base, date(2026, 9, 1), 0
    pct = kw.get("unit") == "pct"
    while d <= end:
        if is_business_day("XNYS", d):
            rows.append(daily(iid, d, round(v, 6), **kw))
            sign = 1 if n % 2 == 0 else -1
            v = v + sign * CYCLE[n % 5] * 0.01 if pct else v * (1 + sign * CYCLE[n % 5] * STEP)
            n += 1
        d += timedelta(days=1)
    return rows


def _holiday_world(tmp_path: Path) -> World:
    # UST_10Y: SIFMA's Wednesday print moves 9 steps (the holiday brief's mover, nothing new on
    # Friday). ES_F: the holiday brief's Thursday quote is 9 steps off Wednesday's close and
    # Thursday's own close stays there; Friday's quote is 1 step off it. WTI: quiet through
    # Thursday, then 10 steps on Friday morning (Friday's own mover).
    ust = _history("UST_10Y", 4.0, TUE, **TSY)
    ust.append(daily("UST_10Y", WED, round(ust[-1]["value"] + 0.09, 6), **TSY))
    es = _history("ES_F", 6000.0, WED, unit="index_pts", **YH)
    wed_es = es[-1]["value"]
    thu_es = round(wed_es * (1 + 9 * STEP), 4)
    es += [
        tick("ES_F", et(THU, "06:00"), thu_es, unit="index_pts"),
        daily("ES_F", THU, thu_es, unit="index_pts", **YH),
        tick("ES_F", et(FRI, "06:00"), round(thu_es * (1 + STEP), 4), unit="index_pts"),
    ]
    wti = _history("WTI", 70.0, WED, unit="USD", **YH)
    wed_wti = wti[-1]["value"]
    wti += [
        tick("WTI", et(THU, "06:00"), wed_wti, unit="USD"),
        daily("WTI", THU, wed_wti, unit="USD", **YH),
        tick("WTI", et(FRI, "06:00"), round(wed_wti * (1 + 10 * STEP), 4), unit="USD"),
    ]
    w = World(tmp_path)
    w.observations([*ust, *es, *wti])
    return w


def test_the_brief_after_an_xnys_holiday_does_not_repeat_the_holiday_briefs_movers(
    tmp_path: Path,
) -> None:
    w = _holiday_world(tmp_path)
    holiday = BriefModel.from_store(w.connect(), w.config, THU, et(THU, "06:15"))
    friday = BriefModel.from_store(w.connect(), w.config, FRI, et(FRI, "06:15"))
    assert sorted(m.instrument_id for m in holiday.movers) == ["ES_F", "UST_10Y"]
    assert [m.instrument_id for m in friday.movers] == ["WTI"]
    assert friday.previous_brief == et(THU, "06:15")
    ust = next(r for r in friday.rows() if r.instrument_id == "UST_10Y")
    assert ust.change is not None
    assert ust.change.unranked_reason is not None
    assert "not new since the previous brief (26 Nov 06:15 ET)" in ust.change.unranked_reason
    es = next(r for r in friday.rows() if r.instrument_id == "ES_F")
    assert es.change is not None
    assert (es.change.basis, es.change.rankable) == ("Thu close", True)
    assert es.sigma is not None
    assert es.sigma < w.config.checks.anomaly.z_warn
