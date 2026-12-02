# Yahoo Finance source (T16, T48)

Code: `src/deskbrief/sources/yahoo.py`. Tier 2, unofficial, wraps the `yfinance` library.
Registered with `register("yahoo", YahooSource)`. For quotes it is a second opinion; since P-019
(card T48) its `history` dataset is the **primary daily close for every ETF and single stock**.

## Datasets

| Dataset | Rows | Notes |
|---|---|---|
| `quote` | `field=last`, `interval=tick`, `as_of` = Yahoo `regularMarketTime` (the quote instant, P-006) | One `Ticker.history(period="1d")` call per symbol, then `history_metadata` (`regularMarketPrice`, `regularMarketTime`). |
| `history` | `field` in open/high/low/close, `interval=1d`, `as_of` = 00:00 ET on the bar's exchange-local date, `is_fallback=false` | Window `[target_date - 10d, target_date + 1d)`, `auto_adjust=False`. Only final trading-day bars are kept (see below). A null field is skipped. Configured for the 12 ETFs and stocks (P-019), the four futures, `^IRX`, `^TNX`, `^VIX` and the three foreign indices. |
| `daily_fallback` | `field=close`, `interval=1d`, `is_fallback=true` | T3 fallback for symbols Stooq normally serves. See below. |
| `futures_contract` | no observations: one `futures_contracts` row per future (T74) | `Ticker.info["underlyingSymbol"]`, the dated contract behind each continuous future. See "Contract rolls" below. |

Planned per job: morning and eod = quote + history + daily_fallback + futures_contract;
intraday = quote only; backfill/rebuild = history + daily_fallback. A dataset with no configured feeds is not planned.
The one-time `history` job (P-020, card T53) uses `plan_range` instead (below).
`tier`, `unit` and `scale` always come from the `config.yaml` feed (`scale` multiplies every
price field; volume is never emitted because it means shares, contracts or zero depending on
the instrument).

## ETF and stock daily close (P-019, card T48)

Every ETF and single stock in `config.yaml` (SPY, QQQ, IWM, AAPL, MSFT, NVDA, USO, BNO, GLD, SHY,
IEF, TLT) has one feed `{source: yahoo, dataset: history, symbol: <ticker>, tier: 2}`. It replaces
the Stooq daily close, which is disabled by owner decision (Stooq serves a browser-verification
page to automated requests; its feeds stay in `config.yaml` with `enabled: false`). The rows are
the primary daily close, not a fallback: `is_fallback=false`, tier 2, so hosted mode shows them.
`daily_fallback` is unchanged and still has no feeds.

What reads them:

- **Dashboard bars** (`app/components/data.build_bars`) and every `1d` reader (`query.py`,
  `store/duck.daily_close`) take the highest visible tier per day; with Stooq off that is Yahoo.
- **`close_vs_official`** compares the Alpaca SIP close of the 1m bar ending at the session close
  with the Yahoo daily close: two independent sources (SIP tape vs Yahoo's consolidated close).
  The Yahoo close is the official closing-auction price, the SIP bar the last trades before it,
  so small gaps remain expected.
- **`proxy_vs_exact`** reads the proxy ETF's daily return from Yahoo. For the `return` groups the
  exact leg is a Yahoo future, so both legs are one provider; the check compares two
  *instruments*, so it stays meaningful, and `details.provider` says `"same provider"`.
  Duration groups pair Yahoo with FRED/Treasury yields: `"different providers"`.

### Adjusted vs unadjusted close

`auto_adjust=False`, and `parse` emits `Close`, not `Adj Close`. Yahoo's `Close` is
split-adjusted but **not dividend-adjusted**: the price that traded. The card does not name one;
`close_vs_official` needs the traded price to match the SIP bar, so unadjusted is required. The
probe shows the difference: SPY on 2024-11-19 has `Close` 590.30 and `Adj Close` 576.98. Known
limit: a daily return across an ex-dividend date includes the dividend drop (SPY, QQQ and the
bond ETFs pay quarterly or monthly; a few bp on those days for `proxy_vs_exact`). `Adj Close`
is not stored; Yahoo revises it at every dividend, so it would rewrite history.

### Freshness and completeness

- **Completeness** already covers every `yahoo/history` feed, per instrument
  (`checks/feed_completeness.py`: one `close` bar for the last finished XNYS session, index
  instruments `skip`). The new feeds are picked up from `config.yaml` without a code change.
- **Freshness**: there is no `yahoo/history` entry in `config.datasets`, and T48 adds none. A
  `datasets` entry would also make `checks/completeness.py` judge every Yahoo history feed a
  second time on the dataset's calendar, which would fail the foreign indices (no exchange
  calendar) and duplicate the per-instrument rows. Checked, not extended; see the follow-ups in
  the T48 PR.

