"""Yahoo Finance source via ``yfinance`` (spec §5.2; cards T16, T48). Tier 2.

Datasets
--------
* ``quote``          last price + quote instant per symbol -> ``field=last``, ``interval=tick``.
* ``history``        daily OHLC bars -> ``field in (open, high, low, close)``, ``interval=1d``.
  For ETFs and single stocks this is the primary daily close (P-019, ``is_fallback=false``);
  for futures and indices it is the only daily series. ``Close`` is Yahoo's unadjusted close
  (``auto_adjust=False``: split-adjusted, not dividend-adjusted), so it matches the traded price
  that ``close_vs_official`` compares with the Alpaca SIP last 1m bar.
* ``daily_fallback`` daily close for symbols that Stooq normally serves (T3 fallback) ->
  ``field=close``, ``interval=1d``, ``is_fallback=true``. Only planned when config has
  ``dataset: daily_fallback`` yahoo feeds (see ``docs/sources/yahoo.md``).
* ``futures_contract`` (T74, P-027/P-029) the dated contract a continuous future stands for
  (``Ticker.info["underlyingSymbol"]``) -> one ``futures_contracts`` row per future, not an
  observation. Planned on the morning and eod jobs only, for the ``history`` symbols of
  ``kind: future`` instruments (no feed of its own). ``parse`` returns an empty observations
  frame for it (``sources/tables.py``); ``table_for`` and ``parse_table`` route its rows.

yfinance does its own HTTP, so :meth:`YahooSource.fetch` ignores the shared ``HttpClient``.
``RawResponse.body`` is therefore **not** a byte-exact provider response: it is a JSON
serialization of what the library returned plus ``yfinance.__version__`` (documented limit).
Rate limiting reuses T03's :class:`~deskbrief.sources.http.TokenBucket`, one token per
symbol call. ``fetch`` never raises: an exception becomes ``RawResponse.error`` (redacted by the
model); a failure of one symbol among several is kept in the body and skipped by ``parse``
(completeness checks see the missing row).

Time semantics (P-006): ``tick`` ``as_of`` = Yahoo's ``regularMarketTime`` (the quote instant);
``1d`` ``as_of`` = 00:00 America/New_York on the bar's exchange-local date.
Volume is not emitted as an observation (shares vs contracts vs zero) but is kept in raw.
Only final trading-day bars are emitted (see ``_final_bar_filter``). Known limit: indices and
yields have no calendar here, so a bar dated *today* (exchange-local) is dropped even when that
session has already ended; it is emitted from the next day's run. Futures (T69) keep today's bar
from CME Globex's 17:00 ET halt to its 18:00 ET reopen, and all weekend after a Friday
(``_future_settled_today``), so a Friday half-day bar is stored by Friday's eod run.
"All symbols empty" is an error only when a requested symbol expects data that day (US ETFs and
stocks: an XNYS business day; other kinds: any weekday); see ``YahooSource._expects_data``.
``fetch`` turns off yfinance's ``hide_exceptions`` so blocks/rate limits raise instead of
looking like empty data.
``plan_range`` (P-020) covers the ``history`` dataset only: one request with every ``history``
symbol over ``[start, end]``, which ``fetch`` turns into one yfinance call per symbol (a 2-year
daily range is one call). ``daily_fallback`` and ``quote`` have no range support.
The module registers ``YahooSource`` with the registry on import.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as wall_time
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from deskbrief import calendars
from deskbrief.config import Config, Feed
from deskbrief.ids import new_id
from deskbrief.logging import get_logger, redact
from deskbrief.models import FetchRequest, FetchStatus, JobKind, RawResponse, RunContext
from deskbrief.schemas import empty_frame, to_frame
from deskbrief.sources.base import HttpClient, ParseError
from deskbrief.sources.http import TokenBucket
from deskbrief.sources.registry import register, registered
from deskbrief.sources.tables import TableName, table_frame
from deskbrief.timeutil import ET, Clock, ensure_utc, et_date, utc_now

SOURCE = "yahoo"
HISTORY_LOOKBACK_DAYS = 10  # enough to span weekends/holidays around the target date
BAR_FIELDS = (("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"))

#: Datasets planned per job. ``daily_fallback`` is skipped when config has no such feeds.
_JOB_DATASETS: dict[JobKind, tuple[str, ...]] = {
    JobKind.MORNING: ("quote", "history", "daily_fallback", "futures_contract"),
    JobKind.INTRADAY: ("quote",),
    JobKind.EOD: ("quote", "history", "daily_fallback", "futures_contract"),
    JobKind.BACKFILL: ("history", "daily_fallback"),
    JobKind.REBUILD: ("history", "daily_fallback"),
}
_BAR_DATASETS = ("history", "daily_fallback")
RANGE_DATASET = "history"  # the only dataset with range support (plan_range, P-020)
#: T74: the contract code of each continuous future; feeds the ``futures_contracts`` table
CONTRACT_DATASET = "futures_contract"
#: the ``Ticker.info`` field that names the dated contract (T74 live probe, yfinance 1.8)
CONTRACT_FIELD = "underlyingSymbol"


def _finite_float(value: object) -> float | None:
    """``value`` as a finite float, or None for missing/NaN/inf (never raises)."""
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _to_utc_iso(value: object) -> str | None:
    """Quote instant from yfinance (aware Timestamp/datetime or epoch seconds) as UTC ISO."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(float(value), UTC).isoformat()
    if isinstance(value, datetime) and value.tzinfo is not None:
        return ensure_utc(value).isoformat()
    return None


