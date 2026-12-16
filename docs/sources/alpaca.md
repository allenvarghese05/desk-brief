# Alpaca source (`sources/alpaca.py`, card T14)

Base URL: `https://data.alpaca.markets/v2/stocks`. Auth: `ALPACA_KEY_ID` and `ALPACA_SECRET_KEY`
(env), sent as the `APCA-API-KEY-ID` / `APCA-API-SECRET-KEY` headers through
`HttpClient.get(secret_headers=...)` only.

**Live probe status: PENDING (owner keys).** No keys were available and live requests to provider
websites are blocked in the build environment, so the parser was written against Alpaca's documented
Market Data v2 format and tested on SYNTHETIC FIXTURES (`tests/fixtures/synthetic/alpaca/`, invented
values). Nothing here has been verified against the live service.

## Datasets

| Dataset | Endpoint | Fields | interval | tier | unit |
|---|---|---|---|---|---|
| `iex_latest` | `/trades/latest` and `/quotes/latest` (`feed=iex`, all symbols in one request each) | `last`; `bid`, `ask` | `tick` | 1 | instrument unit (USD) |
| `iex_bars_1m` | `/bars` (`timeframe=1Min`, `feed=iex`) | `open`, `high`, `low`, `close`, `volume` | `1m` | 1 | USD; volume in `shares` |
| `sip_bars_1m` | `/bars` (`timeframe=1Min`, `feed=sip`) | same | `1m` | 2 | same |

There is no `daily_bars` dataset (ruling P-003). Tier, unit and `scale` come from config; `scale`
applies to prices, never to volume. `as_of` (P-006): `tick` = trade/quote instant (nanoseconds are
truncated to microseconds); `1m` = bar start.

