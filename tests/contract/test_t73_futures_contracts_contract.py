"""Contract tests for card T73 (ruling P-027): the ``futures_contracts`` table, its partition
rule, its storage layer and its DuckDB view.

Every frame below is a SYNTHETIC FIXTURE built in code. The instrument ``EXAMPLE_F``, the
continuous symbol ``EX=F`` and the contract codes ``EXH99`` / ``EXM99`` are invented.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from pandera.errors import SchemaErrors

from deskbrief import schemas
from deskbrief.config import load_config
from deskbrief.models import JobKind, RunContext, Trigger
from deskbrief.schemas import (
    FUTURES_CONTRACTS_NATURAL_KEY,
    FUTURES_CONTRACTS_SCHEMA,
    OBS_NATURAL_KEY,
    REPLACE_SCOPE,
    TABLE_SCHEMAS,
    TABLES,
    columns,
    empty_frame,
    to_frame,
    validate,
)
from deskbrief.store import backend, datasets
from deskbrief.store.backend import (
    CLEAN_CURRENT_KEY,
    CLEAN_PREFIX,
    DERIVED_PREFIX,
    TABLE_LAYER,
    table_key,
    table_prefix,
)
from deskbrief.store.datasets import PARTITION_RULES, Datasets, check_partition
from deskbrief.store.duck import DAILY_CLOSE_FIELDS, TABLE_VIEWS, connect
from deskbrief.store.local import LocalBackend

CONFIG_PATH = Path("config.yaml")

#: 06:05 ET on Tue 2026-03-10 (UTC-4 after the DST change): ET partition date 2026-03-10.
MORNING = datetime(2026, 3, 10, 10, 5, tzinfo=UTC)
#: 17:30 ET on the same day (the eod job).
EOD = datetime(2026, 3, 10, 21, 30, tzinfo=UTC)
#: 06:05 ET on Wed 2026-03-11.
NEXT_MORNING = datetime(2026, 3, 11, 10, 5, tzinfo=UTC)
PART = date(2026, 3, 10)

TABLE = "futures_contracts"

COLUMNS = {
    "instrument_id": "str",
    "source": "str",
    "dataset": "str",
    "symbol": "str",
    "contract": "str?",
    "fetch_id": "str",
    "run_id": "str",
    "ingested_at": "ts",
}


def _row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "instrument_id": "EXAMPLE_F",
        "source": "yahoo",
        "dataset": "futures_contract",
        "symbol": "EX=F",
        "contract": "EXH99",
        "fetch_id": "F1",
        "run_id": "R1",
        "ingested_at": MORNING,
    }
    row.update(over)
    return row


def _ctx(store: LocalBackend, run_id: str, target: date = PART) -> RunContext:
    return RunContext(
        run_id=run_id,
        job=JobKind.MORNING,
        trigger=Trigger.MANUAL,
        target_date=target,
        now_utc=MORNING,
        git_sha="deadbeef",
        config_hash="cafe",
        config=load_config(CONFIG_PATH),
        store=store,
    )


# ---------------------------------------------------------------------------------------------
# the schema
# ---------------------------------------------------------------------------------------------


def test_schema_pinned() -> None:
    assert TABLES[TABLE] == COLUMNS
    assert columns(TABLE) == tuple(COLUMNS)
    assert TABLE_SCHEMAS[TABLE] is FUTURES_CONTRACTS_SCHEMA


def test_natural_key_pinned() -> None:
    assert FUTURES_CONTRACTS_NATURAL_KEY == ("instrument_id", "fetch_id")


def test_rows_validate_including_a_null_contract() -> None:
    df = to_frame(TABLE, [_row(), _row(instrument_id="OTHER_F", symbol="OX=F", contract=None)])
    validate(TABLE, df)
    assert df["contract"].isna().tolist() == [False, True]
    validate(TABLE, empty_frame(TABLE))  # a run that fetched no futures


@pytest.mark.parametrize(
    "bad",
    [
        {"contract": ""},  # an empty code is not a code: null means "the source gave none"
        {"fetch_id": ""},
        {"run_id": ""},
        {"instrument_id": 7},
    ],
)
def test_rejects_bad_values(bad: dict[str, Any]) -> None:
    with pytest.raises(SchemaErrors):
        validate(TABLE, to_frame(TABLE, [_row(**bad)]))


@pytest.mark.parametrize("missing", [c for c, k in COLUMNS.items() if not k.endswith("?")])
def test_required_columns(missing: str) -> None:
    with pytest.raises(ValueError, match="required"):
        to_frame(TABLE, [_row(**{missing: None})])


def test_rejects_naive_and_non_utc() -> None:
    with pytest.raises(ValueError, match="naive"):
        to_frame(TABLE, [_row(ingested_at=datetime(2026, 3, 10, 10, 5))])
    df = to_frame(TABLE, [_row()])
    df["ingested_at"] = df["ingested_at"].dt.tz_convert("America/New_York")
    with pytest.raises(SchemaErrors):
        validate(TABLE, df)


def test_natural_key_is_unique_within_a_frame() -> None:
    dup = to_frame(TABLE, [_row(), _row(contract="EXM99")])
    with pytest.raises(SchemaErrors):
        validate(TABLE, dup)
    # the same instrument in two fetches, or two instruments in one fetch, is fine
    validate(TABLE, to_frame(TABLE, [_row(), _row(fetch_id="F2")]))
    validate(TABLE, to_frame(TABLE, [_row(), _row(instrument_id="OTHER_F", symbol="OX=F")]))


def test_unknown_columns_rejected() -> None:
    with pytest.raises(KeyError, match="unknown columns"):
        to_frame(TABLE, [_row(value=1.0)])


# ---------------------------------------------------------------------------------------------
# append-only history: no replace scope
# ---------------------------------------------------------------------------------------------


def test_replace_scope_unchanged() -> None:
    assert REPLACE_SCOPE == {
        "events": ("source", "dataset"),
        "filings": ("instrument_id", "accession"),
    }
    assert TABLE not in REPLACE_SCOPE


def test_not_an_observation_table() -> None:
    cols = set(columns(TABLE))
    assert not {"value", "field", "interval", "as_of", "tier", "unit"} & cols
    assert not set(OBS_NATURAL_KEY) <= cols
    assert TABLE_VIEWS["obs_all"] == "observations"
    assert list(TABLE_VIEWS.values()).count("observations") == 1
    assert DAILY_CLOSE_FIELDS == ("close", "yield", "rate", "level")


def test_schemas_docstring_counts_three_non_observation_tables() -> None:
    doc = schemas.__doc__ or ""
    assert "Three tables are not observation tables" in doc
    assert "``futures_contracts``" in doc


# ---------------------------------------------------------------------------------------------
# storage layer and partition rule
# ---------------------------------------------------------------------------------------------


def test_lives_under_derived_not_clean() -> None:
    assert TABLE_LAYER[TABLE] == DERIVED_PREFIX
    assert table_prefix(TABLE) == "derived/futures_contracts/"
    # a rebuild flips clean/_CURRENT; this table does not move with it
    assert table_prefix(TABLE, "v7") == "derived/futures_contracts/"
    assert (
        table_key(table=TABLE, part_date=PART, run_id="R1", clean_version="v7")
        == "derived/futures_contracts/date=2026-03-10/run=R1.parquet"
    )
    doc = backend.__doc__ or ""
    assert "futures_contracts   ET date of ``ingested_at``" in doc
    assert "``futures_contracts``" in doc
    assert "rebuild" in doc


def test_partition_is_the_et_date_of_ingested_at() -> None:
    assert PARTITION_RULES[TABLE][0] == "ingested_at"
    check_partition(TABLE, to_frame(TABLE, [_row(), _row(fetch_id="F2", ingested_at=EOD)]), PART)
    late = to_frame(TABLE, [_row(ingested_at=datetime(2026, 3, 11, 3, 0, tzinfo=UTC))])
    check_partition(TABLE, late, PART)  # 23:00 ET on the 10th
    with pytest.raises(ValueError, match="not partition date"):
        check_partition(TABLE, to_frame(TABLE, [_row(ingested_at=NEXT_MORNING)]), PART)
    assert "futures_contracts" in (datasets.__doc__ or "")


def test_append_and_read_round_trip(tmp_path: Path) -> None:
    store = LocalBackend(tmp_path)
    ds = Datasets(store)
    frame = to_frame(TABLE, [_row(), _row(fetch_id="F2", contract=None)])
    key = ds.append(TABLE, frame, _ctx(store, "R1"), PART)
    assert key == "derived/futures_contracts/date=2026-03-10/run=R1.parquet"
    out = ds.read(TABLE)
    validate(TABLE, out)
    assert out["contract"].tolist()[0] == "EXH99"
    assert pd.isna(out["contract"].tolist()[1])
    ds.append(TABLE, empty_frame(TABLE), _ctx(store, "R0"), PART)  # zero-row file is valid


def test_every_run_is_kept_and_survives_a_clean_flip(tmp_path: Path) -> None:
    store = LocalBackend(tmp_path)
    ds = Datasets(store)
    ds.append(TABLE, to_frame(TABLE, [_row()]), _ctx(store, "R1"), PART)
    eod = _row(fetch_id="F2", run_id="R2", ingested_at=EOD, contract="EXM99")
    ds.append(TABLE, to_frame(TABLE, [eod]), _ctx(store, "R2"), PART)
    nxt = _row(fetch_id="F3", run_id="R3", ingested_at=NEXT_MORNING, contract="EXM99")
    day2 = date(2026, 3, 11)
    ds.append(TABLE, to_frame(TABLE, [nxt]), _ctx(store, "R3", day2), day2)
    store.put_bytes(CLEAN_CURRENT_KEY, b"v2", overwrite=True)  # a rebuild flipped clean/
    after = Datasets(store).read(TABLE)
    assert sorted(after["contract"]) == ["EXH99", "EXM99", "EXM99"]
    assert TABLE_LAYER[TABLE] != CLEAN_PREFIX


# ---------------------------------------------------------------------------------------------
# the DuckDB view (read point-in-time by T74's query.py)
# ---------------------------------------------------------------------------------------------


def test_view_pinned() -> None:
    assert TABLE_VIEWS[TABLE] == TABLE


def test_view_is_typed_and_empty_on_a_fresh_store(tmp_path: Path) -> None:
    conn = connect(LocalBackend(tmp_path), load_config(CONFIG_PATH))
    cur = conn.execute("SELECT * FROM futures_contracts")
    assert tuple(d[0] for d in cur.description) == columns(TABLE)
    assert cur.fetchall() == []


def test_view_reads_history_point_in_time(tmp_path: Path) -> None:
    store = LocalBackend(tmp_path)
    ds = Datasets(store)
    ds.append(TABLE, to_frame(TABLE, [_row()]), _ctx(store, "R1"), PART)
    eod = _row(fetch_id="F2", run_id="R2", ingested_at=EOD, contract="EXM99")
    ds.append(TABLE, to_frame(TABLE, [eod]), _ctx(store, "R2"), PART)
    conn = connect(store, load_config(CONFIG_PATH))
    rows = conn.execute(
        "SELECT contract, ingested_at FROM futures_contracts ORDER BY ingested_at"
    ).fetchall()
    assert [r[0] for r in rows] == ["EXH99", "EXM99"]
    assert rows[0][1] == MORNING
    assert rows[0][1].utcoffset().total_seconds() == 0
    # as known at noon ET: only the morning row
    pit = conn.execute(
        "SELECT contract FROM futures_contracts WHERE instrument_id = ? AND ingested_at <= ? "
        "ORDER BY ingested_at DESC LIMIT 1",
        ["EXAMPLE_F", datetime(2026, 3, 10, 16, 0, tzinfo=UTC)],
    ).fetchall()
    assert pit == [("EXH99",)]
    # the table never reaches the observation views
    assert conn.execute("SELECT count(*) FROM obs_all").fetchone() == (0,)
