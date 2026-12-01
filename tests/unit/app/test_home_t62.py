"""Home v4 (P-024, card T62): three panes, the strip's sigma tags and check markers, the
watchlist switch, the brief pane, hosted mode and the dashboard labels from the T61 review.

SYNTHETIC FIXTURE: every value is made up (``brief_synth`` builders, Monday 16 Nov 2026 07:00
ET). Histories move by a repeating 1-5 step cycle, so a final move of 8 steps is a mover.
"""
# ruff: noqa: RUF001  (the sigma sign is intentional output)

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from streamlit.testing.v1 import AppTest
from test_home import Run, page

from brief_synth import FRI, MON, MON_0700, THU, WED, World, daily, et, monday_rows, tick
from deskbrief.calendars import is_business_day
from deskbrief.query import series_by_feed, series_key
from deskbrief.report.model import BriefModel, sigma_label, size_text

REPO = Path(__file__).resolve().parents[3]
YH = {"source": "yahoo", "dataset": "history", "tier": 2}
CYCLE = (1, 2, 3, 4, 5)


def _history(iid: str, base: float, step: float, end: date, **kw: Any) -> list[dict[str, Any]]:
    rows, v, d, n = [], base, date(2026, 9, 1), 0
    while d <= end:
        if is_business_day("XNYS", d):
            rows.append(daily(iid, d, round(v, 6), **kw))
            sign = 1 if n % 2 == 0 else -1
            v = v * (1 + sign * CYCLE[n % 5] * step)
            n += 1
        d += timedelta(days=1)
    return rows


def price(iid: str, k: float, base: float, *, unit: str = "USD", **tick_kw: Any) -> list[Any]:
    rows = _history(iid, base, 0.002, FRI, unit=unit, **YH)
    fri = rows[-1]["value"]
    return [*rows, tick(iid, et(MON, "06:58"), fri * (1 + k * 0.002), unit=unit, **tick_kw)]


def desk_rows() -> list[dict[str, Any]]:
    """The standard Monday rows, ES_F as a mover (8 steps down), Brent and WTI apart."""
    base = [r for r in monday_rows() if r["instrument_id"] not in ("ES_F", "WTI")]
    return [
        *base,
        *price("ES_F", -8, 6000.0, unit="index_pts"),
        *price("BRENT", -15, 75.0),
        *price("WTI", -2, 70.0),
    ]


def strip_item(text: str, iid: str) -> str:
    m = re.search(rf'<a class="db-sx[^"]*" data-db-id="{iid}">.*?</a>', text, flags=re.S)
    assert m is not None, iid
    return m.group(0)


def wl_row(text: str, iid: str) -> str:
    rows = re.findall(r'<a class="db-wl-row db-row.*?</a>', text, flags=re.S)
    return next(r for r in rows if f'data-db-id="{iid}"' in r)


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------


def test_three_panes_in_source_order_brief_watchlist_market(run_home: Run) -> None:
    at = run_home("hosted", rows=desk_rows())
    assert not at.exception
    text = page(at)
    marks = ['<div class="db-brief">', '<div class="db-label">Watchlist', 'class="db-label db-ch"']
    at_ = [text.find(m) for m in marks]
    assert -1 not in at_
    assert at_ == sorted(at_)  # the phone order: brief, watchlist, market
    src = (REPO / "app" / "views" / "markets.py").read_text(encoding="utf-8")
    assert "brief_col, watch_col, hero_col = st.columns(3" in src


def test_wide_screen_places_watchlist_market_brief_and_breakpoints_reflow() -> None:
    from app.components import panels
    from test_home import _rule

    css = panels.HOME_CSS
    watch = '[data-testid="stColumn"]:has(.st-key-db-watch)'
    hero = '[data-testid="stColumn"]:has(.st-key-db-hero)'
    brief = '[data-testid="stColumn"]:has(.st-key-db-brief)'
    assert "order: 1" in _rule(css, watch)
    assert "order: 2" in _rule(css, hero)
    assert "order: 3" in _rule(css, brief)
    at_1280 = css.index("@media (max-width: 1280px) {\n  [data-testid")
    at_960 = css.index("@media (max-width: 960px) {\n  [data-testid")
    wide, narrow = css[at_1280:at_960], css[at_960 : at_960 + 400]
    assert f"{brief} {{ flex: 1 1 100% !important" in wide  # the brief moves above the panes
    assert "order: 0" in wide
    assert "order: 0" in narrow  # below 960 px everything stacks in the source order