## Range planning (`plan_range`, P-020)

`plan_range(start, end, ctx)` covers the `history` dataset only. It returns **one** request with
every configured `history` symbol, `start` = the first ET date and `end` = the day after the last
(yfinance's `end` is exclusive). `fetch` makes one `Ticker.history` call per symbol for the whole
range, so a 2-year load of all 22 history symbols is 22 calls, under a minute at 30/min. The same
final-bar filter applies (judged at the fetch time). `end` before `start` raises `ValueError`; no
`history` feeds means no request. `quote` (a quote is always "now") and `daily_fallback` have no
range support.

## Raw is a serialization, not the provider's bytes (limitation)

yfinance does its own HTTP (curl_cffi, cookies, crumb), so the shared `HttpClient` is not used and
the exact bytes Yahoo sent are not available. `RawResponse.body` is a JSON serialization of what
the library returned, plus `yfinance.__version__` and the fetch time:

```json
{"dataset": "quote", "yfinance_version": "...", "fetched_at": "...",
 "symbols": {"^TNX": {"price": 4.25, "time": "2026-11-13T19:59:54+00:00", "currency": "USD"}}}
```

Consequences: replaying raw reproduces the parse, not Yahoo's response; a yfinance upgrade can
change what lands in raw (the version is recorded for that reason). `url_redacted` is the
pseudo-URL `yfinance://<dataset>`. Per-symbol failures are stored in the body as
`{"error": ...}` and skipped by `parse` (completeness checks see the missing row); if every symbol
fails the response carries `error` and no `http_status`. If no symbol returned data the fetch
status is `empty`.

## Rate limiting

Token bucket from `sources/http.py` (`TokenBucket`), `rate_per_min` from `config.sources.yahoo`
(30), burst 1, one token per symbol call. There is no retry: a failed symbol is reported, and the
next scheduled run tries again.

## Errors are made visible (hide_exceptions)

yfinance 1.8 defaults to `config.debug.hide_exceptions = True`: rate limits and blocks are logged
and come back as empty data. `fetch` sets it to `False` around its calls (restored in `finally`)
so they raise and become per-symbol errors. Because Yahoo can still return nothing for a bad
symbol, "every requested symbol returned no data" is an `error` when at least one requested symbol
normally has data on that day (ET date of the fetch), and `empty` otherwise. The symbol set decides
(`YahooSource._expects_data`): `etf`/`stock` symbols expect data on XNYS business days only;
every other kind (futures, indices, yields, FX, unconfigured symbols) expects data on any weekday,
so a NYSE holiday does not excuse an empty answer for `ES=F` or `^TNX`. A weekend is `empty`.

## Which daily bars are kept

`parse` judges each bar at the fetch time (`RawResponse.responded_at`):

- `etf`/`stock` instruments (the P-019 `history` feeds, and any `daily_fallback` ones): XNYS calendar. The bar's date must be a
  session and the session (early closes honoured) must have closed.
- Everything else (futures, indices, yields): no exchange calendar is modelled. Saturday and
  Sunday bars are dropped (e.g. the `ES=F` Sunday-evening session bar), and so is any bar dated
  today or later in the exchange's own timezone (taken from the history index, ET if unknown),
  because that session may still be running. For indices and yields this holds **even after
  that session has ended** (known limit: without a calendar the bar is emitted from the next
  day's run; the test `test_non_xnys_bar_dated_today_is_dropped_even_after_its_session_ends`
  pins it). Holidays on other exchanges are not filtered; Yahoo normally returns no bar for them.
- Futures (`kind: future`: `ES=F`, `CL=F`, `BZ=F`, `GC=F`; T69, P-026) are the exception to the
  today rule. A bar dated today counts as final from CME Globex's daily halt at 17:00 ET to its
  reopen at 18:00 ET, and on a Friday for the rest of the weekend (Globex reopens Sunday 18:00
  ET) (`_future_settled_today`). The eod run fires at 22:30 UTC: 17:30 ET in winter, inside the
  halt, so it stores that day's bar. In summer (18:30 EDT) it stores it only on a Friday, and the
  next morning run stores the other days' bars, as before.
  - Why: after Thanksgiving 2026 the stored futures history ended at Wednesday's close, while
    the quotes and the ETF and stock history reached the Friday half day. The Friday bar was
    dropped as "today" by Friday's eod run, and no history run follows until Monday's morning
    run, so the bar was missing all weekend. Thanksgiving Thursday itself has no Yahoo futures
    bar (live probe 2026-11-30: `ES=F`, `CL=F` and `BZ=F` list 25 Nov, then 27 Nov), so Wednesday
    was the newest stored bar.
  - Why not later than 18:00 ET: Yahoo dates an evening session's bar by its calendar day (the
    transient Sunday-evening `ES=F` bar seen in the 2026-11-15 probe), so after the reopen
    today's bar may already hold the next session's trades.
  - Limits: CME holiday hours are not modelled. On a half day the equity futures halt at 13:15 ET,
    but the bar is judged final only from 17:00 ET. A Mon-Thu half day's bar is stored by the
    eod run only in winter, and otherwise by the next morning run.

