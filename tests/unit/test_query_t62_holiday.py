"""Each close is ranked once across an XNYS holiday (``query.overnight_changes``, card T62).

"New since the previous brief" is measured from the brief that actually ran (PR #104 review):
the latest archived brief before this report, or the previous XNYS session at the scheduled
time when none is archived. The scheduled morning job skips XNYS holidays, so normally no
holiday brief exists and the session after the holiday ranks the whole holiday window once,
for the email reader who never saw it. When a holiday brief did run and was archived (a manual
``--date`` run), the next session follows it and never ranks its movers again. Markets that
traded on the holiday keep their own sessions (a future's holiday close, an FX pair's quotes,
Tokyo's holiday session).

Thanksgiving is Thu 26 Nov 2026 (Fri 27 Nov is the next session), Labor Day is Mon 6 Sep 2027
and Good Friday is Fri 26 Mar 2027.

SYNTHETIC FIXTURE: every value is made up (``brief_synth`` builders).
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from brief_synth import World, daily, et, tick
from deskbrief.calendars import is_business_day
from deskbrief.query import ChangeRow, PreviousBrief, overnight_changes, previous_brief_time
from deskbrief.report.html import render_html, render_text
from deskbrief.report.model import BriefModel

TUE, WED, THU, FRI = (date(2026, 11, d) for d in (24, 25, 26, 27))
#: Thanksgiving's brief, when one ran and was archived (a manual run)
HOLIDAY_BRIEF = PreviousBrief(THU, et(THU, "06:15"))
LABOR_FRI, LABOR_MON, LABOR_TUE = date(2027, 9, 3), date(2027, 9, 6), date(2027, 9, 7)
GOOD_THU, GOOD_FRI, GOOD_MON = date(2027, 3, 25), date(2027, 3, 26), date(2027, 3, 29)
YH = {"source": "yahoo", "dataset": "history", "tier": 2}
TSY = {"source": "treasury", "dataset": "par_curve", "field": "yield", "unit": "pct"}
FX = {"unit": "fx_rate"}


def change(
    w: World, iid: str, d: date, hhmm: str = "06:15", previous: PreviousBrief | None = None
) -> ChangeRow:
    out = overnight_changes(w.connect(), d, et(d, hhmm), previous_brief=previous)
    return next(c for c in out if c.last.instrument_id == iid)


def assert_not_new_since_the_holiday_brief(ch: ChangeRow) -> None:
    assert not ch.rankable
    assert ch.unranked_reason is not None
    assert "not new since the previous brief (26 Nov 06:15 ET)" in ch.unranked_reason


# ---------------------------------------------------------------------------
# which brief is the previous one
# ---------------------------------------------------------------------------


def test_the_previous_brief_is_the_last_one_that_ran() -> None:
    at = et(FRI, "06:15")
    # nothing archived (the scheduled case: no brief runs on a holiday): the previous session
    assert previous_brief_time(FRI, at) == et(WED, "06:15")
    assert previous_brief_time(LABOR_TUE, et(LABOR_TUE, "06:15")) == et(LABOR_FRI, "06:15")
    assert previous_brief_time(GOOD_MON, et(GOOD_MON, "06:15")) == et(GOOD_THU, "06:15")
    assert previous_brief_time(date(2026, 11, 30), et(date(2026, 11, 30))) == et(FRI)
    # a holiday brief that ran and was archived is followed, at its own time
    assert previous_brief_time(FRI, at, HOLIDAY_BRIEF) == et(THU, "06:15")
    manual = PreviousBrief(THU, et(THU, "14:05"))
    assert previous_brief_time(FRI, at, manual) == et(THU, "14:05")
    # an older archived brief (a missed run) is the one readers last received
    assert previous_brief_time(FRI, at, PreviousBrief(TUE, et(TUE, "06:20"))) == et(TUE, "06:20")
    # never this report's own date, nor a brief written after this one
    assert previous_brief_time(FRI, at, PreviousBrief(FRI, et(FRI, "06:00"))) == et(WED, "06:15")
    late = PreviousBrief(THU, et(FRI, "10:00"))  # a manual Thursday run made on Friday morning
    assert previous_brief_time(FRI, at, late) == et(WED, "06:15")


# ---------------------------------------------------------------------------
# no holiday brief ran (the scheduled case): the holiday window is ranked once, the next session
# ---------------------------------------------------------------------------


def test_with_no_holiday_brief_the_session_after_thanksgiving_ranks_the_holiday_window(
    tmp_path: Path,
) -> None:
    # nobody received a Thanksgiving brief, so Friday's email ranks Wednesday's par yield and
    # ES's move across the holiday, from the last close the Wednesday brief's readers saw
    w = World(tmp_path)
    w.observations(
        [
            daily("UST_10Y", TUE, 4.05, **TSY),
            daily("UST_10Y", WED, 4.15, **TSY),
            *_es(thursday_close=True),
        ]
    )
    ust = change(w, "UST_10Y", FRI)
    assert (ust.last.as_of, ust.rankable) == (et(WED), True)
    es = change(w, "ES_F", FRI)
    assert es.previous is not None
    assert (es.previous.as_of, es.basis, es.rankable) == (et(WED), "previous NYSE close", True)


def _labor_day(w: World) -> None:
    """Labor Day 2027: a Friday par-yield move, a quoted yield's Friday close, and ES trading
    the holiday (its own Monday close) before Tuesday's pre-market quote."""
    w.observations(
        [
            daily("UST_10Y", date(2027, 9, 2), 4.05, **TSY),
            daily("UST_10Y", LABOR_FRI, 4.20, **TSY),
            daily("UST_3M", date(2027, 9, 2), 3.90, unit="pct", **YH),
            daily("UST_3M", LABOR_FRI, 3.95, unit="pct", **YH),
            tick("UST_3M", et(LABOR_TUE, "06:05"), 3.97, unit="pct"),
            daily("ES_F", date(2027, 9, 2), 5990.0, unit="index_pts", **YH),
            daily("ES_F", LABOR_FRI, 6000.0, unit="index_pts", **YH),
            tick("ES_F", et(LABOR_MON, "06:00"), 6120.0, unit="index_pts"),
            daily("ES_F", LABOR_MON, 6130.0, unit="index_pts", **YH),
            tick("ES_F", et(LABOR_TUE, "06:00"), 6140.0, unit="index_pts"),
        ]
    )