def test_strip_shows_a_sigma_tag_only_on_ranked_markets(run_home: Run) -> None:
    text = page(run_home("hosted", rows=desk_rows()))
    es = strip_item(text, "ES_F")
    assert '<span class="db-sig">' in es  # ES_F moved more than usual
    for other in ("UST_10Y", "EURUSD", "WTI", "VIX"):
        assert "db-sig" not in strip_item(text, other)


def test_watchlist_default_is_unusual_first_with_the_movers_on_top(run_home: Run) -> None:
    at = run_home("hosted", rows=desk_rows())
    assert at.segmented_control(key="db-wl-mode").value == "Unusual first"
    text = page(at)
    movers_at = text.find("Moved more than usual · ")
    rest_at = text.find("Everything else · ")
    es = wl_row(text, "ES_F")
    assert movers_at < text.find(es) < rest_at
    assert '<span class="db-sig">' in es
    assert "<small>Yahoo · delayed · 06:58</small>" in es  # source, tier, time
    assert "since Fri 06:15 brief" in text  # the previous brief's time, not the reader's clock
    # everything else starts folded: no 2Y row until its group opens
    assert 'data-db-id="UST_2Y"' not in text
    at.button(key="fold-rates").click().run()
    assert 'data-db-id="UST_2Y"' in page(at)


def test_by_group_shows_every_group_open(run_home: Run) -> None:
    at = run_home("hosted", rows=desk_rows())
    at.segmented_control(key="db-wl-mode").set_value("By group").run()
    text = page(at)
    assert "Moved more than usual" not in text
    assert 'data-db-id="UST_2Y"' in text
    assert 'class="db-grp-chev">▾</span>Rates<' in text


def test_check_marker_on_the_strip_and_the_mover_row(run_home: Run) -> None:
    text = page(run_home("hosted", rows=desk_rows()))
    brent = wl_row(text, "BRENT")
    assert 'class="db-mark db-mark-warn db-check">check' in brent
    assert "db-check" not in wl_row(text, "ES_F")
    assert "db-check" in strip_item(text, "WTI")  # WTI is a headline item and half the pair


def test_brief_pane_shows_the_read_rules_checks_and_today(run_home: Run) -> None:
    text = page(run_home("hosted", rows=desk_rows()))
    pane = text.split('<div class="db-brief">', 1)[1]
    # the read is recomputed at the 07:00 render, so it is labelled live; none is archived, so
    # no brief time is claimed; "new since" follows the 06:15 schedule, not the reader's clock
    assert (
        '<div class="db-label">Live read<span>Mon 07:00 ET · no brief archived yet · '
        "new since Fri 06:15</span>"
    ) in pane
    assert 'class="db-read"><span class="db-regime' in pane
    assert '<div class="db-label">Why “' in pane
    assert '<div class="db-label">Check before using<span>1</span></div>' in pane
    assert "<b>Brent vs WTI</b>" in pane
    assert '<div class="db-label">Today<span>ET</span></div>' in pane
    assert "No note today: no brief has been written today yet." in pane


def test_quiet_store_reads_quiet_and_lists_nothing_to_check(run_home: Run) -> None:
    pane = page(run_home("hosted")).split('<div class="db-brief">', 1)[1]
    assert '<span class="db-regime">Quiet.</span> Nothing moved more than usual.' in pane
    assert "Nothing to check in today&#x27;s read." in pane or "Nothing to check" in pane


def test_slash_focuses_search() -> None:
    from app.views import markets as _  # noqa: F401  (imports cleanly)

    src = (REPO / "app" / "views" / "markets.py").read_text(encoding="utf-8")
    assert "st.html(SLASH_JS, unsafe_allow_javascript=True)" in src
    js = src.split('SLASH_JS = """', 1)[1].split('"""', 1)[0]
    assert 'e.key !== "/"' in js
    assert ".st-key-q input" in js  # the search field's widget key is "q"
    assert 'tag === "input"' in js  # typing "/" in a field is left alone
    assert 'key="q"' in src


# ---------------------------------------------------------------------------
# hosted mode never shows tier 1 in the strip, the movers or the brief
# ---------------------------------------------------------------------------


def _tier1_mover() -> list[dict[str, Any]]:
    alp = {"source": "alpaca", "dataset": "iex_latest", "tier": 1}
    hist = _history("AAPL", 200.0, 0.002, FRI, unit="USD", **YH)
    return [*desk_rows(), *hist, tick("AAPL", et(MON, "06:58"), hist[-1]["value"] * 1.02, **alp)]


