# ruff: noqa: PT018
"""Cboe OVX and VVIX (card T70, P-026): two more single-value Cboe files, like GVZ and SKEW.

No network. ``OVX_History.csv`` and ``VVIX_History.csv`` under tests/fixtures/synthetic/cboe are
SYNTHETIC FIXTURES: the header (``DATE,OVX``, ``DATE,VVIX``) is the one the owner's probe saw on
2026-12-02 (docs/sources/cboe.md), every value is invented. Store rows below come from those
fixtures through the real parser.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from deskbrief.checks.freshness import FreshnessCheck
from deskbrief.checks.validity import find_violations
from deskbrief.config import Config, load_config
from deskbrief.models import DQStatus, FetchRequest, JobKind, RawResponse, RunContext, Trigger
from deskbrief.report.model import BriefModel
from deskbrief.schemas import validate
from deskbrief.sources.base import ParseError
from deskbrief.sources.cboe import DATASET, SYMBOL_SPECS, CboeSource, url_for
from deskbrief.store.duck import connect
from deskbrief.store.local import LocalBackend
from deskbrief.timeutil import et_to_utc
from weekly_synth import ctx_at, write

ROOT = Path(__file__).resolve().parents[3]
FIX = ROOT / "tests" / "fixtures" / "synthetic" / "cboe"
T70 = ("OVX", "VVIX")
#: newest close in each synthetic fixture (11/18/2026), invented
NEWEST = {"OVX": 36.3, "VVIX": 103.5}
TARGET = date(2026, 11, 18)
NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
THU = date(2026, 11, 19)
AT = et_to_utc(THU, "08:00")


@pytest.fixture(scope="module")
def config() -> Config:
    return load_config(ROOT / "config.yaml")


@pytest.fixture
def src(config: Config) -> CboeSource:
    return CboeSource(config)


def ctx_for(config: Config, job: JobKind = JobKind.EOD) -> RunContext:
    return RunContext(
        run_id="r1", job=job, trigger=Trigger.SCHEDULE, target_date=TARGET, now_utc=NOW,
        git_sha="abc", config_hash="h", config=config, store=object(),  # type: ignore[arg-type]
    )  # fmt: skip


def raw_for(symbol: str, body: bytes, params: dict[str, str] | None = None) -> RawResponse:
    req = FetchRequest(
        "cboe", DATASET, params=params if params is not None else {"lookback_days": "10"},
        symbols=(symbol,), target_date=TARGET,
    )  # fmt: skip
    return RawResponse(
        request=req, fetch_id="F", requested_at=NOW, responded_at=NOW, http_status=200,
        content_type="text/csv", body=body, error=None,
    )  # fmt: skip


def fixture(symbol: str) -> bytes:
    return (FIX / f"{symbol}_History.csv").read_bytes()


# --- config and layout ----------------------------------------------------------------------


def test_ovx_is_cboe_only_like_skew(config: Config) -> None:
    """^OVX on Yahoo has no intraday bars (probe 2026-12-02), so it has no quote feed."""
    inst = config.instrument("OVX")
    assert (inst.asset_class, inst.kind, inst.unit) == ("vol", "index", "index_pts")
    assert [(f.source, f.dataset, f.symbol, f.tier) for f in inst.feeds] == [
        ("cboe", DATASET, "OVX", 3)
    ]


def test_vvix_has_the_cboe_close_and_a_yahoo_quote(config: Config) -> None:
    """^VVIX ticks through the session on Yahoo (probe 2026-12-02), like ^VIX9D (T55)."""
    inst = config.instrument("VVIX")
    assert (inst.asset_class, inst.kind, inst.unit) == ("vol", "index", "index_pts")
    assert {(f.source, f.dataset, f.symbol, f.tier) for f in inst.feeds} == {
        ("yahoo", "quote", "^VVIX", 2),
        ("cboe", DATASET, "VVIX", 3),
    }


@pytest.mark.parametrize("symbol", T70)
def test_layout_matches_the_owners_probe(symbol: str) -> None:
    spec = SYMBOL_SPECS[symbol]
    assert spec.header == ("DATE", symbol)
    assert spec.value_column == symbol
    lines = fixture(symbol).decode().splitlines()
    assert lines[0].startswith("# SYNTHETIC FIXTURE")
    assert lines[1] == f"DATE,{symbol}"


@pytest.mark.parametrize("symbol", T70)
def test_planned_daily_and_in_the_history_range(
    src: CboeSource, config: Config, symbol: str
) -> None:
    daily = {r.symbols[0]: r for r in src.plan(JobKind.EOD, ctx_for(config))}
    assert daily[symbol].params == {"lookback_days": "10"}
    ranged = src.plan_range(date(2024, 12, 2), TARGET, ctx_for(config, JobKind.HISTORY))
    assert symbol in {r.symbols[0] for r in ranged}
    assert url_for(symbol).endswith(f"/daily_prices/{symbol}_History.csv")


# --- parse ----------------------------------------------------------------------------------


@pytest.mark.parametrize("symbol", T70)
def test_each_fixture_parses_with_the_card_labels(
    src: CboeSource, config: Config, symbol: str
) -> None:
    df = src.parse(raw_for(symbol, fixture(symbol)))
    validate("parsed_observations", df)
    assert len(df) == 5  # the old first row is outside the 10-day window
    assert set(df["instrument_id"]) == {symbol} and set(df["symbol"]) == {symbol}
    assert set(df["field"]) == {"close"} and set(df["interval"]) == {"1d"}
    assert set(df["unit"]) == {"index_pts"} and set(df["tier"]) == {3}
    newest = df.sort_values("as_of").iloc[-1]
    assert newest["value"] == pytest.approx(NEWEST[symbol])
    assert newest["as_of"] == pd.Timestamp("2026-11-18 05:00", tz="UTC")  # 00:00 EST (P-006)
    assert find_violations(df, config.checks.validity).empty


@pytest.mark.parametrize("symbol", T70)
def test_backfill_without_window_reads_every_row(src: CboeSource, symbol: str) -> None:
    assert len(src.parse(raw_for(symbol, fixture(symbol), {}))) == 6


@pytest.mark.parametrize(("symbol", "other"), [("OVX", "VVIX"), ("VVIX", "GVZ"), ("OVX", "VIX")])
def test_a_file_with_another_symbols_layout_raises(
    src: CboeSource, symbol: str, other: str
) -> None:
    with pytest.raises(ParseError, match=f"not {symbol}_History.csv"):
        src.parse(raw_for(symbol, fixture(other)))


@pytest.mark.parametrize(
    "body",
    [
        b"DATE,OVX\n11/18/2026,n/a\n",
        b"DATE,OVX\n11/18/2026,nan\n",
        b"DATE,OVX\n11/18/2026,36.3,1\n",
        b"DATE,OVX\n11/17/2026,34.9\n11/18/2026,36.",
        b"<!DOCTYPE html><html><body>Access Denied</body></html>",
    ],
)
def test_malformed_ovx_raises(src: CboeSource, body: bytes) -> None:
    with pytest.raises(ParseError):
        src.parse(raw_for("OVX", body))


# --- end to end: store -> freshness, report model and dashboard -----------------------------


def _obs(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Each close becomes visible at 20:30 ET on its own date (invented, after the 20:00 due)."""
    out = []
    for r in df.to_dict("records"):
        day = r["as_of"].tz_convert("America/New_York").date()
        out.append(
            {**r, "run_id": "R1", "ingested_at": et_to_utc(day, "20:30"), "parser_version": "2",
             "fetch_id": f"F-{r['symbol']}-{day:%Y%m%d}"}
        )  # fmt: skip
    return out


