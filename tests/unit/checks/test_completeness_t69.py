"""T69 (P-026): minute-bar completeness on an XNYS early close.

On Fri 27 Nov 2026 (13:00 ET close) the expected count was right, 210 minutes, but the free
plan's IEX feed sends a bar only for a minute with a trade, and a thin half day left minutes
empty. A short, thin IEX session warns; a SIP shortfall and a full day below the limit still fail.

SYNTHETIC FIXTURE: every observation is made up.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from checks_support import ctx_at, duck_for, find, obs, write_obs

from deskbrief.checks.completeness import MIN_MINUTE_RATIO, THIN_EARLY_CLOSE, CompletenessCheck
from deskbrief.models import DQStatus

S = DQStatus
HALF_DAY = date(2026, 11, 27)  # day after Thanksgiving: 09:30-13:00 ET
FULL_DAY = date(2026, 11, 17)
OPEN_UTC = {  # 09:30 EST on both days
    HALF_DAY: datetime(2026, 11, 27, 14, 30, tzinfo=UTC),
    FULL_DAY: datetime(2026, 11, 17, 14, 30, tzinfo=UTC),
}
LATER = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def thin_rows(day: date, symbol: str, dataset: str, minutes: list[int]) -> list[dict[str, object]]:
    """Bars only on the given minutes after the open (a thin tape skips the rest)."""
    return [
        obs(
            instrument_id=symbol,
            source="alpaca",
            dataset=dataset,
            symbol=symbol,
            interval="1m",
            tier=1 if dataset == "iex_bars_1m" else 2,
            as_of=OPEN_UTC[day] + timedelta(minutes=m),
            ingested_at=LATER,
        )
        for m in minutes
    ]


def judge(store, config, day: date, symbol: str, dataset: str = "iex_bars_1m"):  # type: ignore[no-untyped-def]
    ctx = ctx_at(config, store, LATER, target=day)
    res = find(
        CompletenessCheck().evaluate(ctx, duck_for(store, config)),
        source="alpaca",
        instrument_id=symbol,
        dataset=dataset,
    )
    assert len(res) == 1
    return res[0]


def test_thin_half_day_warns_and_does_not_fail(store, config) -> None:  # type: ignore[no-untyped-def]
    # every third minute traded: about a third of the 210-minute session
    write_obs(store, config, thin_rows(HALF_DAY, "TLT", "iex_bars_1m", list(range(0, 210, 3))))
    r = judge(store, config, HALF_DAY, "TLT")
    assert r.status is S.WARN
    assert r.details["expected_bars"] == 210
    assert r.details["bars"] == 70
    assert r.details["early_close"] is True
    assert r.details["reason"] == THIN_EARLY_CLOSE
    assert r.observed is not None
    assert r.observed < MIN_MINUTE_RATIO


def test_half_day_bars_after_the_early_close_do_not_count(store, config) -> None:  # type: ignore[no-untyped-def]
    """The session ends at 13:00 ET: bars stamped later are outside it, as before."""
    write_obs(store, config, thin_rows(HALF_DAY, "SPY", "iex_bars_1m", list(range(210, 300))))
    r = judge(store, config, HALF_DAY, "SPY")
    assert r.status is S.FAIL  # no bar inside the session: nothing to call thin
    assert r.details["bars"] == 0


def test_half_day_with_no_bar_still_fails(store, config) -> None:  # type: ignore[no-untyped-def]
    r = judge(store, config, HALF_DAY, "IWM")
    assert r.status is S.FAIL
    assert "reason" not in r.details


def test_full_half_day_still_passes(store, config) -> None:  # type: ignore[no-untyped-def]
    write_obs(store, config, thin_rows(HALF_DAY, "QQQ", "sip_bars_1m", list(range(210))))
    r = judge(store, config, HALF_DAY, "QQQ", "sip_bars_1m")
    assert r.status is S.PASS
    assert "reason" not in r.details


@pytest.mark.parametrize(("minutes", "status"), [(70, S.FAIL), (370, S.FAIL), (371, S.WARN)])
def test_full_day_below_the_limit_still_fails(store, config, minutes, status) -> None:  # type: ignore[no-untyped-def]
    write_obs(store, config, thin_rows(FULL_DAY, "TLT", "iex_bars_1m", list(range(minutes))))
    r = judge(store, config, FULL_DAY, "TLT")
    assert r.status is status
    assert r.details["expected_bars"] == 390
    assert r.details["early_close"] is False
    assert "reason" not in r.details


@pytest.mark.parametrize("minutes", [list(range(100)), list(range(0, 210, 3))])
def test_sip_feed_on_a_half_day_below_the_limit_still_fails(store, config, minutes) -> None:  # type: ignore[no-untyped-def]
    """SIP consolidates every venue, so a short SIP session is a truncated fetch, not a thin tape:
    100 of 210 bars (or every third minute) still fails, with no thin-trading reason."""
    write_obs(store, config, thin_rows(HALF_DAY, "SPY", "sip_bars_1m", minutes))
    r = judge(store, config, HALF_DAY, "SPY", "sip_bars_1m")
    assert r.status is S.FAIL
    assert r.details["early_close"] is True
    assert "reason" not in r.details
