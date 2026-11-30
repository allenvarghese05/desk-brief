"""Home v4 (P-024, card T62): three panes, the strip's sigma tags and check markers, the
watchlist switch, the brief pane, hosted mode and the dashboard labels from the T61 review.

SYNTHETIC FIXTURE: every value is made up (``brief_synth`` builders, Monday 16 Nov 2026 07:00
ET). Histories move by a repeating 1-5 step cycle, so a final move of 8 steps is a mover.
"""
# ruff: noqa: RUF001  (the sigma sign is intentional output)

from __future__ import annotations

import re
from datetime import date, timedelta
from html import escape
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest
from test_home import Run, page

from brief_synth import FRI, MON, MON_0700, THU, WED, World, daily, et, monday_rows, tick
from deskbrief.calendars import is_business_day
from deskbrief.report.model import BriefModel, last_close_sigma, sigma_label, size_text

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


def test_tearsheet_latest_move_is_the_briefs_sigma_for_the_same_window(tmp_path: Path) -> None:
    """The Risk panel's "Latest move" calls the brief's scoring on the last daily value and
    says so. For an official yield the brief's move is that same window (Thu to Fri), so the
    two print one value; it names its own dates."""
    from app.components import data, tearsheet

    w, m = _model(tmp_path, official("UST_2Y", 8), official("UST_10Y", 1))
    window = w.config.checks.anomaly.window_days
    for iid in ("UST_2Y", "UST_10Y"):  # above and below usual
        r = _row_of(m, iid)
        assert r.sigma is not None
        bars = data.build_bars(w.connect(), MON_0700, iid, frozenset())
        feed = tearsheet.scored_feed(w.connect(), r, window, frozenset(), MON_0700)
        risk = tearsheet.risk_html(r, bars, window, feed)
        assert "<span>Latest move, Thu 12 Nov to Fri 13 Nov</span>" in risk
        assert f'<span class="db-val">{size_text(r.sigma)}</span>' in risk
        assert "sized as the brief sizes a move" in risk
        assert set(SIGMA.findall(risk)) == {f"{abs(r.sigma):.1f}"}
    closes = [b["value"] for b in official("UST_2Y", 8)]
    assert last_close_sigma(closes, "pct", window) == (_row_of(m, "UST_2Y").sigma, 30)


SAT = date(2026, 11, 14)
SAT_1000 = et(SAT, "10:00")
FRED_SPOT = {"source": "fred", "dataset": "series", "tier": 3}


def test_tearsheet_scores_the_briefs_series_not_the_stitched_bars(tmp_path: Path) -> None:
    """PR #107 review: WTI has FRED spot (tier 3) beside Yahoo futures history (tier 2). The
    dashboard's daily bars take the highest tier each day, so they mix spot and futures, with
    a jump on the day they switch. On a Saturday the hero's move is Thu close to Fri close of
    the Yahoo series; the tearsheet's latest move is the same window and must print the same
    sigma, scored on the series the brief scores, not on the stitched bars."""
    from app.components import data, panels, tearsheet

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
    w = World(tmp_path)
    w.observations([*futures, *spot])
    m = BriefModel.from_store(w.connect(), w.config, SAT, SAT_1000)
    r = _row_of(m, "WTI")
    assert r.sigma is not None
    assert r.change.basis == "Thu close"
    window = w.config.checks.anomaly.window_days
    bars = data.build_bars(w.connect(), SAT_1000, "WTI", frozenset())
    assert set(bars["source"]) == {"yahoo", "fred"}  # the stitched bars mix the two
    stitched, _ = last_close_sigma(bars["close"].tolist(), "USD", window)
    assert stitched is not None
    assert size_text(stitched) != size_text(r.sigma)  # what the tearsheet printed before
    feed = tearsheet.scored_feed(w.connect(), r, window, frozenset(), SAT_1000)
    assert {(x.source, x.dataset) for x in feed} == {("yahoo", "history")}
    hero = panels.chart_header(r, SAT_1000)
    risk = tearsheet.risk_html(r, bars, window, feed)
    assert "<span>Latest move, Thu 12 Nov to Fri 13 Nov</span>" in risk
    assert f"{size_text(r.sigma)} for the move since Thu close (12 Nov)" in hero
    assert f'<span class="db-val">{size_text(r.sigma)}</span>' in risk
    assert set(SIGMA.findall(hero)) == set(SIGMA.findall(risk)) == {f"{r.sigma:.1f}"}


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


