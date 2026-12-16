"""Live probe: what Alpaca's feeds show of the 23/5 overnight session (card T71). Owner-run.

Usage::

    PYTHONPATH=src python scripts/probes/probe_t71_overnight.py [--night YYYY-MM-DD] \
        [--symbols SPY,QQQ,AAPL]

``--night`` is the ET date on which the night starts (the evening of a Sunday to Thursday).
The default is the most recent night whose next day is an XNYS session that ended (20:00 ET,
plus the free plan's 15-minute SIP delay) before now.

Keys come from ``ALPACA_KEY_ID`` / ``ALPACA_SECRET_KEY`` in the environment only, sent as
headers through the project's HTTP client (secret masking, rate limit, retries). For each feed
(``sip``, ``iex``, ``boats``, ``overnight``) it asks:

1. 1-minute bars from 04:00 ET on the night's date to 20:00 ET the next day, counted per
   session bucket (bars and trade counts ``n``), with the first and last bar time;
2. trades from 20:00 to 04:00 ET: count per bucket, exchange, tape and condition codes, the
   field names of one trade, and the last trade before and first trade after midnight ET;
3. quotes in each of the pause, before-midnight and after-midnight buckets (one page);
4. daily bars for the night's date and the next day: the bar's time and trade count, checked
   against the minute-bar trade counts to show which trade date overnight trades count toward;
5. the latest trade, quote and bar (time and exchange only; this shows the state at run time).

It prints HTTP statuses, error classes, counts, codes, field names and timestamps only. It never
prints a price, a size, a volume, a key or a response body. Nothing is written to disk.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pandas as pd
from t65_common import probe_config

from deskbrief.calendars import is_business_day
from deskbrief.logging import configure_logging
from deskbrief.models import FetchRequest
from deskbrief.sources.alpaca import BASE_URL, KEY_ID_ENV, SECRET_KEY_ENV
from deskbrief.sources.http import DefaultHttpClient
from deskbrief.timeutil import et_date, et_to_utc, to_et

FEEDS = ("sip", "iex", "boats", "overnight")
FREE_FEEDS = ("sip", "iex")  # a failure on these fails the probe; the other two may be refused
SIP_DELAY = timedelta(minutes=16)  # the free plan refuses SIP data newer than 15 minutes
MAX_PAGES = 20
QUOTE_LIMIT = 1000


@dataclass(frozen=True)
class Night:
    """The ET date ``d`` on which the night starts, and the session buckets around it."""

    d: date

    @property
    def next(self) -> date:
        return self.d + timedelta(days=1)

    def at(self, day: date, hhmm: str) -> datetime:
        return et_to_utc(day, hhmm)

    def buckets(self) -> list[tuple[str, datetime, datetime]]:
        d, n = self.d, self.next
        edges = [
            (f"{d} pre 04-09:30", self.at(d, "04:00"), self.at(d, "09:30")),
            (f"{d} core 09:30-16", self.at(d, "09:30"), self.at(d, "16:00")),
            (f"{d} late 16-20", self.at(d, "16:00"), self.at(d, "20:00")),
            (f"{d} pause 20-21", self.at(d, "20:00"), self.at(d, "21:00")),
            (f"{d} overnight 21-24", self.at(d, "21:00"), self.at(n, "00:00")),
            (f"{n} overnight 00-04", self.at(n, "00:00"), self.at(n, "04:00")),
            (f"{n} pre 04-09:30", self.at(n, "04:00"), self.at(n, "09:30")),
            (f"{n} core 09:30-16", self.at(n, "09:30"), self.at(n, "16:00")),
            (f"{n} late 16-20", self.at(n, "16:00"), self.at(n, "20:00")),
        ]
        return edges

    def bucket_of(self, when: datetime) -> str:
        for label, start, end in self.buckets():
            if start <= when < end:
                return label
        return "outside window"


@dataclass
class Result:
    ok: bool
    status: int | None
    docs: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""


def default_night(now: datetime) -> date:
    """Most recent night (Sun-Thu evening) whose next XNYS session's late hours have ended."""
    day = et_date(now)
    for back in range(1, 15):
        d = day - timedelta(days=back)
        nxt = d + timedelta(days=1)
        if is_business_day("XNYS", nxt) and et_to_utc(nxt, "20:00") + SIP_DELAY <= now:
            return d
    raise SystemExit("no completed night found in the last two weeks")


def iso(ts: str) -> datetime:
    """An Alpaca RFC 3339 time (nanoseconds) as an aware UTC datetime (microseconds)."""
    stamp = pd.Timestamp(ts).tz_convert(UTC)
    return stamp.floor("us").to_pydatetime()