class YahooSource:
    name = SOURCE
    parser_version = "1"

    def __init__(
        self,
        config: Config,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now: Clock = utc_now,
    ) -> None:
        self._config = config
        self._now = now
        settings = config.sources[SOURCE]
        self._bucket = TokenBucket(settings.rate_per_min, 1.0, monotonic, sleep)

    # -- plan ------------------------------------------------------------------------------

    def plan(self, job: JobKind, ctx: RunContext) -> list[FetchRequest]:
        reqs: list[FetchRequest] = []
        for dataset in _JOB_DATASETS.get(job, ()):
            symbols = (
                self._future_symbols()
                if dataset == CONTRACT_DATASET
                else tuple(self._config.feed_index(SOURCE, dataset))
            )
            if not symbols:
                continue
            params: dict[str, str] = {}
            if dataset in _BAR_DATASETS:
                start = ctx.target_date - timedelta(days=HISTORY_LOOKBACK_DAYS)
                params = {
                    "start": start.isoformat(),
                    "end": (ctx.target_date + timedelta(days=1)).isoformat(),  # exclusive
                }
            reqs.append(
                FetchRequest(
                    source=SOURCE,
                    dataset=dataset,
                    params=params,
                    symbols=symbols,
                    target_date=ctx.target_date,
                )
            )
        return reqs

    def _future_symbols(self) -> tuple[str, ...]:
        """The ``history`` symbols of ``kind: future`` instruments (T74): the continuous futures
        whose contract code is recorded. There is no ``futures_contract`` feed in config."""
        return tuple(
            symbol
            for symbol, (inst, _feed) in self._config.feed_index(SOURCE, RANGE_DATASET).items()
            if inst.kind == "future"
        )

    def plan_range(self, start: date, end: date, ctx: RunContext) -> list[FetchRequest]:
        """The ``history`` request for the ET dates ``[start, end]`` (P-020; used by T53).

        One request carries every configured ``history`` symbol; ``fetch`` makes one yfinance
        call per symbol for the whole range. No feeds -> no request.
        """
        if end < start:
            raise ValueError("end must not be before start")
        symbols = tuple(self._config.feed_index(SOURCE, RANGE_DATASET))
        if not symbols:
            return []
        return [
            FetchRequest(
                source=SOURCE,
                dataset=RANGE_DATASET,
                params={
                    "start": start.isoformat(),
                    "end": (end + timedelta(days=1)).isoformat(),  # yfinance end is exclusive
                },
                symbols=symbols,
                target_date=end,
            )
        ]

    # -- fetch -----------------------------------------------------------------------------

    def fetch(self, req: FetchRequest, http: HttpClient) -> RawResponse:
        """Call yfinance once per symbol and serialize the result. Never raises."""
        log = get_logger(source=SOURCE, dataset=req.dataset)
        requested_at = self._now()
        url = f"yfinance://{req.dataset}"
        status: FetchStatus | None = None
        try:
            version = str(yf.__version__)
            symbols = self._collect(req)
            body = json.dumps(
                {
                    "dataset": req.dataset,
                    "yfinance_version": version,
                    "fetched_at": requested_at.isoformat(),
                    "symbols": symbols,
                },
                sort_keys=True,
            ).encode()
            http_status: int | None = 200
            error = None
            errors = [v["error"] for v in symbols.values() if "error" in v]
            if symbols and len(errors) == len(symbols):
                http_status, error = None, errors[0]  # every symbol failed
            elif not any(_has_data(v) for v in symbols.values()):
                if self._expects_data(req, et_date(requested_at)):
                    # a day on which these symbols trade, with nothing at all: block or outage
                    http_status = None
                    error = f"all {len(symbols)} symbols returned no data on a trading day"
                else:
                    status = FetchStatus.EMPTY
            if errors:
                log.warning("yahoo.symbol_errors", n_errors=len(errors), n_symbols=len(symbols))
        except Exception as exc:  # fetch must never raise; the model redacts `error`
            body, http_status, error = b"", None, f"{type(exc).__name__}: {exc}"
        return RawResponse(
            request=req,
            fetch_id=new_id(),
            requested_at=requested_at,
            responded_at=self._now(),
            http_status=http_status,
            content_type="application/json",
            body=body,
            error=error,
            url_redacted=url,
            status=status,
        )

    def _expects_data(self, req: FetchRequest, day: date) -> bool:
        """Would at least one requested symbol normally have data on ``day``?

        US ``etf``/``stock`` symbols follow the XNYS calendar. Everything else (futures, indices,
        yields, FX, unconfigured symbols) has no calendar here and trades on any weekday, so an
        XNYS holiday does not excuse an empty answer for them.
        """
        kinds = {
            feed.symbol: inst.kind
            for inst in self._config.instruments
            for feed in inst.feeds
            if feed.source == SOURCE
        }
        for symbol in req.symbols:
            if kinds.get(symbol) in ("etf", "stock"):
                if calendars.is_business_day("XNYS", day):
                    return True
            elif day.weekday() < 5:
                return True
        return False

    def _collect(self, req: FetchRequest) -> dict[str, dict[str, Any]]:
        if req.dataset not in ("quote", CONTRACT_DATASET) and req.dataset not in _BAR_DATASETS:
            raise ValueError(f"unsupported yahoo dataset {req.dataset!r}")
        out: dict[str, dict[str, Any]] = {}
        # yfinance 1.8 hides exceptions by default (rate limits/blocks come back as empty data);
        # make it raise for the duration of our calls so they become per-symbol errors.
        debug = yf.config.debug
        previous = debug.hide_exceptions
        debug.hide_exceptions = False
        try:
            for symbol in req.symbols:
                self._bucket.acquire()
                try:
                    if req.dataset == "quote":
                        out[symbol] = self._quote(symbol)
                    elif req.dataset == CONTRACT_DATASET:
                        out[symbol] = self._contract(symbol)
                    else:
                        out[symbol] = self._bars(symbol, req.params)
                except Exception as exc:  # isolate one symbol from the rest
                    out[symbol] = {"error": redact(f"{type(exc).__name__}: {exc}")}
        finally:
            debug.hide_exceptions = previous
        return out

    @staticmethod
    def _quote(symbol: str) -> dict[str, Any]:
        ticker = yf.Ticker(symbol)
        ticker.history(period="1d", interval="1d", auto_adjust=False)  # fills history_metadata
        meta = ticker.history_metadata or {}
        price = _finite_float(meta.get("regularMarketPrice"))
        when = _to_utc_iso(meta.get("regularMarketTime"))
        if price is None or when is None:
            return {"no_data": True}
        currency = meta.get("currency")
        return {
            "price": price,
            "time": when,
            "currency": None if currency is None else str(currency),
        }

    @staticmethod
    def _contract(symbol: str) -> dict[str, Any]:
        """The dated contract behind a continuous future (T74): ``Ticker.info``'s
        ``underlyingSymbol``, kept in raw under that name; ``None`` when Yahoo names none.
        One rate-limit token; yfinance makes about six HTTP requests for it (live probe)."""
        info = yf.Ticker(symbol).info or {}
        code = info.get(CONTRACT_FIELD)
        return {CONTRACT_FIELD: (code.strip() or None) if isinstance(code, str) else None}

    @staticmethod
    def _bars(symbol: str, params: Any) -> dict[str, Any]:
        frame = yf.Ticker(symbol).history(
            start=params.get("start"), end=params.get("end"), interval="1d", auto_adjust=False
        )
        tz = getattr(frame.index, "tz", None)
        bars: list[dict[str, Any]] = []
        for idx, rec in frame.iterrows():
            ts = pd.Timestamp(idx)
            bar: dict[str, Any] = {"date": ts.date().isoformat()}  # exchange-local date
            for key, col in (
                ("open", "Open"),
                ("high", "High"),
                ("low", "Low"),
                ("close", "Close"),
                ("volume", "Volume"),  # kept in raw only; parse does not emit it
            ):
                bar[key] = _finite_float(rec.get(col))
            bars.append(bar)
        return {"bars": bars, "tz": None if tz is None else str(tz)}

    # -- parse -----------------------------------------------------------------------------

    def table_for(self, req: FetchRequest) -> TableName | None:
        """``futures_contracts`` for the contract-code request (T74); observations otherwise."""
        return "futures_contracts" if req.dataset == CONTRACT_DATASET else None

    def parse_table(self, raw: RawResponse) -> pd.DataFrame:
        """One ``futures_contracts`` row per configured future that answered (T74).

        A symbol whose call failed gives no row (its code is unknown, not null). A symbol Yahoo
        answered without a code gives a row with a null ``contract``. Symbols that are not a
        configured future's ``history`` symbol stay in raw only.
        """
        if raw.request.dataset != CONTRACT_DATASET:
            raise ParseError(f"yahoo dataset {raw.request.dataset!r} has no table")
        if not raw.body:
            raise ParseError("futures_contract response has no body")
        futures = set(self._future_symbols())
        index = self._config.feed_index(SOURCE, RANGE_DATASET)
        rows: list[dict[str, Any]] = []
        for symbol, entry in _load_symbols(raw.body).items():
            if not isinstance(entry, dict):
                raise ParseError(f"{symbol}: expected an object, got {type(entry).__name__}")
            if "error" in entry or symbol not in futures:
                continue
            code = entry.get(CONTRACT_FIELD)
            if code is not None and (not isinstance(code, str) or not code.strip()):
                raise ParseError(f"{symbol}: bad {CONTRACT_FIELD} {code!r}")
            rows.append(
                {
                    "instrument_id": index[symbol][0].id,
                    "source": SOURCE,
                    "dataset": CONTRACT_DATASET,
                    "symbol": symbol,
                    "contract": None if code is None else code.strip(),
                }
            )
        return table_frame("futures_contracts", rows)

    def parse(self, raw: RawResponse) -> pd.DataFrame:
        dataset = raw.request.dataset
        if dataset == CONTRACT_DATASET:
            return empty_frame("parsed_observations")  # a table fetch (sources/tables.py)
        if dataset not in ("quote", *_BAR_DATASETS):
            raise ParseError(f"unsupported yahoo dataset {dataset!r}")
        if not raw.body:
            return empty_frame("parsed_observations")
        symbols = _load_symbols(raw.body)
        index = self._config.feed_index(SOURCE, dataset)
        rows: list[dict[str, Any]] = []
        for symbol, entry in symbols.items():
            if not isinstance(entry, dict):
                raise ParseError(f"{symbol}: expected an object, got {type(entry).__name__}")
            if "error" in entry or entry.get("no_data"):
                continue
            if dataset == "quote":
                parsed: list[tuple[str, float, datetime]] = [_quote_point(symbol, entry)]
            else:
                hit = index.get(symbol)
                keep = (
                    _final_bar_filter(hit[0].kind, entry.get("tz"), raw.responded_at)
                    if hit
                    else _never
                )
                parsed = _bar_points(
                    symbol, entry, only_close=dataset == "daily_fallback", keep=keep
                )
            hit = index.get(symbol)
            if hit is None:
                continue  # provider rows without a configured instrument stay in raw only
            inst, feed = hit
            rows.extend(
                _obs(dataset, symbol, inst.id, inst.unit, feed, field, value, as_of)
                for field, value, as_of in parsed
            )
        if not rows:
            return empty_frame("parsed_observations")
        return to_frame("parsed_observations", rows)