def test_with_no_labor_day_brief_tuesday_ranks_the_holiday_window_once(tmp_path: Path) -> None:
    w = World(tmp_path)
    _labor_day(w)
    ust = change(w, "UST_10Y", LABOR_TUE)
    assert (ust.last.as_of, ust.rankable, ust.unranked_reason) == (et(LABOR_FRI), True, None)
    bill = change(w, "UST_3M", LABOR_TUE)
    assert bill.previous is not None
    assert (bill.previous.as_of, bill.basis) == (et(LABOR_FRI), "previous Yahoo close")
    assert bill.rankable
    es = change(w, "ES_F", LABOR_TUE)
    assert es.previous is not None
    assert (es.previous.as_of, es.basis) == (et(LABOR_FRI), "previous NYSE close")
    assert es.change is not None
    assert round(es.change, 2) == 2.33  # 6140 against Friday's 6000, the holiday included
    assert es.rankable
    # and once only: Wednesday follows Tuesday's brief
    again = change(w, "UST_10Y", date(2027, 9, 8))
    assert not again.rankable


def test_with_no_good_friday_brief_monday_ranks_thursdays_prints(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.observations(
        [
            daily("UST_10Y", date(2027, 3, 24), 4.05, **TSY),
            daily("UST_10Y", GOOD_THU, 4.18, **TSY),  # stored Thursday 20:00
        ]
    )
    ust = change(w, "UST_10Y", GOOD_MON)
    assert (ust.last.as_of, ust.rankable) == (et(GOOD_THU), True)
    # a Good Friday brief that ran and was archived already ranked it
    archived = PreviousBrief(GOOD_FRI, et(GOOD_FRI, "06:15"))
    assert not change(w, "UST_10Y", GOOD_MON, previous=archived).rankable


def test_the_email_names_the_brief_that_actually_ran(tmp_path: Path) -> None:
    w = World(tmp_path)
    _labor_day(w)
    tue = et(LABOR_TUE, "06:15")
    scheduled = BriefModel.from_store(w.connect(), w.config, LABOR_TUE, tue)
    assert scheduled.previous_brief == et(LABOR_FRI, "06:15")
    assert "since the Fri 06:15 brief" in render_html(scheduled)
    assert "Mon 06:15" not in render_html(scheduled)
    archived = PreviousBrief(LABOR_MON, et(LABOR_MON, "06:15"))
    manual = BriefModel.from_store(w.connect(), w.config, LABOR_TUE, tue, previous_brief=archived)
    assert manual.previous_brief == et(LABOR_MON, "06:15")
    assert "since the Mon 06:15 brief" in render_html(manual)
    assert "Mon 06:15" in render_text(manual)


# ---------------------------------------------------------------------------
# a holiday brief ran and was archived: the next session never ranks its movers again
# ---------------------------------------------------------------------------


def test_an_official_yield_ranked_on_the_holiday_is_not_ranked_again_the_next_session(
    tmp_path: Path,
) -> None:
    # SIFMA is shut on Thanksgiving: Wednesday's par yield (stored Wed 20:00) is the last value
    # on both mornings. The holiday brief ranks it; Friday's must not rank it a second time
    w = World(tmp_path)
    w.observations([daily("UST_10Y", TUE, 4.05, **TSY), daily("UST_10Y", WED, 4.15, **TSY)])
    assert change(w, "UST_10Y", THU).rankable
    assert_not_new_since_the_holiday_brief(change(w, "UST_10Y", FRI, previous=HOLIDAY_BRIEF))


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
    again = change(w, "UST_10Y", FRI, previous=HOLIDAY_BRIEF)
    assert again.last.interval == "1d"
    assert_not_new_since_the_holiday_brief(again)


def test_a_quoted_yields_basis_label_holds_across_the_holiday(tmp_path: Path) -> None:
    # a ^IRX-style quote on Friday: its own close is Wednesday's (no Thanksgiving bar), named as
    # the Yahoo close, with or without a holiday brief
    w = World(tmp_path)
    w.observations(
        [
            daily("UST_3M", TUE, 3.90, unit="pct", **YH),
            daily("UST_3M", WED, 3.94, unit="pct", **YH),
            tick("UST_3M", et(FRI, "06:05"), 3.97, unit="pct"),
        ]
    )
    for previous in (None, HOLIDAY_BRIEF):
        ch = change(w, "UST_3M", FRI, previous=previous)
        assert ch.previous is not None
        assert (ch.previous.as_of, ch.basis, ch.rankable) == (
            et(WED),
            "previous Yahoo close",
            True,
        )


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
    friday = change(w, "UST_10Y", FRI, previous=HOLIDAY_BRIEF)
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


def test_a_future_after_an_archived_holiday_brief_moves_from_its_own_holiday_close(
    tmp_path: Path,
) -> None:
    # the holiday brief ranked Wed close -> Thu 06:00; Friday's measures from the future's own
    # Thursday close, so the holiday move is never ranked a second time inside Friday's
    w = World(tmp_path)
    w.observations(_es(thursday_close=True))
    holiday = change(w, "ES_F", THU)
    assert holiday.previous is not None
    assert (holiday.previous.as_of, holiday.basis, holiday.rankable) == (et(WED), "Wed close", True)
    friday = change(w, "ES_F", FRI, previous=HOLIDAY_BRIEF)
    assert friday.previous is not None
    assert friday.previous.as_of == et(THU)
    assert friday.previous.value == 6100.0
    assert friday.basis == "Thu close"
    assert (friday.rankable, friday.unranked_reason) == (True, None)


def test_a_future_after_an_archived_labor_day_brief_moves_from_mondays_close(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    _labor_day(w)
    archived = PreviousBrief(LABOR_MON, et(LABOR_MON, "06:15"))
    es = change(w, "ES_F", LABOR_TUE, previous=archived)
    assert es.previous is not None
    assert (es.previous.as_of, es.basis) == (et(LABOR_MON), "Mon close")
    assert es.change is not None
    assert round(es.change, 2) == 0.16
    ust = change(w, "UST_10Y", LABOR_TUE, previous=archived)
    assert not ust.rankable  # the Labor Day brief already ranked Friday's print


def test_a_future_without_a_holiday_close_still_moves_from_the_last_nyse_close(
    tmp_path: Path,
) -> None:
    w = World(tmp_path)
    w.observations(_es(thursday_close=False))
    friday = change(w, "ES_F", FRI, previous=HOLIDAY_BRIEF)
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


def test_a_weekend_bar_is_never_a_holiday_close(tmp_path: Path) -> None:
    # a source with no weekend filter stores a Sunday bar: only an XNYS holiday on a weekday is
    # a holiday session, so Monday-after-the-weekend is never measured from a "Sun close"
    mon, sun = date(2026, 11, 30), date(2026, 11, 29)
    w = World(tmp_path)
    w.observations(
        [
            daily("ES_F", FRI, 6000.0, unit="index_pts", **YH),
            daily("ES_F", sun, 6050.0, unit="index_pts", **YH),
            tick("ES_F", et(mon, "06:00"), 6060.0, unit="index_pts"),
        ]
    )
    ch = change(w, "ES_F", mon, previous=PreviousBrief(sun, et(sun, "06:15")))
    assert ch.previous is not None
    assert (ch.previous.as_of, ch.basis) == (et(FRI), "previous NYSE close")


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
    for previous in (None, HOLIDAY_BRIEF):
        friday = change(w, "N225", FRI, previous=previous)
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
    for previous in (None, HOLIDAY_BRIEF):
        friday = change(w, "EURUSD", FRI, previous=previous)
        assert friday.previous is not None
        assert (friday.previous.as_of, friday.rankable) == (et(THU, "17:00"), True)


# ---------------------------------------------------------------------------
# the briefs: the holiday's movers are Friday's only when nobody received them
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
    # UST_10Y: SIFMA's Wednesday print moves 9 steps. ES_F: the Thursday quote is 9 steps off
    # Wednesday's close and Thursday's own close stays there; Friday's quote is 1 step off it.
    # WTI: quiet through Thursday, then 10 steps on Friday morning (Friday's own mover).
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


def test_the_brief_after_an_archived_holiday_brief_does_not_repeat_its_movers(
    tmp_path: Path,
) -> None:
    w = _holiday_world(tmp_path)
    holiday = BriefModel.from_store(w.connect(), w.config, THU, et(THU, "06:15"))
    friday = BriefModel.from_store(
        w.connect(), w.config, FRI, et(FRI, "06:15"), previous_brief=HOLIDAY_BRIEF
    )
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


def test_with_no_holiday_brief_the_next_email_carries_the_holiday_movers(tmp_path: Path) -> None:
    # the scheduled case: no Thanksgiving email went out, so Friday's has Wednesday's par-yield
    # move and ES across the holiday, besides its own WTI move
    w = _holiday_world(tmp_path)
    friday = BriefModel.from_store(w.connect(), w.config, FRI, et(FRI, "06:15"))
    assert friday.previous_brief == et(WED, "06:15")
    assert sorted(m.instrument_id for m in friday.movers) == ["ES_F", "UST_10Y", "WTI"]
    es = next(r for r in friday.rows() if r.instrument_id == "ES_F")
    assert es.change is not None
    assert es.change.basis == "previous NYSE close"