def test_hosted_strip_movers_and_brief_never_show_a_tier1_value(run_home: Run) -> None:
    local = page(run_home("local", rows=_tier1_mover()))
    assert 'data-db-id="AAPL"' in local.split("Everything else", 1)[0]  # a mover when local
    hosted_at = run_home("hosted", rows=_tier1_mover())
    hosted = page(hosted_at)
    movers = hosted.split("Moved more than usual", 1)[1].split("Everything else", 1)[0]
    assert 'data-db-id="AAPL"' not in movers
    assert 'data-tier="1"' not in hosted
    pane = hosted.split('<div class="db-brief">', 1)[1].split('<div class="db-label">Watchlist')[0]
    assert "alpaca" not in pane


def test_overview_drops_a_mover_about_a_withheld_instrument(tmp_path: Path) -> None:
    from app.components import data

    w = World(tmp_path)
    w.observations(_tier1_mover())
    model = BriefModel.from_store(w.connect(), w.config, MON, MON_0700)
    assert any(m.instrument_id == "AAPL" for m in model.movers)
    snap = data.Snapshot(model, {})
    ov = data.overview(snap, "hosted", frozenset({1}))
    assert all(m.instrument_id != "AAPL" for m in ov.movers)


# ---------------------------------------------------------------------------
# labels and notes from the T61 review
# ---------------------------------------------------------------------------


def _row(tmp_path: Path, rows: list[dict[str, Any]], iid: str, d: date = MON) -> Any:
    w = World(tmp_path)
    w.observations(rows)
    m = BriefModel.from_store(w.connect(), w.config, d, et(d, "07:00"))
    return next(r for r in m.rows() if r.instrument_id == iid)


def test_fx_label_says_vs_ny_close(tmp_path: Path) -> None:
    from app.components import panels

    td = {"source": "twelvedata", "dataset": "fx_quote", "unit": "fx_rate"}
    rows = [
        tick("EURUSD", et(FRI, "16:58"), 1.0800, **td),
        tick("EURUSD", et(MON, "06:58"), 1.0854, **td),
    ]
    r = _row(tmp_path, rows, "EURUSD")
    assert panels.move_label(r) == "vs NY close"
    assert panels.basis_text(r) == "vs Fri 13 Nov NY close (16:58 ET quote)"


def test_n225_label_says_vs_tokyo_close(tmp_path: Path) -> None:
    from app.components import panels

    rows = [
        daily("N225", THU, 38000.0, unit="index_pts", **YH),
        daily("N225", FRI, 38400.0, unit="index_pts", **YH),
        tick("N225", et(MON, "01:30"), 38016.0, unit="index_pts"),
    ]
    r = _row(tmp_path, rows, "N225")
    assert panels.move_label(r) == "vs Tokyo close"
    assert panels.basis_text(r) == "vs Fri 13 Nov Tokyo close"


def test_hero_says_why_a_future_has_no_change(tmp_path: Path) -> None:
    from app.components import panels

    rows = [
        daily("BRENT", FRI, 74.0, source="fred", dataset="series"),
        tick("BRENT", et(MON, "06:58"), 73.0),
    ]
    head = panels.chart_header(_row(tmp_path, rows, "BRENT"), MON_0700)
    assert "no change yet" in head
    assert "a future is never compared with another series" in head


def test_hero_shows_sigma_or_why_there_is_none(tmp_path: Path) -> None:
    from app.components import panels

    es = _row(tmp_path / "a", price("ES_F", -8, 6000.0, unit="index_pts"), "ES_F")
    assert es.sigma is not None
    head = panels.chart_header(es, MON_0700)
    # P-026: size against usual on its own line, naming the move it scores; never in the pill
    want = f"{es.sigma:.1f}σ larger than usual for the move since previous NYSE close (13 Nov)"
    assert f'<div class="db-ch-size">{want}</div>' in head
    assert "σ" not in head.split('class="db-pill-basis">', 1)[1].split("</span>", 1)[0]
    own = {"source": "yahoo", "dataset": "history", "field": "close", "tier": 2, "unit": "pct"}
    tsy = {"source": "treasury", "dataset": "par_curve", "field": "yield", "unit": "pct"}
    rows = [
        daily("UST_3M", THU, 4.10, **tsy),
        daily("UST_3M", FRI, 4.0, **own),
        tick("UST_3M", et(MON, "06:58"), 3.5, unit="pct"),
    ]
    three = _row(tmp_path / "b", rows, "UST_3M")
    assert "another series would measure another basis" in panels.chart_header(three, MON_0700)