## Contract rolls (T69, T74; rulings P-027 and P-029)

`ES=F`, `CL=F`, `BZ=F` and `GC=F` are Yahoo's continuous front-month series. Yahoo stitches
them from one contract to the next with no back-adjustment and no roll marker: past bars keep
the old contract's prices, and nothing in the quote or the daily bars says which contract a
value belongs to. A move measured across a roll is partly the calendar spread, not a market
move. The stored values cannot show it (T69): the FRED spot series lag about 8 business days,
`ES_F` and `GOLD_F` have no official series, and a roll gap is about the size of an ordinary
overnight move.

### Recording the code (`futures_contract`, T74)

- **Field.** `Ticker(symbol).info["underlyingSymbol"]` names the dated contract (a code like
  `EXH99.NYM`; quoteType `FUTURE`). The quote's `history_metadata` carries no contract field.
  The raw body keeps it under that name: `{"symbols": {"ES=F": {"underlyingSymbol": ...}}}`;
  a symbol Yahoo answers without one is stored as `null`, a failed symbol as `{"error": ...}`.
- **Which symbols.** The `history` symbols of `kind: future` instruments. There is no
  `futures_contract` feed in `config.yaml`, so adding a future adds its code automatically.
- **When.** Morning and eod jobs only. Intraday, backfill, rebuild and the one-time history job
  (`plan_range`) plan no contract request, and a catch-up or manual run for a past date records
  none (the runner drops table requests whose target date is not today, and its note says
  "events/filings/futures_contracts not fetched").
- **Where.** `table_for` sends the request to the `futures_contracts` table (T73), written
  append-only by `pipeline/clean.py`: one row per future per run, every run kept, each fetch's
  rows buffered once and written in one file (the ET date of the fetch). `parse` returns no
  observations for it, so a rebuild that replays its raw file writes and quarantines nothing.
  A failed symbol gives no row; a lost partition degrades the run, like `events`.
- **Cost.** One more rate-limit token per future per morning and eod run: 4 tokens, about 8
  seconds at 30/min. In HTTP terms `Ticker.info` makes about 6 requests per symbol (quote
  summary, v7 quote, a fundamentals series, and cookie/crumb requests), so about 24 requests per
  run for the four futures (live probe 2026-12-01, yfinance 1.8.0, all answered; no block or
  rate limit seen). A batched v7 quote call returns every code in one request but needs an
  internal yfinance API; the public `Ticker.info` is used instead (P-029).

### Marking a change (`query.py`, P-029)

**What the probe found (T74 live probe).** It printed codes, timestamps and match booleans only.
The code and the live quote switch first, and the continuous *daily bar* follows 0 to 2 sessions
later:

- In one roll the code and quote switched before the open, and the daily bar switched two
  sessions later, across a holiday.
- In another the code and quote had switched by early morning on the old contract's last
  trading day, and that day's final daily bar was still the old contract (one session later).

So Yahoo had already switched the code when the eod run fetched it, and often before the
morning run. A code therefore cannot date a bar, and each switch gets a window of ET dates
instead (`query.py`, `_contract_roll`):

- **Rows read.** A row's ET date is `et_date(ingested_at)`. For one change, the future's rows
  with a non-null code and `ingested_at` no later than the brief's `report_time`, from the date
  `ROLL_LAG_SESSIONS + 1` XNYS sessions before `p0` up to `report_time`, plus the latest such
  row before that date (so the previous code is known); ordered by `ingested_at`, then
  `fetch_id`. Nulls are ignored; there is no other lookback.
- **Switch.** A row whose code differs from the previous row's. The first row read has no
  previous row and is never a switch.
