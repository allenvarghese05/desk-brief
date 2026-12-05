"""Read-only query API over a ``store.duck.connect`` connection (spec §7.3, §9, §10).

One small, stable surface shared by the morning report (``report/model.py``) and the dashboard.
Nothing here writes, and nothing opens a socket: callers pass the DuckDB connection.

Functions
---------
``latest_snapshot(duck, at)``                  latest value per instrument as of ``at``
``overnight_changes(duck, report_date, t)``    last value vs its baseline, labelled per P-009
``health_summary(duck, target_date)``          DQ / cross-check counts, issues, source status
                                               (mirrored ``consistency`` rows count once)
``instrument_flags(duck, target_date)``        worst check / cross-check status per instrument
``latest_check_run(duck, now)``                the latest run with check rows known at ``now``
``series(duck, instrument_id, days, at)``      one official daily value per ET date
``series_all(duck, days, at)``                 the same for every instrument in one query
``lineage(duck, instrument_id, at)``           provenance of the latest value
``lineages(duck, rows)``                       provenance for many value rows in one query

Every value row (:class:`ValueRow`) carries ``source``, ``tier``, ``field``, ``unit``,
``as_of`` and ``is_proxy``. All values come from ``obs_pit(at)`` (point-in-time), so a report
is reproducible. ``interval = '1d'`` rows dated on the current ET date are excluded: that day
is unfinished (P-009). Instruments missing from ``dim_instrument`` (config) are ignored.

``exclude_tiers`` (``latest_snapshot``, ``overnight_changes``) drops those tiers before anything
is picked, so a hosted deployment that may not show tier 1 falls back to the best remaining
value (a tier 2 or 3 row, even an older one) instead of hiding the instrument. An instrument whose
every row is excluded is absent, as if it had no data. Baselines honour the same exclusion.

Health (``health_summary``, ``instrument_flags``, the cross-check items) reads one run for the
date: the newest run that wrote any row to ``dq_results`` or ``crosscheck_results`` (one run id
for both tables). Re-runs keep every run's rows (P-008), but a check that failed in a superseded
run does not count. ``health_summary`` and ``instrument_flags`` take an optional ``as_of``: when
given, check rows evaluated after it (a cross-check row from its run's ``started_at``, since its
``at_time`` is market time), ``runs`` rows started after it and ``source_log`` rows requested
after it are ignored, so a re-run stored later cannot change a brief written earlier.
``None`` (the default) reads everything, as before. :func:`latest_check_run` finds the date to
read on a day without a run of its own (a weekend or holiday).

Overnight change (P-009)
------------------------
* price family (``field`` close/last; indices, futures, ETFs, FX ticks): change in **%** (VIX in
  index points) versus the **previous NYSE close** (``field = close``, 1d, on the previous XNYS
  business day: Monday -> Friday, holidays skipped).
* price family when ``report_date`` is **not an XNYS session** (a weekend or holiday; T60 bug 4),
  for every price interval (tick, 1m, 1d). Let L be the last XNYS session before ``report_date``
  and S the ET date of the last value:

  - S on or before L (Saturday, including Friday ticks stored after the close): the baseline is
    the 1d close of the session before S, and the basis names that session's weekday
    (``"Thu close"``). Such a row is never "no move yet".
  - S after L (a market that traded on an XNYS holiday: ES futures on MLK Monday, FX on
    Thanksgiving, N225 on Good Friday seen on Saturday): the baseline stays L's own close and the
    basis is ``"<L's weekday> close"`` (``"Fri close"``).

  On XNYS sessions nothing changes, including "no move yet" before the morning run. Scheduled
  morning runs only happen on XNYS sessions (``pipeline/jobs.py``), so the scheduled email is
  unchanged; a manual ``--date`` run for a day that is not a session does use this rule.
* a **future** that traded on an XNYS holiday is measured from its own holiday close only when
  the previous brief covered the holiday (it ran on the holiday or later, which on schedule
  means only the weekend after it, since no brief runs on a holiday): then, when a daily close
  of the same series as its baseline close, dated on an XNYS-holiday weekday after the baseline
  session and before the value's day, is stored (CME's Thanksgiving session), the baseline is
  that close, basis ``"<weekday> close"`` (``"Thu close"`` on the Saturday after Thanksgiving,
  or on the Friday after an archived Thanksgiving brief). A holiday bar of another source, or a
  weekend bar, is never used. Otherwise the rules above apply, so the session after a holiday
  nobody received a brief for shows the holiday move inside its own, from the last close the
  previous brief showed. Known gap: Yahoo keeps a daily bar only once it is final, so a holiday
  close may not be stored yet by the next 06:15 run; the future is then measured from the
  baseline session's close, as with no holiday brief.
* yields: change in **bp** versus the **previous official value**.
  A tick compared with an official baseline carries a note saying so (different sources).
* reference rates (``field = rate``, e.g. the ECB fix) and macro series: change versus the
  **previous official value** (% for FX rates, percentage points / points otherwise).
* index levels, positions and open interest (``field`` level / net_position / open_interest,
  P-021) are macro-family: points against the previous official value, never a % of a level
  that may be zero or negative (NFCI).
* weekly series (``interval = 1w``): change versus the **previous weekly value** of the same
  source, dataset and field (week-on-week). Like ``1d`` rows, a ``1w`` row dated on the current
  ET date is excluded.

Own-market bases and ranking (P-024, T61)
-----------------------------------------
* FX pairs (``kind = fx``, price family) compare with their **own previous New York close**: the
  stored quote of the same source, dataset and field nearest 17:00 ET (within two hours) on the
  latest weekday whose 17:00 ET is before the last value, walking back up to
  ``FX_CLOSE_LOOKBACK`` weekdays if none was stored. Yahoo's daily FX bars are not used: their
  close sits at the London-day open (live probe 2026-11-24, recorded in the T61 PR).
* Foreign indices (:data:`HOME_EXCHANGES`: N225, FTSE, DAX) compare with the close of their own
  exchange's previous session before the last value's exchange-local date (``"previous Tokyo
  close"``), whatever the NYSE did that day.
* A price baseline is like-for-like with the value when it has the same source, dataset and field,
  or the pair is in :data:`LIKE_FOR_LIKE` (a quote or trade against the same security's daily
  close). Like-for-like closes are preferred; a **futures** price never falls back to another
  series (Brent's ``BZ=F`` is never compared with FRED's spot ``DCOILBRENTEU``).
* A yield quote (a Yahoo ``^IRX`` tick) compares with its own like-for-like close before the
  quote's date when one is stored (``"previous Yahoo close"``); otherwise with the previous
  official value, noted, as before.
* A move over more than one period is shown with a note but never ranked: an FX baseline that
  had to walk back past a missing 17:00 close, a yield quote whose own close is older than the
  previous SIFMA session.
* ``ChangeRow.rankable`` is True only for an ``ok`` change whose baseline is like-for-like and
  whose value is new since the previous brief: the brief that actually ran, which is the latest
  brief archived before this report (PR #104 review), or, with none archived, the previous XNYS
  session at the report's ET clock time (:func:`previous_brief_of`). No scheduled brief runs on
  an XNYS holiday, so the session after one ranks the holiday's values once, for the readers
  who never saw them; a holiday brief that a manual run archived is followed instead, and its
  movers are not ranked again. "New" compares with the value that brief showed, point-in-time
  on ``ingested_at``: a print first stored after it is new even if dated earlier (FRED's
  day-late series), once; it must belong to a later trading day, or the same day at a later
  instant. ``unranked_reason`` says why not. The brief scores sigma only for rankable changes.

Futures contract rolls (P-027, P-029, card T74)
-----------------------------------------------
Yahoo's continuous futures (``ES=F``) move from one dated contract to the next with no marker,
so a change across a roll is partly the calendar spread. The morning and eod runs record the
contract code Yahoo names (``futures_contracts``). The code and the live quote switch first;
Yahoo's continuous *daily close* can stay on the old contract for up to two more sessions (T74
live probe), so a code cannot date a bar. Instead each switch gets a window of ET dates
(:func:`_contract_roll`):

* **rows read** (:func:`contract_rows`): the future's rows with a non-null code and
  ``ingested_at <= report_time`` whose ET date (``et_date(ingested_at)``) is on or after the date
  ``ROLL_LAG_SESSIONS + 1`` XNYS sessions before ``p0``, plus the latest such row before that
  date; ordered by ``ingested_at``, then ``fetch_id``. Nulls are ignored; no other lookback;
* a **switch** is a row whose code differs from the previous row's;
* its **window** starts at the last old-code row's ET date if that row was recorded before
  16:00 ET that day, else the next *calendar* day (the eod run records a quote on an XNYS
  holiday while CME trades) (:func:`roll_window_start`); it ends :data:`ROLL_LAG_SESSIONS`
  XNYS sessions after the switch row's first bar session (its ET date if a session and before
  the close, else the next XNYS session; :func:`first_bar_session`);
* an ``ok`` change of a future with both ends from Yahoo, from ``p0`` to ``p1`` (ET dates, not
  necessarily sessions; a quote, any interval outside ``OFFICIAL_INTERVALS``, takes its fetch's
  ET date) is ``"contract roll"`` when ``p0 < end`` and ``p1 >= start`` for any window;
* with no switch among the rows read (including no code at all: bars from before T74's first
  run) the change is left as it was. A change a builder already left unranked keeps its reason.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import pandas as pd

from deskbrief.calendars import (
    Calendar,
    ExchangeCalendar,
    add_business_days,
    is_business_day,
    next_business_day,
    prev_business_day,
    session_bounds_utc,
)
from deskbrief.schemas import current_rows
from deskbrief.store.datasets import Datasets
from deskbrief.store.duck import DAILY_CLOSE_FIELDS
from deskbrief.timeutil import ensure_utc, et_date, et_to_utc, to_et

#: fields that can be "the value" of an instrument (never open/high/low/bid/ask/volume)
VALUE_FIELDS: tuple[str, ...] = (
    "close", "last", "yield", "rate", "level", "net_position", "open_interest",
)  # fmt: skip
#: value fields that are neither a price nor a rate: changes are in points (P-021)
LEVEL_FIELDS: tuple[str, ...] = ("level", "net_position", "open_interest")
VALUE_INTERVALS: tuple[str, ...] = ("tick", "1m", "1d", "1w", "1mo")
OFFICIAL_INTERVALS: tuple[str, ...] = ("1d", "1w", "1mo")
#: intervals whose rows are dated (``as_of`` = 00:00 ET of the date): today's is unfinished
DATED_INTERVALS: tuple[str, ...] = ("1d", "1w")
#: how far back a baseline is searched (monthly macro needs two releases)
BASELINE_LOOKBACK_DAYS = 100

#: decimals kept in a computed change (see :func:`measure`)
CHANGE_DECIMALS = 9

#: P-029 (T74): a contract-code switch's window ends this many XNYS sessions after the switch
#: row's first bar session. Yahoo's continuous daily close followed the code by up to two
#: sessions in the rolls the T74 probe saw (``docs/sources/yahoo.md``); a later card may tune it.
ROLL_LAG_SESSIONS = 2
#: ``ChangeRow.unranked_reason`` of a change across a futures contract roll (T74)
ROLL_REASON = "contract roll"

BASIS_NYSE_CLOSE = "previous NYSE close"
BASIS_OFFICIAL = "previous official value"
BASIS_WEEKLY = "previous weekly value"
BASIS_NY_CLOSE = "previous NY close"

#: how a provider is named in basis text ("previous Yahoo close"); unknown ids are shown as is
SOURCE_NAMES: Mapping[str, str] = {
    "yahoo": "Yahoo", "stooq": "Stooq", "cboe": "Cboe", "alpaca": "Alpaca",
    "twelvedata": "Twelve Data", "treasury": "Treasury", "fred": "FRED", "ecb": "ECB",
    "cftc": "CFTC", "fiscaldata": "Treasury", "edgar": "SEC EDGAR",
}  # fmt: skip


def source_name(source: str) -> str:
    return SOURCE_NAMES.get(source, source)


#: FX: the New York close is 17:00 ET; a stored quote within two hours of it stands in for it
FX_CLOSE_HHMM = "17:00"
FX_CLOSE_WINDOW = timedelta(hours=2)
#: how many weekday closes back an FX baseline is searched (a US holiday stores no quote)
FX_CLOSE_LOOKBACK = 4


#: the business-day calendar of each official daily series (``config.datasets``): a daily value
#: whose previous stored value is older than the previous business day spans a gap (T61 review)
_OFFICIAL_CALENDARS: Mapping[tuple[str, str], Calendar] = {
    ("treasury", "par_curve"): "SIFMA_US",
    ("fred", "series"): "SIFMA_US",
    ("ecb", "eurofxref"): "TARGET",
}


@dataclass(frozen=True)
class HomeExchange:
    """A foreign index's own exchange: its calendar, time zone, basis text and local close."""

    calendar: ExchangeCalendar
    tz: str
    basis: str
    close_hhmm: str = "16:30"  # local time of the session's close: its daily bar is final then