def test_an_fx_pair_says_why_it_is_not_ranked_on_the_strip_and_watchlist(tmp_path: Path) -> None:
    # PR #102 review round 2: the reason is not only in the hero
    from app.components import data, panels

    from deskbrief.report.model import NO_DAILY_BASIS_NOTE

    td = {"source": "twelvedata", "dataset": "fx_quote", "unit": "fx_rate"}
    w = World(tmp_path)
    w.observations([tick("EURUSD", et(FRI, "16:58"), 1.0800, **td),
                    tick("EURUSD", et(MON, "06:58"), 1.0854, **td)])  # fmt: skip
    model = BriefModel.from_store(w.connect(), w.config, MON, MON_0700)
    r = next(r for r in model.rows() if r.instrument_id == "EURUSD")
    assert r.sigma_note == NO_DAILY_BASIS_NOTE
    row = panels.wl_row(r, MON_0700, "")
    assert row.count(NO_DAILY_BASIS_NOTE) == 2  # the tooltip and the screen-reader text
    ov = data.overview(data.Snapshot(model, {}), "local", frozenset())
    _, items = panels.strip_items(ov)
    assert NO_DAILY_BASIS_NOTE in dict(items)["EURUSD"]
    assert any("Euro / US dollar" in k.text and k.kind == "fx_unranked" for k in ov.known_limits)


def test_a_proxy_kept_out_of_the_ranking_says_why_beside_its_sigma(tmp_path: Path) -> None:
    from app.components import panels

    alp = {"source": "alpaca", "dataset": "iex_latest", "tier": 1}
    rows = [
        *price("ES_F", -8, 6000.0, unit="index_pts"),
        *price("SPY", -8, 580.0, **alp),
    ]
    w = World(tmp_path)
    w.observations(rows)
    model = BriefModel.from_store(w.connect(), w.config, MON, MON_0700)
    assert [m.instrument_id for m in model.movers] == ["ES_F"]
    spy = next(r for r in model.rows() if r.instrument_id == "SPY")
    assert spy.sigma is not None
    assert spy.sigma_note == "not ranked: a proxy; its underlying (S&P fut) has a value"
    assert "not ranked: a proxy; its underlying (S&amp;P fut) has a value" in panels.chart_header(
        spy, MON_0700
    )


@pytest.mark.parametrize("mode", ["hosted", "local"])
def test_no_title_attribute_in_v4_markup(run_home: Run, mode: str) -> None:
    at: AppTest = run_home(mode, rows=desk_rows())
    assert " title=" not in page(at)


# ---------------------------------------------------------------------------
# T68 (P-026): one sigma per move, labelled as size, naming its window
# ---------------------------------------------------------------------------

TSY = {"source": "treasury", "dataset": "par_curve", "field": "yield", "unit": "pct"}
#: a sigma figure as any surface prints it
SIGMA = re.compile(r"(\d+\.\d)σ")
#: what must follow every sigma figure a reader sees: size against usual and its window
SIZE_LABEL = r"(\d+\.\d)σ (larger|smaller) than usual for the move since [^()]+ \(\d+ \w{3}\)"


def official(iid: str, k: float, step: float = 0.01) -> list[dict[str, Any]]:
    """An official daily yield to Thursday, moving by the 1-5 step cycle, and Friday's value
    ``k`` steps from Thursday's (8 steps is a mover, 1 step is smaller than usual)."""
    rows, v, d, n = [], 4.0, date(2026, 9, 1), 0
    while d <= THU:
        if is_business_day("XNYS", d):
            rows.append(daily(iid, d, round(v, 6), **TSY))
            v += (1 if n % 2 == 0 else -1) * CYCLE[n % 5] * step
            n += 1
        d += timedelta(days=1)
    return [*rows, daily(iid, FRI, round(rows[-1]["value"] + k * step, 6), **TSY)]


def _model(tmp_path: Path, *series: list[dict[str, Any]]) -> tuple[World, BriefModel]:
    w = World(tmp_path)
    w.observations([r for s in series for r in s])
    return w, BriefModel.from_store(w.connect(), w.config, MON, MON_0700)


def _row_of(m: BriefModel, iid: str) -> Any:
    return next(r for r in m.rows() if r.instrument_id == iid)