- **Window start.** The first date a value could carry the new contract, from the last
  old-code row: its own ET date if it was recorded before 16:00 ET that day (any day, so a
  manual run on a weekend or holiday morning followed by a new-code eod row counts from that
  day); otherwise the next calendar day, which may be a weekend or an XNYS holiday (the eod run,
  17:30 to 18:30 ET, still records a quote while CME trades).
- **Window end.** `ROLL_LAG_SESSIONS` = 2 XNYS sessions after the switch row's first bar session
  (its ET date if an XNYS session and recorded before the close, else the next XNYS session).
- **Mark.** A future's `ok` change with both ends from Yahoo (a FRED spot value on the same
  instrument is never marked), from a value dated `p0` to one dated `p1`, gets
  `unranked_reason = "contract roll"` (and `rankable=False`, before the other ranking rules)
  when `p0 < end` and `p1 >= start` for any window. `p0` and `p1` are ET dates and need not be
  sessions (a CME holiday bar, a weekend-dated value); a quote (any interval other than
  `1d`, `1w`, `1mo`) takes its fetch's ET date (`et_date(ingested_at)`), not its market-time
  `as_of`. The brief's "not ranked: contract
  roll" line comes from `chart_header`, and the related-pair check skips unranked changes.

**Why `ROLL_LAG_SESSIONS = 2`.** In the two rolls the probe saw, Yahoo's continuous daily close
followed the switch by two XNYS sessions in one (across an XNYS holiday) and by one session in
the other (re-probed once that session's close was final). Two sessions covers both.

**What the probe could and could not show.** The quote side is timed from Yahoo's 15-minute
history; the code was read only at the probe's own times. In one roll the code and the live
quote were both on the new contract when read together on the switch day; in the other the
switch time of the code itself was not observed, only that of the quote. So the probe does not
prove the code and the quote switch at the same minute.

**Limits.**

- **No back history.** Bars from before T74's first run never have a code, and a code is known
  only from runs that fetched it.
- **Unknown stays as today.** With no switch among the rows read, the change is unchanged.
- **Caught late.** A roll between two runs is caught at the next change that spans it: the
  window starts at the last old-code row, so a gap in runs is covered whole.
- **Cost.** About `ROLL_LAG_SESSIONS + 1` = 3 daily changes per roll per future are unranked
  (more after a gap in runs), including ones whose closes have already caught up. For the
  monthly oil rolls that is about three unranked days a month for each of WTI and Brent.
- **Two observations.** N = 2 rests on two observed rolls. A roll whose bars lag more than two
  sessions is missed after the window. A later card can tune `ROLL_LAG_SESSIONS`, or match each
  continuous bar to the named contract's bar instead (P-029, option B).
- **Correction to T69.** T69's note said the code would be stored "with the futures rows". It
  is a separate table (T73), because the code is a fact about a fetch, not about a bar.

## Scope: daily bars only, volume only in raw

`history` is daily only. The card text says "daily + 1m", but nothing in the spec or the
cross-checks consumes Yahoo 1m bars yet, and a 1m window multiplies requests against the 30/min
limit; add it with the check that needs it. Volume is not emitted as an observation (shares vs
contracts vs zero) but is kept in the raw body so it can be recovered on replay.

## Enabling `daily_fallback` (when Stooq is disabled, T13)

Add one feed per equity/ETF symbol to its instrument in `config.yaml` (tier 3, same tier as
Stooq, which then stays `enabled: false`):

```yaml
      - {source: yahoo, dataset: daily_fallback, symbol: SPY, tier: 3}
```

Yahoo symbols are plain tickers (`SPY`, not Stooq's `spy.us`). Rows carry `is_fallback=true`
and must be labeled as fallback wherever shown. `config.yaml` has no such feeds: since P-019 the
ETFs and stocks read `history` (tier 2, not a fallback) instead.

## `^TNX` / `^IRX` scale: VERIFY at live probe

Yahoo may have quoted `^TNX` and `^IRX` as yield x 10 at some point (unverified, no source
checked); if a live value is ~10x the official yield the feed needs `scale: 0.1`. `config.yaml` currently sets no scale (1.0) and still carries
`# VERIFY scale`. The live probe has not been recorded for this PR (status: PENDING). Check the
live value against the 10-year yield from FRED/Treasury before the first scheduled run and set
`scale` on the `^TNX`/`^IRX` quote and history feeds if the value is ~10x. The validity and anomaly
checks (T20) will also flag a 10x error.

## Informal probe (local machine, 2026-11-15)

Not a verified or recorded probe (see below); yfinance 1.8.0 from a local machine, not GitHub
Actions IPs, about 10 calls, no rate limiting or blocking seen.

- `^TNX` last about 5.154 and `^IRX` about 4.122: Yahoo now returns yields already in percent, so
  scale 1.0 looks right. Pending a cross-check against FRED/Treasury.
- `ES=F` history includes a Sunday-session bar (2026-11-15).
- Index timezones differ per exchange (`^TNX` America/Chicago, `ES=F` America/New_York), so bars
  are dated by their exchange-local date.

## Live probe: `history` for ETFs and stocks (T48, 2026-11-19)

Run by the implementer from a local machine (not GitHub Actions IPs) at 20:38 UTC (15:38 ET, a
trading day, session still open), yfinance 1.8.0, `Ticker.history(start="2024-11-19",
end="2026-11-20", interval="1d", auto_adjust=False)`. No block, CAPTCHA or rate limit seen.

| Symbol | HTTP | Rows (2 years) | Newest final bar (2026-11-18): Close | Adj Close | 2024-11-19 Close / Adj Close |
|---|---|---|---|---|---|
| SPY | 200 | 502 | 730.20 | 730.20 | 590.30 / 576.98 |
| QQQ | 200 | 502 | 659.51 | 659.51 | 503.46 / 498.42 |
| GLD | 200 | 502 | 341.19 | 341.19 | 243.25 / 243.25 (no dividends) |
| MSFT | 200 | 502 | 508.29 | 508.29 | 417.79 / 411.29 |

- HTTP status from yfinance's debug log (`response code=200`).
- The 502 rows include 2026-11-19, the unfinished session (SPY 717.30 at probe time); `parse`
  drops it (XNYS session not closed at fetch time), leaving 501 final bars.
- Index timezone `America/New_York`. Columns: Open, High, Low, Close, Adj Close, Volume,
  Dividends, Stock Splits (ETFs add Capital Gains).
- Owner re-run (keyless):
  `uv run python -c "import yfinance as yf; f=yf.Ticker('SPY').history(period='2y', interval='1d', auto_adjust=False); print(len(f), f.index[-2].date(), f['Close'].iloc[-2])"`

## Live probe: quotes and `^TNX` (T16)

PENDING (formal). Record here: date, yfinance version, one quote and one history call, observed
`^TNX`/`^IRX` magnitude, rate-limit or blocking behaviour, whether GitHub Actions IPs are blocked.
Allowed hosts when probing: `query1.finance.yahoo.com`, `query2.finance.yahoo.com`,
`fc.yahoo.com`, `guce.yahoo.com`.

## Lookups (T75, P-028)

The dashboard's Look up page (`src/deskbrief/lookup.py`) calls the public `YahooSource.fetch`
live for one company someone searched for: one `history` request, one symbol, about a year
(366 days, `end` = today, exclusive). Nothing is stored and `parse` is not used (it keeps only
configured symbols); the lookup reads that symbol's `bars` from the response body.

- **How often**: once per new lookup in local mode. A result is kept for an hour per display
  mode and ticker; a session makes at most 10 new lookups a minute. yfinance may add its own
  session calls. The one `YahooSource` instance the lookup service holds applies the usual
  limiter (`rate_per_min: 30`) to every session.
- **Which bars**: the current ET date's bar is left out (still forming), as the dashboard's
  `data.build_bars` does for stored bars. Each close is tier 2, source `yahoo`, as of 00:00 ET on
  its bar date; the fetch time appears only in the page's "Looked up live ... at" line.
- **Symbol**: the SEC list's own ticker. Both the SEC list and Yahoo write a share class with
  `-` (`EXMQ-B`), so the class separator is kept; a `.` is mapped to `-`. The owner's live
  probe confirms this format.
- **The switch**: `sources.yahoo.enabled: false` means no lookup calls Yahoo (`fetch` does not
  check the switch itself); the page shows prices' "no data" line.
- **Hosted mode**: no Yahoo call and no prices until `lookup.HOSTED_LOOKUP_PRICES` is turned on
  (a one-line PR once H9 records Yahoo's display terms).
- **`hide_exceptions`**: `fetch` flips yfinance's process-wide `config.debug.hide_exceptions`
  around its calls. Two lookups at once could restore it out of order, so every lookup's Yahoo
  call holds one process-wide lock (`lookup._YAHOO_LOCK`). The dashboard runs no scheduled
  job, so nothing else in its process calls Yahoo.

## Terms

Do not commit real Yahoo responses (their terms). Fixtures in `tests/fixtures/synthetic/yahoo/`
are synthetic and labeled. Display terms for hosted mode are tracked as H9.