#: foreign indices measured against their own exchange's previous session (P-024)
HOME_EXCHANGES: Mapping[str, HomeExchange] = {
    "N225": HomeExchange("XTKS", "Asia/Tokyo", "previous Tokyo close", "15:30"),
    "FTSE": HomeExchange("XLON", "Europe/London", "previous London close", "16:30"),
    "DAX": HomeExchange("XETR", "Europe/Berlin", "previous Frankfurt close", "17:30"),
}

#: (source, dataset, field) of a quote or trade on the listed security itself
_QUOTE_SERIES: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("yahoo", "quote", "last"),
        ("alpaca", "iex_latest", "last"),
        ("alpaca", "iex_bars_1m", "close"),
        ("alpaca", "sip_bars_1m", "close"),
    }
)
#: (source, dataset, field) of that same security's (or index's) own daily close
_OWN_CLOSE_SERIES: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("yahoo", "history", "close"),
        ("stooq", "daily", "close"),
        ("cboe", "vix_history", "close"),  # Cboe's own close of the index Yahoo quotes
    }
)
#: (value series, baseline series) pairs that measure the same thing (P-024 like-for-like).
#: Never listed: a spot series (FRED ``DCOIL*``) for a future, an official par yield (Treasury)
#: for a quoted rate (``^IRX`` is a discount rate), a reference fix (ECB) for a quote.
LIKE_FOR_LIKE: frozenset[tuple[tuple[str, str, str], tuple[str, str, str]]] = frozenset(
    (value, base) for value in _QUOTE_SERIES | _OWN_CLOSE_SERIES for base in _OWN_CLOSE_SERIES
)


def session_close_basis(session: date) -> str:
    """Basis of a price change off an XNYS session: ``"Thu close"`` for a Thursday baseline."""
    return f"{session:%a} close"


_ET_DATE = "CAST(timezone('America/New_York', o.as_of) AS DATE)"
_FIELD_RANK = (
    "CASE o.field WHEN 'close' THEN 0 WHEN 'yield' THEN 1 WHEN 'rate' THEN 2 WHEN 'level' THEN 3 "
    "WHEN 'net_position' THEN 4 WHEN 'open_interest' THEN 5 ELSE 6 END"
)
_VALUE_FIELDS_SQL = ", ".join(f"'{f}'" for f in VALUE_FIELDS)
_VALUE_INTERVALS_SQL = ", ".join(f"'{i}'" for i in VALUE_INTERVALS)
_OFFICIAL_INTERVALS_SQL = ", ".join(f"'{i}'" for i in OFFICIAL_INTERVALS)
_DAILY_FIELDS_SQL = ", ".join(f"'{f}'" for f in DAILY_CLOSE_FIELDS)

_SELECT = (
    "SELECT o.instrument_id, d.name, d.asset_class, d.kind, d.is_proxy, d.label, o.value, "
    "o.unit, o.field, o.interval, o.source, o.dataset, o.symbol, o.tier, o.as_of, "
    "o.is_fallback, o.is_derived, o.fetch_id, o.run_id, o.ingested_at, o.parser_version "
    "FROM obs_pit(?) o JOIN dim_instrument d ON d.instrument_id = o.instrument_id"
)
_ORDER = f"o.tier DESC, {_FIELD_RANK}, o.source, o.dataset, o.ingested_at DESC, o.fetch_id DESC"


@dataclass(frozen=True)
class ValueRow:
    """One observed value with everything needed to label and trace it."""

    instrument_id: str
    name: str
    asset_class: str
    kind: str
    is_proxy: bool
    proxy_label: str | None
    value: float
    unit: str
    field: str
    interval: str
    source: str
    dataset: str
    symbol: str
    tier: int
    as_of: datetime
    is_fallback: bool
    is_derived: bool
    fetch_id: str
    run_id: str
    ingested_at: datetime
    parser_version: str


@dataclass(frozen=True)
class ChangeRow:
    """``last`` against its baseline. ``change`` is None unless ``status == "ok"``.

    ``rankable`` (P-024): the change may be scored and ranked (like-for-like baseline, value new
    since the previous brief that ran, :func:`previous_brief_of`). Otherwise ``unranked_reason``
    says why, for an ``ok`` change; it is None for a change that has no number.
    """

    last: ValueRow
    previous: ValueRow | None
    family: str  # price | yield | rate | macro
    basis: str  # BASIS_* | "<weekday> close" | HomeExchange.basis | "previous <source> close"
    change: float | None
    change_unit: str  # pct | bp | pts | pp
    status: str  # ok | no_baseline | no_move_yet
    note: str | None = None
    rankable: bool = False
    unranked_reason: str | None = None


@dataclass(frozen=True)
class Lineage:
    """Where a value came from: observation lineage joined to its ``source_log`` fetch."""

    value: ValueRow
    requested_at: datetime | None
    responded_at: datetime | None
    latency_ms: int | None
    http_status: int | None
    fetch_status: str | None
    raw_key: str | None
    sha256: str | None
    rows_parsed: int | None
    role: str = "value"  # value | baseline: which side of a change this fetch backs


@dataclass(frozen=True)
class CheckItem:
    kind: str  # dq | crosscheck
    name: str
    status: str  # warn | fail
    check_type: str | None
    source: str | None
    instrument_id: str | None
    group_id: str | None
    observed: float | None
    threshold: float | None
    ref_date: date | None = None  # cross-checks: the data date compared (details.ref_date)


@dataclass(frozen=True)
class SourceHealth:
    source: str
    status: str  # ok | failed | skipped | missing
    n_fetches: int
    n_failed: int


@dataclass(frozen=True)
class RunRef:
    """A run that wrote check rows: its target date, id and (if recorded) start time."""

    target_date: date
    run_id: str
    started_at: datetime | None


@dataclass(frozen=True)
class HealthSummary:
    target_date: date
    run_id: str | None
    run_status: str | None
    n_pass: int
    n_warn: int
    n_fail: int
    n_skip: int
    n_xcheck_pass: int
    n_xcheck_warn: int
    n_xcheck_fail: int
    issues: tuple[CheckItem, ...]
    sources: tuple[SourceHealth, ...]

    @property
    def n_checks(self) -> int:
        """DQ results plus cross-checks recorded for ``target_date``."""
        return (
            self.n_pass
            + self.n_warn
            + self.n_fail
            + self.n_skip
            + self.n_xcheck_pass
            + self.n_xcheck_warn
            + self.n_xcheck_fail
        )


# ---------------------------------------------------------------------------
# value rows
# ---------------------------------------------------------------------------


def _rows(duck: duckdb.DuckDBPyConnection, sql: str, params: list[Any]) -> list[ValueRow]:
    # sql is assembled from module constants only; user values are bound parameters
    return [ValueRow(*r) for r in duck.execute(sql, params).fetchall()]


def _current_day_filter() -> str:
    dated = ", ".join(f"'{i}'" for i in DATED_INTERVALS)
    return f"NOT (o.interval IN ({dated}) AND {_ET_DATE} >= ?)"


def _tier_filter(exclude_tiers: Collection[int]) -> tuple[str, list[Any]]:
    """`` AND o.tier NOT IN (?, ...)`` and its bound values (empty when nothing is excluded)."""
    tiers = sorted(set(exclude_tiers))
    if not tiers:
        return "", []
    return f" AND o.tier NOT IN ({', '.join('?' for _ in tiers)})", [int(t) for t in tiers]


def _snapshot(
    duck: duckdb.DuckDBPyConnection,
    at: datetime,
    cutoff: date,
    instrument_id: str | None = None,
    exclude_tiers: Collection[int] = (),
) -> list[ValueRow]:
    at = ensure_utc(at)
    where = (
        f"o.as_of <= ? AND o.field IN ({_VALUE_FIELDS_SQL}) "
        f"AND o.interval IN ({_VALUE_INTERVALS_SQL}) AND {_current_day_filter()}"
    )
    params: list[Any] = [at, at, cutoff]
    if instrument_id is not None:
        where += " AND o.instrument_id = ?"
        params.append(instrument_id)
    tier_sql, tier_params = _tier_filter(exclude_tiers)
    where += tier_sql
    params += tier_params
    sql = (
        f"{_SELECT} WHERE {where} "
        f"QUALIFY row_number() OVER (PARTITION BY o.instrument_id "
        f"ORDER BY o.as_of DESC, {_ORDER}) = 1 ORDER BY o.instrument_id"
    )
    return _rows(duck, sql, params)


def latest_snapshot(
    duck: duckdb.DuckDBPyConnection, at: datetime, *, exclude_tiers: Collection[int] = ()
) -> tuple[ValueRow, ...]:
    """Latest value per instrument with ``as_of <= at``, point-in-time at ``at``.

    Ordered by ``instrument_id``. Instruments with no value are simply absent.
    ``exclude_tiers`` removes those tiers first, so the best remaining value is returned.
    """
    return tuple(_snapshot(duck, at, et_date(at), exclude_tiers=exclude_tiers))


def _official(
    duck: duckdb.DuckDBPyConnection,
    at: datetime,
    cutoff: date,
    exclude_tiers: Collection[int] = (),
) -> list[ValueRow]:
    at = ensure_utc(at)
    tier_sql, tier_params = _tier_filter(exclude_tiers)
    sql = (
        f"{_SELECT} WHERE o.as_of <= ? AND o.as_of > ? "
        f"AND o.field IN ({_VALUE_FIELDS_SQL}) AND o.interval IN ({_OFFICIAL_INTERVALS_SQL}) "
        f"AND {_current_day_filter()}{tier_sql} "
        f"ORDER BY o.instrument_id, o.as_of DESC, {_ORDER}"
    )
    since = at - timedelta(days=BASELINE_LOOKBACK_DAYS)
    return _rows(duck, sql, [at, at, since, cutoff, *tier_params])


# ---------------------------------------------------------------------------
# overnight change
# ---------------------------------------------------------------------------


def family_of(row: ValueRow) -> str:
    """``macro`` | ``yield`` | ``rate`` | ``price``; decides the unit and basis of a change."""
    if row.kind == "macro" or row.field in LEVEL_FIELDS:
        return "macro"
    if row.field == "yield" or row.kind == "yield":
        return "yield"
    if row.field == "rate":
        return "rate"
    return "price"


def measure(row: ValueRow, previous: float, last: float) -> tuple[float | None, str]:
    """The change from ``previous`` to ``last`` in the unit used to display ``row``.

    The change is None (missing) when a percentage is asked of a zero baseline. Results are
    rounded to ``CHANGE_DECIMALS`` so float noise (``22.000000000000064``) never reaches the
    serialised model; that is far below any displayed precision.
    """
    family = family_of(row)
    if family == "yield":
        return round((last - previous) * 100.0, CHANGE_DECIMALS), "bp"
    if row.asset_class == "vol":
        return round(last - previous, CHANGE_DECIMALS), "pts"
    if family in ("price", "rate") and (row.unit != "pct" or family == "price"):
        return (
            round((last / previous - 1.0) * 100.0, CHANGE_DECIMALS) if previous else None
        ), "pct"
    return round(last - previous, CHANGE_DECIMALS), "pp" if row.unit == "pct" else "pts"