def test_one_sigma_per_move_on_every_surface(tmp_path: Path) -> None:
    """For one market and one window, the hero, the strip and watchlist tag, the email (HTML and
    text) and the templated note print the same sigma, with the same label and window."""
    from app.components import panels

    from deskbrief.report import note as note_mod
    from deskbrief.report.html import render_html, render_text

    _, m = _model(tmp_path, price("ES_F", -8, 6000.0, unit="index_pts"))
    (es,) = m.movers
    r = _row_of(m, "ES_F")
    assert r.sigma is not None
    assert r.change is not None
    label = es.label
    assert label == sigma_label(r.sigma, r.change)  # the ranking's sigma is the row's
    window = "since previous NYSE close (13 Nov)"
    assert label == f"{es.sigma:.1f}σ larger than usual for the move {window}"
    hero = panels.chart_header(r, MON_0700)
    ov = SimpleNamespace(sections=m.sections, movers=m.movers)
    tag = panels.sigma_tag(panels.sigmas(ov)["ES_F"])  # type: ignore[arg-type]
    email, text = render_html(m), render_text(m)
    market = note_mod.markets(m, frozenset())["ES_F"]
    for surface in (hero, tag, email, text):
        assert label in surface
        assert set(SIGMA.findall(surface)) == {f"{es.sigma:.1f}"}  # one value, everywhere
    assert market.sigma == label
    assert note_mod._sentence(market, "move_and_sigma")[0] == (
        f"S&P futures fell {es.change_text.lstrip('−')}, {label}."
    )


def test_every_sigma_shown_names_its_window(tmp_path: Path) -> None:
    """No sigma figure a reader sees stands alone: each is followed by size against usual and
    the move it scores, in the hero (above or below usual) and the email."""
    from app.components import panels

    from deskbrief.report.html import render_html, render_text

    _, m = _model(
        tmp_path,
        price("ES_F", -8, 6000.0, unit="index_pts"),
        official("UST_2Y", 8),
        price("GOLD_F", 1, 2000.0),  # a small move: below usual
    )
    heroes = [panels.chart_header(r, MON_0700) for r in m.rows() if r.sigma is not None]
    assert len(heroes) == 3
    assert any("smaller than usual" in h for h in heroes)
    for s in [render_html(m), render_text(m), *heroes]:
        n_sigma, n_labelled = len(SIGMA.findall(s)), len(re.findall(SIZE_LABEL, s))
        assert n_sigma == n_labelled, s


def test_a_sigma_below_zero_never_reads_as_a_direction(tmp_path: Path) -> None:
    """A rise of a smaller size than usual (the walkthrough's positive change beside a negative
    sigma): the hero says "smaller than usual" with the move's window, never a signed sigma
    inside the change's pill, and the move gets no compact tag (it is not ranked)."""
    from app.components import panels

    _, m = _model(tmp_path, price("ES_F", 1, 6000.0, unit="index_pts"))
    r = _row_of(m, "ES_F")
    assert r.sigma is not None
    assert r.sigma < 0
    assert r.change_text.startswith("+")
    hero = panels.chart_header(r, MON_0700)
    want = f"{-r.sigma:.1f}σ smaller than usual for the move since previous NYSE close (13 Nov)"
    assert f'<div class="db-ch-size">{want}</div>' in hero
    assert not re.search(r"[−-]\d+\.\dσ", hero)
    pill = hero.split('class="db-pill ', 1)[1].split('<div class="db-ch-size">', 1)[0]
    assert "σ" not in pill
    ov = SimpleNamespace(sections=m.sections, movers=m.movers)
    assert panels.sigmas(ov) == {}  # type: ignore[arg-type]


SAT = date(2026, 11, 14)
SAT_1000 = et(SAT, "10:00")
FRED_SPOT = {"source": "fred", "dataset": "series", "tier": 3}


STOOQ = {"source": "stooq", "dataset": "daily", "tier": 3}


def _cycle(iid: str, base: float, end: date, kw: dict[str, Any], skip: date | None = None,
           ) -> list[dict[str, Any]]:  # fmt: skip
    """Daily closes to ``end`` on the 1-5 step cycle (``skip``: one day left out)."""
    rows, v, d, n = [], base, date(2026, 9, 1), 0
    while d <= end:
        if is_business_day("XNYS", d):
            if d != skip:
                rows.append(daily(iid, d, round(v, 6), **kw))
            v *= 1 + (1 if n % 2 == 0 else -1) * CYCLE[n % 5] * 0.002
            n += 1
        d += timedelta(days=1)
    return rows


# ---------------------------------------------------------------------------
# the tearsheet's "Latest move" repeats the brief, never scores (PR #107 review round 5)
# ---------------------------------------------------------------------------

Case = tuple[World, Any, datetime]


def _own_sigma(closes: list[float], unit: str, window: int) -> float | None:
    """What scoring one series' own last move would print: the test's evidence that a case
    tells a repeat from a rescore. The tearsheet never calls this maths."""
    from deskbrief.checks.anomaly import daily_moves
    from deskbrief.report.model import size_score

    moves = daily_moves(np.asarray(closes, dtype=float), unit)
    return size_score(float(moves[-1]), moves[:-1][-window:])


def _brief(tmp_path: Path, rows: list[dict[str, Any]], iid: str, d: date, now: datetime) -> Case:
    w = World(tmp_path)
    w.observations(rows)
    return w, _row_of(BriefModel.from_store(w.connect(), w.config, d, now), iid), now