def et(when: datetime) -> str:
    return to_et(when).strftime("%Y-%m-%d %H:%M:%S %Z")


def error_class(status: int | None, body: bytes, error: str | None) -> str:
    """HTTP status, Alpaca's error code and message (never a payload)."""
    try:
        doc = json.loads(body) if body else {}
    except ValueError:
        doc = {}
    message = str(doc.get("message", "")) if isinstance(doc, dict) else ""
    code = doc.get("code", "") if isinstance(doc, dict) else ""
    low = message.lower()
    if status == 401:
        kind = "unauthorized"
    elif "subscription" in low or "permit" in low:
        kind = "subscription"
    elif "feed" in low:
        kind = "feed"
    elif status == 403:
        kind = "forbidden"
    elif status == 422:
        kind = "invalid request"
    else:
        kind = "other"
    text = message[:120] if message else (error or "no message")
    return f"class={kind} code={code or '-'} message={text!r}"


class Probe:
    def __init__(self, http: DefaultHttpClient, now: datetime) -> None:
        self.http = http
        self.now = now
        key_id = os.environ.get(KEY_ID_ENV, "").strip()
        secret = os.environ.get(SECRET_KEY_ENV, "").strip()
        missing = [n for n, v in ((KEY_ID_ENV, key_id), (SECRET_KEY_ENV, secret)) if not v]
        if missing:
            raise SystemExit(f"{', '.join(missing)} is not set in the environment")
        self.headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
        self.failed_free: list[str] = []

    def clamp(self, end: datetime) -> datetime:
        return min(end, self.now - SIP_DELAY)

    def get(
        self, label: str, feed: str, path: str, params: dict[str, str], pages: int = MAX_PAGES
    ) -> Result:
        req = FetchRequest(source="alpaca", dataset=f"probe_t71_{feed}", params=params)
        page_params = {**params, "feed": feed}
        docs: list[dict[str, Any]] = []
        for number in range(1, pages + 1):
            raw = self.http.get(
                req, f"{BASE_URL}/{path}", params=page_params, secret_headers=self.headers
            )
            body: Any = None
            if raw.ok:
                try:
                    body = json.loads(raw.body)
                except ValueError:
                    body = None
            if not raw.ok or not isinstance(body, dict) or "message" in body:
                if feed in FREE_FEEDS:
                    self.failed_free.append(f"{label} {feed}")
                status = raw.http_status
                return Result(False, status, docs, error_class(status, raw.body, raw.error))
            docs.append(body)
            token = body.get("next_page_token")
            if not isinstance(token, str) or not token:
                return Result(True, raw.http_status, docs)
            if number == pages:
                return Result(True, raw.http_status, docs, f"capped at {pages} page(s)")
            page_params["page_token"] = token
        return Result(True, None, docs)

    def window(self, start: datetime, end: datetime) -> dict[str, str] | None:
        end = self.clamp(end)
        if end <= start:
            return None
        return {
            "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


def merged(docs: Iterable[dict[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for doc in docs:
        items = doc.get(key) or {}
        if isinstance(items, dict):
            for symbol, rows in items.items():
                out.setdefault(symbol, []).extend(rows or [])
    return out


def head(result: Result) -> str:
    note = f" ({result.note})" if result.note else ""
    return f"http={result.status} pages={len(result.docs)}{note}"


def tally(counter: Counter[str], top: int = 10) -> str:
    return ",".join(f"{k}:{v}" for k, v in counter.most_common(top)) or "-"


def minute_bars(probe: Probe, night: Night, symbols: list[str]) -> dict[str, dict[str, int]]:
    """Section 1. Returns trade counts per feed/symbol/bucket for the daily check."""
    print("\n== 1. 1-minute bars, per session bucket (bars, trade count n, first-last ET) ==")
    sums: dict[str, dict[str, int]] = {}
    params = probe.window(night.at(night.d, "04:00"), night.at(night.next, "20:00"))
    if params is None:
        print("window is still inside the SIP delay; pass an earlier --night")
        return sums
    params |= {"symbols": ",".join(symbols), "timeframe": "1Min", "limit": "10000"}
    params |= {"adjustment": "raw", "sort": "asc"}
    for feed in FEEDS:
        result = probe.get("bars_1m", feed, "bars", params)
        print(f"-- feed={feed}: {head(result)}")
        if not result.ok:
            continue
        for symbol, bars in sorted(merged(result.docs, "bars").items()):
            per: dict[str, list[datetime]] = {}
            trades: Counter[str] = Counter()
            for bar in bars:
                when = iso(bar["t"])
                bucket = night.bucket_of(when)
                per.setdefault(bucket, []).append(when)
                trades[bucket] += int(bar.get("n") or 0)
            sums[f"{feed}/{symbol}"] = dict(trades)
            print(f"   {symbol}: bars={len(bars)}")
            empty = []
            for label in [*(b[0] for b in night.buckets()), "outside window"]:
                times = per.get(label)
                if not times:
                    empty.append(label)
                    continue
                span = f"{et(min(times))} .. {et(max(times))}"
                print(f"     {label:<26} bars={len(times):>4} n={trades[label]:>7} {span}")
            if empty:
                print(f"     no bars: {'; '.join(empty)}")
    return sums


def overnight_trades(probe: Probe, night: Night, symbols: list[str]) -> None:
    print("\n== 2. Trades 20:00-04:00 ET (counts, codes, field names, midnight crossing) ==")
    params = probe.window(night.at(night.d, "20:00"), night.at(night.next, "04:00"))
    if params is None:
        print("window is still inside the SIP delay; pass an earlier --night")
        return
    params |= {"symbols": ",".join(symbols), "limit": "10000", "sort": "asc"}
    midnight = night.at(night.next, "00:00")
    for feed in FEEDS:
        result = probe.get("trades", feed, "trades", params)
        print(f"-- feed={feed}: {head(result)}")
        if not result.ok:
            continue
        for symbol, trades in sorted(merged(result.docs, "trades").items()):
            buckets: Counter[str] = Counter()
            exchanges: Counter[str] = Counter()
            tapes: Counter[str] = Counter()
            conditions: Counter[str] = Counter()
            times: list[datetime] = []
            raw_t: dict[datetime, str] = {}  # Alpaca's own string, nanoseconds kept
            for trade in trades:
                when = iso(trade["t"])
                times.append(when)
                raw_t.setdefault(when, str(trade["t"]))
                buckets[night.bucket_of(when)] += 1
                exchanges[str(trade.get("x", "?"))] += 1
                tapes[str(trade.get("z", "?"))] += 1
                for cond in trade.get("c") or []:
                    conditions[str(cond)] += 1
            print(f"   {symbol}: trades={len(trades)} buckets={tally(buckets)}")
            if not trades:
                continue
            print(f"     fields={','.join(sorted(trades[0]))}")
            print(f"     exchanges={tally(exchanges)} tapes={tally(tapes)}")
            print(f"     conditions={tally(conditions)}")
            print(f"     first={et(min(times))} last={et(max(times))}")
            before = [t for t in times if t < midnight]
            after = [t for t in times if t >= midnight]
            if before:
                last = max(before)
                print(f"     last before midnight ET: t={raw_t[last]} = {et(last)}")
            if after:
                first = min(after)
                print(f"     first after midnight ET: t={raw_t[first]} = {et(first)}")


def overnight_quotes(probe: Probe, night: Night, symbols: list[str]) -> None:
    print(f"\n== 3. Quotes per bucket (one page of {QUOTE_LIMIT}; >= means more exist) ==")
    windows = [b for b in night.buckets() if "pause" in b[0] or "overnight" in b[0]]
    for feed in FEEDS:
        print(f"-- feed={feed}")
        for symbol in symbols:
            for label, start, end in windows:
                params = probe.window(start, end)
                if params is None:
                    print(f"   {symbol} {label}: inside the SIP delay, not asked")
                    continue
                params |= {"symbols": symbol, "limit": str(QUOTE_LIMIT), "sort": "asc"}
                result = probe.get("quotes", feed, "quotes", params, pages=1)
                if not result.ok:
                    print(f"   {symbol} {label}: http={result.status} {result.note}")
                    continue
                quotes = merged(result.docs, "quotes").get(symbol, [])
                count = f">={len(quotes)}" if result.note else f"={len(quotes)}"
                line = f"   {symbol} {label}: http={result.status} quotes{count}"
                if quotes:
                    times = [iso(q["t"]) for q in quotes]
                    bid_x = Counter(str(q.get("bx", "?")) for q in quotes)
                    ask_x = Counter(str(q.get("ax", "?")) for q in quotes)
                    line += f" first={et(min(times))} last={et(max(times))}"
                    line += f" bid_exch={tally(bid_x, 6)} ask_exch={tally(ask_x, 6)}"
                print(line)


def daily_bars(
    probe: Probe, night: Night, symbols: list[str], sums: dict[str, dict[str, int]]
) -> None:
    print("\n== 4. Daily bars: bar time and trade count n against minute-bar sums ==")
    nd = night.next
    candidates = {
        "next day 04-20 only": [f"{nd} pre 04-09:30", f"{nd} core 09:30-16", f"{nd} late 16-20"],
        "prior 20:00 to next day 20:00": [
            f"{night.d} pause 20-21",
            f"{night.d} overnight 21-24",
            f"{nd} overnight 00-04",
            f"{nd} pre 04-09:30",
            f"{nd} core 09:30-16",
            f"{nd} late 16-20",
        ],
        "prior 21:00 to next day 20:00": [
            f"{night.d} overnight 21-24",
            f"{nd} overnight 00-04",
            f"{nd} pre 04-09:30",
            f"{nd} core 09:30-16",
            f"{nd} late 16-20",
        ],
        "next calendar day 00-20": [
            f"{nd} overnight 00-04",
            f"{nd} pre 04-09:30",
            f"{nd} core 09:30-16",
            f"{nd} late 16-20",
        ],
    }
    params = {
        "symbols": ",".join(symbols),
        "timeframe": "1Day",
        "start": night.d.isoformat(),
        "end": (nd + timedelta(days=1)).isoformat(),
        "adjustment": "raw",
        "limit": "1000",
    }
    for feed in FEEDS:
        result = probe.get("bars_1d", feed, "bars", params)
        print(f"-- feed={feed}: {head(result)}")
        if not result.ok:
            continue
        for symbol, bars in sorted(merged(result.docs, "bars").items()):
            for bar in bars:
                when = iso(bar["t"])
                print(f"   {symbol}: daily t={bar['t']} = {et(when)} n={bar.get('n')}")
                minute = sums.get(f"{feed}/{symbol}")
                if et_date(when) != nd or minute is None:
                    continue
                for name, labels in candidates.items():
                    total = sum(minute.get(label, 0) for label in labels)
                    diff = int(bar.get("n") or 0) - total
                    mark = "MATCH" if diff == 0 else f"diff={diff:+d}"
                    print(f"     minute n summed over {name:<31} = {total:>7} {mark}")


def latest(probe: Probe, symbols: list[str]) -> None:
    print(f"\n== 5. Latest trade/quote/bar at run time ({et(probe.now)}) ==")
    for feed in FEEDS:
        for kind, key in (("trades", "trades"), ("quotes", "quotes"), ("bars", "bars")):
            result = probe.get("latest", feed, f"{kind}/latest", {"symbols": ",".join(symbols)})
            if not result.ok:
                print(f"-- feed={feed} {kind}/latest: http={result.status} {result.note}")
                continue
            items = result.docs[0].get(key) or {}
            parts = []
            for symbol in symbols:
                item = items.get(symbol)
                if not isinstance(item, dict) or "t" not in item:
                    parts.append(f"{symbol}=none")
                    continue
                if kind == "trades":
                    venue = f" x={item.get('x', '?')}"
                elif kind == "quotes":
                    venue = f" bx={item.get('bx', '?')} ax={item.get('ax', '?')}"
                else:
                    venue = ""
                parts.append(f"{symbol}={et(iso(item['t']))}{venue}")
            print(f"-- feed={feed} {kind}/latest: http={result.status} " + "; ".join(parts))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--night", type=date.fromisoformat, help="ET date the night starts")
    parser.add_argument("--symbols", default="SPY,QQQ,AAPL")
    args = parser.parse_args(argv)
    configure_logging(level="WARNING", stream=sys.stderr)

    now = datetime.now(UTC)
    night = Night(args.night or default_night(now))
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    print(f"probe_t71 run at {now.isoformat(timespec='seconds')} = {et(now)}")
    print(f"night of {night.d} ({night.d:%A}) into {night.next} ({night.next:%A})")
    print(f"XNYS session on {night.next}: {is_business_day('XNYS', night.next)}")
    print(f"symbols={','.join(symbols)} feeds={','.join(FEEDS)}")

    cfg = probe_config("alpaca")
    with DefaultHttpClient(cfg.sources) as http:
        probe = Probe(http, now)
        sums = minute_bars(probe, night, symbols)
        overnight_trades(probe, night, symbols)
        overnight_quotes(probe, night, symbols)
        daily_bars(probe, night, symbols, sums)
        latest(probe, symbols)

    if probe.failed_free:
        print(f"\nFAILED on a free feed: {'; '.join(probe.failed_free)}")
        return 1
    print("\nall sip/iex requests answered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