def _change(
    last: ValueRow,
    previous: ValueRow | None,
    basis: str,
    status: str,
    note: str | None = None,
) -> ChangeRow:
    family = family_of(last)
    if previous is None or status != "ok":
        unit = measure(last, 1.0, 1.0)[1]
        return ChangeRow(last, previous, family, basis, None, unit, status)
    change, unit = measure(last, previous.value, last.value)
    if change is None:
        return ChangeRow(last, previous, family, basis, None, unit, "no_baseline")
    return ChangeRow(last, previous, family, basis, change, unit, "ok", note)


def _et(row: ValueRow) -> date:
    return _et_day(row.as_of)


@lru_cache(maxsize=8192)
def _et_day(as_of: datetime) -> date:
    """:func:`et_date`, memoised: the change builders ask it of the same history rows many
    times per render (a cheap win on the dashboard's data path, PR #102 review round 2)."""
    return et_date(as_of)


def overnight_changes(
    duck: duckdb.DuckDBPyConnection,
    report_date: date,
    report_time: datetime,
    *,
    exclude_tiers: Collection[int] = (),
    brief_time: datetime | None = None,
    previous_brief: PreviousBrief | None = None,
) -> tuple[ChangeRow, ...]:
    """One :class:`ChangeRow` per instrument that has a value, ordered by ``instrument_id``.

    ``report_time`` is the point-in-time cut (what was known when the brief was written);
    ``report_date`` is the ET date being reported. Price-family baselines are the ``close`` of
    the previous XNYS business day; everything else uses the previous official value. When
    ``report_date`` is not an XNYS session, price baselines follow the weekend and holiday rule
    of the module docstring. ``exclude_tiers`` applies to the last value and to its baseline alike.

    ``brief_time`` anchors "new since the previous brief" to a brief, not to the reader's clock
    (PR #102 review): the dashboard passes the time of the day's archived brief (or the
    scheduled fire time); the morning job leaves it None, so its own ``report_time`` is used.
    ``previous_brief`` is the latest archived brief before this one (PR #104 review), which
    "new since" is measured from; None falls back to the previous XNYS session at the brief's
    clock time (:func:`previous_brief_of`).

    The value shown is never a stale quote (PR #102 review): an intraday price stamped before
    its session's close, when that close of the same series is stored, gives way to the close;
    a foreign index's daily bar dated the report date counts once its own exchange has closed.
    """
    last_rows = _snapshot(duck, report_time, report_date, exclude_tiers=exclude_tiers)
    by_inst: dict[str, list[ValueRow]] = {}
    for r in _official(duck, report_time, report_date, exclude_tiers):
        by_inst.setdefault(r.instrument_id, []).append(r)
    closed_home = _home_closed_ids(report_time, report_date)
    bars = _finished_home_bars(duck, report_time, report_date, exclude_tiers)
    latest = {r.instrument_id: r for r in last_rows}
    for iid, bar in bars.items():
        cur = latest.get(iid)
        if cur is None or _session_day(cur) <= report_date:
            latest[iid] = bar
    for iid, cur in list(latest.items()):
        close = _superseding_close(cur, by_inst.get(iid, []))
        if close is not None:
            latest[iid] = close
    last_rows = [latest[k] for k in sorted(latest)]
    fx_ids = sorted({r.instrument_id for r in last_rows if _is_fx_price(r)})
    fx_quotes: dict[str, list[ValueRow]] = {}
    for r in _ny_close_quotes(duck, report_time, fx_ids, exclude_tiers):
        fx_quotes.setdefault(r.instrument_id, []).append(r)
    nyse_prev = prev_business_day("XNYS", report_date)
    session = is_business_day("XNYS", report_date)
    prev = previous_brief_of(report_date, brief_time or report_time, previous_brief)
    since, brief_day = prev.report_time, prev.report_date
    # what that brief showed, point-in-time on ingested_at (a late print is new once)
    shown = {
        r.instrument_id: r for r in _snapshot(duck, since, brief_day, exclude_tiers=exclude_tiers)
    }
    # that brief also showed the foreign bars that were final by its time (as this one does), so
    # a Tokyo session it already scored is never scored again after a Tokyo holiday
    for iid, bar in _finished_home_bars(duck, since, brief_day, exclude_tiers).items():
        seen = shown.get(iid)
        if seen is None or _session_day(seen) <= brief_day:
            shown[iid] = bar
    # a close after a print that brief showed is new only if it was not yet stored by then: the
    # earliest stored copy decides, since Yahoo stores its last ten days again on every run
    # (review round 3); looked up only for the few closes that reach that test
    first = _first_stored(
        duck,
        [
            r
            for r in last_rows
            if (seen := shown.get(r.instrument_id)) is not None
            and _session_day(r) == _session_day(seen)
            and _close_after_shown_print(r, seen)
        ],
        report_time,
    )
    out: list[ChangeRow] = []
    for last in last_rows:
        history = by_inst.get(last.instrument_id, [])
        home = HOME_EXCHANGES.get(last.instrument_id)
        if _is_fx_price(last):
            ch = _fx_change(last, fx_quotes.get(last.instrument_id, []))
        elif family_of(last) == "price" and last.interval != "1w":
            if home is not None:
                ch = _home_session_change(last, history, home)
            elif session:
                ch = _price_change(last, history, nyse_prev, brief_day)
            else:
                ch = _off_session_price_change(last, history, brief_day)
        else:
            ch = _official_change(last, history)
        if (
            home is not None
            and last.instrument_id in closed_home
            and _session_day(last) < report_date
        ):
            ch = _home_close_missing(ch, home, report_date)
        if _may_roll(ch):
            assert ch.previous is not None
            rows = contract_rows(duck, last.instrument_id, _value_day(ch.previous), report_time)
            ch = _contract_roll(ch, rows)
        out.append(_ranked(ch, shown.get(last.instrument_id), since, first))
    return tuple(out)


def _home_close_missing(ch: ChangeRow, home: HomeExchange, report_date: date) -> ChangeRow:
    """Say that a foreign index's session of ``report_date`` has closed but its close is not
    stored yet (PR #102 review round 2: Yahoo's writer keeps a Tokyo bar only after Tokyo
    midnight, about 10:00 ET), so the move shown is the session before, never read as today's."""
    shown = _session_day(ch.last)
    text = (
        f"{_exchange_name(home)} close of {report_date:%a} {report_date.day} {report_date:%b} "
        f"not yet stored; this is the {shown:%a} {shown.day} {shown:%b} session"
    )
    return replace(ch, note=f"{ch.note}; {text}" if ch.note else text)


def _exchange_name(home: HomeExchange) -> str:
    return home.basis.removeprefix("previous ").removesuffix(" close")


#: the morning brief's scheduled fire time, ET (``.github/workflows/morning.yml``: the cron that
#: lands in the 06:00-07:00 ET window). The dashboard anchors "new since the previous brief" to
#: the day's archived brief, or to this time when none is archived yet.
BRIEF_CLOCK_ET = "06:15"


@dataclass(frozen=True)
class PreviousBrief:
    """A brief that actually ran: the ET date it reported and its report time (aware UTC),
    read from the archive (``report.archived.previous_brief``)."""

    report_date: date
    report_time: datetime


def previous_brief_of(
    report_date: date, brief_time: datetime, archived: PreviousBrief | None = None
) -> PreviousBrief:
    """The brief "new since the previous brief" (P-024) compares with (PR #104 review).

    ``archived`` is the latest brief archived before this report: used when it reported an
    earlier date and was written by ``brief_time``. That is the brief readers last received: a
    holiday brief that a manual run archived, or an older one when a scheduled run was missed.
    Otherwise (nothing archived, as in tests and before the first run) the previous XNYS session
    at ``brief_time``'s ET clock time: the scheduled morning job runs on XNYS sessions only
    (``pipeline/jobs.py``), so no brief runs on a holiday or a weekend, and the session after
    an XNYS holiday ranks the holiday's values once."""
    if (
        archived is not None
        and archived.report_date < report_date
        and ensure_utc(archived.report_time) <= ensure_utc(brief_time)
    ):
        return PreviousBrief(archived.report_date, ensure_utc(archived.report_time))
    day = prev_business_day("XNYS", report_date)
    return PreviousBrief(day, et_to_utc(day, f"{to_et(brief_time):%H:%M}"))


def previous_brief_time(
    report_date: date, brief_time: datetime, archived: PreviousBrief | None = None
) -> datetime:
    """The previous brief's report time (aware UTC), :func:`previous_brief_of`."""
    return previous_brief_of(report_date, brief_time, archived).report_time


#: the US cash close (ET): an intraday price stamped before it, on a day whose own close is
#: stored, is superseded by that close (PR #102 review: a stale quote is never the value shown)
US_CLOSE_HHMM = "16:00"


def _superseding_close(last: ValueRow, history: list[ValueRow]) -> ValueRow | None:
    """The stored daily close of ``last``'s own series (like-for-like) for a session at or after
    ``last``'s, when ``last`` is an intraday price taken before that close; None otherwise.

    A foreign index (its own session rules), an FX pair (no close: its NY 17:00 quote) and any
    dated value are left as they are."""
    if (
        last.interval in OFFICIAL_INTERVALS
        or last.instrument_id in HOME_EXCHANGES
        or last.kind == "fx"
        or family_of(last) not in ("price", "yield")
    ):
        return None
    day = _et(last)
    before_close = f"{to_et(last.as_of):%H:%M}" < US_CLOSE_HHMM
    closes = [
        r
        for r in history
        if r.field == "close"
        and r.interval == "1d"
        and like_for_like(last, r)
        and (_et(r) > day or (_et(r) == day and before_close))
    ]
    return max(closes, key=lambda r: (r.as_of, r.ingested_at)) if closes else None


def _home_closed_ids(at: datetime, report_date: date) -> list[str]:
    """Foreign indices whose exchange held a session on ``report_date`` and closed it by ``at``."""
    at = ensure_utc(at)
    return [
        iid
        for iid, home in HOME_EXCHANGES.items()
        if is_business_day(home.calendar, report_date)
        and datetime.combine(report_date, time.fromisoformat(home.close_hhmm), ZoneInfo(home.tz))
        <= at
    ]


def _finished_home_bars(
    duck: duckdb.DuckDBPyConnection,
    at: datetime,
    report_date: date,
    exclude_tiers: Collection[int] = (),
) -> dict[str, ValueRow]:
    """Foreign indices' daily bars dated ``report_date`` whose exchange has closed by ``at``
    (Tokyo closes hours before a 07:00 ET brief; London's and Frankfurt's do not). The
    current-day filter leaves every other bar of the day out. Yahoo's writer keeps a Tokyo bar
    only once its date is past in Tokyo (about 10:00 ET), so before then the morning brief has
    none and the row says so (:func:`_home_close_missing`)."""
    at = ensure_utc(at)
    ids = _home_closed_ids(at, report_date)
    if not ids:
        return {}
    tier_sql, tier_params = _tier_filter(exclude_tiers)
    marks = ", ".join("?" for _ in ids)
    sql = (
        f"{_SELECT} WHERE o.as_of <= ? AND o.as_of > ? AND o.interval = '1d' "
        f"AND o.field = 'close' AND o.instrument_id IN ({marks}) AND {_ET_DATE} = ?{tier_sql} "
        f"QUALIFY row_number() OVER (PARTITION BY o.instrument_id ORDER BY {_ORDER}) = 1"
    )
    # the as_of floor only narrows the scan: a bar dated report_date is stamped within a day of it
    floor = et_to_utc(report_date, "00:00") - timedelta(days=1)
    rows = _rows(duck, sql, [at, at, floor, *ids, report_date, *tier_params])
    return {r.instrument_id: r for r in rows}