def _risk(case: Case) -> str:
    from app.components import data, tearsheet

    w, r, now = case
    bars = data.build_bars(w.connect(), now, r.instrument_id, frozenset())
    return tearsheet.risk_html(r, bars, w.config.checks.anomaly.window_days)


def _latest(risk: str) -> str:
    """The "Latest move" fact's value."""
    fact = risk.split("<span>Latest move</span><b>", 1)[1]
    return fact.split("</b></div>", 1)[0]


def _scored_yield(tmp_path: Path, k: float = 8) -> Case:
    """An official yield, Thu to Fri on a Monday (``k`` = 8 above usual, 1 below)."""
    rows = [*official("UST_2Y", k), *official("UST_10Y", 1)]
    return _brief(tmp_path, rows, "UST_2Y", MON, MON_0700)


def _stitched_wti(tmp_path: Path) -> Case:
    """WTI with FRED spot (tier 3) beside Yahoo futures history (tier 2), on a Saturday: the
    dashboard's daily bars take the highest tier each day, so they mix spot and futures."""
    futures, spot, v, d, n = [], [], 70.0, date(2026, 9, 1), 0
    while d <= THU:
        if is_business_day("XNYS", d):
            futures.append(daily("WTI", d, round(v, 6), **YH))
            if d <= WED:  # spot a little below the futures, two days behind
                spot.append(daily("WTI", d, round(v * 0.97, 6), **FRED_SPOT))
            v *= 1 + (1 if n % 2 == 0 else -1) * CYCLE[n % 5] * 0.002
            n += 1
        d += timedelta(days=1)
    futures.append(daily("WTI", FRI, round(futures[-1]["value"] * (1 - 8 * 0.002), 6), **YH))
    return _brief(tmp_path, [*futures, *spot], "WTI", SAT, SAT_1000)


def _joined_spy(tmp_path: Path) -> Case:
    """Yahoo and Stooq closes are like-for-like and Stooq has no Thursday, so on a Saturday the
    brief measures Stooq's Friday close against Yahoo's Thursday close."""
    yahoo = _cycle("SPY", 500.0, THU, YH)
    fri = round(yahoo[-1]["value"] * (1 - 8 * 0.002), 6)
    yahoo.append(daily("SPY", FRI, fri, unit="USD", **YH))
    stooq = _cycle("SPY", 500.0, THU, {**STOOQ, "unit": "USD"}, skip=THU)
    stooq.append(daily("SPY", FRI, round(fri * 1.003, 6), unit="USD", **STOOQ))
    return _brief(tmp_path, [*yahoo, *stooq], "SPY", SAT, SAT_1000)


def _sparse_baseline_spy(tmp_path: Path) -> Case:
    """Stooq (tier 3) holds only a few recent SPY closes beside Yahoo's full history; on a
    Saturday the brief measures Yahoo's Friday close against Stooq's Thursday close and
    declines a sigma (too few values of the baseline's own series)."""
    yahoo = _cycle("SPY", 500.0, THU, {**YH, "unit": "USD"})
    yahoo.append(daily("SPY", FRI, round(yahoo[-1]["value"] * (1 - 8 * 0.002), 6), unit="USD",
                       **YH))  # fmt: skip
    stooq = [
        daily("SPY", THU - timedelta(days=k), 500.5, unit="USD", **STOOQ) for k in (0, 1, 2, 3, 6)
    ]
    return _brief(tmp_path, [*yahoo, *stooq], "SPY", SAT, SAT_1000)


def _no_move_yet_spy(tmp_path: Path) -> Case:
    """Fri 07:00: SPY's latest value is Thursday's close, nothing newer."""
    now = et(FRI, "07:00")
    return _brief(tmp_path, _cycle("SPY", 500.0, THU, {**YH, "unit": "USD"}), "SPY", FRI, now)


def _missing_middle(tmp_path: Path, iid: str = "ES_F", unit: str = "index_pts") -> Case:
    """Yahoo's daily closes to Friday with Thursday's missing, on a Saturday: the brief has no
    Thursday close to measure Friday from (``no_baseline``, no previous value)."""
    rows = _cycle(iid, 500.0, THU, {**YH, "unit": unit}, skip=THU)
    rows.append(daily(iid, FRI, round(rows[-1]["value"] * 0.98, 6), unit=unit, **YH))
    return _brief(tmp_path, rows, iid, SAT, SAT_1000)


