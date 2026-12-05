"""T74 (P-027, P-029): Yahoo records the dated contract behind each continuous future.

yfinance is replaced by a fake; no network. SYNTHETIC FIXTURE: every contract code here is
invented (``EXH99``, ``EXM99``); no real code or price appears.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from deskbrief.config import Config, load_config
from deskbrief.models import FetchRequest, FetchStatus, JobKind, RawResponse, RunContext, Trigger
from deskbrief.schemas import columns
from deskbrief.sources import yahoo
from deskbrief.sources.base import ParseError
from deskbrief.sources.tables import TABLE_LINEAGE_COLUMNS, is_table_source, table_of
from deskbrief.sources.yahoo import CONTRACT_DATASET, CONTRACT_FIELD, YahooSource

T0 = datetime(2026, 11, 16, 11, 15, tzinfo=UTC)  # Mon 06:15 ET
FUTURES = {"ES=F": "ES_F", "CL=F": "WTI", "BZ=F": "BRENT", "GC=F": "GOLD_F"}


class FakeYF:
    """``yfinance`` stand-in: ``Ticker(sym).info`` from a dict; counts ``info`` reads."""

    __version__ = "9.9.9"

    def __init__(self) -> None:
        self.config = SimpleNamespace(debug=SimpleNamespace(hide_exceptions=True))
        self.info: dict[str, dict[str, Any]] = {}
        self.raises: dict[str, Exception] = {}
        self.info_reads: list[str] = []

    def Ticker(self, symbol: str) -> Any:  # noqa: N802 - mirrors yfinance
        outer = self

        class _T:
            @property
            def info(self) -> dict[str, Any]:
                outer.info_reads.append(symbol)
                if symbol in outer.raises:
                    raise outer.raises[symbol]
                return outer.info.get(symbol, {})

            def history(self, **_: Any) -> pd.DataFrame:
                raise AssertionError("the contract request must not read history")

        return _T()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeYF:
    f = FakeYF()
    monkeypatch.setattr(yahoo, "yf", f)
    return f


@pytest.fixture
def config() -> Config:
    return load_config()


class Bucket:
    def __init__(self) -> None:
        self.n = 0

    def acquire(self) -> None:
        self.n += 1


def make(config: Config, now: datetime = T0) -> YahooSource:
    return YahooSource(config, sleep=lambda _: None, now=lambda: now)


def ctx(config: Config, job: JobKind) -> RunContext:
    return RunContext(
        run_id="r1",
        job=job,
        trigger=Trigger.MANUAL,
        target_date=date(2026, 11, 16),
        now_utc=T0,
        git_sha="x",
        config_hash="y",
        config=config,
        store=None,  # type: ignore[arg-type]
    )


def request(symbols: tuple[str, ...] = tuple(FUTURES)) -> FetchRequest:
    return FetchRequest(source="yahoo", dataset=CONTRACT_DATASET, symbols=symbols)


def raw(payload: dict[str, Any], symbols: tuple[str, ...] = tuple(FUTURES)) -> RawResponse:
    return RawResponse(
        request=request(symbols),
        fetch_id="f1",
        requested_at=T0,
        responded_at=T0,
        http_status=200,
        content_type="application/json",
        body=json.dumps({"dataset": CONTRACT_DATASET, "symbols": payload}).encode(),
    )


# ---------------------------------------------------------------------------------------------
# plan: morning and eod only, the history symbols of kind: future
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("job", [JobKind.MORNING, JobKind.EOD])
def test_morning_and_eod_plan_one_contract_request_for_the_futures(
    config: Config, job: JobKind
) -> None:
    reqs = [r for r in make(config).plan(job, ctx(config, job)) if r.dataset == CONTRACT_DATASET]
    assert len(reqs) == 1
    assert set(reqs[0].symbols) == set(FUTURES)
    assert reqs[0].params == {}
    # derived from the history feeds of futures, not from a feed of its own
    assert not config.feed_index("yahoo", CONTRACT_DATASET)
    kinds = {config.feed_index("yahoo", "history")[s][0].kind for s in reqs[0].symbols}
    assert kinds == {"future"}


@pytest.mark.parametrize("job", [JobKind.INTRADAY, JobKind.BACKFILL, JobKind.REBUILD])
def test_other_jobs_plan_no_contract_request(config: Config, job: JobKind) -> None:
    assert all(r.dataset != CONTRACT_DATASET for r in make(config).plan(job, ctx(config, job)))


def test_history_run_plans_no_contract_request(config: Config) -> None:
    reqs = make(config).plan_range(
        date(2026, 1, 2), date(2026, 11, 13), ctx(config, JobKind.BACKFILL)
    )
    assert [r.dataset for r in reqs] == ["history"]


def test_no_futures_in_config_means_no_request(config: Config) -> None:
    insts = tuple(i for i in config.instruments if i.kind != "future")
    cfg = config.model_copy(update={"instruments": insts})
    plan = make(cfg).plan(JobKind.MORNING, ctx(cfg, JobKind.MORNING))
    assert all(r.dataset != CONTRACT_DATASET for r in plan)


# ---------------------------------------------------------------------------------------------
# fetch: one info read (one token) per future; the field is kept in raw
# ---------------------------------------------------------------------------------------------


def test_fetch_keeps_the_code_in_raw_one_token_per_future(config: Config, fake: FakeYF) -> None:
    fake.info = {s: {CONTRACT_FIELD: "EXH99", "quoteType": "FUTURE"} for s in FUTURES}
    fake.info["GC=F"] = {"quoteType": "FUTURE"}  # Yahoo names no contract
    src = make(config)
    bucket = Bucket()
    src._bucket = bucket  # type: ignore[assignment]
    resp = src.fetch(request(), http=None)  # type: ignore[arg-type]
    assert resp.error is None
    assert resp.http_status == 200
    assert resp.status is None
    assert resp.url_redacted == "yfinance://futures_contract"
    body = json.loads(resp.body)
    assert body["symbols"]["ES=F"] == {CONTRACT_FIELD: "EXH99"}
    assert body["symbols"]["GC=F"] == {CONTRACT_FIELD: None}
    assert sorted(fake.info_reads) == sorted(FUTURES)
    assert bucket.n == len(FUTURES)
    assert fake.config.debug.hide_exceptions is True  # restored


def test_fetch_isolates_a_failing_symbol(config: Config, fake: FakeYF) -> None:
    fake.info = {"ES=F": {CONTRACT_FIELD: "EXH99"}}
    fake.raises = {"CL=F": RuntimeError("Too Many Requests")}
    resp = make(config).fetch(request(("ES=F", "CL=F")), http=None)  # type: ignore[arg-type]
    body = json.loads(resp.body)
    assert resp.error is None
    assert "error" in body["symbols"]["CL=F"]


def test_fetch_where_every_symbol_fails_is_an_error(config: Config, fake: FakeYF) -> None:
    fake.raises = {s: RuntimeError("blocked") for s in FUTURES}
    resp = make(config).fetch(request(), http=None)  # type: ignore[arg-type]
    assert resp.http_status is None
    assert resp.error is not None


def test_all_null_codes_are_an_answer_not_an_outage(config: Config, fake: FakeYF) -> None:
    fake.info = {s: {"quoteType": "FUTURE"} for s in FUTURES}
    resp = make(config).fetch(request(), http=None)  # type: ignore[arg-type]
    assert resp.error is None
    assert resp.status != FetchStatus.EMPTY


# ---------------------------------------------------------------------------------------------
# parse: no observations; parse_table: one row per future that answered
# ---------------------------------------------------------------------------------------------


def test_is_a_table_source_for_the_contract_dataset_only(config: Config) -> None:
    src = make(config)
    assert is_table_source(src)
    assert table_of(src, request()) == "futures_contracts"
    for ds in ("quote", "history", "daily_fallback"):
        assert table_of(src, FetchRequest(source="yahoo", dataset=ds)) is None


def test_parse_returns_no_observations(config: Config) -> None:
    df = make(config).parse(raw({"ES=F": {CONTRACT_FIELD: "EXH99"}}))
    assert df.empty
    assert list(df.columns) == list(columns("parsed_observations"))


def test_parse_table_rows(config: Config) -> None:
    payload = {
        "ES=F": {CONTRACT_FIELD: "EXH99"},
        "CL=F": {CONTRACT_FIELD: None},  # answered, no code: a null row
        "BZ=F": {"error": "RuntimeError: blocked"},  # unknown: no row
        "SPY": {CONTRACT_FIELD: "EXM99"},  # not a configured future: raw only
    }
    df = make(config).parse_table(raw(payload, tuple(payload)))
    expected = [c for c in columns("futures_contracts") if c not in TABLE_LINEAGE_COLUMNS]
    assert sorted(df.columns) == sorted(expected)
    rows = {r["symbol"]: r for r in df.to_dict("records")}
    assert set(rows) == {"ES=F", "CL=F"}
    assert rows["ES=F"]["instrument_id"] == "ES_F"
    assert rows["ES=F"]["contract"] == "EXH99"
    assert rows["CL=F"]["instrument_id"] == "WTI"
    assert rows["CL=F"]["contract"] is None or pd.isna(rows["CL=F"]["contract"])
    assert set(df["source"]) == {"yahoo"}
    assert set(df["dataset"]) == {CONTRACT_DATASET}


@pytest.mark.parametrize("bad", ["", "  ", 7])
def test_parse_table_rejects_a_bad_code(config: Config, bad: object) -> None:
    with pytest.raises(ParseError):
        make(config).parse_table(raw({"ES=F": {CONTRACT_FIELD: bad}}))


def test_parse_table_rejects_other_datasets_and_empty_bodies(config: Config) -> None:
    src = make(config)
    other = raw({})
    with pytest.raises(ParseError):
        src.parse_table(
            RawResponse(
                request=FetchRequest(source="yahoo", dataset="quote"),
                fetch_id="f1",
                requested_at=T0,
                responded_at=T0,
                http_status=200,
                content_type="application/json",
                body=other.body,
            )
        )
    with pytest.raises(ParseError):
        src.parse_table(replace(other, body=b""))
