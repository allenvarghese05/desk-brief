"""Macro page (T54): each view's presence, provenance on every figure, figure-free charts,
hosted-mode filtering on the same store, and the plain short-history message.

SYNTHETIC FIXTURE: ``brief_synth`` (Monday 16 Nov 2026, 07:00 ET) plus ``macro_synth`` (seeded
random walks ending Friday 13 Nov, weekly CFTC rows as of Tuesdays). No R2, no network.
"""
# ruff: noqa: RUF001  (true minus sign in expected output)

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # macro_synth sits next to this file
from macro_synth import business_days, macro_rows, tier1_spy

from brief_synth import FRI, MON, MON_0700, World, daily, monday_rows

REPO = Path(__file__).resolve().parents[3]
PAGE = REPO / "app" / "pages" / "2_Macro.py"
_ENV = ("DESKBRIEF_DISPLAY_MODE", "DESKBRIEF_STORAGE_BACKEND", "R2_ACCOUNT_ID",
        "R2_READER_ACCESS_KEY_ID", "R2_READER_SECRET_ACCESS_KEY")  # fmt: skip
KICKERS = (
    "VIX term structure",
    "Treasury curve · change by tenor",
    "2s10s · 10-year minus 2-year yield",
    "Gold vs 10-year real yield",
    "Correlation · 90 days of daily changes",
    "CFTC positioning",
)
FIG = re.compile(r'<span class="db-fig">.*?</span></span>', flags=re.S)
RunMacro = Callable[..., AppTest]