def like_for_like(value: ValueRow, baseline: ValueRow) -> bool:
    """True when ``baseline`` measures the same thing as ``value`` (P-024).

    Same source, dataset and field, or a pair listed in :data:`LIKE_FOR_LIKE`.
    """
    v = (value.source, value.dataset, value.field)
    b = (baseline.source, baseline.dataset, baseline.field)
    return v == b or (v, b) in LIKE_FOR_LIKE


def _session_day(row: ValueRow) -> date:
    """The trading day a value belongs to: a dated row's own date; an intraday row's date in its
    home exchange's zone for a foreign index (Tokyo's Tuesday quote at 01:45 ET), else in ET."""
    home = HOME_EXCHANGES.get(row.instrument_id)
    if row.interval in OFFICIAL_INTERVALS or home is None:
        return _et(row)
    return ensure_utc(row.as_of).astimezone(ZoneInfo(home.tz)).date()


def _not_new(
    last: ValueRow, shown: ValueRow | None, since: datetime, first: FirstStored
) -> str | None:
    """Why ``last`` is not new since the previous brief, which showed ``shown``; None if new.

    P-024 and the planner's ruling on T61. ``shown`` is that brief's own value, point-in-time on
    ``ingested_at``: a value first stored after the brief is new even when dated earlier (FRED
    publishes a day late), and a value the brief already had is not. The value must belong to a
    later trading day than ``shown``, or (a US market) the same day at a later instant. A
    foreign index's session is scored once: a later quote of the session the previous brief
    already showed, against the same previous-session close, is not scored again.
    """
    if shown is None:
        return None
    brief = to_et(since)
    when = f"{brief.day} {brief:%b} {brief:%H:%M} ET"
    day, shown_day = _session_day(last), _session_day(shown)
    home = HOME_EXCHANGES.get(last.instrument_id)
    if day == shown_day and home is not None:
        session = f"{_exchange_name(home)} session of {day.day} {day:%b}"
        return f"{session} already in the previous brief ({when})"
    if day > shown_day or (
        day == shown_day
        and last.interval not in OFFICIAL_INTERVALS
        and ensure_utc(last.as_of) > ensure_utc(shown.as_of)
    ):
        return None
    if (
        day == shown_day
        and _close_after_shown_print(last, shown)
        and ensure_utc(first.get(_version_key(last), last.ingested_at)) > ensure_utc(since)
    ):
        return None
    dated = to_et(last.as_of)
    text = f"{dated.day} {dated:%b}"
    if last.interval not in OFFICIAL_INTERVALS:
        text += f" {dated:%H:%M} ET"
    return f"value dated {text}, not new since the previous brief ({when})"


def _close_after_shown_print(last: ValueRow, shown: ValueRow) -> bool:
    """True when ``last`` is its session's daily close and the previous brief showed only an
    earlier intraday print of the same session (PR #102 review round 2: a Friday pre-market
    quote in Friday's brief never makes Friday's close old news on Saturday, an XNYS holiday
    morning, or for a quoted yield the next morning). The close comes after any print taken
    before it, so it is new and measured close to close, provided that brief could not see it:
    :func:`_not_new` also asks that the close's earliest stored copy (:func:`_first_stored`)
    came after the brief (review round 3)."""
    return (
        last.interval == "1d"
        and last.field == "close"
        and shown.interval not in OFFICIAL_INTERVALS
        and f"{to_et(shown.as_of):%H:%M}" < US_CLOSE_HHMM
    )


#: one stored value's natural key: (instrument_id, source, dataset, field, interval, as_of)
VersionKey = tuple[str, str, str, str, str, datetime]
#: the earliest ``ingested_at`` of each version key looked up
FirstStored = dict[VersionKey, datetime]


def _version_key(row: ValueRow) -> VersionKey:
    return (row.instrument_id, row.source, row.dataset, row.field, row.interval,
            ensure_utc(row.as_of))  # fmt: skip


def _first_stored(
    duck: duckdb.DuckDBPyConnection, rows: Sequence[ValueRow], at: datetime
) -> FirstStored:
    """When each of ``rows`` was first stored (its earliest ``ingested_at`` up to ``at``).

    ``obs_pit`` gives the latest stored copy, and Yahoo's history jobs store their last ten days
    again on every run, so only the earliest copy says what an earlier brief could see (PR #102
    review round 3). One small query, and none when ``rows`` is empty."""
    if not rows:
        return {}
    ids = sorted({r.instrument_id for r in rows})
    stamps = sorted({ensure_utc(r.as_of) for r in rows})
    id_marks = ", ".join("?" for _ in ids)
    as_of_marks = ", ".join("?" for _ in stamps)
    sql = (  # placeholders only; every value is a bound parameter
        "SELECT instrument_id, source, dataset, field, interval, as_of, min(ingested_at) "  # noqa: S608
        f"FROM obs_all WHERE ingested_at <= ? AND instrument_id IN ({id_marks}) "
        f"AND as_of IN ({as_of_marks}) GROUP BY ALL"
    )
    wanted = {_version_key(r) for r in rows}
    out: FirstStored = {}
    for iid, src, ds, fld, itv, as_of, first in duck.execute(
        sql, [ensure_utc(at), *ids, *stamps]
    ).fetchall():
        key = (iid, src, ds, fld, itv, ensure_utc(as_of))
        if key in wanted:
            out[key] = first
    return out


#: one recorded code: (contract, ingested_at aware UTC), in read order
ContractRow = tuple[str, datetime]


def contract_rows(
    duck: duckdb.DuckDBPyConnection, instrument_id: str, p0: date, at: datetime
) -> list[ContractRow]:
    """The recorded codes one change's roll test reads (P-029, T74), point-in-time at ``at``.

    Rows of ``futures_contracts`` for ``instrument_id`` with a non-null ``contract`` and
    ``ingested_at <= at`` whose ET date (``et_date(ingested_at)``) is on or after the date
    ``ROLL_LAG_SESSIONS + 1`` XNYS sessions before ``p0``, plus the latest such row before that
    date (so the previous code is known). Ordered by ``ingested_at``, then ``fetch_id``.
    """
    since = add_business_days("XNYS", p0, -(ROLL_LAG_SESSIONS + 1))
    sql = (  # constants only; every value is a bound parameter
        "WITH r AS (SELECT contract, ingested_at, fetch_id, "
        "CAST(timezone('America/New_York', ingested_at) AS DATE) AS d FROM futures_contracts "
        "WHERE instrument_id = ? AND contract IS NOT NULL AND ingested_at <= ?) "
        "SELECT contract, ingested_at, fetch_id FROM ("
        "SELECT contract, ingested_at, fetch_id FROM r WHERE d >= ? "
        "UNION ALL (SELECT contract, ingested_at, fetch_id FROM r WHERE d < ? "
        "ORDER BY ingested_at DESC, fetch_id DESC LIMIT 1)) ORDER BY ingested_at, fetch_id"
    )
    params = [instrument_id, ensure_utc(at), since, since]
    return [(str(c), ensure_utc(t)) for c, t, _ in duck.execute(sql, params).fetchall()]


def _before_close(at: datetime) -> date | None:
    """``at``'s ET date when it is an XNYS session and ``at`` is before its close (early closes
    honoured); None otherwise."""
    at = ensure_utc(at)
    day = et_date(at)
    bounds = session_bounds_utc(day)
    return day if bounds is not None and at < bounds[1] else None


def first_bar_session(at: datetime) -> date:
    """The first XNYS session whose daily close a code recorded at ``at`` could describe: its ET
    date if that is a session and ``at`` is before the close, else the next XNYS session."""
    return _before_close(at) or next_business_day("XNYS", et_date(at))


def roll_window_start(old_at: datetime) -> date:
    """The first ET date a value could carry the new contract, from the last old-code row: its
    own ET date if it was recorded before 16:00 ET that day (any day: a manual run on a weekend or
    holiday morning, then a new-code eod row the same day), else the next *calendar* day (the eod
    run, 17:30 to 18:30 ET, records a quote on an XNYS holiday or weekend while CME trades)."""
    local = to_et(ensure_utc(old_at))
    day = local.date()
    return day if f"{local:%H:%M}" < US_CLOSE_HHMM else day + timedelta(days=1)


def roll_windows(rows: Sequence[ContractRow]) -> list[tuple[date, date]]:
    """``[start, end]`` ET-date windows of the code switches in ``rows`` (read order). The first
    row has no previous row, so it is never a switch."""
    out: list[tuple[date, date]] = []
    for (old, old_at), (new, new_at) in pairwise(rows):
        if new != old:
            end = add_business_days("XNYS", first_bar_session(new_at), ROLL_LAG_SESSIONS)
            out.append((roll_window_start(old_at), end))
    return out


def _value_day(row: ValueRow) -> date:
    """A value's ET date for the roll rule: a dated row's own date; a quote's fetch ET date
    (``et_date(ingested_at)``), since its ``as_of`` is market time and may fall on another day."""
    if row.interval in OFFICIAL_INTERVALS:
        return _et(row)
    return et_date(row.ingested_at)


#: the source whose continuous futures the recorded codes describe (T74)
ROLL_SOURCE = "yahoo"


def _may_roll(ch: ChangeRow) -> bool:
    """An ``ok`` change of a future, both ends from Yahoo (a FRED spot value on the same
    instrument is never a contract), that no builder has already left unranked."""
    return (
        ch.status == "ok"
        and ch.previous is not None
        and ch.unranked_reason is None
        and ch.last.kind == "future"
        and ch.last.source == ROLL_SOURCE
        and ch.previous.source == ROLL_SOURCE
    )


def _contract_roll(ch: ChangeRow, rows: Sequence[ContractRow]) -> ChangeRow:
    """Mark ``ch`` ``"contract roll"`` when it overlaps a switch window in ``rows`` (P-029):
    ``p0 < end`` and ``p1 >= start``. Anything else is left as it is: a change with no number or
    another status, one a builder already left unranked, a non-future, and no switch."""
    if not _may_roll(ch):
        return ch
    assert ch.previous is not None
    p0, p1 = _value_day(ch.previous), _value_day(ch.last)
    for start, end in roll_windows(rows):
        if p0 < end and p1 >= start:
            return replace(ch, unranked_reason=ROLL_REASON, rankable=False)
    return ch


def _ranked(
    ch: ChangeRow, shown: ValueRow | None, since: datetime, first: FirstStored
) -> ChangeRow:
    if ch.status != "ok" or ch.previous is None or ch.unranked_reason is not None:
        return ch  # a builder already said why it may not rank (a move spanning two periods)
    if not like_for_like(ch.last, ch.previous):
        prev = ch.previous
        return replace(
            ch,
            unranked_reason=f"baseline is another series ({prev.source} {prev.dataset} "
            f"{prev.field}), not {ch.last.source} {ch.last.dataset} {ch.last.field}",
        )
    reason = _not_new(ch.last, shown, since, first) or _not_after_baseline(ch.last, ch.previous)
    if reason is not None:
        return replace(ch, unranked_reason=reason)
    return replace(ch, rankable=True)


def _not_after_baseline(last: ValueRow, prev: ValueRow) -> str | None:
    """Why ``last`` is not later than its baseline close; None when it is (T61 review).

    A stale quote must never be ranked against a later close. A dated baseline (a daily close,
    a weekly or monthly value) stands for its whole day, whose close time differs by market, so
    the value must belong to a later trading day (:func:`_session_day`). An intraday baseline
    (an FX pair's 17:00 ET quote) is always earlier than the value already (``_fx_change``).
    """
    if prev.interval not in OFFICIAL_INTERVALS:
        return None  # an FX pair's 17:00 quote: _fx_change keeps only earlier quotes already
    day, base = _session_day(last), _et(prev)
    if day > base:
        return None
    dated = to_et(last.as_of)
    when = f"{dated.day} {dated:%b}"
    if last.interval not in OFFICIAL_INTERVALS:
        when += f" {dated:%H:%M} ET"
    return f"value dated {when}, not after its baseline close ({base.day} {base:%b})"


