"""The append-only ``futures_contracts`` write path (card T74, P-027).

Real ``RunBuffer``, ``Datasets`` on a ``LocalBackend`` and the real runner with the real Yahoo
adapter; only yfinance is faked. SYNTHETIC FIXTURE: every contract code is invented
(``EXH99``, ``EXM99``); no price appears.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from pipeline_fakes import FakeClock, load_test_config

from deskbrief.config import Config
from deskbrief.models import FetchRequest, JobKind, RawResponse, RunContext, Trigger
from deskbrief.pipeline import runner
from deskbrief.pipeline.clean import (
    APPEND_TABLES,
    RunBuffer,
    clean_response,
    clean_table_response,
)
from deskbrief.pipeline.jobs import JobSteps
from deskbrief.pipeline.runner import RunEnv, execute_run, make_context
from deskbrief.sources import yahoo
from deskbrief.sources.tables import table_frame
from deskbrief.sources.yahoo import CONTRACT_DATASET, CONTRACT_FIELD, YahooSource
from deskbrief.store.datasets import Datasets
from deskbrief.store.local import LocalBackend
from deskbrief.timeutil import et_date

MON = datetime(2026, 11, 23, 11, 20, tzinfo=UTC)  # Monday 06:20 ET
MON_EOD = datetime(2026, 11, 23, 22, 35, tzinfo=UTC)  # Monday 17:35 ET
FUTURES = ("ES=F", "CL=F", "BZ=F", "GC=F")


class FakeYF:
    __version__ = "9.9.9"

    def __init__(self, code: str = "EXH99") -> None:
        self.config = SimpleNamespace(debug=SimpleNamespace(hide_exceptions=True))
        self.code = code

    def Ticker(self, symbol: str) -> Any:  # noqa: N802 - mirrors yfinance
        return SimpleNamespace(info={CONTRACT_FIELD: self.code})


class ContractOnly(YahooSource):
    """The real adapter, planning only its contract-code request (the rest is not under test)."""

    def plan(self, job: JobKind, ctx: RunContext) -> list[FetchRequest]:
        return [r for r in super().plan(job, ctx) if r.dataset == CONTRACT_DATASET]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeYF:
    f = FakeYF()
    monkeypatch.setattr(yahoo, "yf", f)
    return f


def _env(tmp_path: Path, config: Config, clock: FakeClock) -> RunEnv:
    env = RunEnv(
        config=config,
        store=LocalBackend(tmp_path / "data"),
        http=None,  # type: ignore[arg-type]  # yfinance does its own HTTP (faked)
        sources=[ContractOnly(config, sleep=lambda _: None, now=clock)],
        clock=clock,
        git_sha="t74",
    )
    env.steps_for = lambda job: JobSteps()
    return env


def _run(env: RunEnv, at: datetime, job: JobKind = JobKind.MORNING, target: Any = None) -> Any:
    clock = FakeClock(at)
    env.clock = clock
    env.sources = [ContractOnly(env.config, sleep=lambda _: None, now=clock)]
    ctx = make_context(env, job, Trigger.MANUAL, target or et_date(at), at)
    return ctx, execute_run(env, ctx)


def _rows(env: RunEnv) -> pd.DataFrame:
    return Datasets(env.store).read("futures_contracts")


def _contract_raw(fetch_id: str, at: datetime) -> RawResponse:
    req = FetchRequest("yahoo", CONTRACT_DATASET, symbols=FUTURES)
    return RawResponse(req, fetch_id, at, at, 200, "application/json", b"{}")


def _fetch_rows(fetch_id: str, at: datetime, code: str = "EXH99") -> pd.DataFrame:
    """One clean fetch's rows, lineage filled, as the runner buffers them."""
    frame = table_frame(
        "futures_contracts",
        [
            {
                "instrument_id": iid,
                "source": "yahoo",
                "dataset": CONTRACT_DATASET,
                "symbol": sym,
                "contract": code,
            }
            for iid, sym in (("ES_F", "ES=F"), ("WTI", "CL=F"))
        ],
    )

    class Src:
        name, parser_version = "yahoo", "1"

        def parse_table(self, raw: RawResponse) -> pd.DataFrame:
            return frame

    res = clean_table_response(Src(), _contract_raw(fetch_id, at), "RUN-1", "futures_contracts")  # type: ignore[arg-type]
    assert res.ok, res.detail
    return res.rows


# ---------------------------------------------------------------------------------------------
# the buffer: each fetch once (T73 review: key uniqueness is checked only within one frame)
# ---------------------------------------------------------------------------------------------


def test_a_fetch_is_buffered_once_and_a_repeat_is_refused() -> None:
    buf = RunBuffer()
    rows = _fetch_rows("FETCH-1", MON)
    buf.add_table_rows("futures_contracts", rows)
    with pytest.raises(ValueError, match="already buffered"):
        buf.add_table_rows("futures_contracts", rows)
    out = buf.table_rows("futures_contracts")
    assert len(out) == len(rows) == 2
    assert not out.duplicated(subset=["instrument_id", "fetch_id"]).any()