@pytest.fixture
def run_macro(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RunMacro:
    """``run_macro(mode, rows=...)`` runs the Macro page against a fresh synthetic store."""
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    st.cache_data.clear()
    n = iter(range(100))

    def run(
        mode: str | None = "hosted",
        rows: list[dict[str, Any]] | None = None,
        *,
        base: bool = True,
    ) -> AppTest:
        """``base=False`` leaves out ``brief_synth.monday_rows`` (fixed-value tests)."""
        w = World(tmp_path / f"w{next(n)}")
        w.observations(
            (monday_rows() if base else []) + (macro_rows(120, 12) if rows is None else rows)
        )
        w.dq(MON, [("fresh_a", "pass", None, None)])
        w.run(MON)
        text = (REPO / "config.yaml").read_text(encoding="utf-8")
        cfg = w.store.root.parent / "config.yaml"
        cfg.write_text(text.replace("local_root: ./.data", f"local_root: {w.store.root}"))
        monkeypatch.setenv("DESKBRIEF_CONFIG", str(cfg))
        if mode is not None:
            monkeypatch.setenv("DESKBRIEF_DISPLAY_MODE", mode)
        from app.components import data

        monkeypatch.setattr(data, "current_time", lambda: MON_0700)
        return AppTest.from_file(str(PAGE), default_timeout=120).run()

    return run


def page(at: AppTest) -> str:
    """Rendered markdown (the stylesheet left out) and captions."""
    parts = [m.value for m in at.markdown if "<style>" not in m.value]
    return "\n".join(parts + [c.value for c in at.caption])


def charts(at: AppTest) -> int:
    """TradingView charts drawn: each ``tvchart.chart`` ends with its attribution line."""
    from app.components import tvchart

    return page(at).count(tvchart.attribution_html())


def row(at: AppTest, name: str) -> str:
    """The markup of one table row (T59: a grid row under its in-session button)."""
    for m in at.markdown:
        if m.value.startswith('<div class="db-pickbody">') and (
            f'<span class="db-mx-name">{name}</span>' in m.value
        ):
            return str(m.value)
    raise AssertionError(f"no row named {name!r}")


def mx(where: str, iid: str) -> str:
    """The key of a Macro row's in-session button (built, so it never reads like a secret)."""
    return "-".join(("mx", where, iid))


def tvchart_href() -> str:
    from app.components import tvchart

    return f'href="{tvchart.ATTRIBUTION_URL}"'


def plain(text: str) -> str:
    """The page with every provenance cell, inline SVG and style attribute removed."""
    text = FIG.sub("", text)
    text = re.sub(r"<svg.*?</svg>", "", text, flags=re.S)
    return re.sub(r'style="[^"]*"', "", text)


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------


def test_every_view_is_present(run_macro: RunMacro) -> None:
    at = run_macro("hosted")
    assert not at.exception
    text = page(at)
    for kicker in KICKERS:
        assert kicker in text
    assert '<span class="db-brand">Macro</span>' in text  # T57: the router's nav marks the page
    assert re.search(r"Contango|Backwardation|Flat", text)  # the VIX shape in words
    assert "Over the month the curve" in text
    # T59: names open the instrument on Markets through in-session buttons, never a link
    assert at.button(key=mx("vix", "VIX3M")).label == "Open 3M · VIX3M on Markets"
    assert at.button(key=mx("curve", "UST_10Y")).label == "Open 10Y on Markets"
    assert at.button(key=mx("heat", "UST_10Y"))
    assert "href=" not in text.replace(tvchart_href(), "")
    assert charts(at) == 6  # 2s10s, gold, real yield, three CFTC histories


def test_every_figure_goes_through_value_cell(run_macro: RunMacro) -> None:
    text = page(run_macro("local"))
    cells = FIG.findall(text)
    assert len(cells) >= 60
    for cell in cells:  # each names its source, tier, as-of and what it is
        assert re.search(r"[●◐○]", cell)
        for part in ("db-src", "db-asof", "db-field"):
            assert part in cell
    rest = plain(text)
    assert not re.search(r"\d\.\d", rest), re.findall(r".{40}\d\.\d.{20}", rest)[:3]
    assert not re.search(r"[+−]\d", rest), re.findall(r".{40}[+−]\d.{20}", rest)[:3]


def test_inline_charts_carry_no_figures(run_macro: RunMacro) -> None:
    svgs = re.findall(r"<svg.*?</svg>", page(run_macro("local")), flags=re.S)
    assert len(svgs) == 2  # VIX term structure and the Treasury curve
    labels = {t for s in svgs for t in re.findall(r"<text[^>]*>([^<]*)</text>", s)}
    assert labels <= {"9D", "30D", "3M", "6M", "2Y", "10Y", "20Y", "30Y"}


def test_chart_captions_state_sources_tiers_and_span(run_macro: RunMacro) -> None:
    caps = [c.value for c in run_macro("hosted").caption]
    assert len(caps) >= 8
    for cap in caps:
        if "withheld" in cap:
            continue
        assert re.search(r"[●◐○] (live|delayed|official)", cap)
        assert re.search(r"\d{1,2} \w{3} \d{4} to \d{1,2} \w{3} \d{4}\.$", cap)
    joined = "\n".join(caps)
    for source in ("cboe", "treasury", "fred", "yahoo", "cftc"):
        assert source in joined
    assert "TIPS real yield (bottom, percent)" in joined  # two charts, each on its own scale


def test_cftc_shows_weekly_date_and_week_on_week_contracts(run_macro: RunMacro) -> None:
    text = page(run_macro("hosted"))
    assert "Positions as of Tue 10 Nov 2026" in text
    wow = [c for c in FIG.findall(text) if "+12,000 contracts" in c]
    assert len(wow) == 3  # gold, ES and ZN, each from the report's own change text
    for cell in wow:
        assert "cftc" in cell
        assert "net speculative position" in cell
        assert "previous weekly value" in cell
    assert "Open interest" in text


def test_curve_change_has_1y_with_long_history(run_macro: RunMacro) -> None:
    text = page(run_macro("hosted", rows=macro_rows(280, 30)))
    assert "needs 1Y" not in text
    assert re.search(r"yield of \d{2} Nov 2025", text)  # the 1Y comparison's basis


# ---------------------------------------------------------------------------
# hosted mode on the same store
# ---------------------------------------------------------------------------


def _tier1_only_spy() -> list[dict[str, Any]]:
    return [r for r in macro_rows(120, 12) if r["instrument_id"] != "SPY"] + tier1_spy(120)


def test_local_mode_shows_tier1_spy_in_the_heatmap(run_macro: RunMacro) -> None:
    at = run_macro("local", rows=_tier1_only_spy())
    text = page(at)
    assert "alpaca" in text
    assert 'data-tier="1"' in text
    assert 'data-tier="1"' in row(at, "<b>SPY</b>")
    assert at.button(key=mx("heat", "SPY"))


@pytest.mark.parametrize("mode", ["hosted", None, "LIVE!"])
def test_hosted_and_unknown_modes_never_read_tier1(run_macro: RunMacro, mode: str | None) -> None:
    at = run_macro(mode, rows=_tier1_only_spy())
    assert not at.exception
    text = page(at)
    assert "alpaca" not in text
    assert 'data-tier="1"' not in text
    spy = row(at, "<b>SPY</b>")  # SPY's one tier-3 close (brief_synth) keeps its row ...
    assert "db-fig" not in spy  # ... but one day gives no correlation to print


def test_build_series_hosted_vs_local_on_the_same_store(tmp_path: Path) -> None:
    from app.components import data

    w = World(tmp_path / "w")
    w.observations(_tier1_only_spy())
    conn = w.connect()
    try:
        local = data.build_series(conn, MON_0700, ("SPY", "VIX", "NOPE"), frozenset())
        hosted = data.build_series(conn, MON_0700, ("SPY", "VIX", "NOPE"), frozenset({1}))
    finally:
        conn.close()
    assert set(local["SPY"]["tier"]) == {1}
    assert hosted["SPY"].empty
    assert not hosted["VIX"].empty
    assert local["NOPE"].empty
    assert hosted["NOPE"].empty


# ---------------------------------------------------------------------------
# short history (before the owner's two-year load)
# ---------------------------------------------------------------------------


def test_short_history_says_so_and_draws_no_lines(run_macro: RunMacro) -> None:
    at = run_macro("hosted", rows=macro_rows(5, 2))
    assert not at.exception
    text = page(at)
    assert charts(at) == 0
    assert "2s10s history: the store holds 5 days" in text
    assert "A line needs at least 20 days, so none is drawn" in text
    assert "the store holds 2 weekly reports" in text
    assert "A heatmap needs at least" in text
    assert "needs 1W" in text
    assert "needs 1M" in text
    assert "two-year history load" in text
    for kicker in KICKERS:  # every view is still there, saying what it lacks
        assert kicker in text


def test_empty_store_does_not_raise(run_macro: RunMacro) -> None:
    at = run_macro("hosted", rows=[])
    assert not at.exception
    text = page(at)
    assert "Not enough Cboe volatility indices" in text
    assert "No CFTC report stored yet" in text


# ---------------------------------------------------------------------------
# the pieces
# ---------------------------------------------------------------------------


def _bars(values: list[float], start: date = date(2026, 9, 1), **kw: Any) -> pd.DataFrame:
    days = [start + timedelta(days=i) for i in range(len(values))]
    return pd.DataFrame(
        {
            "d": pd.to_datetime(days),
            "close": values,
            "tier": kw.get("tier", 3),
            "source": kw.get("source", "cboe"),
            "field": kw.get("field", "close"),
            "unit": kw.get("unit", "index_pts"),
        }
    )


def test_vix_shape_in_words() -> None:
    from app.components.macro import vix_shape

    calm = vix_shape({"VIX9D": 12.0, "VIX": 14.0, "VIX3M": 16.0, "VIX6M": 17.0})
    assert calm.startswith("Contango")
    assert "all four tenors" in calm
    stress = vix_shape({"VIX9D": 35.0, "VIX": 30.0, "VIX3M": 25.0})
    assert stress.startswith("Backwardation")
    assert "front end is inverted" in stress
    assert "needs both" in vix_shape({"VIX": 14.0})
    assert not re.search(r"\d\.\d", calm + stress)  # words only; figures are in the table


def test_curve_words() -> None:
    from app.components.macro import curve_words

    assert curve_words({"UST_2Y": -20.0, "UST_10Y": -5.0}) == (
        "Over the month the curve bull-steepened (yields fell)."
    )
    assert curve_words({"UST_2Y": 15.0, "UST_10Y": 5.0}).endswith("bear-flattened (yields rose).")
    assert curve_words({"UST_10Y": 5.0}) == ""


def test_point_never_reaches_far_back() -> None:
    from app.components.macro import point

    bars = _bars([10.0, 11.0, 12.0], start=date(2026, 9, 1))
    assert point(bars) is not None
    assert point(bars).value == 12.0
    assert point(bars, date(2026, 8, 31)) is None  # before the first stored day
    assert point(bars, date(2026, 9, 2)).value == 11.0  # type: ignore[union-attr]
    assert point(bars, date(2026, 9, 20)) is None  # nearest bar is 17 days older


def test_correlation_sign_and_minimum() -> None:
    from app.components.macro import MIN_CORR, correlation

    up = [100 + i + (i % 3) for i in range(40)]
    a, b = _bars(up), _bars([2.0 - v / 1000 for v in up], unit="pct")
    corr = correlation(a, b, date(2026, 9, 1))
    assert corr is not None
    assert corr[0] < -0.99
    assert corr[1] == 39
    short = _bars(up[:MIN_CORR])  # MIN_CORR closes give MIN_CORR - 1 changes
    assert correlation(short, short, date(2026, 9, 1)) is None
    assert correlation(_bars([5.0]), a, date(2026, 9, 1)) is None  # one day: no change at all


def test_spread_2s10s_in_basis_points_on_common_dates() -> None:
    from app.components.macro import spread_2s10s

    ten = _bars([4.30, 4.40, 4.50], unit="pct", source="treasury", field="yield")
    two = _bars([4.10, 4.60], unit="pct", source="fred", field="yield", tier=3)
    s = spread_2s10s({"UST_10Y": ten, "UST_2Y": two})
    assert list(s["close"].round(6)) == [20.0, -20.0]
    assert set(s["source"]) == {"treasury + fred"}
    assert spread_2s10s({"UST_10Y": ten}).empty


def test_signed_uses_a_true_minus() -> None:
    from app.components.macro import signed

    assert signed(-0.404, 2) == "−0.40"
    assert signed(12000, 0, " contracts") == "+12,000 contracts"
    assert signed(0.0001, 2) == "0.00"


def test_macro_rows_cover_the_page() -> None:
    from app.components.macro import ALL_IDS

    stored = {r["instrument_id"] for r in macro_rows(3, 1)}
    # gold and oil come from futures in the fixture; their ETF proxies are the fallbacks
    assert set(ALL_IDS) - stored == {"GLD", "USO"}
    assert len(business_days(3)) == 3


# ---------------------------------------------------------------------------
# review round 1: chart provenance, aligned changes, two-year window, fixed values
# ---------------------------------------------------------------------------


def test_every_chart_point_carries_provenance(
    run_macro: RunMacro, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T59: every TradingView series names field, tier and source for each point (its
    tooltip shows them with the as-of date), and hosted mode draws no tier-1 point."""
    from app.components import tvchart

    real = tvchart.chart
    drawn: list[list[Any]] = []

    def spy(series: Any, **kw: Any) -> bool:
        drawn.append(list(series))
        return real(series, **kw)

    monkeypatch.setattr(tvchart, "chart", spy)
    at = run_macro("local")
    assert not at.exception
    assert len(drawn) == 6
    for series in drawn:
        for s in series:
            assert s["points"]
            assert all(0 <= p["m"] < len(s["meta"]) for p in s["points"])
            for field, tier, source in s["meta"]:
                assert field
                assert source
                assert re.match(r"[●◐○] (live|delayed|official)$", tier)


def test_tv_line_names_derived_fields() -> None:
    from app.components import macro

    spread = macro.spread_2s10s(
        {"UST_10Y": _bars([4.3, 4.4], source="treasury", field="yield", unit="pct"),
         "UST_2Y": _bars([4.0, 4.1], source="treasury", field="yield", unit="pct")}
    )  # fmt: skip
    s = macro.tv_line(spread, "2s10s", field="10Y minus 2Y yield spread, bp")
    assert s["meta"] == [["10Y minus 2Y yield spread, bp", "○ official", "treasury"]]
    assert [p["value"] for p in s["points"]] == pytest.approx([30.0, 30.0])


def test_chart_range_windows_every_series() -> None:
    from app.components import macro

    bars = _bars([1.0] * 400)
    assert len(macro.window(bars, "3M")) == 92
    assert len(macro.window(bars, "All")) == 400
    assert macro.DEFAULT_RANGE in macro.RANGES


def test_rebased_compare_rows_keep_provenance_columns() -> None:
    """The compare payload of Markets (T36 rule, now TradingView) keeps its provenance."""
    from app.components import chart

    days = pd.to_datetime([date(2026, 11, 2) + timedelta(days=i) for i in range(5)])
    bars = pd.DataFrame(
        {"d": days, "close": [10.5, 11.5, 12.5, 13.5, 14.5], "tier": 2, "source": "yahoo",
         "field": "close"}
    )  # fmt: skip
    long = chart.rebased(bars, bars.assign(source="stooq", tier=3), "A", "B")
    assert {"field_text", "tier_text", "source"} <= set(long.columns)
    assert "rebased to 100 on 02 Nov 2026" in long["field_text"].iloc[0]


def test_correlation_joins_levels_before_differencing() -> None:
    """A day missing from one series must not pair a two-day change with a one-day one."""
    from app.components.macro import correlation

    n = 45
    a_vals = [100.0 + (5 if i % 2 else 0) + i * 0.01 for i in range(n)]
    a = _bars(a_vals)
    # b tracks a exactly, but every third day is missing from b
    b = _bars(a_vals).iloc[[i for i in range(n) if i % 3 != 1]].reset_index(drop=True)
    corr = correlation(a, b, date(2026, 9, 1))
    assert corr is not None
    assert corr[0] == pytest.approx(1.0)  # differencing first gives about 0.70 here
    assert corr[1] == len(b) - 1


def test_page_reads_the_two_year_history(run_macro: RunMacro) -> None:
    from datetime import datetime

    at = run_macro("hosted", rows=macro_rows(520, 100))
    cap = next(c.value for c in at.caption if c.value.startswith("Daily 2s10s spread"))
    start = re.search(r"(\d{1,2} \w{3} \d{4}) to \d{1,2} \w{3} \d{4}\.$", cap)
    assert start is not None, cap
    first = datetime.strptime(start.group(1), "%d %b %Y").date()
    assert (FRI - first).days > 700  # beyond BAR_DAYS (400): the T53 load shows


def _fixed_rows() -> list[dict[str, Any]]:
    """Known values: 10Y rises 1bp a business day, 2Y is flat, gold steps from 2,000 to 2,100
    after 14 Oct, QQQ is SPY doubled and HY OAS moves against SPY."""
    tsy = {"source": "treasury", "dataset": "par_curve", "field": "yield", "unit": "pct"}
    rows: list[dict[str, Any]] = []
    for i, d in enumerate(business_days(60)):
        zig = 5.0 if i % 2 else 0.0
        spy = 500.0 + zig + i * 0.5
        rows += [
            daily("UST_10Y", d, round(4.00 + 0.01 * i, 4), **tsy),
            daily("UST_2Y", d, 4.00, **tsy),
            daily(
                "GOLD_F",
                d,
                2000.0 if d <= date(2026, 10, 14) else 2100.0,
                tier=2,
                source="yahoo",
                dataset="history",
            ),
            daily("SPY", d, spy),
            daily("QQQ", d, spy * 2),
            daily(
                "HY_OAS",
                d,
                round(3.00 - zig / 100, 4),
                source="fred",
                dataset="series",
                field="rate",
                unit="pct",
            ),
        ]
    return rows


def test_fixed_values_on_the_page(run_macro: RunMacro) -> None:
    at = run_macro("hosted", rows=_fixed_rows(), base=False)
    text = page(at)
    row10, row2 = row(at, "10Y"), row(at, "2Y")
    assert '<span class="db-val db-up">+5bp</span>' in row10  # vs 1W: 5 days x 1bp
    assert '<span class="db-val db-up">+22bp</span>' in row10  # vs 1M: 22 days
    assert '<span class="db-val db-flat">0bp</span>' in row2
    gold = next(c for c in FIG.findall(text) if "since the close of 14 Oct 2026" in c)
    assert '<span class="db-val db-up">+5.0%</span>' in gold
    cells = FIG.findall(text)
    spy_qqq = next(c for c in cells if "SPY vs QQQ" in c)
    assert '<span class="db-val">+1.00</span>' in spy_qqq
    spy_hy = next(c for c in cells if "SPY vs HY OAS" in c)
    assert re.search(r'<span class="db-val">−0\.9\d|<span class="db-val">−1\.00', spy_hy)


# ---------------------------------------------------------------------------
# T59: in-session navigation, caveat words once, no full-reload links
# ---------------------------------------------------------------------------


def _qp(at: AppTest, key: str) -> str:
    value = at.query_params[key]
    return value[0] if isinstance(value, list) else value


def _chart_name(at: AppTest) -> str:
    m = re.search(r'<span class="db-ch-name">([^<]*)</span>', page(at))
    assert m is not None
    return m.group(1)


def test_a_name_opens_the_instrument_on_markets_in_session(
    run_home: Callable[..., AppTest],
) -> None:
    """Carry-over 1: no ``<a target="_self">``; a click selects the instrument on Markets in
    the same session, and Markets' kept selection brings it back after another page."""
    at = run_home("hosted", rows=monday_rows() + macro_rows(60, 12))
    at.session_state["probe"] = "still here"  # gone if the click started a new session
    at.switch_page("pages/2_Macro.py").run()
    assert not at.exception
    assert 'target="_self"' not in page(at)
    at.button(key=mx("curve", "UST_2Y")).click().run()
    assert not at.exception
    assert _qp(at, "id") == "UST_2Y"
    assert _chart_name(at) == "2Y"
    assert at.session_state["probe"] == "still here"
    assert at.session_state["db-keep-id"] == "UST_2Y"
    at.switch_page("pages/2_Macro.py").run()  # Markets, then Macro, then Markets again
    at.switch_page("Home.py").run()  # AppTest names the default page by the router
    assert not at.exception
    assert _chart_name(at) == "2Y"


def test_macro_uses_markets_keep_key() -> None:
    from app.components import macro

    src = (REPO / "app" / "views" / "markets.py").read_text(encoding="utf-8")
    assert f'KEEP_ID, KEEP_RNG, KEEP_STYLE = "{macro.MARKETS_KEEP_ID}"' in src
    macro_src = (REPO / "app" / "pages" / "2_Macro.py").read_text(encoding="utf-8")
    assert "st.switch_page(Home.pages()[0]" in macro_src  # the router's Markets page object


def test_chart_range_is_kept_across_a_visit(run_home: Callable[..., AppTest]) -> None:
    at = run_home("hosted", rows=monday_rows() + macro_rows(60, 12))
    at.switch_page("pages/2_Macro.py").run()
    at.segmented_control(key="mx-rng").set_value("3M").run()
    at.switch_page("Home.py").run()  # AppTest names the default page by the router
    at.switch_page("pages/2_Macro.py").run()
    assert not at.exception
    assert at.segmented_control(key="mx-rng").value == "3M"


def _cot_row(iid: str, flags: tuple[str, ...]) -> Any:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    now = datetime(2026, 11, 10, 20, tzinfo=UTC)
    quals = tuple(f"{f}: synthetic" for f in flags if f != "proxy")
    return SimpleNamespace(
        instrument_id=iid, tier=3, as_of_text="10 Nov", available=True,
        is_proxy="proxy" in flags, qualifiers=quals, value_text="240,000 contracts",
        change_text="+12,000 contracts", basis="previous weekly value",
        change=SimpleNamespace(last=SimpleNamespace(source="cftc", as_of=now, field="close",
                                                    dataset="cot")),
    )  # fmt: skip


def _visible(html: str) -> str:
    html = re.sub(r'<span class="db-sr[^"]*"[^>]*>.*?</span>', "", html, flags=re.S)
    html = re.sub(r'<span class="db-tip"[^>]*>.*?</span></span>', "</span>", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)


def test_cftc_strip_shows_each_caveat_word_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Carry-over 2: the strip printed its caveat words beside the value and the change. Each
    word is now visible once, and the later figures still name it in their accessible label."""
    from datetime import UTC, datetime

    from app.components import macro, panels

    monkeypatch.setattr(panels, "field_label", lambda last: "net speculative position")
    net = _cot_row("COT_GC_NET", ("fallback",))
    oi = _cot_row("COT_GC_OI", ("fallback",))
    html = macro.cot_card(net, oi, "Gold (COMEX)", datetime(2026, 11, 16, 12, tzinfo=UTC))
    shown = _visible(html)
    assert len(re.findall(r"\bfallback\b", shown)) == 1
    labels = re.findall(r'class="db-prov[^"]*"[^>]*aria-label="([^"]*)"', html)
    assert len(labels) == 3  # value, change and open interest each keep their glyph
    assert all("fallback" in label for label in labels)


def test_proxy_instruments_say_proxy_and_gld_is_named(run_macro: RunMacro) -> None:
    """Review round 1, minor 3: SPY (an ETF proxy) shows "proxy" beside its heatmap figures,
    and when gold comes from GLD the row, the strip and the chart name GLD as a proxy."""
    rows = [
        {**r, "instrument_id": "GLD"} if r["instrument_id"] == "GOLD_F" else r
        for r in macro_rows(120, 12)
    ]
    at = run_macro("local", rows=rows)
    assert not at.exception
    spy = row(at, "<b>SPY</b>")
    assert spy.count('class="db-flag">proxy<') >= 5  # every correlation printed for SPY
    labels = re.findall(r'class="db-prov[^"]*"[^>]*aria-label="([^"]*)"', spy)
    assert labels
    assert all("proxy" in label for label in labels)
    gld = row(at, "<b>GLD</b>")  # not "Gold": the ETF stands in for it
    assert 'class="db-flag">proxy<' in gld
    text = page(at)
    assert "GLD (gold ETF, proxy)" in text
    assert "<b>Gold</b>" not in text
    ten = row(at, "<b>10Y</b>")  # not a proxy: no word beside its own figures ...
    cells = re.findall(
        r'<span class="db-mx-heatc".*?</span></span>(?:<span class="db-flags">.*?</span></span>)?',
        ten,
        flags=re.S,
    )
    assert cells
    plain_pairs = [c for c in cells if "SPY" not in c and "GLD" not in c]
    assert plain_pairs
    assert not any("db-flag" in c for c in plain_pairs)  # ... unless the pair has a proxy


def _strip_cell(at: AppTest, label: str) -> str | None:
    """The gold panel's strip cell under ``label`` (its figure markup), or None."""
    m = re.search(
        rf'<div class="db-mx-cell"><span class="db-hz-label">{re.escape(label)}</span>'
        r"(.*?)</div>(?=<div class=\"db-mx-cell\"|</div>)",
        page(at),
        flags=re.S,
    )
    return m.group(1) if m else None


def test_gold_change_label_follows_the_gold_series(run_macro: RunMacro) -> None:
    """PR #90 round 2 follow-up (T60B): the 1M change reads "GLD vs 1M", with "proxy" visible
    beside it, when gold comes from GLD; "Gold vs 1M" without the word for gold futures."""
    gld_rows = [
        {**r, "instrument_id": "GLD"} if r["instrument_id"] == "GOLD_F" else r
        for r in macro_rows(120, 12)
    ]
    gld = run_macro("local", rows=gld_rows)
    assert not gld.exception
    cell = _strip_cell(gld, "GLD vs 1M")
    assert cell is not None
    assert re.search(r"\bproxy\b", _visible(cell))
    assert _strip_cell(gld, "Gold vs 1M") is None
    fut = run_macro("local")
    cell = _strip_cell(fut, "Gold vs 1M")
    assert cell is not None
    assert "proxy" not in cell
    assert _strip_cell(fut, "GLD vs 1M") is None


# ---------------------------------------------------------------------------
# T70: implied volatility across assets
# ---------------------------------------------------------------------------

IVOL = ("VIX · S&amp;P 500", "GVZ · Gold", "OVX · Oil", "VVIX · VIX", "SKEW · S&amp;P tail")


def _daily_bars(values: list[float], end: date = FRI, **kw: Any) -> pd.DataFrame:
    """Bars on the last ``len(values)`` weekdays up to ``end`` (SYNTHETIC values)."""
    return _bars(values, **kw).assign(d=pd.to_datetime(business_days(len(values), end)))


def test_implied_vol_panel_shows_every_index(run_macro: RunMacro) -> None:
    at = run_macro("hosted", rows=macro_rows(280, 12))
    assert not at.exception
    text = page(at)
    assert "Implied volatility across assets · beside realised" in text
    assert [tab.label for tab in at.tabs][:2] == ["VIX term structure", "Across assets"]
    for name in IVOL:
        r = row(at, name)
        assert r.count('class="db-fig"') >= 4, name  # level, 1W, 1M, 1Y percentile
    for name in IVOL[:4]:  # each implied vol sits beside its underlying's realised vol
        assert "20-day realised volatility of" in row(at, name), name
    assert "20-day realised volatility of S&amp;P 500 e-mini futures" in row(at, IVOL[0])
    assert "20-day realised volatility of gold futures" in row(at, IVOL[1])
    assert "20-day realised volatility of WTI crude futures" in row(at, IVOL[2])
    assert "20-day realised volatility of VIX daily closes" in row(at, IVOL[3])
    assert "not a volatility" in row(at, IVOL[4])  # SKEW has no realised counterpart
    assert at.button(key=mx("ivol", "OVX")).label == "Open OVX · Oil on Markets"
    cap = next(c.value for c in at.caption if c.value.startswith("Cboe implied volatility"))
    assert "cboe" in cap
    assert "13 Nov 2026" in cap


def test_a_missing_index_shows_no_data_never_zero(run_macro: RunMacro) -> None:
    rows = [r for r in macro_rows(280, 12) if r["instrument_id"] not in ("OVX", "VVIX")]
    at = run_macro("hosted", rows=rows)
    assert not at.exception
    for name in ("OVX · Oil", "VVIX · VIX"):
        with pytest.raises(AssertionError):
            row(at, name)  # no data: the row opens nothing, so it has no button ...
    text = page(at)
    for name in ("OVX · Oil", "VVIX · VIX"):  # ... but it is there, saying so
        m = re.search(rf'<span class="db-mx-name">{re.escape(name)}</span>(.*?)</div>', text)
        assert m is not None, name
        cells = m.group(1)
        assert "no data" in cells
        assert not re.search(r'db-val[^"]*">[+−]?0(\.0+)?<', cells)  # never a zero
    # OVX's underlying is stored, so its realised vol still shows; VVIX's is VIX itself
    assert "20-day realised volatility of WTI" in re.search(
        r"OVX · Oil</span>(.*?)</div>", text
    ).group(1)  # type: ignore[union-attr]


def test_implied_vol_with_nothing_stored() -> None:
    from app.components.macro import implied_vol

    panel = implied_vol({})
    assert panel.table is not None
    assert [iid for iid, _, _ in panel.table.rows] == ["", "", "", "", ""]
    assert all("no data" in html for _, _, html in panel.table.rows)
    assert "0.00" not in "".join(html for _, _, html in panel.table.rows)
    assert panel.caption == ""


def test_percentile_uses_only_stored_closes_of_the_past_year() -> None:
    from app.components.macro import PCTILE_DAYS, percentile, point

    # SYNTHETIC: 300 weekdays (over a year) of 1, 2, ..., 300; the oldest ~40 fall outside
    frame = _daily_bars([float(v) for v in range(1, 301)])
    p = point(frame)
    assert p is not None
    assert p.value == 300.0
    got = percentile(frame, p)
    assert got is not None
    rank, win = got
    start = p.d - timedelta(days=PCTILE_DAYS)
    assert win["d"].dt.date.min() > start  # nothing older than a year
    assert len(win) == len(frame[frame["d"].dt.date > start])
    assert rank == pytest.approx((len(win) - 0.5) / len(win) * 100)  # the year's high
    # a far older, higher close cannot move it: only the past year counts
    older = pd.concat(
        [_daily_bars([999.0], end=frame["d"].iloc[0].date() - timedelta(days=3)), frame]
    )
    assert percentile(older, p)[0] == rank  # type: ignore[index]
    # a stored low today ranks at the bottom; ties count half
    low = frame.assign(close=frame["close"].where(frame["d"] != frame["d"].iloc[-1], 0.5))
    lp = point(low)
    assert lp is not None
    assert percentile(low, lp)[0] == pytest.approx(0.5 / len(win) * 100)  # type: ignore[index]
    flat = frame.assign(close=7.0)
    fp = point(flat)
    assert fp is not None
    assert percentile(flat, fp)[0] == pytest.approx(50.0)  # type: ignore[index]


def test_percentile_needs_a_year_of_history() -> None:
    from app.components.macro import IMPLIED, implied_vol, percentile, point

    short = _daily_bars([20.0 + i % 3 for i in range(120)])  # about six months
    p = point(short)
    assert p is not None
    assert percentile(short, p) is None
    bars = {iid: short for iid, _, _ in IMPLIED}
    panel = implied_vol(bars)
    assert panel.table is not None
    assert all("needs 1Y" in html for _, _, html in panel.table.rows)


def test_realised_vol_matches_the_tearsheet() -> None:
    """One realised volatility per market (P-026): the panel's figure is the tearsheet's."""
    import math as _math
    import random

    from app.components import tearsheet
    from app.components.macro import realised_vol

    rng = random.Random(70)
    vals, v = [], 5600.0
    for _ in range(60):
        v *= 1 + rng.gauss(0, 0.01)
        vals.append(round(v, 2))
    frame = _daily_bars(vals, unit="USD", source="yahoo", tier=2)
    got = realised_vol(frame)
    assert got is not None
    vol, used, skipped = got
    want = float(tearsheet._moves(frame).tail(tearsheet.VOL_DAYS).std()) * _math.sqrt(252)
    assert vol == pytest.approx(want)
    assert len(used) == tearsheet.VOL_DAYS + 1
    assert not skipped
    # a hole of more than five business days: the move across it is left out, as there
    holed = frame.drop(index=range(45, 52)).reset_index(drop=True)
    got = realised_vol(holed)
    assert got is not None
    want = float(tearsheet._moves(holed).tail(tearsheet.VOL_DAYS).std()) * _math.sqrt(252)
    assert got[0] == pytest.approx(want)
    assert got[2]  # and the figure says so
    assert realised_vol(frame.head(20)) is None  # 19 moves are not 20-day volatility


def test_realised_falls_back_to_the_proxy_and_says_so() -> None:
    from app.components.macro import implied_vol, mark_proxies

    vals = [100.0 + (i % 5) for i in range(40)]
    bars = mark_proxies(
        {"GVZ": _daily_bars(vals), "GLD": _daily_bars(vals, unit="USD", source="yahoo", tier=2)},
        frozenset({"GLD"}),
    )
    panel = implied_vol(bars)
    assert panel.table is not None
    gvz = next(html for iid, _, html in panel.table.rows if iid == "GVZ")
    assert "realised volatility of GLD daily closes" in gvz
    assert 'class="db-flag">proxy<' in gvz


def test_implied_vol_hosted_never_reads_tier1(run_macro: RunMacro) -> None:
    """Hosted mode shows only the tiers it allows: with ES futures absent, the S&P's realised
    volatility would come from tier-1 SPY bars, which hosted mode never reads."""
    rows = [r for r in _tier1_only_spy() if r["instrument_id"] != "ES_F"]
    hosted = row(run_macro("hosted", rows=rows, base=False), IVOL[0])
    assert "alpaca" not in hosted
    assert 'data-tier="1"' not in hosted
    assert "no S&amp;P 500 e-mini futures or SPY closes" in hosted  # tier-1 SPY is not read
    local = row(run_macro("local", rows=rows, base=False), IVOL[0])
    assert 'data-tier="1"' in local
    assert "alpaca" in local
    assert "realised volatility of SPY daily closes" in local
