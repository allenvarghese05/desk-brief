"""BriefModel's P-024 sections (card T62): the ranking, the read and Check before using.

SYNTHETIC FIXTURE: every value below is made up. Histories move by a repeating cycle of 1 to 5
steps, so a final move of ``k`` steps scores about ``(k - 3) / 1.44`` sigma: 8 steps is a mover
(at or above ``checks.anomaly.z_warn`` = 3), 5 steps meets a 1-sigma regime rule, 3 steps is
nothing.
"""
# ruff: noqa: RUF001  (the sigma sign is intentional output)

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from brief_synth import FRI, MON, MON_0700, THU, World, daily, et, tick
from deskbrief.calendars import is_business_day
from deskbrief.query import ChangeRow, ValueRow
from deskbrief.report.model import (
    NO_DAILY_BASIS_NOTE,
    BriefModel,
    Row,
    _caveats,
    size_text,
)

CYCLE = (1, 2, 3, 4, 5)
START = date(2026, 9, 1)


def _history(iid: str, base: float, step: float, end: date, **kw: Any) -> list[dict[str, Any]]:
    """Daily rows from START to ``end`` (XNYS days), moving by the 1-5 step cycle, alternating
    sign. ``step`` is a return for prices, a yield change in percentage points for ``pct``."""
    rows, v, d, n = [], base, START, 0
    pct = kw.get("unit") == "pct"
    while d <= end:
        if is_business_day("XNYS", d):
            rows.append(daily(iid, d, round(v, 6), **kw))
            sign = 1 if n % 2 == 0 else -1
            v = v + sign * CYCLE[n % 5] * step if pct else v * (1 + sign * CYCLE[n % 5] * step)
            n += 1
        d += timedelta(days=1)
    return rows


YH = {"source": "yahoo", "dataset": "history", "tier": 2}
CBOE = {"source": "cboe", "dataset": "vix_history"}
TSY = {"source": "treasury", "dataset": "par_curve", "field": "yield", "unit": "pct"}
FRED = {"source": "fred", "dataset": "series", "field": "close", "unit": "pct"}