def test_a_frame_must_hold_one_fetch() -> None:
    both = pd.concat([_fetch_rows("FETCH-1", MON), _fetch_rows("FETCH-2", MON)], ignore_index=True)
    with pytest.raises(ValueError, match="one fetch per frame"):
        RunBuffer().add_table_rows("futures_contracts", both)


def test_flush_writes_each_fetch_once_in_its_ingested_et_date(tmp_path: Path) -> None:
    store = LocalBackend(tmp_path / "data")
    ds = Datasets(store)
    cfg = load_test_config()
    ctx = RunContext(
        run_id="RUN-1",
        job=JobKind.EOD,
        trigger=Trigger.MANUAL,
        target_date=et_date(MON),
        now_utc=MON_EOD,
        git_sha="t74",
        config_hash="x",
        config=cfg,
        store=store,
    )
    buf = RunBuffer()
    buf.add_table_rows("futures_contracts", _fetch_rows("FETCH-1", MON))
    # 23:10 ET on Monday is still Monday's partition; 00:10 ET Tuesday is Tuesday's
    buf.add_table_rows("futures_contracts", _fetch_rows("FETCH-2", MON + timedelta(hours=16)))
    buf.add_table_rows("futures_contracts", _fetch_rows("FETCH-3", MON + timedelta(hours=18)))
    report = buf.flush(ds, ctx, only={"futures_contracts"})
    assert report.errors == []
    assert report.written == 2  # two ET dates, one file each
    stored = ds.read("futures_contracts")
    assert len(stored) == 6
    assert stored.groupby("fetch_id").size().to_dict() == {"FETCH-1": 2, "FETCH-2": 2, "FETCH-3": 2}
    keys = store.list("derived/futures_contracts/")
    assert sorted(k.split("/")[2] for k in keys) == ["date=2026-11-23", "date=2026-11-24"]


def test_a_duplicate_instrument_in_one_fetch_is_quarantined() -> None:
    row = {
        "instrument_id": "ES_F",
        "source": "yahoo",
        "dataset": CONTRACT_DATASET,
        "symbol": "ES=F",
        "contract": "EXH99",
    }
    frame = table_frame("futures_contracts", [row, {**row, "contract": "EXM99"}])

    class Src:
        name, parser_version = "yahoo", "1"

        def parse_table(self, raw: RawResponse) -> pd.DataFrame:
            return frame

    res = clean_table_response(Src(), _contract_raw("F", MON), "R", "futures_contracts")  # type: ignore[arg-type]
    assert res.reason == "schema_invalid"


def test_contract_partitions_flush_with_the_data_tables() -> None:
    """A lost partition degrades the run like ``events`` (it is flushed first, not failed)."""
    assert set(APPEND_TABLES) == {"futures_contracts"}
    assert "futures_contracts" in runner._FIRST_FLUSH
    assert "futures_contracts" not in runner._DATA_TABLES


def test_a_rebuild_replaying_the_raw_file_quarantines_nothing() -> None:
    cfg = load_test_config()
    raw = RawResponse(
        FetchRequest("yahoo", CONTRACT_DATASET, symbols=FUTURES),
        "F1",
        MON,
        MON,
        200,
        "application/json",
        b'{"symbols": {"ES=F": {"underlyingSymbol": "EXH99"}}}',
    )
    res = clean_response(YahooSource(cfg), raw, "REBUILD")
    assert res.ok
    assert res.observations.empty


# ---------------------------------------------------------------------------------------------
# the runner: one row per future per run; append-only across runs; none on catch-up
# ---------------------------------------------------------------------------------------------


def test_morning_and_eod_runs_each_record_one_row_per_future(tmp_path: Path, fake: FakeYF) -> None:
    cfg = load_test_config()
    env = _env(tmp_path, cfg, FakeClock(MON))
    ctx1, _m1 = _run(env, MON)
    fake.code = "EXM99"
    ctx2, _m2 = _run(env, MON_EOD, JobKind.EOD)
    rows = _rows(env)
    assert len(rows) == 2 * len(FUTURES)  # every run's rows kept
    for ctx in (ctx1, ctx2):
        mine = rows[rows["run_id"] == ctx.run_id]
        assert sorted(mine["symbol"]) == sorted(FUTURES)
        assert mine["fetch_id"].nunique() == 1
    assert set(rows[rows["run_id"] == ctx1.run_id]["contract"]) == {"EXH99"}
    assert set(rows[rows["run_id"] == ctx2.run_id]["contract"]) == {"EXM99"}
    log = Datasets(env.store).read("source_log")
    contract_log = log[log["dataset"] == CONTRACT_DATASET]
    assert sorted(contract_log["status"]) == ["ok", "ok"]
    assert sorted(contract_log["rows_parsed"]) == [len(FUTURES)] * 2


def test_a_catch_up_run_for_a_past_date_records_no_code(tmp_path: Path, fake: FakeYF) -> None:
    cfg = load_test_config()
    env = _env(tmp_path, cfg, FakeClock(MON))
    past = et_date(MON) - timedelta(days=3)
    _, manifest = _run(env, MON, target=past)
    assert _rows(env).empty
    assert any("futures_contracts not fetched" in n for n in manifest.notes)
