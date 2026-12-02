"""A change across a futures contract roll is left out of related pairs (card T74, P-029).

``_pair_caveat`` reads ``rankable``; a "contract roll" change is unranked, so Brent's roll gap
never reads as Brent and WTI moving apart, and it is not a mover.

SYNTHETIC FIXTURE: every value and every contract code (``EXF99``, ``EXH99``) is invented.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from brief_synth import FRI, MON, MON_0700, World, daily, et, tick
from deskbrief.calendars import is_business_day
from deskbrief.query import ROLL_REASON
from deskbrief.report.model import BriefModel
from deskbrief.timeutil import et_date

YH = {"source": "yahoo", "dataset": "history", "tier": 2}
CYCLE = (1, 2, 3, 4, 5)


def price(iid: str, k: float, base: float) -> list[dict[str, Any]]:
    """Daily closes from September to Fri 13 Nov moving by a 1-5 step cycle, and a Monday
    06:58 quote ``k`` steps from Friday's close (as in ``test_brief_t62``)."""
    rows, v, d, n, step = [], base, date(2026, 9, 1), 0, 0.002
    while d <= FRI:
        if is_business_day("XNYS", d):
            rows.append(daily(iid, d, round(v, 6), unit="USD", **YH))
            v *= 1 + (1 if n % 2 == 0 else -1) * CYCLE[n % 5] * step
            n += 1
        d += timedelta(days=1)
    return [*rows, tick(iid, et(MON, "06:58"), rows[-1]["value"] * (1 + k * step), unit="USD")]


def code(iid: str, hhmm_day: date, hhmm: str, contract: str, n: int) -> dict[str, Any]:
    return {
        "instrument_id": iid,
        "source": "yahoo",
        "dataset": "futures_contract",
        "symbol": "EX=F",
        "contract": contract,
        "fetch_id": f"FC{iid}{n}",
        "run_id": f"RUNFC{n}",
        "ingested_at": et(hhmm_day, hhmm),
    }


def world(tmp_path: Path, brent_codes: tuple[str, str]) -> World:
    w = World(tmp_path)
    w.observations([*price("BRENT", -15, 75.0), *price("WTI", -2, 70.0)])
    rows = [
        code("BRENT", FRI, "06:05", brent_codes[0], 1),
        code("BRENT", MON, "06:05", brent_codes[1], 2),  # before the 07:00 brief
        code("WTI", FRI, "06:05", "EXF99", 1),
        code("WTI", MON, "06:05", "EXF99", 2),
    ]
    w._append("futures_contracts", rows, lambda r: et_date(r["ingested_at"]))
    return w


def build(w: World) -> BriefModel:
    return BriefModel.from_store(w.connect(), w.config, MON, MON_0700)


def test_a_roll_is_unranked_and_left_out_of_related_pairs(tmp_path: Path) -> None:
    m = build(world(tmp_path, ("EXF99", "EXH99")))
    brent = next(r for r in m.rows() if r.instrument_id == "BRENT")
    assert brent.change is not None
    assert brent.change.unranked_reason == ROLL_REASON
    assert not brent.change.rankable
    assert [c for c in m.caveats if c.kind == "pair"] == []
    assert all(x.instrument_id != "BRENT" for x in m.movers)


def test_the_same_contract_still_gets_the_pair_caveat(tmp_path: Path) -> None:
    m = build(world(tmp_path, ("EXF99", "EXF99")))
    c = next(c for c in m.caveats if c.kind == "pair")
    assert c.instrument_ids == ("BRENT", "WTI")
    brent = next(r for r in m.rows() if r.instrument_id == "BRENT")
    assert brent.change is not None
    assert brent.change.rankable