def _pick_close(last: ValueRow, closes: list[ValueRow]) -> tuple[ValueRow | None, str | None]:
    """The baseline among ``closes`` (best first) and its note.

    A like-for-like close wins. Failing that, a future gets none (never a spot series from
    another source); anything else falls back to the best close, with a note.
    """
    for r in closes:
        if like_for_like(last, r):
            return r, None
    if not closes or last.kind == "future":
        return None, None
    prev = closes[0]
    return prev, f"baseline from {prev.source} {prev.dataset}, not {last.source} {last.dataset}"


def _close_change(
    last: ValueRow, closes: list[ValueRow], basis: str, day: date | None = None
) -> ChangeRow:
    prev, note = _pick_close(last, closes)
    ch = _change(last, prev, basis, "ok" if prev else "no_baseline", note)
    if prev is None and last.kind == "future":
        # T61 review: say why a future has no change; it never falls back to another series
        on = f" for {day:%a} {day.day} {day:%b}" if day is not None else ""
        ch = replace(
            ch,
            note=f"no {source_name(last.source)} daily close stored{on}; a future is never "
            "compared with another series",
        )
    return ch


def _daily_closes(history: list[ValueRow], on: date) -> list[ValueRow]:
    return [r for r in history if r.field == "close" and r.interval == "1d" and _et(r) == on]


def _holiday_closes(
    last: ValueRow, history: list[ValueRow], base: date, brief_day: date
) -> list[ValueRow]:
    """A future's own daily close of a session it traded on an XNYS holiday (CME's Thanksgiving
    session), when the previous brief covered that holiday (it ran on the holiday or later,
    ``brief_day``): the latest stored close dated on an XNYS holiday weekday after the XNYS
    session ``base`` and before the value's own day, of the same series as the close of
    ``base`` it would otherwise be measured from. Empty for anything but a future, or when none
    is stored. A bar of another source on the holiday is never used (it may be a stale or wrong
    row, not that market's session), nor a weekend bar of a source without a weekend filter.

    When no brief covered the holiday (the scheduled case: no brief runs on one), the holiday
    session's move belongs in the next brief, measured from the last close the previous brief
    showed, so this is empty and the caller keeps ``base``."""
    if last.kind != "future":
        return []
    ref, _ = _pick_close(last, _daily_closes(history, base))
    if ref is None:
        return []
    series = (ref.source, ref.dataset, ref.field)
    day = _session_day(last)
    own = [
        r
        for r in history
        if r.interval == "1d"
        and (r.source, r.dataset, r.field) == series
        and base < _et(r) < day
        and _et(r) <= brief_day
        and _et(r).weekday() < 5
        and not is_business_day("XNYS", _et(r))
    ]
    latest = max((_et(r) for r in own), default=None)
    return [r for r in own if _et(r) == latest]


def _price_change(
    last: ValueRow, history: list[ValueRow], nyse_prev: date, brief_day: date
) -> ChangeRow:
    if last.interval == "1d" and _et(last) >= nyse_prev:
        return _change(last, None, BASIS_NYSE_CLOSE, "no_move_yet")
    if holiday := _holiday_closes(last, history, nyse_prev, brief_day):
        day = _et(holiday[0])
        return _close_change(last, holiday, session_close_basis(day), day)
    return _close_change(last, _daily_closes(history, nyse_prev), BASIS_NYSE_CLOSE, nyse_prev)


def _off_session_price_change(
    last: ValueRow, history: list[ValueRow], brief_day: date
) -> ChangeRow:
    """Price change on a day that is not an XNYS session (module docstring, T60 bug 4)."""
    # S <= L: the session before S. S > L (a holiday trade): L itself, which is also the
    # session before S, since no session lies between L and the report date.
    base = prev_business_day("XNYS", _et(last))
    if holiday := _holiday_closes(last, history, base, brief_day):
        base = _et(holiday[0])
        return _close_change(last, holiday, session_close_basis(base), base)
    return _close_change(last, _daily_closes(history, base), session_close_basis(base), base)


def _home_session_change(last: ValueRow, history: list[ValueRow], home: HomeExchange) -> ChangeRow:
    """A foreign index against its own exchange's previous session (P-024, T61).

    The session is the one before the last value's exchange-local date: a dated row's own date
    (Yahoo dates a daily bar by the exchange-local day), a quote's date in the exchange's zone.
    """
    if last.interval in DATED_INTERVALS:
        local = _et(last)
    else:
        local = ensure_utc(last.as_of).astimezone(ZoneInfo(home.tz)).date()
    base = prev_business_day(home.calendar, local)
    return _close_change(last, _daily_closes(history, base), home.basis, base)


def _is_fx_price(row: ValueRow) -> bool:
    return row.kind == "fx" and family_of(row) == "price"


def _ny_close_quotes(
    duck: duckdb.DuckDBPyConnection,
    at: datetime,
    instrument_ids: Sequence[str],
    exclude_tiers: Collection[int] = (),
) -> list[ValueRow]:
    """Intraday rows of ``instrument_ids`` stamped within ``FX_CLOSE_WINDOW`` of 17:00 ET."""
    if not instrument_ids:
        return []
    at = ensure_utc(at)
    tier_sql, tier_params = _tier_filter(exclude_tiers)
    ids = ", ".join("?" for _ in instrument_ids)
    hours = FX_CLOSE_WINDOW.total_seconds() / 3600
    close_h = int(FX_CLOSE_HHMM[:2])
    local = "timezone('America/New_York', o.as_of)"
    sql = (
        f"{_SELECT} WHERE o.as_of <= ? AND o.as_of > ? AND o.instrument_id IN ({ids}) "
        f"AND o.field IN ({_VALUE_FIELDS_SQL}) AND o.interval IN ('tick', '1m') "
        f"AND abs(hour({local}) + minute({local}) / 60.0 - {close_h}) <= {hours}{tier_sql} "
        f"ORDER BY o.instrument_id, o.as_of DESC, {_ORDER}"
    )
    since = at - timedelta(days=FX_CLOSE_LOOKBACK + 4)  # weekends on top of the weekdays
    return _rows(duck, sql, [at, at, since, *instrument_ids, *tier_params])


def _ny_closes_before(t: datetime) -> list[datetime]:
    """The ``FX_CLOSE_LOOKBACK`` latest weekday 17:00 ET instants strictly before ``t``."""
    out: list[datetime] = []
    d = et_date(t)
    while len(out) < FX_CLOSE_LOOKBACK:
        close = et_to_utc(d, FX_CLOSE_HHMM)
        if d.weekday() < 5 and close < ensure_utc(t):
            out.append(close)
        d -= timedelta(days=1)
    return out


def _fx_change(last: ValueRow, quotes: list[ValueRow]) -> ChangeRow:
    """An FX pair against its own stored quote at the previous New York close (P-024, T61)."""
    series = [
        q
        for q in quotes
        if (q.source, q.dataset, q.field) == (last.source, last.dataset, last.field)
        and ensure_utc(q.as_of) < ensure_utc(last.as_of)
    ]
    closes = _ny_closes_before(last.as_of)
    for close in closes:
        near = [q for q in series if abs(ensure_utc(q.as_of) - close) <= FX_CLOSE_WINDOW]
        if near:
            prev = min(near, key=lambda q: (abs(ensure_utc(q.as_of) - close), -q.as_of.timestamp()))
            basis = f"{BASIS_NY_CLOSE}, {to_et(prev.as_of):%H:%M} ET quote"
            ch = _change(last, prev, basis, "ok")
            if close == closes[0] or ch.status != "ok":
                return ch
            # walked back past a missing close: a move over more than one FX day, never ranked
            want = to_et(closes[0])
            return replace(
                ch,
                note=f"no {last.source} quote stored near the {want:%a} {want.day} {want:%b} "
                "NY close",
                unranked_reason="spans more than one FX day",
            )
    return _change(last, None, BASIS_NY_CLOSE, "no_baseline")


#: sources of official yields (par curve, FRED); any other source's yield is a quoted yield
OFFICIAL_YIELD_SOURCES: frozenset[str] = frozenset({"treasury", "fred"})


def _quoted_yield(row: ValueRow) -> bool:
    """A yield from a non-official source (Yahoo ^TNX / ^IRX), quote or its own daily close
    (PR #102 review round 2: a quote superseded by its Yahoo close stays a quoted yield)."""
    return family_of(row) == "yield" and row.source not in OFFICIAL_YIELD_SOURCES


def _official_change(last: ValueRow, history: list[ValueRow]) -> ChangeRow:
    if last.interval not in OFFICIAL_INTERVALS or _quoted_yield(last):
        # a quoted yield (Yahoo ^IRX) against its own previous close when one is stored: the
        # official par yield measures something else (P-024, T61)
        own = [r for r in history if like_for_like(last, r) and _et(r) < _et(last)]
        if own:
            prev = own[0]
            ch = _change(last, prev, f"previous {source_name(prev.source)} close", "ok")
            session = prev_business_day("SIFMA_US", _et(last))
            if ch.status != "ok" or _et(prev) >= session:
                return ch
            # a missing close in between: a move over more than one session, never ranked
            return replace(
                ch,
                note=f"baseline close dated {_et(prev).day} {_et(prev):%b}, not the previous "
                f"session ({session.day} {session:%b})",
                unranked_reason="spans more than one session",
            )
    earlier = [r for r in history if r.as_of < last.as_of]
    if last.interval in OFFICIAL_INTERVALS:
        same = [
            r
            for r in earlier
            if (r.source, r.dataset, r.field) == (last.source, last.dataset, last.field)
        ]
        # a weekly value is only ever compared with the previous week of the same series
        earlier = same if last.interval == "1w" else same or earlier
    previous = earlier[0] if earlier else None  # history is newest first, best tier first
    note = None
    if previous is not None and last.interval not in OFFICIAL_INTERVALS:
        note = f"{last.source} {last.interval} value against an official {previous.source} baseline"
    elif previous is not None and previous.source != last.source:
        note = f"baseline from {previous.source}, not {last.source}"
    basis = BASIS_WEEKLY if last.interval == "1w" else BASIS_OFFICIAL
    ch = _change(last, previous, basis, "ok" if previous else "no_baseline", note)
    cal = _OFFICIAL_CALENDARS.get((last.source, last.dataset))
    if ch.status != "ok" or previous is None or last.interval != "1d" or cal is None:
        return ch
    expected = prev_business_day(cal, _et(last))
    if _et(previous) >= expected:
        return ch
    # T61 review: a missing day in an official series is a two-day move, never ranked as one
    gap = (
        f"baseline dated {_et(previous).day} {_et(previous):%b}, not the previous session "
        f"({expected.day} {expected:%b})"
    )
    return replace(
        ch,
        note=f"{ch.note}; {gap}" if ch.note else gap,
        unranked_reason="spans more than one session",
    )


# ---------------------------------------------------------------------------
# series
# ---------------------------------------------------------------------------


def series_all(
    duck: duckdb.DuckDBPyConnection, days: int, at: datetime
) -> dict[str, tuple[ValueRow, ...]]:
    """Official daily values of the last ``days`` calendar days, oldest first, per instrument.

    One value per instrument and ET date (tier 3, then 2, then 1; field close, yield, rate),
    point-in-time at ``at``; the current ET date is excluded.
    """
    return _series(duck, days, at, None)


def series(
    duck: duckdb.DuckDBPyConnection, instrument_id: str, days: int, at: datetime
) -> tuple[ValueRow, ...]:
    """:func:`series_all` for one instrument (empty tuple if it has no data)."""
    return _series(duck, days, at, instrument_id).get(instrument_id, ())


#: one daily series of one instrument: (instrument_id, source, dataset, field)
SeriesKey = tuple[str, str, str, str]