def _quote_on_daily(tmp_path: Path, *, short: bool = False) -> Case:
    """ES_F's Monday 06:58 quote against Friday's daily close; ``short`` keeps only the last
    week of daily closes, too few for the brief to score."""
    rows = price("ES_F", -8, 6000.0, unit="index_pts")
    if short:
        rows = [r for r in rows if r["interval"] != "1d" or r["as_of"] >= et(FRI - timedelta(7))]
    return _brief(tmp_path, rows, "ES_F", MON, MON_0700)


CASES = {
    "scored yield": _scored_yield,
    "stitched bars": _stitched_wti,
    "joined series": _joined_spy,
    "sparse baseline": _sparse_baseline_spy,
    "no move yet": _no_move_yet_spy,
    "missing middle session, future": _missing_middle,
    "missing middle session, ETF": lambda p: _missing_middle(p, "SPY", "USD"),
    "quote on a daily baseline": _quote_on_daily,
    "quote on a short daily baseline": lambda p: _quote_on_daily(p, short=True),
}


def test_tearsheet_prints_the_briefs_sigma_with_the_briefs_label(tmp_path: Path) -> None:
    """A scored row: the tearsheet's "Latest move" is the brief's number with the brief's own
    label, the text the hero prints, and the note under it names the window."""
    from app.components import panels

    for k in (8, 1):  # above and below usual
        case = _scored_yield(tmp_path / str(k), k)
        r = case[1]
        assert r.sigma is not None
        label = sigma_label(r.sigma, r.change)
        assert "(12 Nov)" in label  # Thu to Fri, the window the brief scored
        risk = _risk(case)
        assert f'<span class="db-val">{label}</span>' in _latest(risk)
        assert f'<div class="db-ch-size">{label}</div>' in panels.chart_header(r, MON_0700)
        assert "repeats the brief's σ" in risk
        assert set(SIGMA.findall(risk)) == {f"{abs(r.sigma):.1f}"}


@pytest.mark.parametrize(
    ("build", "other"), [(_stitched_wti, "bars"), (_joined_spy, "last")], ids=["stitched", "joined"]
)
def test_tearsheet_repeats_the_briefs_sigma_where_one_series_would_score_another(
    tmp_path: Path, build: Any, other: str
) -> None:
    """PR #107 review rounds 1 and 2: the stitched daily bars (FRED spot with Yahoo futures)
    and one series' own last move (Stooq's Friday against Stooq's Wednesday) both score
    differently from the brief. The tearsheet prints the brief's sigma and label."""
    from app.components import data, panels

    case = build(tmp_path)
    w, r, now = case
    assert r.sigma is not None
    window = w.config.checks.anomaly.window_days
    if other == "bars":  # the stitched daily bars
        bars = data.build_bars(w.connect(), now, r.instrument_id, frozenset())
        closes = bars["close"].tolist()
    else:  # the last value's own series
        key = series_key(r.change.last)
        closes = [x.value for x in series_by_feed(w.connect(), 2 * window, now, keys={key})[key]]
    z = _own_sigma(closes, "USD", window)
    assert z is not None
    assert size_text(z) != size_text(r.sigma)  # a rescore would print another sigma
    label = sigma_label(r.sigma, r.change)
    hero, risk = panels.chart_header(r, now), _risk(case)
    assert f'<span class="db-val">{label}</span>' in _latest(risk)
    assert f'<div class="db-ch-size">{label}</div>' in hero
    assert set(SIGMA.findall(hero)) == set(SIGMA.findall(risk)) == {f"{r.sigma:.1f}"}


def test_tearsheet_repeats_the_briefs_reason_when_it_declines_a_sigma(tmp_path: Path) -> None:
    """PR #107 review round 4: the brief measures Yahoo's Friday close against Stooq's sparse
    Thursday close and declines a sigma. The tearsheet prints the brief's reason; Yahoo's own
    move, which would score, is never printed."""
    from app.components import panels

    case = _sparse_baseline_spy(tmp_path)
    w, r, _ = case
    assert r.change.previous is not None
    assert (r.change.previous.source, r.change.last.source) == ("stooq", "yahoo")
    assert r.change.rankable
    assert r.sigma is None
    assert "fewer than" in r.sigma_note
    yahoo = [x["value"] for x in _cycle("SPY", 500.0, THU, {**YH, "unit": "USD"})]
    own = _own_sigma([*yahoo, round(yahoo[-1] * (1 - 8 * 0.002), 6)], "USD",
                     w.config.checks.anomaly.window_days)  # fmt: skip
    assert own is not None  # what a rescore of Yahoo's own move would print
    latest = _latest(_risk(case))
    assert latest == f'<span class="db-unavailable">{escape(r.sigma_note)}</span>'
    hero = panels.chart_header(r, SAT_1000)
    assert escape(r.sigma_note) in hero
    assert not SIGMA.findall(hero)