def test_tearsheet_prints_the_briefs_sigma_when_the_change_joins_two_series(
    tmp_path: Path,
) -> None:
    """PR #107 review round 2: Yahoo and Stooq closes are like-for-like, so on a Saturday
    the brief can measure Stooq's Friday close against Yahoo's Thursday close (Stooq has no
    Thursday). The tearsheet's "Thu 12 Nov to Fri 13 Nov" is that window, so it prints the
    brief's sigma and never rescores one series' own last move."""
    from app.components import data, panels, tearsheet

    yahoo = _cycle("SPY", 500.0, THU, YH)
    fri = round(yahoo[-1]["value"] * (1 - 8 * 0.002), 6)
    yahoo.append(daily("SPY", FRI, fri, unit="USD", **YH))
    stooq = _cycle("SPY", 500.0, THU, {**STOOQ, "unit": "USD"}, skip=THU)
    stooq.append(daily("SPY", FRI, round(fri * 1.003, 6), unit="USD", **STOOQ))
    w = World(tmp_path)
    w.observations([*yahoo, *stooq])
    m = BriefModel.from_store(w.connect(), w.config, SAT, SAT_1000)
    r = _row_of(m, "SPY")
    assert r.sigma is not None
    assert r.change is not None
    assert r.change.previous is not None
    window = w.config.checks.anomaly.window_days
    feed = tearsheet.scored_feed(w.connect(), r, window, frozenset(), SAT_1000)
    own, _ = last_close_sigma([x.value for x in feed], "USD", window)
    assert own is not None
    bars = data.build_bars(w.connect(), SAT_1000, "SPY", frozenset())
    hero = panels.chart_header(r, SAT_1000)
    risk = tearsheet.risk_html(r, bars, window, feed)
    assert "<span>Latest move, Thu 12 Nov to Fri 13 Nov</span>" in risk
    assert f'<span class="db-val">{size_text(r.sigma)}</span>' in risk
    assert set(SIGMA.findall(hero)) == set(SIGMA.findall(risk)) == {f"{r.sigma:.1f}"}
    # the joined window: the series' own last move scores differently, and is not printed
    assert (r.change.last.source, r.change.previous.source) == ("stooq", "yahoo")
    assert size_text(own) != size_text(r.sigma)


def test_latest_move_before_any_new_quote_scores_the_last_values_own_series(
    tmp_path: Path,
) -> None:
    """PR #107 review round 2: at Fri 07:00 SPY's latest value is Thursday's close and there
    is no move yet. The hero has no sigma; the tearsheet still sizes Wed to Thu on that one
    series, as the brief would, instead of going blank with a false reason."""
    from app.components import data, panels, tearsheet

    w = World(tmp_path)
    w.observations(_cycle("SPY", 500.0, THU, {**YH, "unit": "USD"}))
    now = et(FRI, "07:00")
    m = BriefModel.from_store(w.connect(), w.config, FRI, now)
    r = _row_of(m, "SPY")
    assert r.change is not None
    assert r.change.status == "no_move_yet"
    assert r.sigma is None
    window = w.config.checks.anomaly.window_days
    feed = tearsheet.scored_feed(w.connect(), r, window, frozenset(), now)
    assert {(x.source, x.dataset) for x in feed} == {("yahoo", "history")}
    z, _ = last_close_sigma([x.value for x in feed], "USD", window)
    assert z is not None
    risk = tearsheet.risk_html(r, data.build_bars(w.connect(), now, "SPY", frozenset()),
                               window, feed)  # fmt: skip
    assert "<span>Latest move, Wed 11 Nov to Thu 12 Nov</span>" in risk
    assert f'<span class="db-val">{size_text(z)}</span>' in risk
    assert "no daily series" not in risk
    assert "σ" not in panels.chart_header(r, now)


def test_tearsheet_repeats_the_briefs_reason_when_it_declines_a_sigma(tmp_path: Path) -> None:
    """PR #107 review round 3: Stooq (tier 3) has only a few recent SPY closes beside Yahoo's
    full history. On a Saturday the brief measures Yahoo's Friday close against Stooq's
    Thursday close and declines a sigma (too few values of the baseline's own series). For
    that window the tearsheet repeats the brief's reason; it never rescores Yahoo's own move."""
    from app.components import data, panels, tearsheet

    yahoo = _cycle("SPY", 500.0, THU, {**YH, "unit": "USD"})
    yahoo.append(daily("SPY", FRI, round(yahoo[-1]["value"] * (1 - 8 * 0.002), 6), unit="USD",
                       **YH))  # fmt: skip
    stooq = [
        daily("SPY", r_["d"], round(r_["v"] * 1.001, 6), unit="USD", **STOOQ)
        for r_ in ({"d": THU - timedelta(days=k), "v": 500.0} for k in (0, 1, 2, 3, 6))
    ]
    w = World(tmp_path)
    w.observations([*yahoo, *stooq])
    m = BriefModel.from_store(w.connect(), w.config, SAT, SAT_1000)
    r = _row_of(m, "SPY")
    assert r.change is not None
    assert r.change.previous is not None
    assert (r.change.previous.source, r.change.last.source) == ("stooq", "yahoo")
    assert r.change.rankable
    assert r.sigma is None
    assert r.sigma_note is not None
    assert "fewer than" in r.sigma_note
    window = w.config.checks.anomaly.window_days
    own = [x["value"] for x in yahoo]
    assert last_close_sigma(own, "USD", window)[0] is not None  # what a rescore would print
    feed = tearsheet.scored_feed(w.connect(), r, window, frozenset(), SAT_1000)
    risk = tearsheet.risk_html(r, data.build_bars(w.connect(), SAT_1000, "SPY", frozenset()),
                               window, feed)  # fmt: skip
    latest = risk.split("<span>Latest move, Thu 12 Nov to Fri 13 Nov</span>", 1)[1]
    latest = latest.split("</div>", 1)[0]
    assert "no data" in latest
    assert escape(r.sigma_note) in latest
    assert "σ" not in latest
    hero = panels.chart_header(r, SAT_1000)
    assert escape(r.sigma_note) in hero
    assert not SIGMA.findall(hero)
