"""Look up any US-listed company by ticker, live and on demand (card T75, ruling P-028).

The morning brief watches only the instruments in ``config.yaml``. This module lets the
dashboard look up any other company when someone searches for it. A lookup is live: it never
writes to the store, never runs in a job, and gets no sigma, ranking, cross-check or note.

What one lookup fetches
-----------------------
* **The ticker list**: the SEC's public ``company_tickers_exchange.json`` (ticker, CIK, name,
  exchange), as the ``edgar`` source, at most once a day (:data:`TICKER_LIST_TTL`). A failed
  fetch is retried after :data:`LIST_RETRY` at the earliest. A search accepts only a ticker on
  that list. Typed text is matched case-insensitively, and a ``.`` share-class separator is read
  as the SEC's ``-`` (``exmq.b`` finds ``EXMQ-B``).
* **Filings**: EDGAR submissions for the list's own CIK, parsed with
  :func:`deskbrief.sources.edgar.recent_filings`; the :data:`FILINGS_SHOWN` most recent are kept.
* **Daily closes**: one call of the public :meth:`YahooSource.fetch` (``history``, about a year,
  one symbol), on one shared instance, so yfinance's error mode and the Yahoo rate limiter apply.
  The symbol is the list's own ticker in Yahoo's format (:func:`yahoo_symbol`). The current ET
  date is left out (still forming), as ``data.build_bars`` does. Each close is tier 2, source
  ``yahoo``, dated 00:00 ET on its bar date (:attr:`Bar.as_of`).

Every request is built from the list's CIK (SEC) or the list's ticker (Yahoo), never from the
typed text. A new lookup makes at most two SEC requests (submissions, plus the list when its day
cache is cold) and one Yahoo history call, counted before the HTTP client's own retries
(``sources.edgar.retries``); yfinance may add its own session calls.

Rules
-----
* **SEC User-Agent.** Read from the variable named by ``sources.edgar.user_agent_env``, as
  ``EdgarSource`` does, at each request; passed only as ``secret_headers``. Never in a URL, a
  ``FetchRequest``, a log, the result or the page. Without it nothing is fetched.
* **Setup.** With ``edgar`` disabled or absent, nothing is fetched (the HTTP client would refuse
  anyway). With ``yahoo`` disabled, no Yahoo call is made (``YahooSource.fetch`` does not check
  the switch itself) and prices show their "no data" line.
* **Hosted mode** shows filings only until :data:`HOSTED_LOOKUP_PRICES` is turned on (a later
  one-line PR, once H9 records Yahoo's display terms): no Yahoo call, no prices. Tier 1 is never
  fetched by a lookup.
* **Configured instruments.** A ticker whose CIK is in ``filings.companies``, or whose Yahoo
  symbol is a configured instrument's Yahoo feed symbol, is not looked up: the result names the
  instrument, and the page opens its tearsheet instead of showing a second copy.
* **Caches.** The day cache (ticker list) and the hour cache (one result per display mode and
  ticker, :data:`RESULT_TTL`) live in :class:`Lookups`, one per process. The mode is part of the
  key, so a local result never carries prices into hosted mode. A result in which a source
  failed is not cached, so the next search tries again.
* **Throttle.** A session makes at most :data:`MAX_LOOKUPS_PER_MINUTE` new lookups a minute
  (:class:`Throttle`); cached results don't count.
* **Yahoo's global switch.** ``YahooSource._collect`` flips yfinance's process-wide
  ``config.debug.hide_exceptions`` for the duration of its calls. Two lookups at once could
  restore it out of order, so every Yahoo call here holds :data:`_YAHOO_LOCK`.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from deskbrief.config import Config
from deskbrief.models import FetchRequest, FetchStatus, RawResponse
from deskbrief.sources.base import HttpClient, ParseError
from deskbrief.sources.edgar import SUBMISSIONS_URL, Filing, pad_cik, recent_filings
from deskbrief.sources.yahoo import YahooSource
from deskbrief.timeutil import ET, Clock, et_date, utc_now

#: Looked-up prices in hosted mode. Off until H9 records Yahoo's display terms as acceptable;
#: turning it on is a one-line PR (P-028).
HOSTED_LOOKUP_PRICES = False

SEC = "edgar"
YAHOO = "yahoo"
TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
TICKERS_DATASET = "lookup_tickers"
SUBMISSIONS_DATASET = "lookup_submissions"
HISTORY_DATASET = "history"

TICKER_LIST_TTL = timedelta(days=1)
LIST_RETRY = timedelta(minutes=5)
RESULT_TTL = timedelta(hours=1)
MAX_CACHED_RESULTS = 500
MAX_LOOKUPS_PER_MINUTE = 10
FILINGS_SHOWN = 20
PRICE_DAYS = 366
#: what a lookup's closes are: Yahoo's delayed daily close
CLOSE_TIER = 2
CLOSE_FIELD = "close"

#: typed text: letters and digits, with ``-`` or ``.`` between share-class parts; nothing else
#: (no ``/``, ``?``, ``#``, ``%``, spaces or ``..``)
_TYPED = re.compile(r"^[A-Z0-9]+(?:[.-][A-Z0-9]+)*$")
MAX_TICKER_LEN = 12

#: the process-wide lock around every Yahoo call (see the module docstring)
_YAHOO_LOCK = threading.Lock()

NoticeKind = Literal["invalid", "not_listed", "edgar_off", "no_user_agent", "list_failed", "wait"]


# ---------------------------------------------------------------------------------------------
# tickers
# ---------------------------------------------------------------------------------------------


def normalize(text: str) -> str | None:
    """Typed text as an SEC-format ticker (upper case, ``-`` between class parts), or None when
    it is not a ticker. Path characters, spaces and anything else are rejected here."""
    t = text.strip().upper()
    if not t or len(t) > MAX_TICKER_LEN or not _TYPED.match(t):
        return None
    return t.replace(".", "-")


def yahoo_symbol(sec_ticker: str) -> str:
    """The Yahoo symbol of a ticker on the SEC list.

    Both write a share class with ``-`` (``EXMQ-B``), so the class separator stays ``-``; a
    ``.`` (some lists use it) is mapped to ``-`` as well. The owner's live probe confirms the
    format (PR text, T75)."""
    return sec_ticker.upper().replace(".", "-")


@dataclass(frozen=True)
class Company:
    """One row of the SEC's ticker list."""

    ticker: str
    cik: str  # 10 digits, zero-padded
    name: str
    exchange: str | None