def _has_data(entry: dict[str, Any]) -> bool:
    """A symbol's entry carries data: a quote price, bars, or an answer about its contract
    (T74; a null code is still an answer, recorded as such)."""
    return "price" in entry or bool(entry.get("bars")) or CONTRACT_FIELD in entry


def _load_symbols(body: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(body)
    except ValueError as exc:
        raise ParseError(f"yahoo body is not JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("symbols"), dict):
        raise ParseError("yahoo body must be an object with a 'symbols' object")
    return doc["symbols"]  # type: ignore[no-any-return]


def _quote_point(symbol: str, entry: dict[str, Any]) -> tuple[str, float, datetime]:
    price = _finite_float(entry.get("price"))
    if price is None:
        raise ParseError(f"{symbol}: bad quote price {entry.get('price')!r}")
    try:
        when = datetime.fromisoformat(str(entry["time"]))
    except (KeyError, ValueError) as exc:
        raise ParseError(f"{symbol}: bad quote time {entry.get('time')!r}") from exc
    if when.tzinfo is None:
        raise ParseError(f"{symbol}: quote time must be timezone-aware: {entry['time']!r}")
    return "last", price, ensure_utc(when)


def _never(_: date) -> bool:
    return False


def _final_bar_filter(kind: str, tz_name: object, now: datetime) -> Callable[[date], bool]:
    """Which bar dates are final, trading-day bars, judged at ``now`` (the fetch time).

    US ``etf``/``stock`` instruments follow XNYS: a bar counts only if that day was a session
    and the session has closed (early closes honoured). Everything else (futures, indices,
    yields, other exchanges) has no calendar here: drop Saturday/Sunday bars, and drop any bar
    dated today or later in the exchange's own timezone (the session may still be running).
    Exception (T69): a ``future``'s bar dated today (ET) is kept while CME Globex is halted, from
    17:00 to 18:00 ET and all weekend after a Friday (:func:`_future_settled_today`).
    """
    if kind in ("etf", "stock"):

        def xnys(d: date) -> bool:
            bounds = calendars.session_bounds_utc(d)
            return bounds is not None and bounds[1] <= now

        return xnys
    try:
        zone = ZoneInfo(tz_name) if isinstance(tz_name, str) else ET
    except (KeyError, ValueError):  # unknown tz name in a hand-edited raw file
        zone = ET
    today = now.astimezone(zone).date()
    settled = _future_settled_today(now) if kind == "future" else None
    return lambda d: d.weekday() < 5 and (d < today or d == settled)


#: CME Globex's daily halt and reopen (ET) for the futures in config (ES, CL, BZ, GC; T69)
FUTURES_HALT_ET = wall_time(17, 0)
FUTURES_REOPEN_ET = wall_time(18, 0)


def _future_settled_today(now: datetime) -> date | None:
    """Today's ET date if a future's bar dated today is final at ``now``, else None (T69).

    CME Globex halts every weekday at 17:00 ET (earlier on a half day, e.g. the Friday after
    Thanksgiving) and reopens at 18:00 ET, or on Sunday at 18:00 ET after a Friday. From the
    halt to the reopen today's bar is final, so the eod run (22:30 UTC: 17:30 ET in winter)
    stores it instead of waiting for the next run; on a Friday that next run was Monday's, so the
    half-day bar after Thanksgiving was missing all weekend. After the reopen it is not judged
    final: Yahoo dates an evening session's bar by its calendar day (the Sunday-evening ``ES=F``
    bar), so that bar may already hold the next session's trades; the next day's run stores it.
    Known limit: CME holiday schedules are not modelled, only the weekday halt.
    """
    local = now.astimezone(ET)
    day, clock = local.date(), local.time()
    if day.weekday() >= 5 or clock < FUTURES_HALT_ET:
        return None
    if day.weekday() == 4 or clock < FUTURES_REOPEN_ET:  # Friday: no reopen until Sunday
        return day
    return None


def _bar_points(
    symbol: str,
    entry: dict[str, Any],
    *,
    only_close: bool,
    keep: Callable[[date], bool],
) -> list[tuple[str, float, datetime]]:
    bars = entry.get("bars")
    if not isinstance(bars, list):
        raise ParseError(f"{symbol}: 'bars' must be a list")
    points: list[tuple[str, float, datetime]] = []
    for bar in bars:
        if not isinstance(bar, dict):
            raise ParseError(f"{symbol}: bar must be an object")
        try:
            day = date.fromisoformat(str(bar["date"]))
        except (KeyError, ValueError) as exc:
            raise ParseError(f"{symbol}: bad bar date {bar.get('date')!r}") from exc
        as_of = datetime(day.year, day.month, day.day, tzinfo=ET).astimezone(UTC)
        final = keep(day)  # False: non-business day or session not finished at fetch time
        for field, key in BAR_FIELDS:
            if only_close and field != "close":
                continue
            if bar.get(key) is None:
                continue  # partial bar (e.g. open session): skip the field, not the bar
            value = _finite_float(bar[key])
            if value is None:
                raise ParseError(f"{symbol}: bad {key} {bar[key]!r} on {day}")
            if final:
                points.append((field, value, as_of))
    return points


def _obs(
    dataset: str,
    symbol: str,
    instrument_id: str,
    unit: str,
    feed: Feed,
    field: str,
    value: float,
    as_of: datetime,
) -> dict[str, Any]:
    return {
        "instrument_id": instrument_id,
        "source": SOURCE,
        "dataset": dataset,
        "symbol": symbol,
        "tier": feed.tier,
        "field": field,
        "interval": "tick" if dataset == "quote" else "1d",
        "as_of": as_of,
        "value": value * feed.scale,
        "unit": unit,
        "is_derived": False,
        "is_fallback": dataset == "daily_fallback",
    }


if SOURCE not in registered():
    register(SOURCE, YahooSource)