`iex_latest` needs two HTTP calls per plan (trades, quotes). They are told apart by the public
request param `part=trades|quotes`, which `fetch` removes before calling the API. A quote side of
`0` (Alpaca's "no quote") is skipped rather than stored as a price.

## Plans

| Job | Requests |
|---|---|
| morning | `iex_latest` trades + quotes (pre-market latest) |
| intraday | `iex_latest` trades + quotes |
| eod | `iex_bars_1m` and `sip_bars_1m` for `crosschecks.iex_vs_sip.symbols` over the XNYS session of `target_date` |
| backfill | the same bars for the target date |
| rebuild | nothing (replays raw files) |

The session window is `session_bounds_utc(target_date)`, so DST and early closes are honoured
(2026-11-27 closes 13:00 ET = 18:00 UTC). A day with no XNYS session plans nothing.

## SIP 15-minute rule

The free plan serves SIP data only once it is older than 15 minutes. `plan` clamps the SIP window
end to `ctx.now_utc - 16 minutes` (`SIP_DELAY`, one minute of margin) and drops the SIP request if
nothing is left (`end <= start`, for example an `eod` run minutes after the open). IEX is real time
and is not clamped. A violation would come back as HTTP 403 and is recorded as an ordinary fetch
error. Tests: `test_sip_window_always_ends_at_least_16_minutes_before_now` (sweep),
`test_plan_sip_window_exactly_16_minutes_old_is_allowed_unclamped`,
`test_plan_sip_is_skipped_when_the_whole_window_is_too_recent`.

## Pagination

Bars follow `next_page_token` inside `fetch` (`limit=10000` per page), bounded two ways: a hard cap
of `MAX_PAGES = 20` pages and a repeated-token check, so it can never loop forever. Either failure,
a failing HTTP page, or a non-JSON later page returns an error `RawResponse` (the whole fetch
fails; never a partial frame). When the failure is the page cap, a repeated token or a non-JSON
later page, the error `RawResponse` body still holds the pages fetched so far (same `pages` shape),
so raw keeps them even though `parse` refuses the response. A single page is stored byte-for-byte; several pages are stored as
`{"pages":[<page 1 bytes>,<page 2 bytes>,...]}` so each page stays verbatim, and `parse` accepts both
shapes.

## IEX covers one exchange only

On the free plan `feed=iex` returns trades, quotes and bars from the IEX exchange alone. IEX prices
can differ from the consolidated tape, and its volume is a small fraction of consolidated volume
(IEX volume is never comparable to SIP or to a full-market figure). The `tier` 1 / tier 2 split
and the `iex_vs_sip` cross-check exist because of this; do not show IEX volume as market volume.

## Deferred (T08)

* A SIP window guard in `fetch` (as well as `plan`) was not added: `fetch` would have to read the
  wall clock, which makes the recorded-fixture fetch tests depend on the date they run. `plan`
  stays the single guard (clamped at `now - 16 min`).
* Per-symbol quarantine (one bad symbol rejecting the whole payload) waits for the live probe,
  which shows whether real payloads ever carry one bad symbol among good ones.

## Errors and empty responses

* Non-2xx (401 bad keys, 403 SIP-too-recent, 422, 429 ...): the HttpClient returns an error
  `RawResponse`; `parse` raises `ParseError`.
* A provider error body (`{"code": ..., "message": ...}`), even inside a 200: `ParseError`.
* Malformed payloads (not JSON, missing `bars`/`trades`/`quotes`, bad timestamp, non-numeric or
  non-finite value, missing field): `ParseError`; one bad row rejects the whole payload.
* Empty `bars` (`{}` or `null`) or empty `trades`/`quotes`: `empty_frame`, and `fetch` marks the
  response `FetchStatus.EMPTY`. On a business day the T20 completeness check is what flags it.
* Symbols in a response that are not configured for that dataset are ignored.

## Missing keys

Decision (same as FRED): **return an error `RawResponse`, do not skip the plan.** If either
`ALPACA_KEY_ID` or `ALPACA_SECRET_KEY` is unset or blank, `fetch` makes no HTTP call and returns
`http_status=None`, `status=error`, `error="<NAME(S)> is not set; no request made"`, and logs
`alpaca.fetch.no_api_key` (variable names only). Values are stripped before use.

## Key handling

Keys never appear in `FetchRequest` (the model rejects secret-looking param names anyway),
`RawResponse.url_redacted`, `RawResponse.error`, the stored raw body or sidecar, or logs. Tests
(respx): `test_fetch_sends_keys_in_headers_only`, `test_keys_never_reach_the_raw_body_or_sidecar`,
`test_http_error_does_not_leak_keys`, `test_transport_error_does_not_leak_keys`.

## Live probe checklist (owner, with real keys)

Run once locally; do not commit the responses (commercial provider data):

1. `GET /v2/stocks/trades/latest?symbols=SPY,QQQ&feed=iex` and `/quotes/latest`: HTTP 200, objects
   keyed by symbol under `trades` / `quotes`, `t` an RFC 3339 timestamp with nanoseconds,
   `p` / `bp` / `ap` numbers. Note what a symbol with no quote looks like (`ap: 0`?) and what
   happens for a symbol IEX never traded.
2. `GET /v2/stocks/bars?symbols=SPY,QQQ&timeframe=1Min&start=...&end=...&feed=iex&adjustment=raw&sort=asc&limit=10000`:
   `bars` is an object of per-symbol arrays with `t,o,h,l,c,v,n,vw`; `t` is the bar start (UTC).
   Confirm what an empty result looks like (`{}` vs `null`) and what `next_page_token` is on the
   last page (`null`).
3. Pagination: repeat with `limit=100` to force several pages; confirm the token is accepted as
   `page_token` and the combined data has no duplicates or gaps.
4. SIP: `feed=sip` with `end` older than 15 minutes returns HTTP 200; with `end` inside the window,
   record the exact status and body (assumed 403 with a `message`). Confirm the margin of 16
   minutes is enough and not needlessly large.
5. Early close (for example 2026-11-27): bars stop at 12:59 ET; the last bar start is 17:59 UTC.
6. Errors: wrong key returns 401 (or 403) with a JSON `message`; the response and
   `url_redacted` must not contain the key.
7. Run `AlpacaSource.parse` over each capture: it validates against `parsed_observations`; tiers
   and units match `config.yaml`; volume rows have unit `shares`.
8. Rate: eod issues about 2 bars requests, intraday 2 latest requests, far below
   `rate_per_min: 180`.

Record the date, HTTP statuses and any surprises in the PR and update this file.

## 23/5 trading (card T71, probe only)

From 6 December 2026 US stocks and ETFs trade 23 hours a day, five days a week. The first
overnight session opened at 21:00 ET on Sunday 6 December, under trade date Monday 7 December.
Five exchanges run an overnight session: Nasdaq, NYSE Arca, Cboe EDGX, MEMX and 24X. The NYSE
itself, NYSE American, NYSE National and NYSE Texas keep their old hours [ARCA]. The SIPs
carry quotes and trades from 21:00 Sunday to 20:00 Friday, with a pause from 20:00 to 21:00
[ARCA; SEC-SIP]. The FINRA trade reporting facilities run the same hours [FINRA].

Ruling P-026 stands: the base of every overnight move is still the official 16:00 close (T61),
and an overnight price is never ranked and never a base. This section records facts only. It
changes no pipeline code.

### Session hours (ET)

| Session | Hours | Runs | Sources |
|---|---|---|---|
| Overnight | 21:00 to 04:00 | Sunday to Thursday nights | [ARCA] [CBOE] [MEMX] [NDAQ] [24X] |
| Pre-market (NYSE Arca "Early") | 04:00 to 09:30 | Monday to Friday | [ARCA] [CBOE] |
| Core (regular) | 09:30 to 16:00 | Monday to Friday | [ARCA] [CBOE] [FINRA] |
| Late (post-market) | 16:00 to 20:00 | Monday to Friday | [ARCA] [CBOE] |
| Pause | 20:00 to 21:00 | Monday to Thursday | [ARCA] [CBOE] [MEMX] [FINRA] |

* The trading week runs from 21:00 Sunday to 20:00 Friday. No session runs on Friday or
  Saturday night [ARCA] [CBOE] [24X] [FINRA].
* The overnight session has no opening auction. The pre-market still opens at 04:00 with
  NYSE Arca's Early Open Auction [ARCA]. Nasdaq cancels orders still open at 04:00 [NDAQ].
* Some news reports say Nasdaq's night session ends at 03:55, followed by a five-minute
  transition. None of the primary sources below says so, so this section does not rely on it.
* NYSE Arca still publishes its Official Closing Price from the 16:00 Core Closing Auction
  [ARCA]. That is the close T61 uses as the base.

### Trade date

A trade date now runs from 20:00 ET on one calendar day to 20:00 ET the next [FINRA] [ARCA].

* A trade between 20:00 and midnight ET carries the **next** calendar day's trade date. On the
  five exchanges, trading resumes at 21:00 [FINRA] [ARCA] [NDAQ] [CBOE] [MEMX]. The probe below
  still found trades stamped in the 20:00 to 21:00 pause, on SIP and BOATS.
* A trade from midnight to 20:00 ET carries **that** calendar day's trade date [FINRA] [ARCA]
  [NDAQ] [MEMX].
* Example: Sunday 6 December, 21:00 to 23:59, is trade date Monday 7 December. Monday 7
  December, 00:00 to 04:00, is also trade date 7 December [ARCA, trade date table].
* CAT moved its Industry Member trade date to the same 20:00-to-20:00 window from 6 December.
  Weekends and holidays are still not trade dates: an event on one gets the next trade date
  [CAT, section 3.1].

So between 20:00 and midnight ET, the ET calendar date of a timestamp is one day earlier than
its trade date. `timeutil.et_date` gives the calendar date, not the trade date.

### Holidays: no overnight session before a full market holiday

* The last session before a full holiday is the Late session of the business day before it. On
  an early-close day the session is shortened. The next overnight session starts at 21:00 on
  the evening of the holiday [ARCA] [MEMX].
* The TRFs stop at 20:00 on the last business day before the holiday. They reopen at 21:00 on
  the evening of the holiday if it falls Monday to Thursday, and at 21:00 on Sunday if it falls on
  a Friday [FINRA].
* A Friday or Monday holiday follows the weekend schedule [ARCA]. A Monday holiday therefore has
  no Sunday night session, and trading resumes at 21:00 on the Monday.
* MEMX: on an early-close day there is no overnight session for that calendar day [MEMX]. That
  means the evening of the early-close day itself (for example Thursday 24 December, before
  Christmas). It does not appear to rule out the session on the evening of a holiday before an
  early close, such as Thanksgiving evening before the shortened Friday. There MEMX's holiday
  rule ("trading will commence at 9:00 PM on the holiday evening") applies.
* Example: Christmas Day falls on Friday 25 December 2026. The last session is NYSE Arca's Late
  session until 17:00 on Thursday 24 December, an early close. Trading resumes with the
  overnight session at 21:00 on Sunday 27 December [ARCA].

In code terms, an evening has an overnight session only if the next calendar day is an XNYS
session (`calendars.is_business_day("XNYS", next_day)`). That evening's trades belong to that
next session's trade date.

### What Alpaca's feeds show overnight (probe, 2026-12-15)

Run by the owner on 2026-12-15 at 17:54 ET with `--night 2026-12-09`: the night from Wednesday 9
December into trade date Thursday 10 December. The symbols were SPY, QQQ and AAPL, on the free
plan's keys. The probe printed statuses, counts, codes and timestamps only, and no prices.
Neither the output nor any response is committed. This summary is from the planner's
condensation of the full output.

| Feed | Historical bars / trades / quotes, 20:00 to 04:00 ET | Latest endpoints at 17:54 ET |
|---|---|---|
| `sip` | 200. Bars, trades and quotes from 21:00 to 03:59 in both overnight buckets for all three symbols. No bars and no quotes in the 20:00 to 21:00 pause; SPY had 2 trades stamped in it. | 403 "subscription does not permit querying recent SIP data" (the free plan's 15-minute rule, as before) |
| `iex` | 200, but nothing overnight: no bars, trades or quotes from 20:00 to 04:00. Bars only in pre-market (first bar about 08:11 ET in this sample), core and a few just after 16:00. | 200; last trade, quote and bar from the afternoon session (exchange `V`) |
| `boats` | 200 on the free plan. Bars, trades and quotes from 20:00 to 03:59, the pause included; exchange `B` only, tape `N`. No bars in pre-market, core or late. | 403 "subscription does not permit querying BOATS data" |
| `overnight` | 400 "invalid feed: overnight" on every historical bars, trades and quotes request | 200: trades, quotes and bars for all three symbols, exchange `B`, last trade 03:55 to 03:59 ET and quotes at 04:00 ET (the end of that morning's overnight session) |

Findings:

* **Free historical SIP carries the overnight session.** The trades come from several venues.
  The exchange codes seen were `D`, `P`, `Q`, `K`, `U`, `G` and `T`, and the conditions
  included `@`, `T`, `I` and `F`. This repo does not map these codes to venue names. SIP data is
  still served only once it is older than 15 minutes (latest SIP returned 403, as in the
  existing SIP 15-minute rule above). Inferred, not tested: the probe read a night six days
  old, so it follows from the 15-minute rule, not from the probe, that a 07:00 ET run could
  read the night's SIP minute bars up to about 06:44 ET without the paid plan.
* **IEX shows nothing overnight.** IEX is not an overnight venue. The `iex_latest` the morning
  job reads at 07:00 ET is unaffected by 23/5. In this sample IEX's first pre-market bar came
  after 08:00 ET, so at 07:00 the latest IEX trade can still be the previous afternoon's.
* **`overnight` is a latest-only feed on the free plan.** Its latest trade, quote and bar
  endpoints answer 200 with BOATS (`B`) data; its historical endpoints refuse the name (400).
  Alpaca's docs say this feed is derived from BOATS, with trades delayed 15 minutes and adjusted
  to fit the bid-ask spread [ALPACA]. That makes it an indicative figure, not a trade print.
* **`boats` is historical-only on the free plan.** Historical BOATS answered 200 for a night
  six days old. Alpaca's docs describe it as 15-minute delayed for the free plan [ALPACA]. BOATS
  latest returned 403. BOATS is one alternative trading system, Blue Ocean ATS [ALPACA,
  real-time stock data], not an exchange session. Unlike the five exchanges, it also trades in the 20:00 to 21:00 pause.
* **How a trade is stamped across midnight.** A trade carries only an RFC 3339 UTC time `t`
  with nanoseconds. Its fields are `c`, `i`, `p`, `s`, `t`, `x` and `z`, with no trade-date
  field. In EST the ET calendar date changes at 05:00Z (04:00Z in EDT). Across midnight the
  stamps simply continue: the last SIP trade before midnight was at 04:59:5xZ (23:59:5x ET on
  the 9th) and the first after was at 05:00:0xZ (00:00:0x ET on the 10th). The trade date has
  to be derived by the rule above.
* **Alpaca's SIP daily bar follows the new trade date.** The 1Day SIP bar dated 10 December is
  stamped 05:00Z, that is 00:00 ET of the 10th. For each symbol its trade count `n` came within
  0.1 to 0.6 % of the sum of minute-bar `n` from 20:00 on the 9th to 20:00 on the 10th. It
  fell well short of 04:00 to 20:00 on the 10th, or the calendar day of the 10th. So the
  prior evening's overnight trades count toward the next trade date's daily bar. The small gap
  fits Alpaca's per-condition bar rules (market data FAQ, "How are bars aggregated?"). The
  pipeline stores no daily bars (P-003), so nothing reads this today.
* **BOATS daily bars are stamped 20:00 ET on the prior evening.** The stamps are 01:00Z, that
  is 20:00 ET on the evening before the bar's date. Where such a bar ends was not tested. The probe's daily-bar check sums SIP-style windows, so
  its BOATS lines are offset by one evening and prove nothing either way.
* The probe exited 1 because of the three `sip` latest requests. They returned 403 because
  recent SIP data is outside the free plan, not because SIP failed overnight. Every historical
  `sip` and `iex` request returned 200.

What this means for the pipeline today: nothing breaks. The eod and backfill SIP and IEX bars
cover only the XNYS core session (`session_bounds_utc`), and the morning job reads IEX latest,
which has no overnight data. Any use of overnight data is left to the planner's follow-up
ruling and the owner's decision H12. The options this probe shows are free historical SIP
(delayed 15 minutes) and the free derived `overnight` latest feed.

### Sources

Each was checked on 2026-12-15.

* [FINRA] FINRA Regulatory Notice 26-25, "Upcoming Extension of Trade Reporting Facility
  Operating Hours for 23/5 Trading" (30 Nov 2026), sections "Updated TRF Definitions" (Trade
  Date) and "Updated Transaction Reporting Timeframes" (reporting chart, Holidays):
  https://www.finra.org/rules-guidance/notices/26-25
* [ARCA] NYSE, "Extended-hours FAQs for members", v5.0, November 2026 (NYSE Arca Rule 7.34-E(T),
  Regulatory Memo RM-26-08). Sections "Trading hours and support", "Will extended-hours trading
  be available on holidays?", "Trade dates, clearing and settlement" and "Sale conditions,
  corporate actions, market data and CAT":
  https://www.nyse.com/publicdocs/nyse/NYSE_Extended_Hours_Trading_FAQ.pdf
* [CBOE] Cboe, "Cboe EDGX Equities Expands Trading Hours" (effective 6 Dec 2026, trade date 7
  Dec 2026; Table 1 sessions; trade date of overnight trades before midnight):
  https://www.cboe.com/notices/content/?id=60738
* [NDAQ] Nasdaq Equity Trader Alert 2026-46 (17 Aug 2026): the 21:00 to 04:00 session from 6 Dec
  2026, the trade-date rule and the cancellation of orders open at 04:00:
  https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2026-46
* [MEMX] MEMX, "US Equities 23x5 FAQ" (current as of 21 Aug 2026): session, Sunday start,
  Monday-to-Thursday pause, trade date table and holidays:
  https://info.memxtrading.com/equities-trading-resources/23-5-faq/
* [24X] 24X National Exchange press release, "24X National Exchange Launches 23/5 Trading,
  Delivering on Its Vision for Around-the-Clock U.S. Equities", issued by 24 Exchange through
  PR Newswire on 6 Dec 2026: 21:00 Sunday to 20:00 Friday, with a daily one-hour pause:
  https://www.prnewswire.com/news-releases/24x-national-exchange-launches-235-trading-delivering-on-its-vision-for-around-the-clock-us-equities-302958666.html
* [SEC-SIP] SEC orders approving the CTA/CQ Plan (Release 34-105779) and UTP Plan (34-105780)
  amendments, which extend the SIPs to 23 hours a day, 5 days a week, with compliance from 6 Dec
  2026 (91 FR 40082 and 91 FR 40058, 1 July 2026). The plans must file an amendment if they
  miss that date. Cited in footnote 16 of
  https://www.govinfo.gov/content/pkg/FR-2026-08-14/html/2026-16572.htm (SEC Release 34-106061).
  The SIP hours themselves are from [ARCA], "Will Overnight Session activity be reported to the
  consolidated tape".
* [CAT] CAT Alert 2026-02 (23 Sep 2026), section 3.1 "Revisions to the Definition of Trade Date":
  https://catnmsplan.com/sites/default/files/2026-09/09.23.26-CAT-Alert-2026-02.pdf
* [ALPACA] Alpaca docs: "24/5 Trading" (the market-data plans and feeds section:
  `overnight` for latest endpoints on the free plan, `boats` for historical) and
  "Historical Stock Data" (the `overnight` feed is derived from BOATS, its trades are delayed
  15 minutes and adjusted to the bid-ask spread):
  https://docs.alpaca.markets/us/docs/245-trading-for-trading-api and
  https://docs.alpaca.markets/us/docs/historical-stock-data-1. "Real-time Stock Data" names
  the `boats` feed as Blue Ocean ATS:
  https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data. The bar aggregation rules per
  trade condition are in the market data FAQ, "How are bars aggregated?":
  https://docs.alpaca.markets/us/docs/market-data-faq