def series_key(row: ValueRow) -> SeriesKey:
    return (row.instrument_id, row.source, row.dataset, row.field)


def series_by_feed(
    duck: duckdb.DuckDBPyConnection,
    days: int,
    at: datetime,
    keys: Collection[SeriesKey] | None = None,
) -> dict[SeriesKey, tuple[ValueRow, ...]]:
    """Daily (``1d``) values of the last ``days`` calendar days, oldest first, per
    (instrument, source, dataset, field): one value per series and ET date (the latest
    ingested), point-in-time at ``at``, the current ET date excluded.

    Unlike :func:`series_all` it never mixes sources within a series, so a move can be scored
    in sigma against the history of its own baseline series (T61 review: a quoted yield's
    discount basis is not the official par yield's). ``keys`` limits the read to those series
    (the brief needs only each change's own baseline series: PR #102 review round 3 timing);
    None reads every series.
    """
    at = ensure_utc(at)
    params: list[Any] = [at, at, at - timedelta(days=days), et_date(at)]
    only = ""
    if keys is not None:
        if not keys:
            return {}
        ids = sorted({k[0] for k in keys})
        sources = sorted({k[1] for k in keys})
        datasets = sorted({k[2] for k in keys})
        only = (
            f" AND o.instrument_id IN ({', '.join('?' for _ in ids)})"
            f" AND o.source IN ({', '.join('?' for _ in sources)})"
            f" AND o.dataset IN ({', '.join('?' for _ in datasets)})"
        )
        params += [*ids, *sources, *datasets]
    sql = (
        f"{_SELECT} WHERE o.as_of <= ? AND o.as_of > ? AND o.interval = '1d' "
        f"AND o.field IN ({_DAILY_FIELDS_SQL}) AND {_current_day_filter()}{only} "
        f"QUALIFY row_number() OVER (PARTITION BY o.instrument_id, o.source, o.dataset, "
        f"o.field, {_ET_DATE} ORDER BY o.ingested_at DESC, o.fetch_id DESC) = 1 "
        "ORDER BY o.instrument_id, o.source, o.dataset, o.field, o.as_of"
    )
    wanted = None if keys is None else set(keys)
    out: dict[SeriesKey, list[ValueRow]] = {}
    for r in _rows(duck, sql, params):
        key = series_key(r)
        if wanted is None or key in wanted:
            out.setdefault(key, []).append(r)
    return {k: tuple(v) for k, v in out.items()}


def _series(
    duck: duckdb.DuckDBPyConnection, days: int, at: datetime, instrument_id: str | None
) -> dict[str, tuple[ValueRow, ...]]:
    at = ensure_utc(at)
    where = (
        f"o.as_of <= ? AND o.as_of > ? AND o.interval = '1d' AND o.field IN ({_DAILY_FIELDS_SQL}) "
        f"AND {_current_day_filter()}"
    )
    params: list[Any] = [at, at, at - timedelta(days=days), et_date(at)]
    if instrument_id is not None:
        where += " AND o.instrument_id = ?"
        params.append(instrument_id)
    sql = (
        f"{_SELECT} WHERE {where} "
        f"QUALIFY row_number() OVER (PARTITION BY o.instrument_id, {_ET_DATE} "
        f"ORDER BY {_ORDER}) = 1 ORDER BY o.instrument_id, o.as_of"
    )
    out: dict[str, list[ValueRow]] = {}
    for r in _rows(duck, sql, params):
        out.setdefault(r.instrument_id, []).append(r)
    return {k: tuple(v) for k, v in out.items()}


# ---------------------------------------------------------------------------
# lineage
# ---------------------------------------------------------------------------


def lineages(
    duck: duckdb.DuckDBPyConnection, rows: Sequence[ValueRow], role: str = "value"
) -> tuple[Lineage, ...]:
    """Provenance of ``rows`` (same order), joined to ``source_log`` by ``fetch_id``.

    ``role`` tags every result: ``value`` for a reported value, ``baseline`` for the value a
    change was measured against.
    """
    ids = sorted({r.fetch_id for r in rows})
    logs: dict[str, tuple[Any, ...]] = {}
    if ids:
        marks = ", ".join("?" for _ in ids)
        sql = (
            "SELECT fetch_id, requested_at, responded_at, latency_ms, http_status, status, "  # noqa: S608
            f"raw_key, sha256, rows_parsed FROM source_log WHERE fetch_id IN ({marks}) "
            "QUALIFY row_number() OVER (PARTITION BY fetch_id ORDER BY attempt DESC) = 1"
        )
        logs = {r[0]: r[1:] for r in duck.execute(sql, ids).fetchall()}
    empty: tuple[Any, ...] = (None,) * 8
    return tuple(replace(Lineage(r, *logs.get(r.fetch_id, empty)), role=role) for r in rows)


def lineage(duck: duckdb.DuckDBPyConnection, instrument_id: str, at: datetime) -> Lineage | None:
    """Provenance of the latest value of ``instrument_id`` at ``at`` (None if no value)."""
    rows = _snapshot(duck, at, et_date(at), instrument_id)
    return lineages(duck, rows)[0] if rows else None


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------

_STATUS_RANK = {"fail": 0, "warn": 1}
_FLAG_RANK = {"pass": 0, "warn": 1, "fail": 2}
_FETCH_OK = ("ok", "empty")


def health_summary(
    duck: duckdb.DuckDBPyConnection,
    target_date: date,
    *,
    expected_sources: Collection[str] | None = None,
    as_of: datetime | None = None,
) -> HealthSummary:
    """Quality-check and source status for ``target_date`` (empty tables give zero counts).

    Only the latest run for ``target_date`` is read, one run id for both tables (see the module
    docstring); within it a re-evaluated check counts once (the latest evaluation). Each
    cross-check is mirrored into ``dq_results`` as a ``consistency`` row (spec §7.2); those rows
    are left out of the DQ counts so a cross-check counts once, from ``crosscheck_results``.
    ``expected_sources`` defaults to every source with a feed in the config; a source with no
    fetch that day is ``missing``.

    A partial re-run (one that evaluated only some checks) is still the latest run, so it
    supersedes both check tables for ``target_date``: checks the earlier, fuller run recorded and
    the re-run did not repeat are not counted, in the DQ and the cross-check counts alike.

    ``as_of`` bounds every read: check rows evaluated after it, ``runs`` rows started after it
    and fetches requested after it are ignored. ``None`` reads everything.
    """
    dq = _latest_dq(duck, target_date, as_of)
    xc = _latest_xchecks(duck, target_date, as_of)
    issues: list[CheckItem] = [
        CheckItem("dq", n, st, ct, src, inst, None, obs, thr)
        for n, ct, src, inst, st, obs, thr in dq
        if st in _STATUS_RANK
    ]
    issues += [
        CheckItem(
            "crosscheck",
            n,
            st,
            None,
            f"{ls}/{rs}",
            li,
            grp,
            diff,
            warn if st == "warn" else fail,
            _ref_date(details),
        )
        for n, grp, ls, rs, st, diff, warn, fail, li, _ri, details in xc
        if st in _STATUS_RANK
    ]
    issues.sort(
        key=lambda i: (
            _STATUS_RANK[i.status],
            i.kind,
            i.name,
            i.instrument_id or "",
            i.source or "",
        )
    )

    def count(rows: list[tuple[Any, ...]], idx: int, status: str) -> int:
        return sum(1 for r in rows if r[idx] == status)

    run_sql, run_params = _bound("started_at", as_of)
    run = duck.execute(
        f"SELECT run_id, status FROM runs WHERE target_date = ?{run_sql} "  # noqa: S608
        "ORDER BY started_at DESC, run_id DESC LIMIT 1",
        [target_date, *run_params],
    ).fetchone()
    return HealthSummary(
        target_date=target_date,
        run_id=run[0] if run else None,
        run_status=run[1] if run else None,
        n_pass=count(dq, 4, "pass"),
        n_warn=count(dq, 4, "warn"),
        n_fail=count(dq, 4, "fail"),
        n_skip=count(dq, 4, "skip"),
        n_xcheck_pass=count(xc, 4, "pass"),
        n_xcheck_warn=count(xc, 4, "warn"),
        n_xcheck_fail=count(xc, 4, "fail"),
        issues=tuple(issues),
        sources=_source_health(duck, target_date, expected_sources, as_of),
    )


#: Cross-check rows with ``eval_at``, when the row was evaluated. ``at_time`` is the market time
#: the check refers to (a fix, a close, midnight of the ref date), not when it ran, and
#: ``crosscheck_results`` has no evaluation timestamp; so a row counts from the start of the run
#: that wrote it (``runs.started_at``). A row whose run has no ``runs`` row falls back to
#: ``at_time``.
_XC_EVAL = (
    "(SELECT x.*, coalesce(r.started_at, x.at_time) AS eval_at FROM xchecks x LEFT JOIN "
    "(SELECT run_id, max(started_at) AS started_at FROM runs GROUP BY run_id) r "
    "ON r.run_id = x.run_id)"
)


def _bound(column: str, as_of: datetime | None) -> tuple[str, list[Any]]:
    """`` AND <column> <= ?`` and its bound value (empty when ``as_of`` is None)."""
    if as_of is None:
        return "", []
    return f" AND {column} <= ?", [ensure_utc(as_of)]


def latest_check_run(duck: duckdb.DuckDBPyConnection, now: datetime) -> RunRef | None:
    """The run whose checks a status line should show at ``now`` (None if there is none).

    The run with the greatest ``target_date`` on or before ``et_date(now)`` that has check rows
    (``dq_results`` or ``crosscheck_results``, skipped checks included) evaluated at or before
    ``now`` (a cross-check counts from its run's ``started_at``; see ``_XC_EVAL``). Among that
    date's rows the newest run wins, as in ``health_summary``. A backfill run started later for
    an earlier date is therefore not chosen. ``started_at`` comes from the ``runs`` table (None
    when the run has no row there).
    """
    now = ensure_utc(now)
    today = et_date(now)
    row = duck.execute(
        "SELECT target_date, run_id FROM ("  # noqa: S608
        "SELECT target_date, run_id, evaluated_at AS ts, result_id FROM dq "
        "WHERE target_date <= ? AND evaluated_at <= ? "
        f"UNION ALL SELECT target_date, run_id, eval_at, result_id FROM {_XC_EVAL} "
        "WHERE target_date <= ? AND eval_at <= ?"
        ") ORDER BY target_date DESC, ts DESC, result_id DESC LIMIT 1",
        [today, now, today, now],
    ).fetchone()
    if row is None:
        return None
    started = duck.execute("SELECT max(started_at) FROM runs WHERE run_id = ?", [row[1]]).fetchone()
    return RunRef(row[0], row[1], started[0] if started else None)


def _latest_run(
    duck: duckdb.DuckDBPyConnection, target_date: date, as_of: datetime | None = None
) -> str | None:
    """The newest run that wrote any check row (``dq_results`` or ``crosscheck_results``).

    One run id serves both tables, so the DQ counts, the cross-check items and the instrument
    flags always describe the same run. A newer run that wrote only one of the two tables still
    wins: the other table then contributes nothing for that date. Rows evaluated after
    ``as_of`` (when given) are ignored; a cross-check counts from its run's ``started_at``
    (see ``_XC_EVAL``).
    """
    dq_sql, dq_params = _bound("evaluated_at", as_of)
    xc_sql, xc_params = _bound("eval_at", as_of)
    row = duck.execute(
        "SELECT run_id FROM ("  # noqa: S608
        f"SELECT run_id, evaluated_at AS ts, result_id FROM dq WHERE target_date = ?{dq_sql} "
        f"UNION ALL SELECT run_id, eval_at, result_id FROM {_XC_EVAL} "
        f"WHERE target_date = ?{xc_sql}"
        ") ORDER BY ts DESC, result_id DESC LIMIT 1",
        [target_date, *dq_params, target_date, *xc_params],
    ).fetchone()
    return row[0] if row else None