@pytest.fixture
def store(tmp_path: Path, src: CboeSource, config: Config) -> LocalBackend:
    s = LocalBackend(tmp_path / "data")
    rows: list[dict[str, Any]] = []
    for symbol in T70:
        rows += _obs(src.parse(raw_for(symbol, fixture(symbol))))
    write(s, config, rows)
    return s


def test_report_model_shows_each_index_in_the_vol_section(
    store: LocalBackend, config: Config
) -> None:
    model = BriefModel.from_store(connect(store, config), config, THU, AT)
    where = {r.instrument_id: (s.asset_class, r) for s in model.sections for r in s.rows}
    for symbol in T70:
        section, row = where[symbol]
        assert section == "vol", symbol
        assert row.available, symbol
        assert row.value == pytest.approx(NEWEST[symbol]), symbol


@pytest.mark.parametrize("symbol", T70)
def test_dashboard_bars(store: LocalBackend, config: Config, symbol: str) -> None:
    from app.components import data

    bars = data.build_bars(connect(store, config), AT, symbol, frozenset({1}))
    assert len(bars) == 5
    assert set(bars["tier"]) == {3} and set(bars["source"]) == {"cboe"}


def test_freshness_covers_the_new_files(store: LocalBackend, config: Config) -> None:
    ctx = ctx_at(config, store, et_to_utc(TARGET, "21:00"))  # after expected_by_et 20:00
    results = [
        r for r in FreshnessCheck().evaluate(ctx, connect(store, config)) if r.source == "cboe"
    ]
    assert results and all(r.status is DQStatus.PASS for r in results), results