def parse_ticker_list(body: bytes) -> dict[str, Company]:
    """``company_tickers_exchange.json`` as ``{ticker: Company}``; the first row of a ticker
    wins. Raises :class:`ParseError` when the shape is not the SEC's."""
    try:
        doc = json.loads(body)
    except ValueError as exc:
        raise ParseError(f"SEC ticker list is not JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ParseError("SEC ticker list is not a JSON object")
    fields, rows = doc.get("fields"), doc.get("data")
    if not isinstance(fields, list) or not isinstance(rows, list):
        raise ParseError("SEC ticker list needs 'fields' and 'data' lists")
    try:
        at = {name: fields.index(name) for name in ("cik", "name", "ticker", "exchange")}
    except ValueError as exc:
        raise ParseError(f"SEC ticker list fields {fields!r} lack one of cik/name/ticker") from exc
    out: dict[str, Company] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < len(fields):
            continue
        ticker, cik = row[at["ticker"]], row[at["cik"]]
        if not isinstance(ticker, str) or not ticker or isinstance(cik, bool):
            continue
        try:
            padded = pad_cik(cik)
        except (TypeError, ValueError):
            continue
        key = ticker.strip().upper()
        if key in out or normalize(key) != key:
            continue  # first row wins; a ticker we could never match is left out
        name, exchange = row[at["name"]], row[at["exchange"]]
        out[key] = Company(
            ticker=key,
            cik=padded,
            name=str(name) if name else key,
            exchange=str(exchange) if exchange else None,
        )
    return out


# ---------------------------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Bar:
    """One completed daily bar from Yahoo (tier 2, source ``yahoo``)."""

    day: date
    close: float
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None

    @property
    def as_of(self) -> datetime:
        """00:00 ET on the bar date, in UTC: the as-of of every daily bar (P-006)."""
        return datetime(self.day.year, self.day.month, self.day.day, tzinfo=ET).astimezone(UTC)


@dataclass(frozen=True)
class Notice:
    """Why there is no result: a bad ticker, a missing setup, a wait. ``text`` is page copy."""

    kind: NoticeKind
    text: str


@dataclass(frozen=True)
class LookupResult:
    """One company looked up live. A failed part has its own ``*_error`` and no values."""

    company: Company
    mode: str
    looked_up_at: datetime  # UTC
    #: a configured instrument's id: open its tearsheet, nothing else is fetched
    configured: str | None = None
    #: the sources actually called for this result, for the "Looked up live from" line
    sources: tuple[str, ...] = ()
    filings: tuple[Filing, ...] = ()
    filings_error: str | None = None
    bars: tuple[Bar, ...] = ()
    #: prices were wanted but none came: the "no data" line's reason
    prices_error: str | None = None
    #: prices were not looked up on purpose (hosted mode)
    prices_note: str | None = None

    @property
    def failed(self) -> bool:
        """A source failed (not cached, so the next search tries again). The Yahoo source
        being off is a setting, not a failure."""
        return self.filings_error is not None or self.prices_error not in (None, YAHOO_OFF)


def prices_allowed(mode: str) -> bool:
    """Local mode shows looked-up prices; hosted mode only once :data:`HOSTED_LOOKUP_PRICES`."""
    return mode == "local" or HOSTED_LOOKUP_PRICES


HOSTED_PRICES_NOTE = "Prices for looked-up companies show only in local mode."
YAHOO_OFF = "the Yahoo source is off"


# ---------------------------------------------------------------------------------------------
# throttle
# ---------------------------------------------------------------------------------------------


class Throttle:
    """At most ``limit`` new lookups in any ``window_s`` seconds (one per session)."""

    def __init__(
        self,
        limit: int = MAX_LOOKUPS_PER_MINUTE,
        window_s: float = 60.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit, self.window_s, self._mono = limit, window_s, monotonic
        self._times: list[float] = []
        self._lock = threading.Lock()

    def take(self) -> float:
        """Count one new lookup and return 0, or return the seconds to wait (nothing counted)."""
        with self._lock:
            now = self._mono()
            self._times = [t for t in self._times if now - t < self.window_s]
            if len(self._times) >= self.limit:
                return max(0.0, self.window_s - (now - self._times[0]))
            self._times.append(now)
            return 0.0


# ---------------------------------------------------------------------------------------------
# the service
# ---------------------------------------------------------------------------------------------


def _reason(raw: RawResponse) -> str:
    """A short, safe reason for a failed response (no URL, no header)."""
    if raw.http_status is not None and raw.fetch_status is not FetchStatus.OK:
        return f"HTTP {raw.http_status}"
    if raw.fetch_status is FetchStatus.EMPTY:
        return "an empty reply"
    return "no response"


@dataclass
class _ListCache:
    companies: dict[str, Company] | None = None
    fetched_at: datetime | None = None
    failed_at: datetime | None = None
    reason: str = ""


@dataclass
class _Results:
    entries: dict[tuple[str, str], LookupResult] = field(default_factory=dict)


class Lookups:
    """The lookup service: one per process (``st.cache_resource`` in the page component), so
    every session shares its caches and the HTTP client's per-source rate limiters."""

    def __init__(
        self,
        config: Config,
        http: HttpClient,
        *,
        yahoo: YahooSource | None = None,
        now: Clock = utc_now,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config
        self._http = http
        self._now = now
        self._env = env
        self._yahoo = yahoo
        self._lock = threading.Lock()  # the two caches
        self._list_lock = threading.Lock()  # one ticker-list fetch at a time
        self._list = _ListCache()
        self._results = _Results()

    # -- setup ----------------------------------------------------------------------------

    def _env_value(self, name: str) -> str:
        env = os.environ if self._env is None else self._env
        return env.get(name, "").strip()

    def _user_agent(self) -> str | None:
        settings = self.config.sources.get(SEC)
        name = settings.user_agent_env if settings is not None else None
        value = self._env_value(name) if name else ""
        return value or None

    def setup_notice(self) -> Notice | None:
        """What stops every lookup, or None: the SEC source off, or no contact User-Agent."""
        settings = self.config.sources.get(SEC)
        if settings is None or not settings.enabled:
            return Notice(
                "edgar_off",
                "The SEC source is off, so nothing is looked up. It is turned on in config.yaml "
                "once the owner's SEC check passes (H11).",
            )
        if self._user_agent() is None:
            env = settings.user_agent_env or "the SEC User-Agent variable"
            return Notice(
                "no_user_agent",
                f"The lookup needs the SEC contact User-Agent ({env}, H14). Nothing was fetched.",
            )
        return None

    def _yahoo_on(self) -> bool:
        settings = self.config.sources.get(YAHOO)
        return settings is not None and settings.enabled

    # -- SEC ------------------------------------------------------------------------------

    def _sec_get(
        self, dataset: str, url: str, params: Mapping[str, str] | None = None
    ) -> tuple[bytes, str | None]:
        """One SEC request, with the User-Agent in ``secret_headers`` only: ``(body, None)``,
        or ``(b"", reason)``."""
        ua = self._user_agent()
        if ua is None:  # setup_notice() is checked first; this is a backstop
            return b"", "no SEC User-Agent"
        req = FetchRequest(SEC, dataset, params=dict(params or {}))
        raw = self._http.get(req, url, secret_headers={"User-Agent": ua})
        if raw.fetch_status is not FetchStatus.OK:
            return b"", _reason(raw)
        return raw.body, None

    def ticker_list(self) -> dict[str, Company] | None:
        """The SEC's ticker list from the day cache, fetched when cold. None when it cannot be
        had (setup missing, or a failure in the last :data:`LIST_RETRY`)."""
        if self.setup_notice() is not None:
            return None
        with self._list_lock:
            now = self._now()
            c = self._list
            if c.companies is not None and c.fetched_at and now - c.fetched_at < TICKER_LIST_TTL:
                return c.companies
            if c.failed_at is not None and now - c.failed_at < LIST_RETRY:
                return None
            body, error = self._sec_get(TICKERS_DATASET, TICKERS_URL)
            if error is None:
                try:
                    companies = parse_ticker_list(body)
                except ParseError:
                    error = "a list in an unexpected shape"
                else:
                    self._list = _ListCache(companies, now)
                    return companies
            self._list = _ListCache(c.companies, c.fetched_at, now, error or "")
            return None

    def _filings(self, company: Company) -> tuple[tuple[Filing, ...], str | None]:
        body, error = self._sec_get(
            SUBMISSIONS_DATASET, SUBMISSIONS_URL.format(cik=company.cik), {"cik": company.cik}
        )
        if error is not None:
            return (), f"SEC EDGAR sent {error}"
        try:
            filings = recent_filings(json.loads(body))
        except (ValueError, ParseError):
            return (), "SEC EDGAR sent filings in an unexpected shape"
        newest = sorted(filings, key=lambda f: (f.filed, f.accession), reverse=True)
        return tuple(newest[:FILINGS_SHOWN]), None

    # -- Yahoo ----------------------------------------------------------------------------

    def _yahoo_source(self) -> YahooSource:
        with self._lock:
            if self._yahoo is None:
                self._yahoo = YahooSource(self.config)
            return self._yahoo

    def _bars(self, company: Company) -> tuple[tuple[Bar, ...], str | None]:
        symbol = yahoo_symbol(company.ticker)
        today = et_date(self._now())
        req = FetchRequest(
            YAHOO,
            HISTORY_DATASET,
            params={
                "start": (today - timedelta(days=PRICE_DAYS)).isoformat(),
                "end": today.isoformat(),  # exclusive: today's bar is still forming
            },
            symbols=(symbol,),
        )
        source = self._yahoo_source()
        with _YAHOO_LOCK:
            raw = source.fetch(req, self._http)
        try:
            entry = json.loads(raw.body)["symbols"][symbol] if raw.body else None
        except (ValueError, KeyError, TypeError):
            entry = None
        if not isinstance(entry, dict) or "error" in entry:
            return (), "Yahoo sent no daily closes"
        bars: list[Bar] = []
        for b in entry.get("bars") or []:
            try:
                day = date.fromisoformat(str(b["date"]))
            except (KeyError, TypeError, ValueError):
                continue
            close = b.get("close")
            if day >= today or not isinstance(close, int | float):
                continue  # the current ET date is left out, as data.build_bars does
            bars.append(
                Bar(day, float(close), b.get("open"), b.get("high"), b.get("low"), b.get("volume"))
            )
        if not bars:
            return (), "Yahoo sent no completed daily closes"
        return tuple(sorted(bars, key=lambda x: x.day)), None

    # -- lookup ---------------------------------------------------------------------------

    def configured_instrument(self, company: Company) -> str | None:
        """The configured instrument this company is, by CIK or by Yahoo feed symbol."""
        for c in self.config.filings.companies:
            if pad_cik(c.cik) == company.cik:
                return c.instrument
        symbol = yahoo_symbol(company.ticker)
        for inst, feed in self.config.feeds_for(YAHOO):
            if feed.symbol.upper() == symbol:
                return inst.id
        return None

    def cached(self, text: str, mode: str) -> LookupResult | None:
        ticker = normalize(text)
        if ticker is None:
            return None
        with self._lock:
            hit = self._results.entries.get((mode, ticker))
            if hit is not None and self._now() - hit.looked_up_at < RESULT_TTL:
                return hit
        return None

    def _keep(self, result: LookupResult) -> None:
        now = self._now()
        with self._lock:
            entries = {
                k: v for k, v in self._results.entries.items() if now - v.looked_up_at < RESULT_TTL
            }
            if len(entries) >= MAX_CACHED_RESULTS:
                del entries[min(entries, key=lambda k: entries[k].looked_up_at)]
            entries[(result.mode, result.company.ticker)] = result
            self._results.entries = entries

    def lookup(self, text: str, mode: str, throttle: Throttle) -> LookupResult | Notice:
        """Look up ``text`` (typed) in display mode ``mode`` (``local`` or ``hosted``)."""
        ticker = normalize(text)
        if ticker is None:
            return Notice(
                "invalid",
                "Type a ticker: letters and digits, with '-' or '.' before a share class.",
            )
        notice = self.setup_notice()
        if notice is not None:
            return notice
        hit = self.cached(ticker, mode)
        if hit is not None:
            return hit
        wait = throttle.take()
        if wait > 0:
            return Notice(
                "wait",
                f"That is {MAX_LOOKUPS_PER_MINUTE} new lookups in a minute. Wait "
                f"{math.ceil(wait)} s and try again.",
            )
        companies = self.ticker_list()
        if companies is None:
            reason = self._list.reason or "no reply"
            return Notice(
                "list_failed",
                f"The SEC's company list could not be fetched ({reason}). Try again later.",
            )
        company = companies.get(ticker)
        if company is None:
            return Notice("not_listed", f"{ticker} is not in the SEC's company list.")
        configured = self.configured_instrument(company)
        if configured is not None:
            result = LookupResult(company, mode, self._now(), configured=configured)
            self._keep(result)
            return result
        filings, filings_error = self._filings(company)
        sources = ["SEC EDGAR"]
        bars: tuple[Bar, ...] = ()
        prices_error = prices_note = None
        if not prices_allowed(mode):
            prices_note = HOSTED_PRICES_NOTE
        elif not self._yahoo_on():
            prices_error = YAHOO_OFF
        else:
            bars, prices_error = self._bars(company)
            sources.append("Yahoo")
        result = LookupResult(
            company,
            mode,
            self._now(),
            sources=tuple(sources),
            filings=filings,
            filings_error=filings_error,
            bars=bars,
            prices_error=prices_error,
            prices_note=prices_note,
        )
        if not result.failed:
            self._keep(result)
        return result