def _latest_dq(
    duck: duckdb.DuckDBPyConnection, target_date: date, as_of: datetime | None = None
) -> list[tuple[Any, ...]]:
    """Single-source results of the latest run for ``target_date`` (mirrored rows left out)."""
    bound_sql, bound_params = _bound("evaluated_at", as_of)
    return duck.execute(
        "SELECT check_name, check_type, source, instrument_id, status, observed, threshold "  # noqa: S608
        f"FROM dq WHERE target_date = ? AND check_type <> 'consistency' AND run_id = ?{bound_sql} "
        "QUALIFY row_number() OVER (PARTITION BY check_name, "
        "coalesce(source, ''), coalesce(instrument_id, '') ORDER BY evaluated_at DESC, "
        "result_id DESC) = 1",
        [target_date, _latest_run(duck, target_date, as_of), *bound_params],
    ).fetchall()


def _latest_xchecks(
    duck: duckdb.DuckDBPyConnection, target_date: date, as_of: datetime | None = None
) -> list[tuple[Any, ...]]:
    """Cross-check results of the latest run for ``target_date``."""
    bound_sql, bound_params = _bound("eval_at", as_of)
    return duck.execute(
        "SELECT check_name, group_id, left_source, right_source, status, diff_bps, "  # noqa: S608
        "warn_bps, fail_bps, left_instrument, right_instrument, details_json "
        f"FROM {_XC_EVAL} WHERE target_date = ? AND run_id = ?{bound_sql} "
        "QUALIFY row_number() OVER (PARTITION BY check_name, coalesce(group_id, ''), "
        "left_instrument, right_instrument, left_source, right_source "
        "ORDER BY at_time DESC, result_id DESC) = 1",
        [target_date, _latest_run(duck, target_date, as_of), *bound_params],
    ).fetchall()


def instrument_flags(
    duck: duckdb.DuckDBPyConnection, target_date: date, *, as_of: datetime | None = None
) -> dict[str, str]:
    """Worst check status per instrument for ``target_date``: ``fail`` > ``warn`` > ``pass``.

    Reads single-source results (by ``instrument_id``) and cross-checks (both instruments of
    the pair) of the latest run. ``skip`` counts as no result; an instrument with no
    pass/warn/fail result is absent from the mapping (callers show ``none``). ``as_of`` (when
    given) ignores check rows evaluated after it, as in :func:`health_summary`.
    """
    worst: dict[str, str] = {}

    def note(iid: str | None, status: str) -> None:
        if iid and _FLAG_RANK.get(status, -1) > _FLAG_RANK.get(worst.get(iid, ""), -1):
            worst[iid] = status

    for r in _latest_dq(duck, target_date, as_of):
        note(r[3], r[4])
    for r in _latest_xchecks(duck, target_date, as_of):
        note(r[8], r[4])
        note(r[9], r[4])
    return worst


def _ref_date(details_json: str | None) -> date | None:
    """``details.ref_date`` of a cross-check row (None when absent or malformed)."""
    try:
        ref = json.loads(details_json or "{}").get("ref_date")
        return date.fromisoformat(ref) if isinstance(ref, str) else None
    except (ValueError, AttributeError):
        return None


def _source_health(
    duck: duckdb.DuckDBPyConnection,
    target_date: date,
    expected: Collection[str] | None,
    as_of: datetime | None = None,
) -> tuple[SourceHealth, ...]:
    if expected is None:
        expected = [r[0] for r in duck.execute("SELECT DISTINCT source FROM dim_feed").fetchall()]
    bound_sql, bound_params = _bound("requested_at", as_of)
    rows = duck.execute(
        "SELECT source, status, count(*) FROM source_log WHERE "  # noqa: S608
        f"CAST(timezone('America/New_York', requested_at) AS DATE) = ?{bound_sql} "
        "GROUP BY source, status",
        [target_date, *bound_params],
    ).fetchall()
    stats: dict[str, dict[str, int]] = {}
    for source, status, n in rows:
        stats.setdefault(source, {})[status] = n
    out: list[SourceHealth] = []
    for source in sorted(set(expected) | set(stats)):
        by_status = stats.get(source, {})
        total = sum(by_status.values())
        ok = sum(by_status.get(s, 0) for s in _FETCH_OK)
        skipped = by_status.get("skipped_calendar", 0)
        if total == 0:
            status = "missing"
        elif ok:
            status = "ok"
        elif skipped == total:
            status = "skipped"
        else:
            status = "failed"
        out.append(SourceHealth(source, status, total, total - ok - skipped))
    return tuple(out)


# ---------------------------------------------------------------------------
# labels shared by report and dashboard (P-009)
# ---------------------------------------------------------------------------


def field_label(row: ValueRow) -> str:
    """What the value *is*: never calls a yield or an ECB fix a close."""
    if row.field == "rate":
        if row.source != "ecb":
            return "rate"
        return "ECB derived cross rate" if row.is_derived else "ECB reference rate"
    if row.field == "yield" or row.kind == "yield":
        return "yield"
    return _FIELD_LABELS.get(row.field, row.field)  # close | last | level


_FIELD_LABELS = {"net_position": "net speculative position", "open_interest": "open interest"}


def value_label(row: ValueRow) -> str:
    """Instrument name plus its field label, e.g. ``Euro / US dollar (ECB reference rate)``."""
    label = field_label(row)
    return row.name if label.lower() in row.name.lower() else f"{row.name} ({label})"


# ---------------------------------------------------------------------------
# Today's calendar and the Company section (P-024, card T65): ``events`` and ``filings``
# ---------------------------------------------------------------------------
#
# Neither table has a DuckDB view (they are not observations), so these helpers read them with
# ``Datasets`` (or take frames already read) and always go through ``schemas.current_rows``.
# Point in time: rows ingested after ``now`` and ``source_log`` rows that responded after it
# are ignored, so a brief written earlier reads the same rows later. "Newest" in
# ``current_rows`` means the latest ``ingested_at`` (= the fetch's ``responded_at``) per scope,
# ties to the larger ``run_id``.
#
# ``events_today(datasets, now, horizon_days)``         current events, ET today .. +horizon
# ``company_filings(datasets, instrument_id, now, insider_days)``
#                                                       latest 10-Q/10-K, insiders, 13F holders
# ``current_events`` / ``company_filings_from_frame``   the same over frames already read


@dataclass(frozen=True)
class EventItem:
    """One scheduled release or auction (``events``)."""

    event_date: date  # ET calendar date
    scheduled_at: datetime | None  # UTC instant when the time is known
    kind: str  # release | auction
    title: str
    source: str
    dataset: str
    period: str | None
    url: str | None
    details: Mapping[str, Any]


@dataclass(frozen=True)
class FilingRef:
    """A filing (row ``seq = 0``): the latest 10-Q or 10-K."""

    accession: str
    form: str
    filed_date: date
    period: date | None
    url: str


@dataclass(frozen=True)
class InsiderTrade:
    """One Form 4 non-derivative transaction."""

    accession: str
    form: str
    filed_date: date
    trade_date: date
    party: str
    party_role: str | None
    trade_code: str
    side: str  # buy | sell | other
    shares: float
    price: float | None  # USD per share
    value_usd: float | None
    plan_10b5_1: bool
    url: str


@dataclass(frozen=True)
class InsiderSummary:
    """Form 4 transactions filed in ``[since, as-of date]`` and their totals (USD).

    ``net_usd`` = ``buys_usd - sells_usd`` (positive is net buying); trades with no price are
    left out of the sums and counted in ``n_unpriced``. ``n_10b5_1`` counts the buys and sells
    marked as under a Rule 10b5-1 plan (other codes, such as an option exercise, are not counted).
    """

    since: date
    trades: tuple[InsiderTrade, ...]
    n_buys: int
    n_sells: int
    buys_usd: float
    sells_usd: float
    net_usd: float
    n_10b5_1: int
    n_unpriced: int
    #: Form 4/As that could not be matched to one original (two or more candidates): their
    #: candidates are left out, so a Form 4 nobody amended may be missing; the section says so
    n_ambiguous: int = 0
    #: Form 4/As held back by the latest fetch because a possible original could not be read
    #: (a 404): the stored rows stay as they were, which may be the pre-amendment trade
    n_held_back: int = 0


@dataclass(frozen=True)
class HolderChange:
    """A 13F holder's position at ``period`` end and its change from the previous quarter."""

    party: str
    party_cik: str
    period: date
    filed_date: date
    shares: float
    shares_change: float
    value_usd: float | None
    accession: str
    form: str
    url: str


@dataclass(frozen=True)
class CompanyFilings:
    """Everything the Company section shows for one stock."""

    instrument_id: str
    latest_filing: FilingRef | None
    insiders: InsiderSummary
    #: the newest 13F as-of quarter end among ``holders`` (filed up to 45 days after it);
    #: each holder is at its own latest period (``HolderChange.period``), which can be older
    holders_period: date | None
    holders: tuple[HolderChange, ...]

    @property
    def holders_periods_differ(self) -> bool:
        """Some holders are still at an older quarter than ``holders_period`` (the 13F filing
        window): show ``HolderChange.period`` per holder ("as of") rather than once."""
        return len({h.period for h in self.holders}) > 1


def _known_at(df: pd.DataFrame, column: str, at: datetime) -> pd.DataFrame:
    """Rows of ``df`` whose ``column`` (tz-aware) is not after ``at``."""
    if df.empty:
        return df
    stamps = pd.to_datetime(df[column], utc=True)
    return df[stamps <= pd.Timestamp(ensure_utc(at))].reset_index(drop=True)


def _opt(value: Any) -> Any:
    """``None`` for pandas' missing markers, else the value."""
    if value is None:
        return None
    try:
        return None if bool(pd.isna(value)) else value
    except (TypeError, ValueError):
        return value


def current_events(
    events: pd.DataFrame,
    source_log: pd.DataFrame | None,
    now: datetime,
    horizon_days: int,
) -> list[EventItem]:
    """Current events dated ET ``today .. today + horizon_days``, by date then time then title.

    ``events`` and ``source_log`` are the stored tables (any partitions); rows known after
    ``now`` are ignored, then ``current_rows("events", ...)`` picks each scope's newest run.
    """
    known = _known_at(events, "ingested_at", now)
    log = _known_at(source_log, "responded_at", now) if source_log is not None else None
    cur = current_rows("events", known, log)
    today = et_date(now)
    last = today + timedelta(days=horizon_days)
    out: list[EventItem] = []
    for r in cur.to_dict("records"):
        day = r["event_date"]
        if not today <= day <= last:
            continue
        at = _opt(r["scheduled_at"])
        out.append(
            EventItem(
                event_date=day,
                scheduled_at=ensure_utc(at.to_pydatetime()) if at is not None else None,
                kind=str(r["kind"]),
                title=str(r["title"]),
                source=str(r["source"]),
                dataset=str(r["dataset"]),
                period=_opt(r["period"]),
                url=_opt(r["url"]),
                details=json.loads(r["details_json"]) if r["details_json"] else {},
            )
        )
    far = datetime.max.replace(tzinfo=ensure_utc(now).tzinfo)
    out.sort(key=lambda e: (e.event_date, e.scheduled_at or far, e.title, e.source))
    return out


def events_today(
    datasets: Datasets,
    now: datetime,
    horizon_days: int,
    *,
    source_log: pd.DataFrame | None = None,
) -> list[EventItem]:
    """:func:`current_events` over the stored ``events`` and ``source_log`` tables.

    Pass ``source_log`` when it is already read (the dashboard caches it) to skip that read.
    """
    log = source_log if source_log is not None else datasets.read("source_log")
    return current_events(datasets.read("events"), log, now, horizon_days)