@pytest.mark.parametrize(
    ("iid", "unit"), [("ES_F", "index_pts"), ("SPY", "USD")], ids=["future", "etf"]
)
def test_tearsheet_never_scores_across_a_missing_session(
    tmp_path: Path, iid: str, unit: str
) -> None:
    """PR #107 review round 5: Thursday's close is missing, so the brief has no baseline for
    Friday's close (``no_baseline``, no previous value) and shows no sigma. The tearsheet
    prints the brief's reason (the change's own note, or "not scored by the brief" when it
    gives none), never a Wednesday-to-Friday move scored against one-session moves."""

    case = _missing_middle(tmp_path, iid, unit)
    w, r, _ = case
    assert r.change.status == "no_baseline"
    assert r.change.previous is None
    assert r.sigma is None
    assert r.sigma_note is None
    window = w.config.checks.anomaly.window_days
    closes = [x["value"] for x in _cycle(iid, 500.0, THU, {**YH, "unit": unit}, skip=THU)]
    assert _own_sigma([*closes, closes[-1] * 0.98], unit, window) is not None  # a rescore's sigma
    why = r.change.note or "not scored by the brief"
    if iid == "ES_F":
        assert "a future is never compared with another series" in why
    latest = _latest(_risk(case))
    assert latest == f'<span class="db-unavailable">{escape(why)}</span>'
    assert "σ" not in _risk(case)


@pytest.mark.parametrize("short", [False, True], ids=["scored", "not scored"])
def test_tearsheet_repeats_the_brief_for_a_quote_on_a_daily_baseline(
    tmp_path: Path, short: bool
) -> None:
    """PR #107 review round 5 (planner ruling 5): ES_F's Monday quote against Friday's close.
    Where the brief scores it, the tearsheet prints the brief's sigma and label; where it does
    not (too few daily closes), the brief's reason. Never the baseline's own Thu-to-Fri move."""
    from app.components import panels

    case = _quote_on_daily(tmp_path, short=short)
    r = case[1]
    assert r.change.previous is not None
    assert r.change.previous.interval == "1d"
    assert r.change.last.interval == "tick"
    latest = _latest(_risk(case))
    if short:
        assert r.sigma is None
        assert "fewer than" in r.sigma_note
        assert latest == f'<span class="db-unavailable">{escape(r.sigma_note)}</span>'
    else:
        assert r.sigma is not None
        label = sigma_label(r.sigma, r.change)
        assert f'<span class="db-val">{label}</span>' in latest
        assert f'<div class="db-ch-size">{label}</div>' in panels.chart_header(r, MON_0700)


def test_no_move_yet_says_so_and_shows_no_sigma(tmp_path: Path) -> None:
    """PR #107 review round 5: at Fri 07:00 SPY has no value newer than Thursday's close. The
    brief shows no sigma, so neither does the tearsheet: never yesterday's close-to-close."""
    from app.components import panels

    case = _no_move_yet_spy(tmp_path)
    r, now = case[1], case[2]
    assert r.change.status == "no_move_yet"
    assert r.sigma is None
    risk = _risk(case)
    assert _latest(risk) == '<span class="db-unavailable">no move since the last close yet</span>'
    assert "σ" not in risk
    assert "σ" not in panels.chart_header(r, now)


def test_the_tearsheet_never_calls_the_sigma_maths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #107 review round 5: the tearsheet repeats the brief and never scores. It imports
    none of the scoring, and with every scoring function made to raise it still renders the
    latest move of every case, each as the brief says it."""
    from app.components import tearsheet

    from deskbrief.checks import anomaly
    from deskbrief.report import model

    banned = {"size_score", "_scores", "_sigma_history", "daily_moves", "MIN_MOVES",
              "last_close_sigma", "series_by_feed", "scored_feed", "brief_feed"}  # fmt: skip
    assert not banned & set(vars(tearsheet))
    cases = {name: build(tmp_path / str(i)) for i, (name, build) in enumerate(CASES.items())}

    def boom(*_: object, **__: object) -> None:
        raise AssertionError("the tearsheet scored a move")

    for mod, names in ((model, ("size_score", "_scores", "_sigma_history", "daily_moves")),
                       (anomaly, ("daily_moves",))):  # fmt: skip
        for name in names:
            monkeypatch.setattr(mod, name, boom)
    for name, case in cases.items():
        r = case[1]
        latest = _latest(_risk(case))
        if r.sigma is not None:
            assert sigma_label(r.sigma, r.change) in latest, name
        else:
            assert "σ" not in latest, name
