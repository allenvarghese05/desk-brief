"""A futures change across a contract roll is unranked (card T74, rulings P-027 and P-029).

Yahoo's contract code (and its live quote) switch before its continuous daily close does: in the
T74 probe, one future's closes followed two sessions later across a holiday, another's one session
later. So each recorded switch gets a window of ET dates, from the first date a value could carry
the new contract (read from the last old-code row) to ``ROLL_LAG_SESSIONS`` XNYS sessions after
the switch row's first bar session, and a change overlapping a window is "contract roll".

Thanksgiving is Thu 26 Nov 2026. SYNTHETIC FIXTURE: every value and every contract code
(``EXZ99``, ``EXG99``, ...) is invented; the dates are real so the XNYS calendar applies.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

from brief_synth import World, daily, et, tick
from deskbrief.query import (
    ROLL_LAG_SESSIONS,
    ROLL_REASON,
    ChangeRow,
    _contract_roll,
    contract_rows,
    first_bar_session,
    overnight_changes,
    roll_window_start,
    roll_windows,
)
from deskbrief.timeutil import et_date

MON, TUE, WED, THU, FRI = (date(2026, 11, d) for d in (23, 24, 25, 26, 27))
SAT, SUN = date(2026, 11, 28), date(2026, 11, 29)
MON30, TUE1, WED2, THU3 = (
    date(2026, 11, 30),
    date(2026, 12, 1),
    date(2026, 12, 2),
    date(2026, 12, 3),
)
SESSIONS = (date(2026, 11, 19), date(2026, 11, 20), MON, TUE, WED, FRI, MON30, TUE1, WED2, THU3)
YH = {"source": "yahoo", "dataset": "history", "tier": 2}


def code(iid: str, at: datetime, contract: str | None, symbol: str = "EX=F") -> dict[str, Any]:
    n = code.counter = getattr(code, "counter", 0) + 1  # type: ignore[attr-defined]
    return {
        "instrument_id": iid,
        "source": "yahoo",
        "dataset": "futures_contract",
        "symbol": symbol,
        "contract": contract,
        "fetch_id": f"FC{n}",
        "run_id": f"RUNFC{n}",
        "ingested_at": at,
    }


def world(tmp_path: Path, iid: str, codes: list[dict[str, Any]], unit: str = "USD") -> World:
    """A future with a daily close on every session and a 06:10 quote each session morning."""
    w = World(tmp_path)
    rows: list[dict[str, Any]] = []
    for i, d in enumerate(SESSIONS):
        rows.append(daily(iid, d, 100.0 + i, unit=unit, **YH))
        rows.append(tick(iid, et(d, "06:10"), 100.5 + i, unit=unit))
    w.observations(rows)
    if codes:
        w._append("futures_contracts", codes, lambda r: et_date(r["ingested_at"]))
    return w


def runs(iid: str, schedule: dict[date, str | None], eod: bool = True) -> list[dict[str, Any]]:
    """A morning (06:05 ET) and an eod (17:35 ET) code row per session, from ``schedule``:
    each date's code holds from that date's morning run on."""
    out: list[dict[str, Any]] = []
    current: str | None = None
    for d in SESSIONS:
        current = schedule.get(d, current)
        out.append(code(iid, et(d, "06:05"), current))
        if eod:
            out.append(code(iid, et(d, "17:35"), current))
    return out


def change(w: World, iid: str, d: date, hhmm: str = "06:15") -> ChangeRow:
    out = overnight_changes(w.connect(), d, et(d, hhmm))
    return next(c for c in out if c.last.instrument_id == iid)


def assert_roll(ch: ChangeRow) -> None:
    assert ch.status == "ok"
    assert ch.unranked_reason == ROLL_REASON
    assert ch.rankable is False


def assert_not_roll(ch: ChangeRow) -> None:
    assert ch.status == "ok"
    assert ch.unranked_reason != ROLL_REASON


def shifted(ch: ChangeRow, p0: date, p1: datetime, status: str = "ok") -> ChangeRow:
    """``ch`` with its baseline a close dated ``p0`` and its last value a quote fetched at
    ``p1`` (for windows the brief's own schedule would not reach: gaps, holidays, weekends)."""
    assert ch.previous is not None
    return replace(
        ch,
        status=status,
        previous=replace(ch.previous, as_of=et(p0), interval="1d"),
        last=replace(ch.last, as_of=p1, ingested_at=p1, interval="tick"),
    )


def rows_of(*pairs: tuple[str, datetime]) -> list[tuple[str, datetime]]:
    return list(pairs)


# ---------------------------------------------------------------------------
# the window
# ---------------------------------------------------------------------------


def test_lag_and_reason_are_the_ruling() -> None:
    assert (ROLL_LAG_SESSIONS, ROLL_REASON) == (2, "contract roll")


def test_first_bar_session() -> None:
    assert first_bar_session(et(WED, "06:05")) == WED
    assert first_bar_session(et(WED, "15:59")) == WED
    assert first_bar_session(et(TUE, "16:00")) == WED  # at the close: next session
    assert first_bar_session(et(TUE, "17:35")) == WED
    assert first_bar_session(et(FRI, "14:00")) == MON30  # the 13:00 half-day close
    # a row dated on a day that is not an XNYS session starts from the next session
    assert first_bar_session(et(THU, "06:05")) == FRI  # Thanksgiving
    assert first_bar_session(et(SAT, "06:05")) == MON30


def test_window_start_is_the_rows_own_date_before_1600_else_the_next_calendar_day() -> None:
    assert roll_window_start(et(WED, "06:05")) == WED
    assert roll_window_start(et(WED, "15:59")) == WED
    assert roll_window_start(et(WED, "16:00")) == THU
    assert roll_window_start(et(WED, "17:35")) == THU  # the holiday the eod run still quotes
    assert roll_window_start(et(FRI, "14:00")) == FRI  # after a 13:00 half-day close, before 16:00
    assert roll_window_start(et(FRI, "17:35")) == SAT
    assert roll_window_start(et(THU, "17:35")) == FRI  # a holiday eod row: next calendar day
    # a manual run on a non-session day, before 16:00 ET: that day itself
    assert roll_window_start(et(THU, "10:00")) == THU
    assert roll_window_start(et(SAT, "10:00")) == SAT


def test_windows_come_from_switches_only() -> None:
    rows = rows_of(
        ("EXZ99", et(TUE, "06:05")),
        ("EXZ99", et(TUE, "17:35")),
        ("EXG99", et(WED, "06:05")),  # switch: old row after Tuesday's close
        ("EXG99", et(WED, "17:35")),
    )
    assert roll_windows(rows) == [(WED, MON30)]
    assert roll_windows(rows[:2]) == []
    # the first row read has no previous row: never a switch, whatever its code
    assert roll_windows(rows[2:3]) == []
    assert roll_windows(rows[2:]) == []


# ---------------------------------------------------------------------------
# the two rolls the probe saw, in invented codes, through overnight_changes
# ---------------------------------------------------------------------------


def test_gold_like_roll_closes_follow_two_sessions_later_across_a_holiday(tmp_path: Path) -> None:
    """Code and quote switch before Wednesday's open; daily closes switch on Mon 30 Nov."""
    w = world(tmp_path, "GOLD_F", runs("GOLD_F", {SESSIONS[0]: "EXZ99", WED: "EXG99"}))
    assert_not_roll(change(w, "GOLD_F", TUE))  # Mon close to Tue quote, before the window
    assert_roll(change(w, "GOLD_F", WED))  # Tue close (old) to Wed quote (new)
    assert_roll(change(w, "GOLD_F", FRI))  # Wed close (still old) to Fri quote
    assert_roll(change(w, "GOLD_F", MON30))  # Fri close (still old) to Mon quote
    tue = change(w, "GOLD_F", TUE1)  # Mon close (new) to Tue quote: after the window
    assert_not_roll(tue)
    assert tue.rankable


def test_brent_like_roll_closes_follow_one_session_later(tmp_path: Path) -> None:
    """Code and quote switch before Monday's open on the old contract's last day."""
    w = world(tmp_path, "BRENT", runs("BRENT", {SESSIONS[0]: "EXF99", MON30: "EXH99"}))
    assert_not_roll(change(w, "BRENT", FRI))
    assert_roll(change(w, "BRENT", MON30))  # Fri close (old) to Mon quote (new)
    assert_roll(change(w, "BRENT", TUE1))  # Mon close (old, last day) to Tue quote (new)
    assert_roll(change(w, "BRENT", WED2))  # the window's last session: the stated cost
    assert change(w, "BRENT", THU3).rankable  # entirely after the window: unchanged


def test_an_eod_switch_marks_that_evenings_quote_against_the_previous_close(
    tmp_path: Path,
) -> None:
    """Morning row of TUE on the old code, eod row of TUE on the new: the 17:30 quote dated TUE
    (not replaced by Tuesday's close: it was taken after 16:00 ET) against Monday's close."""
    codes = [
        code("ES_F", et(MON, "06:05"), "EXZ99"),
        code("ES_F", et(MON, "17:35"), "EXZ99"),
        code("ES_F", et(TUE, "06:05"), "EXZ99"),
        code("ES_F", et(TUE, "17:35"), "EXH99"),
    ]
    w = world(tmp_path, "ES_F", codes)
    w.observations([tick("ES_F", et(TUE, "17:30"), 107.0, unit="USD")])
    ch = change(w, "ES_F", TUE, "18:00")
    assert ch.previous is not None
    assert (ch.last.interval, et_date(ch.previous.as_of)) == ("tick", MON)
    assert_roll(ch)
    # the same evening with no switch is not marked
    same = world(tmp_path / "same", "ES_F", [{**c, "contract": "EXZ99"} for c in codes])
    same.observations([tick("ES_F", et(TUE, "17:30"), 107.0, unit="USD")])
    assert_not_roll(change(same, "ES_F", TUE, "18:00"))


def test_holiday_eod_quote_after_a_switch_is_marked(tmp_path: Path) -> None:
    """eod rows on session H-1 (old code) and on XNYS holiday H (new code, CME trading): the
    holiday quote dated H against the close of H-1 is marked."""
    codes = [
        code("ES_F", et(TUE, "17:35"), "EXZ99"),
        code("ES_F", et(WED, "06:05"), "EXZ99"),
        code("ES_F", et(WED, "17:35"), "EXZ99"),  # H-1, after its close: start is H
        code("ES_F", et(THU, "17:35"), "EXH99"),  # H: first bar session Fri, end Tue 1
    ]
    w = world(tmp_path, "ES_F", codes)
    w.observations([tick("ES_F", et(THU, "17:30"), 108.0, unit="USD")])
    ch = change(w, "ES_F", THU, "18:00")
    assert ch.previous is not None
    assert et_date(ch.previous.as_of) == WED
    assert et_date(ch.last.ingested_at) == THU
    assert_roll(ch)


def test_a_manual_holiday_run_then_a_new_code_eod_row_starts_that_day(tmp_path: Path) -> None:
    """A manual run on XNYS holiday H at 10:00 (old code), then the eod row of H (new code): the
    window starts on H itself, so the holiday quote against the close of H-1 is marked (from
    the next calendar day it would start on H+1 and miss it)."""
    codes = [
        code("ES_F", et(WED, "06:05"), "EXZ99"),
        code("ES_F", et(WED, "17:35"), "EXZ99"),
        code("ES_F", et(THU, "10:00"), "EXZ99"),  # manual run on Thanksgiving morning
        code("ES_F", et(THU, "17:35"), "EXH99"),
    ]
    w = world(tmp_path, "ES_F", codes)
    w.observations([tick("ES_F", et(THU, "17:30"), 108.0, unit="USD")])
    assert roll_windows([(c["contract"], c["ingested_at"]) for c in codes]) == [(THU, TUE1)]
    assert_roll(change(w, "ES_F", THU, "18:00"))


# ---------------------------------------------------------------------------
# windows the schedule rarely reaches: gaps, CME holiday bars, weekend values, statuses
# ---------------------------------------------------------------------------


def _gold(tmp_path: Path) -> ChangeRow:
    w = world(tmp_path, "GOLD_F", runs("GOLD_F", {SESSIONS[0]: "EXZ99"}))
    return change(w, "GOLD_F", WED)


def test_a_gap_in_runs_marks_a_change_anywhere_in_the_gap(tmp_path: Path) -> None:
    """The last old-code row is Monday morning, the next row (new) Friday morning (an outage or
    a catch-up): the window runs Mon 23 to Tue 1, so a Tue-to-Wed change is marked."""
    rows = rows_of(("EXZ99", et(MON, "06:05")), ("EXG99", et(FRI, "06:05")))
    assert roll_windows(rows) == [(MON, TUE1)]
    ch = _gold(tmp_path)
    assert _contract_roll(shifted(ch, TUE, et(WED, "06:10")), rows).unranked_reason == ROLL_REASON
    assert _contract_roll(shifted(ch, TUE1, et(WED2, "06:10")), rows).unranked_reason is None


def test_a_change_ending_on_a_holiday_bar_or_weekend_value_in_the_window_is_marked(
    tmp_path: Path,
) -> None:
    rows = rows_of(("EXZ99", et(TUE, "17:35")), ("EXG99", et(WED, "06:05")))  # [WED, MON30]
    ch = _gold(tmp_path)
    assert ch.previous is not None
    holiday_bar = replace(
        ch,
        previous=replace(ch.previous, as_of=et(WED)),
        last=replace(ch.last, as_of=et(THU), interval="1d", field="close", dataset="history"),
    )
    assert _contract_roll(holiday_bar, rows).unranked_reason == ROLL_REASON  # CME Thanksgiving
    weekend = shifted(ch, FRI, et(SAT, "10:00"))
    assert _contract_roll(weekend, rows).unranked_reason == ROLL_REASON
    after = shifted(ch, MON30, et(TUE1, "06:10"))  # p0 == end: not inside
    assert _contract_roll(after, rows).unranked_reason is None


def test_a_change_with_another_status_is_never_marked(tmp_path: Path) -> None:
    rows = rows_of(("EXZ99", et(TUE, "17:35")), ("EXG99", et(WED, "06:05")))
    ch = _gold(tmp_path)
    for status in ("no_move_yet", "no_baseline"):
        out = _contract_roll(shifted(ch, TUE, et(WED, "06:10"), status), rows)
        assert out.unranked_reason is None
    no_base = replace(ch, previous=None, status="no_baseline", change=None)
    assert _contract_roll(no_base, rows) == no_base


def test_quotes_take_their_fetch_date(tmp_path: Path) -> None:
    """A tick whose ``as_of`` is the evening before (market time) is judged on the ET date it
    was fetched: ``et_date(ingested_at)``."""
    rows = rows_of(("EXZ99", et(TUE, "17:35")), ("EXG99", et(WED, "06:05")))  # [WED, MON30]
    ch = _gold(tmp_path)
    assert ch.previous is not None
    stale = replace(
        ch,
        previous=replace(ch.previous, as_of=et(MON)),
        last=replace(ch.last, as_of=et(TUE, "20:30"), ingested_at=et(WED, "06:10")),
    )
    assert _contract_roll(stale, rows).unranked_reason == ROLL_REASON


def test_only_yahoo_changes_are_marked(tmp_path: Path) -> None:
    """The codes describe Yahoo's continuous series: a FRED spot value on the same instrument,
    at either end, is never a contract roll."""
    rows = rows_of(("EXZ99", et(TUE, "17:35")), ("EXG99", et(WED, "06:05")))
    ch = shifted(_gold(tmp_path), TUE, et(WED, "06:10"))
    assert ch.previous is not None
    assert _contract_roll(ch, rows).unranked_reason == ROLL_REASON
    fred_last = replace(ch, last=replace(ch.last, source="fred", dataset="series"))
    fred_prev = replace(ch, previous=replace(ch.previous, source="fred", dataset="series"))
    assert _contract_roll(fred_last, rows).unranked_reason is None
    assert _contract_roll(fred_prev, rows).unranked_reason is None


def test_a_change_a_builder_already_left_unranked_keeps_its_reason(tmp_path: Path) -> None:
    rows = rows_of(("EXZ99", et(TUE, "17:35")), ("EXG99", et(WED, "06:05")))
    held = replace(_gold(tmp_path), unranked_reason="spans more than one session")
    assert _contract_roll(held, rows).unranked_reason == "spans more than one session"


# ---------------------------------------------------------------------------
# left as today
# ---------------------------------------------------------------------------


def test_the_same_code_throughout_is_unchanged(tmp_path: Path) -> None:
    w = world(tmp_path, "WTI", runs("WTI", {SESSIONS[0]: "EXF99"}))
    for d in (TUE, WED, FRI, MON30, TUE1):
        ch = change(w, "WTI", d)
        assert_not_roll(ch)
        assert ch.rankable


def test_no_known_code_leaves_the_change_unchanged(tmp_path: Path) -> None:
    # no code at all (bars from before T74's first run)
    assert change(world(tmp_path / "none", "WTI", []), "WTI", WED).rankable
    # only null codes
    w = world(tmp_path / "null", "WTI", runs("WTI", {SESSIONS[0]: None}))
    assert change(w, "WTI", WED).rankable
    # a null between two equal codes is not a switch
    codes = [
        code("WTI", et(TUE, "06:05"), "EXF99"),
        code("WTI", et(TUE, "17:35"), None),
        code("WTI", et(WED, "06:05"), "EXF99"),
    ]
    assert change(world(tmp_path / "gap", "WTI", codes), "WTI", WED).rankable
    # the first code ever recorded is not a switch
    first = [code("WTI", et(WED, "06:05"), "EXF99")]
    assert change(world(tmp_path / "first", "WTI", first), "WTI", WED).rankable


def test_a_null_between_two_codes_is_skipped_not_a_reset(tmp_path: Path) -> None:
    codes = [
        code("WTI", et(TUE, "06:05"), "EXF99"),
        code("WTI", et(TUE, "17:35"), None),
        code("WTI", et(WED, "06:05"), "EXG99"),
    ]
    assert_roll(change(world(tmp_path, "WTI", codes), "WTI", WED))


def test_a_code_recorded_after_report_time_is_ignored(tmp_path: Path) -> None:
    codes = [
        code("BRENT", et(TUE, "06:05"), "EXF99"),
        code("BRENT", et(WED, "06:30"), "EXH99"),  # after the 06:15 brief
    ]
    w = world(tmp_path, "BRENT", codes)
    assert change(w, "BRENT", WED, "06:15").rankable
    assert_roll(change(w, "BRENT", WED, "07:00"))  # a later read sees it


def test_a_non_future_is_unchanged(tmp_path: Path) -> None:
    codes = [code("SPY", et(TUE, "06:05"), "EXF99"), code("SPY", et(WED, "06:05"), "EXH99")]
    ch = change(world(tmp_path, "SPY", codes), "SPY", WED)
    assert ch.last.kind != "future"
    assert ch.unranked_reason != ROLL_REASON


def test_other_futures_are_not_marked_by_one_futures_roll(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.observations(
        [
            *(daily(i, TUE, 100.0, unit="USD", **YH) for i in ("BRENT", "WTI")),
            *(tick(i, et(WED, "06:10"), 101.0, unit="USD") for i in ("BRENT", "WTI")),
        ]
    )
    w._append(
        "futures_contracts",
        [
            code("BRENT", et(TUE, "06:05"), "EXF99"),
            code("BRENT", et(WED, "06:05"), "EXH99"),
            code("WTI", et(TUE, "06:05"), "EXF99"),
            code("WTI", et(WED, "06:05"), "EXF99"),
        ],
        lambda r: et_date(r["ingested_at"]),
    )
    assert_roll(change(w, "BRENT", WED))
    assert change(w, "WTI", WED).rankable


# ---------------------------------------------------------------------------
# the rows read (T73 review: the point-in-time read's ET-date range and the row before it)
# ---------------------------------------------------------------------------


def test_rows_read_are_the_range_plus_the_row_before(tmp_path: Path) -> None:
    """For p0 = Tue 1 Dec the range starts ROLL_LAG_SESSIONS + 1 = 3 XNYS sessions before:
    Wed 25 Nov (Thanksgiving skipped). Rows from then up to ``at`` are read, plus the latest
    earlier one; nulls and rows recorded after ``at`` are not."""
    rows = [
        code("GOLD_F", et(MON, "06:05"), "EXA99"),
        code("GOLD_F", et(TUE, "06:05"), "EXB99"),  # the latest row before the range
        code("GOLD_F", et(TUE, "17:35"), None),  # null: ignored, even as "the row before"
        code("GOLD_F", et(WED, "06:05"), "EXC99"),  # first in range
        code("GOLD_F", et(MON30, "06:05"), "EXD99"),
        code("GOLD_F", et(WED2, "06:05"), "EXE99"),  # after p1 but before at: read
        code("GOLD_F", et(THU3, "06:05"), "EXF99"),  # after at: not read
        code("WTI", et(WED, "06:05"), "EXX99"),  # another future
    ]
    w = world(tmp_path, "GOLD_F", rows)
    got = contract_rows(w.connect(), "GOLD_F", TUE1, et(WED2, "12:00"))
    assert [c for c, _ in got] == ["EXB99", "EXC99", "EXD99", "EXE99"]
    assert [t for _, t in got] == sorted(t for _, t in got)
    assert all(t.tzinfo is not None for _, t in got)


def test_rows_read_order_by_fetch_id_on_a_tie(tmp_path: Path) -> None:
    at = et(WED, "06:05")
    rows = [
        {**code("GOLD_F", at, "EXB99"), "fetch_id": "F2"},
        {**code("GOLD_F", at, "EXA99"), "fetch_id": "F1"},
    ]
    got = contract_rows(world(tmp_path, "GOLD_F", rows).connect(), "GOLD_F", WED, et(WED, "07:00"))
    assert [c for c, _ in got] == ["EXA99", "EXB99"]