def price(
    iid: str,
    k: float,
    *,
    base: float = 100.0,
    step: float = 0.002,
    at: str = "06:58",
    unit: str = "USD",
    hist: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """A price history to Friday and a Monday quote ``k`` steps from Friday's close."""
    rows = _history(iid, base, step, FRI, unit=unit, **(hist or YH))
    fri = rows[-1]["value"]
    return [*rows, tick(iid, et(MON, at), fri * (1 + k * step), unit=unit)]


def official(iid: str, k: float, *, base: float = 4.0, step: float = 0.01,
             kw: dict[str, Any] = TSY) -> list[dict[str, Any]]:  # fmt: skip
    """An official daily series to Thursday and Friday's value ``k`` steps from Thursday's."""
    rows = _history(iid, base, step, THU, **kw)
    return [*rows, daily(iid, FRI, round(rows[-1]["value"] + k * step, 6), **kw)]


def build(w: World) -> BriefModel:
    return BriefModel.from_store(w.connect(), w.config, MON, MON_0700)


def world(tmp_path: Path, *series: list[dict[str, Any]]) -> World:
    w = World(tmp_path)
    w.observations([r for s in series for r in s])
    return w


def row(m: BriefModel, iid: str) -> Row:
    return next(r for r in m.rows() if r.instrument_id == iid)


# ---------------------------------------------------------------------------
# the ranking
# ---------------------------------------------------------------------------


def test_movers_are_rankable_changes_at_or_above_z_warn_in_sigma_order(tmp_path: Path) -> None:
    w = world(
        tmp_path,
        price("ES_F", -8, base=6000.0, unit="index_pts"),
        price("WTI", 10),
        price("BRENT", 4),  # about 0.7 sigma: scored, not a mover
        official("UST_2Y", -9),
    )
    m = build(w)
    assert [x.instrument_id for x in m.movers] == ["WTI", "UST_2Y", "ES_F"]
    sigmas = [x.sigma for x in m.movers]
    assert sigmas == sorted(sigmas, reverse=True)
    assert all(x.sigma >= w.config.checks.anomaly.z_warn for x in m.movers)
    assert row(m, "BRENT").sigma is not None
    assert row(m, "BRENT").sigma < w.config.checks.anomaly.z_warn  # type: ignore[operator]
    es = next(x for x in m.movers if x.instrument_id == "ES_F")
    assert es.short == "S&P fut"
    assert es.direction == "down"
    assert es.source == "Yahoo"
    assert es.tier == 2
    assert es.basis.startswith("previous NYSE close (13 Nov)")
    assert es.window == "since previous NYSE close (13 Nov)"
    # P-026: sigma is size against usual, with the move it scores
    assert es.text == (
        f"S&P fut −1.6% since previous NYSE close (13 Nov) is {es.sigma:.1f}σ larger than usual "
        "(prior 30 daily moves)"
    )
    assert es.label == f"{es.sigma:.1f}σ larger than usual for the move {es.window}"
    # the email's notable list is the same ranking, in the same order
    assert [n.instrument_id for n in m.notable if n.kind == "move"] == ["WTI", "UST_2Y", "ES_F"]


def test_an_unrankable_change_is_never_a_mover_however_large(tmp_path: Path) -> None:
    tsy = official("UST_10Y", 0)
    w = world(tmp_path, tsy, [tick("UST_10Y", et(MON, "06:58"), 9.0, unit="pct")])
    m = build(w)
    r = row(m, "UST_10Y")
    assert r.change is not None
    assert r.change.status == "ok"
    assert not r.change.rankable  # a Yahoo quote against Treasury's official yield
    assert r.sigma is None
    assert m.movers == ()


def test_a_quoted_yield_is_scored_against_its_own_closes(tmp_path: Path) -> None:
    own = {"source": "yahoo", "dataset": "history", "field": "close", "tier": 2, "unit": "pct"}
    hist = _history("UST_3M", 4.0, 0.01, FRI, **own)
    w = world(
        tmp_path,
        hist,
        official("UST_3M", 0, step=0.5),  # the official par yield moves far more: never used
        [tick("UST_3M", et(MON, "06:58"), hist[-1]["value"] - 0.08, unit="pct")],
    )
    r = row(build(w), "UST_3M")
    assert r.change is not None
    assert r.change.rankable
    assert r.change.basis == "previous Yahoo close"
    assert r.sigma == pytest.approx((8 - 3) / 1.438, abs=0.05)
    assert r.sigma_note is None


def test_a_quoted_yield_without_its_own_history_is_left_unscored_and_says_why(
    tmp_path: Path,
) -> None:
    own = {"source": "yahoo", "dataset": "history", "field": "close", "tier": 2, "unit": "pct"}
    w = world(
        tmp_path,
        official("UST_3M", 0),
        [
            daily("UST_3M", FRI, 4.0, **own),
            tick("UST_3M", et(MON, "06:58"), 3.5, unit="pct"),
        ],
    )
    m = build(w)
    r = row(m, "UST_3M")
    assert r.change is not None
    assert r.change.rankable
    assert r.sigma is None
    assert r.sigma_note is not None
    assert "another series would measure another basis" in r.sigma_note
    assert m.movers == ()


def test_hosted_movers_never_hold_a_tier_one_value(tmp_path: Path) -> None:
    alp = {"source": "alpaca", "dataset": "iex_latest", "tier": 1}
    hist = _history("AAPL", 200.0, 0.002, FRI, unit="USD", **YH)
    w = world(tmp_path, hist, [tick("AAPL", et(MON, "06:58"), hist[-1]["value"] * 1.02, **alp)])
    local = BriefModel.from_store(w.connect(), w.config, MON, MON_0700)
    hosted = BriefModel.from_store(w.connect(), w.config, MON, MON_0700, exclude_tiers=(1,))
    assert [x.instrument_id for x in local.movers] == ["AAPL"]
    assert all(x.tier != 1 for x in hosted.movers)
    assert all(r.tier != 1 for r in hosted.rows() if r.available)


# ---------------------------------------------------------------------------
# the read
# ---------------------------------------------------------------------------


def _read(tmp_path: Path, es: float, vix: float, hy: float = 3, two: float = 3) -> BriefModel:
    w = world(
        tmp_path,
        price("ES_F", es, base=6000.0, unit="index_pts"),
        price("VIX", vix, base=16.0, unit="index_pts", hist=CBOE),
        official("HY_OAS", hy, kw=FRED),
        official("UST_2Y", two),
    )
    return build(w)


def test_read_risk_off_lists_the_rules_met(tmp_path: Path) -> None:
    m = _read(tmp_path, es=-8, vix=5)
    assert m.read is not None
    assert m.read.label == "Risk-off"
    assert m.read.kind == "regime"
    assert m.read.tone == "down"
    assert m.read.regime == "Risk-off"
    assert [r.label for r in m.read.met] == ["Equity futures down", "VIX up"]
    assert m.read.text == "Risk-off. Equity futures down and VIX up."
    assert m.read.n_ranked == len(m.movers) >= 1
    assert len(m.read.rules) == 8  # every configured rule, met or not


def test_read_risk_on(tmp_path: Path) -> None:
    m = _read(tmp_path, es=8, vix=-5)
    assert m.read is not None
    assert (m.read.label, m.read.tone) == ("Risk-on", "up")


def test_read_mixed_when_the_rules_split(tmp_path: Path) -> None:
    m = _read(tmp_path, es=-8, vix=-5)  # equity futures down (risk-off), VIX down (risk-on)
    assert m.read is not None
    assert (m.read.label, m.read.kind, m.read.tone) == ("Mixed", "mixed", "flat")
    assert m.read.regime is None
    assert m.read.text == "Mixed. The rules split between Risk-off and Risk-on."
    assert [(r.regime, r.label) for r in m.read.met] == [
        ("Risk-off", "Equity futures down"), ("Risk-on", "VIX down"),
    ]  # fmt: skip


def test_read_quiet_when_nothing_is_ranked(tmp_path: Path) -> None:
    m = _read(tmp_path, es=-5, vix=5)  # rules met at 1 sigma, but nothing moved more than usual
    assert m.movers == ()
    assert m.read is not None
    assert (m.read.label, m.read.kind) == ("Quiet", "quiet")
    assert m.read.text == "Quiet. Nothing moved more than usual."


def test_read_no_clear_read_when_too_few_rules_are_met(tmp_path: Path) -> None:
    m = _read(tmp_path, es=-8, vix=3)
    assert m.read is not None
    assert (m.read.label, m.read.kind) == ("No clear read", "unclear")
    assert m.read.regime == "Risk-off"
    assert m.read.text == (
        "No clear read. 1 market moved more than usual; 1 of the 2 Risk-off rules needed are met."
    )


def test_read_of_an_empty_store_is_quiet(tmp_path: Path) -> None:
    m = build(World(tmp_path))
    assert m.read is not None
    assert m.read.label == "Quiet"
    assert m.caveats == ()


# ---------------------------------------------------------------------------
# Check before using
# ---------------------------------------------------------------------------


def test_crosscheck_on_a_ranked_market_is_a_caveat_and_marks_the_mover(tmp_path: Path) -> None:
    w = world(tmp_path, price("ES_F", -8, base=6000.0, unit="index_pts"))
    w.xchecks(MON, [("sp500_spy_es", "warn", 7.0)])
    m = build(w)
    c = next(c for c in m.caveats if c.kind == "crosscheck")
    assert c.title == "S&P fut"
    assert c.instrument_ids == ("ES_F",)
    assert "Cross-check sp500_spy_es" in c.text
    assert "WARN" in c.text
    assert m.movers[0].check


def test_crosscheck_on_an_unranked_market_is_not_a_caveat(tmp_path: Path) -> None:
    w = world(tmp_path, price("ES_F", -3, base=6000.0, unit="index_pts"))
    w.xchecks(MON, [("sp500_spy_es", "fail", 30.0)])
    assert [c for c in build(w).caveats if c.kind == "crosscheck"] == []


def _value(iid: str, source: str = "yahoo") -> ValueRow:
    return ValueRow(
        iid, iid, "rates", "yield", False, None, 4.0, "pct", "yield", "tick", source, "quote",
        "SYN", 2, MON_0700, False, False, "F1", "R1", MON_0700, "synthetic-1",
    )  # fmt: skip


def test_basis_note_on_a_ranked_move_is_a_caveat(tmp_path: Path) -> None:
    m = build(world(tmp_path, price("ES_F", -8, base=6000.0, unit="index_pts")))
    rows = {r.instrument_id: r for r in m.rows()}
    es = rows["ES_F"]
    assert es.change is not None
    noted: ChangeRow = replace(es.change, note="baseline from stooq daily, not yahoo quote")
    rows["ES_F"] = replace(es, change=noted)
    from deskbrief.query import HealthSummary

    empty = HealthSummary(MON, None, None, 0, 0, 0, 0, 0, 0, 0, (), ())
    caveats = _caveats(World(tmp_path / "c").config, rows, m.movers, empty, {})
    basis = [c for c in caveats if c.kind == "basis"]
    assert [(c.title, c.text) for c in basis] == [
        ("S&P fut", "Baseline from stooq daily, not yahoo quote.")
    ]


def test_related_pair_moving_apart_on_matching_windows_is_a_caveat(tmp_path: Path) -> None:
    w = world(tmp_path, price("BRENT", -15, base=75.0), price("WTI", -2, base=70.0))
    m = build(w)
    c = next(c for c in m.caveats if c.kind == "pair")
    assert c.title == "Brent vs WTI"
    assert c.instrument_ids == ("BRENT", "WTI")
    assert c.text == (
        "2.6% apart (Brent −3.0%, WTI −0.4%, since the Fri 13 Nov close); "
        "they usually move within 1%."
    )
    assert next(x for x in m.movers if x.instrument_id == "BRENT").check


def test_related_pair_within_its_limit_is_not_a_caveat(tmp_path: Path) -> None:
    w = world(tmp_path, price("BRENT", -4, base=75.0), price("WTI", -2, base=70.0))
    assert [c for c in build(w).caveats if c.kind == "pair"] == []


def test_related_pair_on_different_windows_compares_daily_closes(tmp_path: Path) -> None:
    gold = price("GOLD_F", 1, base=2000.0, at="06:55")
    gld = _history("GLD", 185.0, 0.002, THU, unit="USD", **YH)
    thu = gld[-1]["value"]
    gld += [
        daily("GLD", FRI, round(thu * 1.03, 6), unit="USD", **YH),  # +3% Thursday to Friday
        tick("GLD", et(MON, "04:10"), thu * 1.03 * 1.001, unit="USD"),  # pre-market, early
    ]
    m = build(world(tmp_path, gold, gld))
    c = next(c for c in m.caveats if c.kind == "pair")
    assert c.title == "Gold vs GLD"
    assert "daily closes Thu 12 Nov to Fri 13 Nov" in c.text
    assert "GLD +3.0%" in c.text


def _energy_over_thanksgiving(brent_thu: bool) -> list[dict[str, Any]]:
    """Brent and WTI to Wed 25 Nov, then a bar on Thanksgiving (an NYSE holiday the energy
    markets trade in this fixture) and Friday's, then Monday quotes hours apart."""
    wed, thu, fri, mon = (date(2026, 11, d) for d in (25, 26, 27, 30))
    out: list[dict[str, Any]] = []
    for iid, base, k, at, has_thu in (("BRENT", 75.0, 1.03, "06:58", brent_thu),
                                      ("WTI", 70.0, 1.002, "03:00", True)):  # fmt: skip
        rows = _history(iid, base, 0.002, wed, unit="USD", **YH)
        v = rows[-1]["value"]
        if has_thu:
            rows.append(daily(iid, thu, v, unit="USD", **YH))
        rows.append(daily(iid, fri, round(v * k, 6), unit="USD", **YH))
        rows.append(tick(iid, et(mon, at), v * k, unit="USD"))
        out += rows
    return out


def test_related_pair_over_a_bar_on_an_nyse_holiday_is_still_compared(tmp_path: Path) -> None:
    # PR #102 review round 2 N6: both legs store a Thanksgiving bar; Thursday to Friday is one
    # session for both, so the caveat is not dropped for want of the NYSE's Wednesday
    mon = date(2026, 11, 30)
    w = world(tmp_path, _energy_over_thanksgiving(brent_thu=True))
    m = BriefModel.from_store(w.connect(), w.config, mon, et(mon, "07:00"))
    c = next(c for c in m.caveats if c.kind == "pair")
    assert "daily closes Thu 26 Nov to Fri 27 Nov" in c.text


def test_related_pair_skips_a_window_one_leg_traded_inside(tmp_path: Path) -> None:
    # only WTI has the Thanksgiving bar: Wed to Fri is two sessions for WTI, so no caveat
    mon = date(2026, 11, 30)
    w = world(tmp_path, _energy_over_thanksgiving(brent_thu=False))
    m = BriefModel.from_store(w.connect(), w.config, mon, et(mon, "07:00"))
    assert [c for c in m.caveats if c.kind == "pair"] == []


def test_related_pair_with_an_unranked_leg_is_skipped(tmp_path: Path) -> None:
    gold = price("GOLD_F", 12, base=2000.0, at="06:55")
    gld = _history("GLD", 185.0, 0.002, FRI, unit="USD", **YH)
    gld.append(tick("GLD", et(FRI, "15:00"), gld[-1]["value"], unit="USD"))  # stale, Friday
    assert [c for c in build(world(tmp_path, gold, gld)).caveats if c.kind == "pair"] == []


def test_previous_brief_is_the_last_session_at_the_same_clock_time(tmp_path: Path) -> None:
    assert build(World(tmp_path)).previous_brief == et(FRI, "07:00")


def test_model_json_round_trip_keeps_the_p024_sections(tmp_path: Path) -> None:
    w = world(tmp_path, price("BRENT", -15, base=75.0), price("WTI", -2, base=70.0))
    m = build(w)
    back = BriefModel.from_json(m.to_json())
    assert back == m
    assert back.read is not None
    assert back.movers == m.movers


def test_an_older_model_json_without_the_p024_sections_still_loads(tmp_path: Path) -> None:
    import json

    m = build(World(tmp_path))
    data = json.loads(m.to_json())
    for key in ("movers", "read", "caveats", "previous_brief"):
        data.pop(key)
    for sec in data["sections"]:
        for r in sec["rows"]:
            r.pop("sigma")
            r.pop("sigma_note")
    old = BriefModel.from_json(json.dumps(data))
    assert old.movers == ()
    assert old.read is None


def test_a_proxy_never_ranks_beside_its_underlying(tmp_path: Path) -> None:
    alp = {"source": "alpaca", "dataset": "iex_latest", "tier": 1}
    spy = _history("SPY", 600.0, 0.002, FRI, unit="USD", **YH)
    spy_tick = tick("SPY", et(MON, "06:59"), spy[-1]["value"] * (1 - 8 * 0.002), unit="USD", **alp)
    es = price("ES_F", -8, base=6000.0, unit="index_pts")
    both = build(world(tmp_path / "both", es, spy, [spy_tick]))
    assert [x.instrument_id for x in both.movers] == ["ES_F"]  # SPY stands in for ES_F
    assert both.read is not None
    assert both.read.n_ranked == 1
    alone = build(world(tmp_path / "alone", spy, [spy_tick]))
    assert [x.instrument_id for x in alone.movers] == ["SPY"]  # no future: the proxy ranks


def test_an_fx_move_has_no_sigma_from_another_basis(tmp_path: Path) -> None:
    td = {"source": "twelvedata", "dataset": "fx_quote", "unit": "fx_rate"}
    ecb = {"source": "ecb", "dataset": "eurofxref", "field": "rate", "unit": "fx_rate"}
    rows = [
        *_history("EURUSD", 1.08, 0.001, FRI, **ecb),
        tick("EURUSD", et(FRI, "16:58"), 1.0800, **td),
        tick("EURUSD", et(MON, "06:58"), 1.0900, **td),
    ]
    r = row(build(world(tmp_path, rows)), "EURUSD")
    assert r.change is not None
    assert r.change.rankable
    assert r.sigma is None  # the ECB fix's history is another basis than the NY close
    assert r.sigma_note == NO_DAILY_BASIS_NOTE
    # PR #102 review round 2: the email says why too, in the snapshot and the known limits
    m = build(world(tmp_path / "again", rows))
    snap = next(x for g in m.snapshot for x in g.rows if x.instrument_id == "EURUSD")
    assert snap.meta.endswith(NO_DAILY_BASIS_NOTE)
    assert any(
        k.kind == "fx_unranked" and "Euro / US dollar" in k.text and "EURUSD" not in k.text
        for k in m.known_limits
    )


def test_the_pair_fallback_uses_only_the_latest_session(tmp_path: Path) -> None:
    gold = price("GOLD_F", 1, base=2000.0, at="06:55")
    gld = _history("GLD", 185.0, 0.002, date(2026, 11, 11), unit="USD", **YH)  # stalls on Wed
    wed = gld[-1]["value"]
    gld += [
        daily("GLD", FRI, round(wed * 1.05, 6), unit="USD", **YH),  # Friday, no Thursday close
        tick("GLD", et(MON, "04:10"), wed * 1.05, unit="USD"),
    ]
    caveats = build(world(tmp_path, gold, gld)).caveats
    # the latest date both have is Friday, but the window before it is Wed to Fri for GLD:
    # only a window ending on both baselines' own session is used, and Thu is missing
    assert all("Wed" not in c.text for c in caveats if c.kind == "pair")


# ---------------------------------------------------------------------------
# T68 (P-026): one sigma per move, labelled as size, naming its window
# ---------------------------------------------------------------------------


def test_sigma_is_worded_as_size_never_as_a_direction() -> None:
    """The label test (P-026): the exact wording is pinned. A sigma below zero is a move smaller
    than usual, never a fall: no sign and no direction word, whatever the value."""
    assert size_text(3.62) == "3.6σ larger than usual"
    assert size_text(0.96) == "1.0σ larger than usual"
    assert size_text(-0.41) == "0.4σ smaller than usual"
    assert size_text(-1.4) == "1.4σ smaller than usual"
    assert size_text(0.04) == size_text(-0.04) == "usual size"  # never a signed zero
    for z in (-3.0, -0.41, -0.04, 0.0, 0.04, 0.96, 3.62):
        text = size_text(z)
        assert not re.search(r"[−+-]", text), text
        assert not re.search(r"\b(up|down|fell|rose|higher|lower|gain|loss)\b", text), text