def latest_amendments_only(filings: pd.DataFrame) -> pd.DataFrame:
    """Keep, for each original, only its latest amendment (P-024 review, round 3).

    ``current_rows`` drops a filing that a current amendment names in ``amends_accession``,
    but two amendments of one original would both survive and double-count. Among the filing
    rows (``seq = 0``) naming the same ``(instrument_id, amends_accession)`` the one with the
    latest ``filed_date`` (ties: the larger accession) is kept, with all its rows; the other
    amendments' rows are dropped.

    A Form 4/A that the writer could not match to exactly one original carries
    ``amendment_unmatched`` and ``amends_candidates`` in its seq 0 ``details_json``
    (``sources/edgar.py``): every candidate original is dropped, so the amendment is counted
    alone and never next to its original (PR #102 review). Of several such amendments by one
    owner naming the same original (:func:`_unmatched_amendments`), only the latest is kept:
    they restate one original.
    """
    if filings.empty:
        return filings
    heads = filings[(filings["seq"] == 0) & filings["amends_accession"].notna()]
    drop: set[tuple[str, str]] = set()
    for _, grp in heads.groupby(["instrument_id", "amends_accession"], sort=False):
        ranked = sorted(
            zip(grp["filed_date"], grp["accession"], grp["instrument_id"], strict=True),
            reverse=True,
        )
        drop.update((inst, acc) for _, acc, inst in ranked[1:])
    candidates, grouped_out = _unmatched_amendments(filings)
    drop |= candidates | grouped_out
    if not drop:
        return filings
    keep = [
        (i, a) not in drop
        for i, a in zip(filings["instrument_id"], filings["accession"], strict=True)
    ]
    return filings[keep].reset_index(drop=True)


def _details(raw: object) -> dict[str, Any]:
    info = json.loads(raw) if isinstance(raw, str) and raw else {}
    return info if isinstance(info, dict) else {}


def _unmatched_amendments(
    filings: pd.DataFrame,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The rows :func:`latest_amendments_only` drops for Form 4/As matched to no single original:
    ``(instrument_id, accession)`` of every candidate original, and of every such amendment that
    a later one of the same owner, naming the same original, supersedes.

    Two unmatched amendments restate one original when they share the owner, the original date
    they name (``date_of_original_submission``) and the period (PR #102 review rounds 3-4: B6,
    B7, N2). An amendment with no candidates (its original is older than the fetch window) is
    grouped the same way, never by its empty candidate set, so amendments of two different old
    originals are both counted.
    """
    candidates: set[tuple[str, str]] = set()
    groups: dict[tuple[str, str, str, str], list[tuple[date, str]]] = {}
    heads = filings[(filings["seq"] == 0) & filings["amends_accession"].isna()]
    for inst, acc, filed, party, period, details in zip(
        heads["instrument_id"], heads["accession"], heads["filed_date"], heads["party_cik"],
        heads["period"], heads["details_json"], strict=True,
    ):  # fmt: skip
        info = _details(details)
        if not info.get("amendment_unmatched"):
            continue
        candidates.update((str(inst), str(c)) for c in info.get("amends_candidates") or ())
        named = str(info.get("date_of_original_submission") or "")
        key = (str(inst), str(_opt(party) or ""), named, str(_opt(period) or ""))
        groups.setdefault(key, []).append((filed, str(acc)))
    grouped_out = {
        (key[0], acc) for key, same in groups.items() for _, acc in sorted(same, reverse=True)[1:]
    }
    return candidates, grouped_out


def _ambiguous_amendments(rows: pd.DataFrame, since: date, until: date) -> int:
    """Form 4/A filing rows in the window that are not counted as written: those whose original
    could not be told from two or more candidates (``amends_candidates`` in their
    ``details_json``), and those a later amendment of the same original supersedes
    (:func:`_unmatched_amendments`). Each leaves something out, so the section says "check"."""
    heads = rows[(rows["seq"] == 0) & rows["amends_accession"].isna() & (rows["form"] == "4/A")]
    _, grouped_out = _unmatched_amendments(rows)
    n = 0
    for inst, acc, filed, details in zip(
        heads["instrument_id"], heads["accession"], heads["filed_date"], heads["details_json"],
        strict=True,
    ):  # fmt: skip
        if not since <= filed <= until:
            continue
        several = len(_details(details).get("amends_candidates") or ()) >= 2
        if several or (str(inst), str(acc)) in grouped_out:
            n += 1
    return n


#: ``details_json`` key the EDGAR writer sets on a company fetch's filing rows when it held a
#: Form 4/A back because a possible original was unreadable (``sources/edgar.py``)
HELD_BACK_KEY = "held_back_amendments"


def _held_back_amendments(rows: pd.DataFrame, since: date, until: date) -> int:
    """Form 4/As filed in the window that the newest company fetch held back (PR #102 review
    round 4, N1). The marker is read only from that fetch's rows, so a later run that held
    nothing back clears it."""
    heads = rows[(rows["seq"] == 0) & (rows["dataset"] == "company")]
    if heads.empty:
        return 0
    newest = heads["ingested_at"].max()
    held: set[str] = set()
    for details in heads.loc[heads["ingested_at"] == newest, "details_json"]:
        for item in _details(details).get(HELD_BACK_KEY) or ():
            if not isinstance(item, dict):
                continue
            try:
                filed = date.fromisoformat(str(item.get("filed")))
            except ValueError:
                continue
            if since <= filed <= until:
                held.add(str(item.get("accession")))
    return len(held)


def _insiders(rows: pd.DataFrame, since: date, until: date) -> InsiderSummary:
    trades: list[InsiderTrade] = []
    sel = rows[(rows["row_kind"] == "insider_trade")]
    for r in sel.to_dict("records"):
        if not since <= r["filed_date"] <= until:
            continue
        trades.append(
            InsiderTrade(
                accession=str(r["accession"]),
                form=str(r["form"]),
                filed_date=r["filed_date"],
                trade_date=r["trade_date"],
                party=str(r["party"]),
                party_role=_opt(r["party_role"]),
                trade_code=str(r["trade_code"]),
                side=str(r["side"]),
                shares=float(r["shares"]),
                price=_opt(r["price"]),
                value_usd=_opt(r["value_usd"]),
                plan_10b5_1=bool(r["plan_10b5_1"]),
                url=str(r["url"]),
            )
        )
    trades.sort(key=lambda t: (t.trade_date, t.filed_date, t.accession), reverse=True)
    buys = [t for t in trades if t.side == "buy"]
    sells = [t for t in trades if t.side == "sell"]
    buys_usd = sum(t.value_usd for t in buys if t.value_usd is not None)
    sells_usd = sum(t.value_usd for t in sells if t.value_usd is not None)
    return InsiderSummary(
        since=since,
        trades=tuple(trades),
        n_buys=len(buys),
        n_sells=len(sells),
        buys_usd=float(buys_usd),
        sells_usd=float(sells_usd),
        net_usd=float(buys_usd - sells_usd),
        # over the same trades as the buy and sell counts (an exercise or a tax withholding
        # can carry the plan footnote, but it is neither: PR #102 review B4)
        n_10b5_1=sum(t.plan_10b5_1 for t in buys + sells),
        n_ambiguous=_ambiguous_amendments(rows, since, until),
        n_unpriced=sum(t.value_usd is None for t in buys + sells),
    )


#: 13F reports are due this many days after the quarter end (SEC rule 13f-1)
THIRTEEN_F_FILING_DAYS = 45
#: a holder whose latest 13F period has missed this many later filing deadlines is stale and
#: left out: two quarters, so a holder that is merely late for the newest quarter (inside the
#: 45-day window, or a 13F-NT) still shows with its previous quarter, labelled by its period
HOLDER_STALE_QUARTERS = 2


def holder_period_is_stale(period: date, today: date) -> bool:
    """True when the 13F deadlines of the ``HOLDER_STALE_QUARTERS`` quarters after ``period``
    have all passed by ``today`` (ET) without a newer filing from that holder."""
    later = (pd.Timestamp(period) + pd.offsets.QuarterEnd(HOLDER_STALE_QUARTERS)).date()
    return today > later + timedelta(days=THIRTEEN_F_FILING_DAYS)


def _holders(rows: pd.DataFrame, today: date) -> tuple[date | None, tuple[HolderChange, ...]]:
    """One row per holder at that holder's own latest period (PR #102 review: during the 13F
    filing window holders that have not filed the new quarter yet keep their previous one);
    stale holders are left out. Returns the newest period shown and the holders."""
    sel = rows[rows["row_kind"] == "holder_change"]
    if sel.empty:
        return None, ()
    latest_by_holder = sel.groupby("party_cik")["period"].transform("max")
    sel = sel[sel["period"] == latest_by_holder]
    sel = sel[[not holder_period_is_stale(p, today) for p in sel["period"]]]
    if sel.empty:
        return None, ()
    period = max(sel["period"])
    best: dict[str, HolderChange] = {}
    for r in sel.to_dict("records"):
        change = HolderChange(
            party=str(r["party"]),
            party_cik=str(r["party_cik"]),
            period=r["period"],
            filed_date=r["filed_date"],
            shares=float(r["shares"]),
            shares_change=float(r["shares_change"]),
            value_usd=_opt(r["value_usd"]),
            accession=str(r["accession"]),
            form=str(r["form"]),
            url=str(r["url"]),
        )
        prior = best.get(change.party_cik)
        if prior is None or (change.filed_date, change.accession) > (
            prior.filed_date,
            prior.accession,
        ):
            best[change.party_cik] = change
    ordered = sorted(best.values(), key=lambda h: (-abs(h.shares_change), h.party))
    return period, tuple(ordered)


def company_filings_from_frame(
    filings: pd.DataFrame, instrument_id: str, now: datetime, insider_days: int
) -> CompanyFilings:
    """The Company section for one stock from the stored ``filings`` table.

    Rows known after ``now`` are ignored; then ``current_rows`` and
    :func:`latest_amendments_only`. Latest filing: the 10-Q or 10-K with the latest
    ``filed_date`` (ties: the larger accession). Insiders: Form 4 rows filed in the last
    ``insider_days`` up to ET today. Holders: each holder's ``holder_change`` row at its own
    latest 13F ``period`` (the latest filed), leaving out holders whose period is stale
    (:func:`holder_period_is_stale`), largest change first.
    """
    known = _known_at(filings, "ingested_at", now)
    live = current_rows("filings", known)
    cur = latest_amendments_only(live)
    rows = cur[cur["instrument_id"] == instrument_id] if not cur.empty else cur
    # every ambiguous amendment is counted for the flag, also those the rule above left out
    mine = live[live["instrument_id"] == instrument_id] if not live.empty else live
    today = et_date(now)
    since = today - timedelta(days=insider_days)
    latest: FilingRef | None = None
    if not rows.empty:
        heads = rows[(rows["seq"] == 0) & rows["form"].isin(["10-K", "10-Q"])]
        if not heads.empty:
            top = max(
                heads.to_dict("records"), key=lambda r: (r["filed_date"], str(r["accession"]))
            )
            latest = FilingRef(
                accession=str(top["accession"]),
                form=str(top["form"]),
                filed_date=top["filed_date"],
                period=_opt(top["period"]),
                url=str(top["url"]),
            )
    ambiguous = _ambiguous_amendments(mine, since, today) if not mine.empty else 0
    held = _held_back_amendments(mine, since, today) if not mine.empty else 0
    if rows.empty:
        insiders = InsiderSummary(since, (), 0, 0, 0.0, 0.0, 0.0, 0, 0, ambiguous, held)
        return CompanyFilings(instrument_id, latest, insiders, None, ())
    period, holders = _holders(rows, today)
    insiders = replace(_insiders(rows, since, today), n_ambiguous=ambiguous, n_held_back=held)
    return CompanyFilings(instrument_id, latest, insiders, period, holders)


def company_filings(
    datasets: Datasets, instrument_id: str, now: datetime, insider_days: int
) -> CompanyFilings:
    """:func:`company_filings_from_frame` over the stored ``filings`` table."""
    return company_filings_from_frame(datasets.read("filings"), instrument_id, now, insider_days)
