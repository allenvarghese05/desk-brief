# Desk Brief — System Design Spec

Status: v1, 2026-11-15. Owner: Allen Varghese. Author: planner.
Companion docs: `docs/plan/implementation-plan.md` (phases, task cards), `docs/process/agent-workflow.md` (planner / implementer / reviewer protocol, CI gates).

> Personal project built on public data. Real data only; synthetic data appears only inside tests and is labeled as fault injection or fixtures.

---

## 0. Decisions log (settled)

| # | Decision | Choice | Why |
|---|---|---|---|
| D1 | Persistent storage | Private Cloudflare R2 bucket. Raw files immutable; clean/derived as Parquet; DuckDB is the query engine, not the store | $0, no egress fees, no single-writer lock, reproducible, keeps provider data out of the public repo |
| D2 | Source of truth | `raw/` only. Everything else is rebuildable from raw | Parser bugs and provider revisions become replayable, not fatal |
| D3 | Scheduler | GitHub Actions workflows, triggered by a Cloudflare Worker cron (P-018) that calls `workflow_dispatch` at the scheduled minutes; the workflows' own `schedule:` crons stay as a fallback. Designed as if unreliable: idempotent runs, duplicate-fire skip, catch-up, SLA watchdog, dead-man's-switch | Free, public run history for reviewers; failures become real incidents. GitHub's own cron started every event 5–8.5 h late on 2026-11-18 (P-018) |
| D4 | Dataframe library | pandas (transforms, Excel); DuckDB SQL for queries/joins over Parquet | Brief standard; team-familiar |
| D5 | Excel | `.xlsx` (pandas + XlsxWriter) **and** `.xlsm` macro workbook (XlsxWriter `add_vba_project`). VBA source in repo as `.bas` | User request |
| D6 | Report delivery | Email (HTML body + `.xlsx`/`.xlsm` attachments). Archived to R2 | User request |
| D7 | Dashboard hosting | Hosted privately (Streamlit Community Cloud private app, allowlisted viewers) showing delayed + official tiers. Live tier-1 polling only in `local` mode | User request + free-tier display terms |
| D8 | Universe | User's revised list (§3) — every instrument has a cross-check partner | Pairing is the core of the project |
| D9 | Cross-checks run in batch | IEX vs SIP compared on the *same minute* retrospectively from historical bars; FX vs ECB from historical 1-min series | No always-on poller needed; only the dashboard needs a live process |
| D10 | Layering | raw (bronze) → clean (silver) → derived (gold) → serving (tiny snapshot files for dashboard) | Fast dashboard, few R2 reads |

### Open decisions (defaults chosen; user can override, nothing is blocked)

| # | Question | Default |
|---|---|---|
| O1 | Reviewer GitHub identity | **Settled: single account.** Reviewer agent posts its review as a PR comment and sets a required commit status `review/approved` on the head SHA (workflow doc §6). A new push changes the SHA, so approval is automatically stale |
| O2 | Email sender | Gmail SMTP + app password (free, can send to any recipient). Use Resend instead if you own a domain |
| O3 | `vbaProject.bin` must be produced once in desktop Excel (Mac or Windows) | Human task H6. Until it exists, `.xlsm` export is skipped with a logged warning, `.xlsx` still ships |

---

## 1. Goals, non-goals, constraints

**Goals:** overnight brief at ~07:00 ET on NYSE business days; near-live dashboard; every number carries source, tier, as-of; cross-source checks; measured per-source scorecard; incident log grounded in real runs.

**Non-goals:** trading, signals, predictions, backtests; public display of live provider data; claims of production use.

**Constraints:** $0/month; free API limits (§5.3); Python 3.12, uv, pandas, DuckDB, pytest, ruff, mypy, Streamlit, XlsxWriter; secrets only in env vars / GitHub secrets / Streamlit secrets.

---

## 2. Architecture

### 2.1 Context / deployment

```mermaid
flowchart LR
  subgraph Providers
    TR[Treasury]:::off; FRED[FRED]:::off; ECB[ECB]:::off; STQ[Stooq]:::off; CBOE[Cboe VIX csv]:::off
    ALP[Alpaca IEX + SIP]:::mkt; TD[Twelve Data]:::mkt; YH[Yahoo / yfinance]:::mkt
  end
  subgraph GHA[GitHub Actions - public repo]
    M[morning.yml 10:15/11:15 UTC]; I[intraday.yml every 15m]; E[eod.yml 22:30 UTC]; S[sla.yml 12:20 UTC]; B[backfill.yml manual]; CI[ci.yml on PR]
  end
  subgraph R2[Cloudflare R2 - private bucket]
    RAW[(raw/)]; CLEAN[(clean/)]; DER[(derived/)]; SERV[(serving/)]; REP[(reports/)]; LOGS[(logs/)]
  end
  Providers --> M & I & E
  M & I & E --> RAW --> CLEAN --> DER --> SERV
  M --> REP --> MAIL[Email recipients]
  S -->|missing report| MAIL
  M & E -.ping.-> HC[healthchecks.io dead-man switch]
  SERV --> DASH[Streamlit Cloud private app]
  CLEAN --> DASH
  SERV --> LOCAL[Local dashboard + live polling]
  classDef off fill:#eef,stroke:#88a; classDef mkt fill:#efe,stroke:#8a8;
```

### 2.2 Layers and the one rule per layer

| Layer | Content | Format | Rule |
|---|---|---|---|
| raw | Exact provider response bytes + `.meta.json` sidecar | json/csv/xml as received | Write-once. Key contains timestamp + sha256 prefix; writer refuses to overwrite |
| clean | Normalized observations, fetch log, quarantined rows | Parquet, one file per run per dataset | Derived from raw only. Every row carries `fetch_id`, `as_of`, `ingested_at`, `parser_version` |
| derived | dq_results, crosscheck_results, revisions, alerts, scorecard, runs | Parquet | Derived from clean only |
| serving | Small snapshot files the dashboard reads every refresh | Parquet / JSON, overwritten per run | Derived from derived+clean; disposable |
| reports | brief.html, brief.xlsx, brief.xlsm per date | files | One folder per report date, versioned `v{n}` on reruns |

### 2.3 Point-in-time (bitemporal) model

Every observation has two times:
- `as_of` — when the market/publisher says the value applies (UTC).
- `ingested_at` — when we fetched it (UTC).

All versions are kept. Views:
- `obs_latest` — latest `ingested_at` per natural key.
- `obs_pit(t)` — latest version with `ingested_at <= t` (table macro). Lets us reproduce exactly what the 07:00 report knew.

A differing value for the same natural key is a **revision**: recorded in `revisions`, raises a `revision` DQ result.

### 2.4 Failure isolation principles

1. One source failing never blocks others. Run status becomes `degraded`, not `failed`.
2. A parse/validation failure quarantines that fetch's rows (`clean/quarantine/`) and emits a DQ `fail`; the run continues.
3. The morning report always ships. Missing inputs appear under "Known limits today".
4. Runs are idempotent: rerunning a job for the same target date creates no duplicate logical rows (views dedupe on natural key).
5. Flush semantics (P-008): the runner buffers clean rows in memory and writes each (table, ET date) once, in a `finally` block, so a failing source never loses other sources' rows. If the process dies before the flush, nothing clean is written for that run, but raw/ already holds every fetched response, so `rebuild` (or the next run's catch-up) recovers it. The `runs` row is written last, so a run that died mid-flush counts as missed and is retried by catch-up. A retried run always gets a new `run_id`, so it can never collide with a half-flushed predecessor; duplicate logical rows are removed by the `obs_latest` view.
6. Catch-up: each scheduled job checks the `runs` table for missed target dates (last 5 business days) and backfills them, marked `trigger=catchup`. One run backfills at most 2 dates, oldest first, and starts none once 12 minutes have passed, so the main run still fits the 30-minute job timeout; the rest wait for the next morning or eod run (T25c).

---

## 3. Instrument universe and pairings

Tier legend: **T1** fast/proxy, **T2** exact but delayed, **T3** official daily.

| Group (quantity) | T1 fast proxy | T2 exact delayed | T3 official | Relation used in check |
|---|---|---|---|---|
| sp500 | SPY (Alpaca IEX) | ES=F (Yahoo); SPY (Alpaca SIP, Yahoo) | SPY close (Stooq) | return vs return |
| nasdaq | QQQ (IEX) | QQQ (SIP, Yahoo) | QQQ close (Stooq) | same instrument |
| smallcap | IWM (IEX) | IWM (SIP, Yahoo) | IWM close (Stooq) | same instrument |
| oil_wti | USO (IEX) | CL=F (Yahoo) | DCOILWTICO (FRED) | return vs return; roll days → warn only |
| oil_brent | BNO (IEX) | BZ=F (Yahoo) | DCOILBRENTEU (FRED) | return vs return |
| gold | GLD (IEX) | GC=F (Yahoo) | none (verify; FRED LBMA series discontinued) | return vs return |
| ust_2y | SHY (IEX) | none | DGS2 (FRED), Treasury curve 2Y | inverse-duration |
| ust_10y | IEF (IEX) | ^TNX (Yahoo, ÷10 if needed — verify scale) | DGS10 (FRED), Treasury curve 10Y | inverse-duration; Treasury vs FRED |
| ust_long | TLT (IEX) | none | DGS20, DGS30 (FRED), Treasury curve 20Y/30Y | inverse-duration |
| ust_3m | — | ^IRX (Yahoo) | DTB3? / Treasury curve 3M (verify) | level vs level |
| eurusd, gbpusd, usdjpy | Twelve Data | Yahoo (EURUSD=X etc.) | ECB reference (cross via EUR for GBP, JPY) | level at 14:15 CET |
| vix | — | ^VIX (Yahoo) | Cboe VIX_History.csv (verify access) | level vs level |
| intl indices | — | ^N225, ^FTSE, ^GDAXI (Yahoo) | next-day Yahoo close (self-consistency) | close stability |
| stocks (portfolio only) | AAPL, MSFT, NVDA (IEX) | SIP, Yahoo | Stooq close | same instrument |
| macro | — | — | CPIAUCSL, UNRATE (monthly), DFF (daily) (FRED) | revision + freshness only |

ECB cross rates: ECB publishes EUR base. GBPUSD = EURUSD_ecb / EURGBP_ecb; USDJPY = EURJPY_ecb / EURUSD_ecb. Derived values are tagged `derived=true`.

Durations for inverse-duration checks live in config (approximate effective durations; verify against issuer fact sheets at build time): SHY ~1.9, IEF ~7.0, TLT ~16.5. Expected ETF return ≈ −D × Δyield (in decimal).

---

## 4. Configuration (`config.yaml`) — contract

Validated by pydantic models in `deskbrief/config.py`. Shape:

```yaml
version: 1
timezone_report: America/New_York
storage:
  backend: r2            # r2 | local
  bucket: deskbrief-data
  local_root: ./.data    # used when backend=local (tests, dev)
sources:
  alpaca:     {rate_per_min: 180, timeout_s: 10, retries: 3}
  twelvedata: {rate_per_min: 7, daily_budget: 750, timeout_s: 10, retries: 2}
  fred:       {rate_per_min: 100, timeout_s: 15, retries: 3}
  treasury:   {rate_per_min: 30, timeout_s: 20, retries: 3}
  ecb:        {rate_per_min: 30, timeout_s: 15, retries: 3}
  stooq:      {rate_per_min: 20, timeout_s: 15, retries: 2}
  yahoo:      {rate_per_min: 30, timeout_s: 15, retries: 2}
  cboe:       {rate_per_min: 10, timeout_s: 15, retries: 2}
  fiscaldata: {rate_per_min: 30, timeout_s: 20, retries: 3}              # P-024: Treasury upcoming auctions
  edgar:      {rate_per_min: 300, timeout_s: 20, retries: 2,             # P-024: SEC allows 10/s (600/min max)
               user_agent_env: DESKBRIEF_SEC_USER_AGENT}                 # contact UA from a secret, never committed
instruments:
  - id: SPY
    name: SPDR S&P 500 ETF
    asset_class: equity      # equity|rates|fx|commodity|index|vol|macro
    kind: etf                # etf|stock|future|index|yield|fx|macro
    unit: USD                # USD | pct | fx_rate | index_pts  (observations may also use shares for volume)
    feeds:
      - {source: alpaca, dataset: iex_latest, symbol: SPY, tier: 1}
      - {source: alpaca, dataset: sip_bars_1m, symbol: SPY, tier: 2}
      - {source: yahoo, dataset: quote, symbol: SPY, tier: 2}
      - {source: stooq, dataset: daily, symbol: spy.us, tier: 3}
  - id: UST_10Y
    asset_class: rates
    kind: yield
    unit: pct
    feeds:
      - {source: yahoo, dataset: quote, symbol: ^TNX, tier: 2, scale: 0.1}  # verify scale
      - {source: fred, dataset: series, symbol: DGS10, tier: 3}
      - {source: treasury, dataset: par_curve, symbol: "10 Yr", tier: 3}
  # ... full list per §3
groups:
  - id: ust_10y
    label: US 10-year
    proxy: IEF
    exact: UST_10Y
    official: UST_10Y
    relation: inverse_duration   # same | return | inverse_duration | level
    duration: 7.0
    tolerance: {warn_bps: 15, fail_bps: 40}
datasets:                       # expected publish times drive freshness
  - {source: treasury, dataset: par_curve, expected_by_et: "18:00", lag_bdays: 0, calendar: SIFMA_US}
  - {source: fred, dataset: series, expected_by_et: "16:30", lag_bdays: 1, calendar: SIFMA_US}
  - {source: ecb, dataset: eurofxref, expected_by_et: "11:00", lag_bdays: 0, calendar: TARGET}
  - {source: stooq, dataset: daily, expected_by_et: "20:00", lag_bdays: 0, calendar: XNYS}
checks:
  anomaly: {window_days: 30, z_warn: 3.0, z_fail: 5.0}
  validity:                     # sane ranges by unit/kind
    yield_pct: [-2, 25]
    fx: [0.0001, 100000]
    price_usd: [0.01, 1000000]
crosschecks:
  iex_vs_sip:   {symbols: [SPY, QQQ, IWM, GLD, TLT], warn_bps: 5, fail_bps: 20, max_fail_minutes_pct: 5}
  fx_vs_ecb:    {pairs: [EURUSD, GBPUSD, USDJPY], fix_time_cet: "14:15", warn_bps: 5, fail_bps: 15}
  official_pair: {pairs: [[DGS10, "10 Yr"], [DGS2, "2 Yr"], [DGS30, "30 Yr"]], warn_bps: 0.5, fail_bps: 2}
  yahoo_vs_primary: {warn_bps: 10, fail_bps: 50}
  close_vs_official: {warn_bps: 5, fail_bps: 25}
report:
  recipients_env: REPORT_RECIPIENTS   # comma-separated, from secret
  headline_instruments: [ES_F, UST_10Y, EURUSD, WTI, VIX]   # S&P futures trade overnight; SPY does not
dashboard:
  mode_env: DESKBRIEF_DISPLAY_MODE    # hosted | local
  refresh_seconds: 60
  hosted_hidden_tiers: [1]
brief:                          # P-024 (contract T64); the read, Check before using, the note
  regime_rules:                 # a label whose min_met rules are met while no other label has one met;
    - label: Risk-off           # rankable moves only (T61). BriefSettings.read_label decides.
      min_met: 2
      rules:                    # market, direction, and min_sigma OR (min_change + change_unit pct|bp|pts|pp)
        - {market: ES_F, direction: down, min_sigma: 1.0, label: Equity futures down}
        # ... VIX up, HY_OAS up, UST_2Y down; Risk-on mirrors them
  quiet_label: Quiet            # nothing ranked
  mixed_label: Mixed            # rules met for more than one label
  unclear_label: No clear read  # moves ranked, but no label's rules met far enough
  related_pairs:                # flagged when both rankable changes, over matching windows, differ by more than limit
    - {pair: [BRENT, WTI], limit: 1.0, unit: pct}
    - {pair: [GOLD_F, GLD], limit: 1.0, unit: pct}
  note:                         # T66; inert without the key
    model: claude-sonnet-5-5
    api_key_env: ANTHROPIC_API_KEY
    max_sentences: 5
    timeout_s: 30
    effort: low                 # adaptive thinking kept short
    max_output_tokens: 8000     # covers thinking + the note, so thinking cannot starve the text
    monthly_cap_usd: 5.0
    price_input_usd_per_mtok: 2.0
    price_output_usd_per_mtok: 10.0
    forbidden_words: [buy, sell, target, will rise, ...]
events:                         # Today's calendar (T65)
  horizon_days: 7
  fred_releases: []             # each {release_id, title, time_et: "HH:MM"}; FRED gives dates only
filings:                        # SEC EDGAR (T65), instruments of kind stock only
  companies: []                 # each {instrument, cik: 10 digits, cusip (optional, for 13F)}; share classes may share a cik
  insider_days: 90              # Form 4 look-back
  holders: []                   # 13F filers compared quarter on quarter: {cik, name}
```

All thresholds above are starting values; tuning them is expected and each tuning is an INCIDENTS.md entry ("false alarm tuned").

---

## 5. Sources and ingestion

### 5.1 Provider interface — contract (frozen after T01)

```python
# deskbrief/sources/base.py
@dataclass(frozen=True)
class FetchRequest:
    source: str
    dataset: str
    params: Mapping[str, str]  # never contains secrets
    symbols: tuple[str, ...]
    target_date: date | None
    window: tuple[datetime, datetime] | None  # UTC


@dataclass(frozen=True)
class RawResponse:
    request: FetchRequest
    fetch_id: str  # ulid
    requested_at: datetime
    responded_at: datetime  # UTC
    http_status: int | None
    content_type: str
    body: bytes
    error: str | None  # set on transport/HTTP failure; body may be empty


class Source(Protocol):
    name: str
    parser_version: str  # bump on any parse change

    def plan(self, job: JobKind, ctx: RunContext) -> list[FetchRequest]: ...
    def fetch(self, req: FetchRequest, http: HttpClient) -> RawResponse: ...  # IO only
    def parse(self, raw: RawResponse) -> pd.DataFrame: ...  # pure; returns OBS_COLUMNS
```

- `fetch` does IO only; `parse` is a pure function of bytes → DataFrame. Parsers are unit-tested from fixture files and can replay any raw file.
- `HttpClient` (shared, `sources/http.py`): httpx, per-source token-bucket rate limiter, retry with exponential backoff + jitter on timeout/5xx/429 (honors `Retry-After`), no retry on 401/403/404, secret redaction of URLs/headers before logging, User-Agent from config (EDGAR later).
- Twelve Data daily budget tracked in `logs/budget/twelvedata/date=…json`; when ≥ budget, requests are skipped with status `budget_exhausted`.
- yfinance is wrapped behind the same interface; its "raw" is the JSON/CSV we serialize from its returned DataFrame plus library version (documented limitation: not byte-exact provider response).

### 5.2 Source catalogue (verify each on day 1 — task T10–T17 acceptance includes a recorded live probe)

| Source | Datasets | Endpoint (verify) | Auth | Notes |
|---|---|---|---|---|
| Treasury | par_curve | home.treasury.gov daily par yield curve CSV/XML for month | none | Published after close; holidays per SIFMA |
| FRED | series, series_weekly | api.stlouisfed.org/fred/series/observations | `FRED_API_KEY` | Values "." mean missing. P-021a adds the 10Y TIPS real yield (`DFII10`), 10Y breakeven (`T10YIE`), broad dollar (`DTWEXBGS`, field `level`), HY OAS (`BAMLH0A0HYM2`) and the weekly NFCI (`series_weekly`, field `level`, unit `index`, may be negative) |
| ECB | eurofxref | data-api.ecb.europa.eu SDMX (EXR.D.USD+GBP+JPY.EUR.SP00.A), CSV | none | ~16:00 CET; TARGET holidays |
| Stooq | daily | stooq.com CSV download | none | **Disabled** (`enabled: false`, owner decision): it serves a JS verification page to automated requests, and bot checks are never bypassed. ETF and single-stock daily bars come from Yahoo `history` instead (P-019) |
| Cboe | vix_history | cdn.cboe.com `{symbol}_History.csv` | none | VIX, plus VIX9D, VIX3M, VIX6M, VXN, GVZ and SKEW (P-021b): field `close`, unit `index_pts`, `asset_class` vol |
| Alpaca | iex_latest, sip_bars_1m, iex_bars_1m (daily_bars dropped, P-003) | data.alpaca.markets v2 stocks | key id + secret headers | Free: IEX real-time; SIP only ≥15 min old |
| Twelve Data | fx_quote (batch), fx_series_1m | api.twelvedata.com | `apikey` param (redact!) | 8/min, 800/day; batch counts per symbol |
| Yahoo | quote, history | yfinance | none | Unofficial; expect rate limits from GHA IPs. `quote` is a second opinion. `history` (daily OHLCV, tier 2, `is_fallback = false`) is the primary daily close for every ETF and single stock (P-019; P-003 stands, no Alpaca daily bars) |
| CFTC | cot | publicreporting.cftc.gov Socrata API, legacy futures-only report | none | Weekly Commitments of Traders (P-021c) for gold, E-mini S&P 500 and the 10Y note: `net_position` (non-commercial long − short, `is_derived`) and `open_interest`, unit `contracts`, interval `1w`, `as_of` = the position Tuesday; released Friday 15:30 ET |

Range support (P-020): FRED, Treasury, ECB, Yahoo `history`, Cboe and CFTC implement `plan_range(start, end, ctx)`, used only by the `history` job (§5.4). Alpaca and Twelve Data have none, and Yahoo `quote` is not range-planned; the history job lists and skips them.

### 5.3 Request budget per day (weekday)

| Job | Alpaca | Twelve Data | Yahoo | Official |
|---|---|---|---|---|
| morning | ~5 | 3 | ~4 batch | ~12 |
| intraday ×~30 | ~2 each = 60 | 3 each = 90 | 1–2 each, +1 batch at the ECB fix (P-012) | 0 |
| eod | ~25 (bars for 10 syms × 2 feeds) | 3–6 (1-min series for fix window) | ~4 | ~6 |
| dashboard local (8h @ 60s) | ~480 | **0 by default** (reads serving); live FX only if budget left | 0 | 0 |
| **Total** | ≪ 200/min | **~100–200 / 750 budget** | low | low |

### 5.4 Jobs

| Job | Trigger (UTC) | Target | Steps |
|---|---|---|---|
| `morning` | two fire times, `15 10 * * 1-5` and `15 11 * * 1-5` (P-013); code proceeds only for the trigger landing 06:00–07:00 ET (handles DST), other one exits as `skipped` | previous NYSE business day close → now | catch-up → fetch official (T3 for D-1) + overnight (Yahoo intl indices, futures, FX, VIX) + Alpaca pre-market latest → clean → checks → alerts → scorecard → build serving → report (html/xlsx/xlsm) → email → write `runs` → ping healthcheck |
| `intraday` | cron `*/15 13-21 * * 1-5`; code exits early outside NYSE session. Plus cron `15 12 * * 1-5` (P-012). At the 14:15 Europe/Berlin ECB fix (12:15 UTC summer, 13:15 UTC winter) the run fetches Yahoo quotes even before the NYSE open; the 12:15 trigger is `skipped` in winter | now | fetch Alpaca IEX latest, Twelve Data FX batch, Yahoo quotes (ES=F, CL=F, BZ=F, GC=F, ^TNX, ^VIX) → clean → freshness/validity/anomaly → scorecard → serving. At the ECB fix outside the session: Yahoo quotes only (`--sources yahoo`) |
| `eod` | cron `30 22 * * 1-5` | today | Alpaca 1-min bars IEX+SIP for xcheck symbols, daily bars; Twelve Data 1-min around ECB fix; Treasury curve; ECB; Yahoo `history` (ETF and stock daily bars, P-019); Cboe; CFTC (weekly, P-021) → clean → all checks + cross-checks → scorecard → compaction (last 7 ET days) → serving → ping |
| `sla` | cron `20 12 * * 1-5` | today | if no report for today's date: email "report missed SLA", fail job (red X = visible incident) |
| `backfill` | `workflow_dispatch(start, end, sources)` | range | official + daily sources for range, one run per XNYS business day; `trigger=manual` |
| `history` | `workflow_dispatch(start, end, sources, dry_run)`, owner only (P-020) | range, default the two years up to yesterday (ET) | one run: each source's `plan_range` (never `plan`) → raw → clean → skip natural keys already stored and rows outside the range → one `observations` file per touched ET date (P-008) → `source_log`, `quarantine`, `runs` (job `history`). No checks, scorecard, serving, report or notify. Rows keep their real `ingested_at`, so `obs_pit(t)` before the load does not see them. Own concurrency group `deskbrief-history`. `--dry-run` prints sources, requests, spans and estimated rows and partitions; runbook §"History load" |
| `rebuild` | `workflow_dispatch(from_date)` | range | re-parse raw → new `clean/v{N+1}/` → recompute derived → atomically flip `clean/_CURRENT` |

Every job ends with the same serving step (P-017). It rescores `scorecard_daily` for the job's target date, overwriting that date's file. In `eod` only, it then compacts `observations` and `quarantine` for today's ET date and the six before it, skipping partitions with fewer than two files. Last, it writes the serving files, anchored on the current ET date rather than the target date, so a backfill of an old date never replaces the latest view. Every intraday poll counts in the scorecard; for other jobs, the latest run of each job per source counts.

Triggers (P-018): one Cloudflare Worker (`infra/cron-worker/`) with a single every-minute Cron Trigger holds the UTC schedule table, mirrored from the four workflows' `schedule:` crons (a test fails if they differ). At each matching minute it calls `workflow_dispatch` for `morning`, `intraday`, `eod` or `sla` with two inputs: `fire`, the exact cron string, and `slot`, the scheduled minute in UTC computed from the table. A dispatch carrying both is a scheduled run: `trigger=schedule`, `scheduled_for = slot`, same gates. The GitHub `schedule:` crons stay as a fallback. A pipeline run whose job and `scheduled_for` match an `ok` or `degraded` `runs` row skips with reason `duplicate fire`, so a late GitHub fallback for a once-a-day fire is skipped, and a late `*/15` fallback resolves to a later slot and runs as one more poll. `sla` writes no `runs` row; a duplicate sla run just checks again. A human dispatch without `fire` and `slot` stays `trigger=manual` and ungated. The Worker's token is a fine-grained PAT (this repository, Actions: write), set as a Worker secret, never committed or logged.

Known limit (P-012): the ECB-fix FX leg needs a Yahoo quote within about a minute of the fix. With the Worker the run is dispatched at the slot; if both the Worker and GitHub's fallback start after the fix window, the leg still skips, with its specific reason.

DST: cron is UTC. Each job computes ET local time and NYSE calendar in code and decides; report date is always an ET date. The pipeline workflows use `concurrency: {group: deskbrief-pipeline, cancel-in-progress: false}` so runs never overlap. `history` has its own group (`deskbrief-history`), so it never queues behind or cancels a scheduled run.

### 5.5 Pipeline runner — sequence (morning)

```mermaid
sequenceDiagram
  participant GHA as GitHub Actions
  participant CLI as deskbrief CLI
  participant R as Runner
  participant S as Source (xN)
  participant ST as Store (R2)
  participant Q as Checks
  participant RP as Report
  GHA->>CLI: deskbrief run morning
  CLI->>R: RunContext(run_id, job, target_date, git_sha, config_hash)
  R->>ST: read runs → missed dates? (catch-up list)
  loop each source, each FetchRequest
    R->>S: fetch(req)
    S-->>R: RawResponse
    R->>ST: put raw (write-once) + meta sidecar
    R->>ST: append source_log row
    R->>S: parse(raw)
    alt schema valid
      R->>R: buffer rows in memory (per table, per ET date)
    else invalid
      R->>R: buffer quarantine row + dq fail
    end
  end
  Note over R,ST: P-008: flush once per (table, ET date) in a finally block, also when the run is degraded
  R->>ST: append clean/observations, quarantine, source_log (one file per table/date)
  R->>Q: run checks(target_date)
  Q->>ST: dq_results, crosscheck_results, revisions, alerts
  R->>ST: write serving snapshot
  R->>RP: build BriefModel(date) → html, xlsx, xlsm
  RP->>ST: reports/date=…/v{n}/
  RP-->>GHA: email sent, step summary
  R->>ST: runs row (status ok|degraded|failed)
  R-->>GHA: ping healthchecks; exit 0 (ok/degraded) or 1 (failed)
```

---

## 6. Storage layout (R2) — contract

```
deskbrief-data/
  raw/source={src}/dataset={ds}/date={YYYY-MM-DD}/{ingested_at:%Y%m%dT%H%M%S%fZ}_{sha256[:12]}.{ext}
  raw/.../{raw key}.meta.json         # raw key + ".meta.json"; fetch_id, run_id, request (redacted), status, latency, sha256, bytes
  clean/_CURRENT                       # text: "v1"
  clean/v1/observations/date={as_of_date}/run={run_id}.parquet
  clean/v1/quarantine/date={…}/run={run_id}.parquet
  logs/source_log/date={…}/run={run_id}.parquet
  logs/budget/{source}/date={…}.json
  derived/dq_results/date={target_date}/run={run_id}.parquet
  derived/crosscheck_results/date={…}/run={run_id}.parquet
  derived/revisions/date={detected_date}/run={run_id}.parquet
  derived/alerts/date={…}/run={run_id}.parquet
  derived/runs/date={…}/run={run_id}.parquet
  derived/scorecard_daily/date={…}.parquet          # overwritten per day
  derived/events/date={ingested ET date}/run={run_id}.parquet    # P-024: Today's calendar
  derived/filings/date={ingested ET date}/run={run_id}.parquet   # P-024: SEC EDGAR facts
  derived/futures_contracts/date={ingested ET date}/run={run_id}.parquet  # P-027: contract per fetch
  serving/latest_snapshot.parquet  serving/health.json  serving/scorecard_30d.parquet
  serving/crosschecks_7d.parquet   serving/series_30d.parquet  serving/runs_14d.parquet
  reports/date={YYYY-MM-DD}/v{n}/brief.html|brief.xlsx|brief.xlsm|model.json
```

- **Partition dates and `as_of`:** defined once in `src/deskbrief/store/backend.py` (module docstring). Raw uses the UTC date of `ingested_at`; observations use the ET date of `as_of`; run-scoped tables use `target_date`. `as_of` for `1d` = 00:00 ET on the reference date, for `1w` = 00:00 ET on the date the weekly value describes (e.g. the COT report's Tuesday, not its release day; P-021), for `1mo` = 00:00 ET on the 1st, for `1m` = bar start, for `tick` = the trade/quote instant.
- **Small-files control:** `eod` compacts `clean/.../run=*.parquet` for today's ET date and the six before it (P-017; partitions with fewer than two files are skipped) into `run=compacted-{date}.parquet` (dedup on natural key keeping all distinct versions) and deletes the inputs only after a verified row-count match. Raw is never compacted.
- **Local backend** mirrors the same layout under `.data/` for tests and dev.
- **Access:** DuckDB `httpfs` with `CREATE SECRET (TYPE r2, ...)`. Three R2 API tokens: `ci-writer` (GHA, read/write this bucket), `dashboard-reader` (read-only), `admin` (Allen only, never in CI).

---

## 7. Data model

### 7.1 ER diagram

```mermaid
erDiagram
  INSTRUMENT ||--o{ FEED : "has"
  INSTRUMENT ||--o{ OBSERVATION : "observed as"
  GROUP }o--|| INSTRUMENT : "proxy/exact/official"
  RUN ||--o{ SOURCE_LOG : "performs"
  SOURCE_LOG ||--o{ OBSERVATION : "produces"
  SOURCE_LOG ||--|| RAW_FILE : "stores"
  RUN ||--o{ DQ_RESULT : "evaluates"
  RUN ||--o{ CROSSCHECK_RESULT : "evaluates"
  OBSERVATION ||--o{ REVISION : "revised by"
  RUN ||--o{ ALERT : "raises"
  RUN ||--o| REPORT : "publishes"
  SOURCE ||--o{ SCORECARD_DAILY : "scored"
```

`INSTRUMENT`, `FEED`, `GROUP`, `SOURCE` come from `config.yaml` and are materialized as DuckDB views (`dim_instrument`, `dim_feed`, `dim_group`) at connection time.

### 7.2 Tables (Parquet schemas; enforced by pandera in `deskbrief/schemas.py`)

**observations** (clean) — natural key `(instrument_id, source, dataset, field, interval, as_of)`

| column | type | notes |
|---|---|---|
| instrument_id | VARCHAR | config id |
| source / dataset | VARCHAR | |
| symbol | VARCHAR | provider symbol |
| tier | TINYINT | 1,2,3 |
| field | VARCHAR | open, high, low, close, last, bid, ask, mid, volume, yield, rate, level (an index value that is neither a price nor a rate), net_position, open_interest (P-021) |
| interval | VARCHAR | tick, 1m, 1d, 1w, 1mo |
| as_of | TIMESTAMP (UTC) | |
| value | DOUBLE | in `unit` |
| unit | VARCHAR | USD, pct, fx_rate, index_pts, shares, index (may be negative, e.g. NFCI), contracts (CFTC) |
| is_derived | BOOLEAN | e.g. ECB cross rates |
| is_fallback | BOOLEAN | e.g. Yahoo `daily_fallback` standing in for an official close; Yahoo `history` for ETFs and stocks is primary, `false` (P-019) |
| fetch_id / run_id | VARCHAR | lineage |
| ingested_at | TIMESTAMP (UTC) | |
| parser_version | VARCHAR | |

**source_log** — one row per fetch attempt

`fetch_id, run_id, source, dataset, symbols, request_redacted, requested_at, responded_at, latency_ms, http_status, status (ok|empty|error|rate_limited|budget_exhausted|skipped_calendar), error, bytes, sha256, raw_key, rows_parsed, rows_quarantined, data_min_as_of, data_max_as_of, attempt`

**dq_results**

`result_id, run_id, check_name, check_type (freshness|completeness|calendar|validity|anomaly|uniqueness|consistency|revision|reconciliation), source, instrument_id, target_date, evaluated_at, status (pass|warn|fail|skip), observed, threshold, details_json`

**crosscheck_results**

`result_id, run_id, check_name, group_id, target_date, at_time, left_instrument, left_source, left_value, right_instrument, right_source, right_value, relation, expected_value, diff_bps, warn_bps, fail_bps, status, details_json` (each row also emits a `consistency` row in dq_results)

**revisions** — `instrument_id, source, dataset, field, interval, as_of, old_value, new_value, old_fetch_id, new_fetch_id, detected_at, run_id`

**alerts** — `alert_id, run_id, kind (zscore_move|volume_spike|crosscheck_fail|source_down|sla_miss|stale), severity (info|warn|crit), instrument_id, source, as_of, observed, threshold, message`

**runs** — `run_id, job (morning|intraday|eod|backfill|rebuild|history), trigger (schedule|manual|catchup), target_date, scheduled_for, started_at, finished_at, status (ok|degraded|failed), git_sha, config_hash, n_fetch, n_fetch_failed, n_obs, n_dq_fail, n_dq_warn, report_key, schedule_delay_s`

**scorecard_daily** — `source, date, fetches, ok_rate, median_latency_ms, p95_latency_ms, median_data_age_s, error_rate, disagreement_rate, n_crosschecks`

**events** (derived, P-024) — key `(source, dataset, event_id)` unique within a run (`event_id` includes the event date); not an observation table (no `obs_latest`, checks or σ). Re-fetched each run: the newest run that wrote a `(source, dataset)` replaces it whole (`schemas.current_rows`, the one reader rule). A newer run that wrote nothing empties it only when every fetch of that scope was logged `empty` with zero rows quarantined; a failed fetch, a quarantined parse (logged `ok`) or `ok` with no rows leaves the previous rows. "Newest" = latest `ingested_at` in the scope; scheduled runs are serialised (one concurrency group), and ties go to the larger `run_id` (a ULID). Writer rules: a run writes a scope only when every fetch of it succeeded, and `events.source`/`dataset` are exactly the fetch's `source_log` source/dataset. `scheduled_at`, when known, falls on `event_date` in ET.

`event_id, source (fiscaldata|fred), dataset, kind (release|auction), title, event_date (ET date), scheduled_at (UTC, null when only the date is known), period (reference period as the source names it), url, details_json, fetch_id, run_id, ingested_at`

**filings** (derived, P-024) — key `(instrument_id, accession, seq)` unique within a run; seq 0 is exactly the filing row, 1.. the facts parsed from it; not an observation table. The newest run that wrote an `(instrument_id, accession)` replaces all of its rows (`schemas.current_rows`), so a re-parse with fewer facts leaves none behind. Insider-trade rows (Form 4 only) carry party, trade date, code, side and shares; holder-change rows (13F only) carry party, party CIK, shares and shares change; 13F rows carry `period`; `plan_10b5_1` only on insider trades. An `/A` filing names the accession it amends in `amends_accession` (when the filing says which); readers drop the amended filing. Old accessions are never replaced by newer ones, so readers filter by date: Form 4 by `filed_date` within `filings.insider_days`, 13F by the latest `period`, the latest 10-Q/10-K by `filed_date`.

`instrument_id, cik (10 digits), accession (0000000000-00-000000), seq, row_kind (filing|insider_trade|holder_change), form (10-K, 10-K/A, 10-Q, 10-Q/A, 4, 4/A, 13F-HR, 13F-HR/A), filed_date, period (period of report; 13F as-of quarter end), url (EDGAR), party (Form 4 owner or 13F filer), party_cik, party_role, trade_date, trade_code (Form 4 code), side (buy|sell|other), shares (shares; ≥ 0), shares_change (13F, vs previous quarter; may be negative), price (USD per share; ≥ 0), value_usd (USD; ≥ 0), plan_10b5_1 (true only when the Form 4 row says so), details_json, amends_accession (an /A filing: the accession it amends), source (edgar), dataset, fetch_id, run_id, ingested_at`

**futures_contracts** (derived, P-027) — key `(instrument_id, fetch_id)`: one row per continuous future per fetch, recording which dated contract the source says the continuous symbol stood for. Not an observation table: it does not feed `obs_latest`, checks, σ or the Excel workbook. **Append-only history**, not a replace scope (no `REPLACE_SCOPE` entry, no `current_rows` rule): every run's rows are kept, because a past code cannot be fetched again and readers judge the contract in force point-in-time from `ingested_at` (T74). It is a separate table, not an `observations` column, because the code is a fact about the fetch, not about a bar: Yahoo `history` stores the last ten days again on every run, so a column would stamp today's code on bars of the previous contract. It lives under `derived/`, not `clean/`, because a rebuild writes a new `clean/` version of observations only and would lose the code history.

`instrument_id, source, dataset (the fetch's dataset), symbol (the continuous symbol), contract (the dated contract code the source gives; null when it gives none, never an empty string), fetch_id, run_id, ingested_at (UTC, the fetch's responded_at)`

**reports** (in runs + `model.json`) — `report_date, version, run_id, html_key, xlsx_key, xlsm_key, email_status, recipients_count, sent_at`

**holdings / positions** (P4) — `holdings.csv: account, instrument_id, quantity, cost_basis, currency` (HYPOTHETICAL); `broker_statement.csv` same shape; `positions_valued: date, instrument_id, quantity, price, price_source, price_tier, market_value, day_pnl`.

### 7.3 DuckDB views (created by `store/duck.py` on connect)

`obs_all`, `obs_latest`, `obs_pit(t)` (macro), `daily_close` (one end-of-day value per instrument/ET date, fields `close`, `yield` or `rate`, preferring tier 3 → 2 → 1, with `chosen_source` and `field`; latest-version, not point-in-time; consumers label by field/unit per P-009), `overnight_change(date)` (macro), `source_log`, `dq`, `xchecks`, `runs`, `scorecard`, `futures_contracts` (every recorded row, P-027; readers filter by `ingested_at` for a point-in-time read; never part of `obs_*`), `dim_instrument`, `dim_feed`, `dim_group`.

### 7.4 Core classes (UML)

```mermaid
classDiagram
  class Config { +instruments +groups +sources +datasets +checks +crosschecks +load(path) Config }
  class RunContext { +run_id +job +trigger +target_date +now_utc +git_sha +config_hash +store +config }
  class Source { <<protocol>> +name +parser_version +plan(job, ctx) list~FetchRequest~ +fetch(req, http) RawResponse +parse(raw) DataFrame }
  class HttpClient { +get(url, params, headers) +rate_limiter +retry_policy +redact() }
  class StorageBackend { <<protocol>> +put_bytes(key, data, overwrite=False) +get_bytes(key) +list(prefix) +exists(key) +delete(key) }
  class LocalBackend
  class R2Backend
  class Store { +write_raw(raw) key +append(dataset, df, ctx) +read(dataset, filters) +duck() Connection }
  class Runner { +run(job) RunResult -fetch_all() -clean() -check() -publish() }
  class Check { <<protocol>> +name +check_type +evaluate(ctx, duck) list~DQResult~ }
  class CrossCheck { <<protocol>> +name +evaluate(ctx, duck) list~XResult~ }
  class BriefModel { +date +headline +sections +health +limits +from_store(duck, date) }
  class HtmlRenderer; class ExcelWriter; class VbaWorkbookWriter
  class Notifier { <<protocol>> +send(subject, html, attachments) }
  StorageBackend <|.. LocalBackend
  StorageBackend <|.. R2Backend
  Store o-- StorageBackend
  Runner o-- Source
  Runner o-- Store
  Runner o-- Check
  Runner o-- CrossCheck
  Source ..> HttpClient
  BriefModel ..> Store
  HtmlRenderer ..> BriefModel
  ExcelWriter ..> BriefModel
  VbaWorkbookWriter --|> ExcelWriter
```

---

## 8. Quality checks and cross-checks

### 8.1 Single-source checks (8 types for DoD; reconciliation is the 9th, P4)

| Type | Rule | Status logic |
|---|---|---|
| freshness | data age vs `expected_by_et` + `lag_bdays` per dataset; intraday: age of latest tick vs session. Before `expected_by_et` the check returns `skip` ("not yet due") — e.g. eod at 17:30 ET runs before Treasury/Stooq publish; next morning's run evaluates them | warn > grace, fail > 2×grace; on a SIFMA recommended early close a late `SIFMA_US` value is at most warn (P-011) |
| completeness | every expected (instrument, feed) for target date has ≥1 obs; minute bars ≥ 95% of session minutes (an early-close day counts only minutes up to the early close, P-011) | warn <100%, fail <95% / missing; on a SIFMA recommended early close a missing `SIFMA_US` value is at most warn (P-011) |
| calendar | expected dates come from calendars (XNYS, SIFMA_US, TARGET); holidays/weekends produce `skip`, not fail | — |
| validity | value within range for unit/kind; no NaN/inf; high ≥ low; volume ≥ 0 | fail |
| uniqueness | no duplicate natural key within a single fetch | fail |
| anomaly | |return| or |Δbps| z-score vs 30-day window | warn ≥3, fail ≥5 (fail = "verify", not "wrong") |
| consistency | cross-checks §8.2 | per check |
| revision | same key, new value | warn (macro revisions are normal; recorded) |
| reconciliation (P4) | holdings vs broker statement: quantity and market value | fail on mismatch |

### 8.2 Cross-checks

| Check | Computation |
|---|---|
| iex_vs_sip | For each config symbol and each session minute, compare IEX 1m close vs SIP 1m close (both fetched in `eod`). Report median abs gap (bps), p95, % minutes over warn. Status from `max_fail_minutes_pct`. |
| proxy_vs_exact (return) | Daily return of proxy vs exact (USO vs CL=F, BNO vs BZ=F, GLD vs GC=F, SPY vs ES=F); the proxy ETF's return comes from Yahoo `history` (P-019). It compares two instruments, not two sources, so `details` say "same provider" when both legs are Yahoo. Fail if direction disagrees and both moves > 25 bps; warn/fail on |diff| thresholds. Futures roll windows → cap at warn. |
| proxy_vs_exact (inverse_duration) | Expected ETF return = −D × Δy. Compare to actual ETF return (SHY↔DGS2, IEF↔DGS10/^TNX, TLT↔DGS20). |
| fx_vs_ecb | Twelve Data 1m mid at 14:15 CET vs ECB reference (cross rates derived). Also Yahoo vs ECB. |
| official_pair | Treasury curve vs FRED DGS* for same date. Expected ≈ exact (FRED republishes Treasury) → this check measures publication lag and revisions; documented honestly. |
| yahoo_vs_primary | Yahoo last vs Alpaca SIP (same minute ±1) for equities; Yahoo FX vs Twelve Data. |
| close_vs_official | Alpaca SIP last 1m bar before the 16:00 ET close vs the Yahoo `history` daily close: two independent sources (P-019; Stooq is disabled). Closing auction vs last trade → small gaps expected. |

---

## 9. Morning report

**BriefModel** (pure, `report/model.py`) built from DuckDB for an ET report date: overnight changes since previous NYSE close; headline line; sections by asset class; alerts; data-health summary; known limits; lineage table. Serialized to `model.json` → renderers are dumb.

### 9.1 Email / HTML layout (email-safe, inline CSS, single column, ~640px)

```
Desk Brief — Tue 18 Nov 2026, 07:00 ET                       ● 46/48 checks pass
Overnight: S&P fut −0.4% · 10Y 4.31% (−3bp) · EURUSD 1.0842 (+0.2%) · WTI $71.20 (−1.1%) · VIX 16.8

RATES          last     chg      as of (ET)  tier
 US 2Y         4.18%   −2bp     17 Nov       ○ official
 US 10Y        4.31%   −3bp     06:58        ◐ delayed  (^TNX)
 2s10s         +13bp   −1bp
FX / COMMODITIES / EQUITIES / GLOBAL  … same table shape

NOTABLE   • WTI −1.1% is 2.4σ vs 30d  • IEX vs SIP: SPY median gap 0.6bp (pass)
DATA HEALTH  2 warnings: Stooq late (expected 20:00, arrived 21:14) · ^TNX stale 32m
KNOWN LIMITS TODAY  Proxies: USO/BNO/GLD/SHY/IEF/TLT · IEX = one exchange · Brent official lags 1 day
Personal project built on public data. Not investment advice.
```

Tier glyphs everywhere: ● live/proxy (T1), ◐ delayed (T2), ○ official (T3). Proxies always labeled "proxy".

### 9.2 Excel workbook (`.xlsx` and `.xlsm` share one writer)

Sheets: `Brief` (headline + index), `Rates`, `FX`, `Commodities`, `Equities`, `Global`, `Checks`, `Sources`, `Lineage`, `About` (honesty labels, tier legend, limits). Each data block is an Excel Table with a stable name (`tbl_rates`, `tbl_fx`, `tbl_commod`, `tbl_equity`, `tbl_global`, `tbl_checks`, `tbl_sources`, `tbl_lineage`) and stable column headers — **this naming is the contract between Python and VBA.** Number formats: yields `0.00"%"`, bps `+0;-0`, prices `#,##0.00`, FX `0.0000`.

Column headers (P-015; changing them needs a `contract:` PR):

| Table | Headers, in order |
|---|---|
| `tbl_rates`, `tbl_fx`, `tbl_commod`, `tbl_equity`, `tbl_global` | `instrument_id`, `asset_class`, `name`, `label`, `field`, `value`, `unit`, `change`, `change_unit`, `basis`, `status`, `as_of`, `tier`, `tier_name`, `proxy`, `qualifiers`, `description`, `dq_flag`, `as_of_utc` |
| `tbl_checks` | `label`, `kind`, `status`, `check_type`, `source`, `instrument_id`, `group_id`, `observed`, `threshold`, `ref_date` |
| `tbl_sources` | `label`, `status`, `n_fetches`, `n_failed` |
| `tbl_lineage` | `label`, `field`, `role`, `instrument_id`, `value`, `unit`, `as_of_et`, `source`, `dataset`, `symbol`, `tier`, `is_fallback`, `fetch_id`, `run_id`, `requested_at_et`, `latency_ms`, `http_status`, `fetch_status`, `raw_key`, `rows_parsed` |

In the market tables, `status` is the row's own state (for example no baseline). `dq_flag` carries the instrument's worst check result for the report date, for `ShowFlaggedOnly`; `as_of_utc` is a UTC timestamp next to the display text in `as_of`. A table with nothing to list keeps one placeholder row: its first cell reads `none: nothing to list` and the other cells are blank, except that in every table with a `status` column the placeholder's `status` is `empty` (P-016). Macros skip rows whose `status` is `empty`. `tbl_lineage` has no `status` column; macros recognise its placeholder by the first cell. `Volatility` and `Macro` rows sit in `tbl_global`, told apart by `asset_class`.

### 9.3 VBA (`vba/*.bas`, embedded via `vbaProject.bin`)

| Module | Macro | What it does |
|---|---|---|
| modNav | `GoToIndex`, `BuildIndex` | Hyperlinked index on `Brief` |
| modFilter | `ShowFlaggedOnly`, `ShowAll`, `ToggleProxies` | Filter all tables to rows with warn/fail, or hide proxy rows |
| modFormat | `ApplyHighlights` | Re-apply breach highlighting after user edits |
| modCharts | `RebuildCharts` | 30-day sparkline-style charts from `tbl_*` |
| modExport | `ExportBriefPDF` | One-page PDF of `Brief` |

Build: H6 imports `.bas` files into a blank `.xlsm` in desktop Excel, adds buttons on `Brief`, saves; `uv run vba_extract.py` (ships with XlsxWriter) produces `vba/vbaProject.bin`; `vba/MANIFEST.json` records sha256 of each `.bas` used. CI fails if a `.bas` changed without a new `vbaProject.bin` + manifest. Known limit: Office blocks macros in files from the internet (Mark of the Web) — README documents "Unblock" steps; `.xlsx` is the default attachment, `.xlsm` is optional.

---

## 10. Dashboard

### 10.1 Modes

| Mode | Where | Reads | Live polling | Tiers shown |
|---|---|---|---|---|
| hosted | Streamlit Community Cloud, private app, viewer allowlist (owner + invited reviewers) | `serving/*` (cached 60s), `clean` for drill-down | none | 2, 3 (+ T1 snapshots ≥15 min old only if terms allow — verify, default hidden) |
| local | `uv run streamlit run app/Home.py` | same + direct provider calls | every 60s, budget-aware | 1, 2, 3 |

Dashboard never writes to R2. It uses the read-only token.

### 10.2 Design principles (editorial calm, no containers; P-023 on the P-022 palette, rewritten by T60)

- **Look (P-023).** Blocks sit on the near-black page background: no panels, card surfaces, rounded boxes, outlines around blocks or shadows. A section opens with a small uppercase label over a hairline rule, and sections are separated by hairlines and whitespace. A block container (any element that wraps a section or a group of rows or figures: keyed Streamlit containers, KPI cells, column and tab bodies, expanders) may have no background other than transparent, no border other than one hairline top or bottom rule, no radius and no shadow. Only these may have a background of their own: the hero change pill; the selected watchlist row and the hover highlight of a clickable row; tooltips, popovers and dialogs; the search field; the selected segment of a segmented control; inline markers and data encodings (tier glyphs, σ tags, status dots, failed-check and warn markers, stale tags, check squares, heatmap cells, chart canvases, the 52-week range track and its marker); the selected-tab underline and the hairline under the tab row; keyboard focus indicators. A default-deny checker in the tests enforces this on every shared stylesheet. One blue accent, for the selected state and keyboard focus only. Every page has one focal point and 4–6 blocks per screen; depth goes into tabs, not further down the page. Charts are quiet: gridlines, lines and candles only.
- **Type (P-023).** Four sizes: the hero figure (42 px on desktop, 36 px on a phone); 15 px for strip values, the verdict answer and the brand; 13 px for body text, rows and tables; 11.5 px for labels, qualifiers and meta. Hierarchy comes from weight and colour. Inter with tabular figures.
- **Colour.** Muted green and red mean up and down, and nothing else; changes in lists are coloured text, and the hero pill is the only pill. **P-022 supersedes "red reserved for check failures":** a failed check is a ✕ and the word "failed" in amber, a warning is "warn" in the same amber family, so neither relies on colour alone. Nothing flashes. Stale data turns grey with a "stale" tag.
- **Numbers.** Tabular figures, right-aligned in tables; units always shown; as-of in ET, with the relative age in the tooltip ("45h ago"). Statistics respect data gaps: a horizon change refuses a base close older than the horizon allows and says "no data"; realised volatility, sigma and drawdown skip every move across a gap longer than 5 business days and say so; a date span names the year when it crosses one. On a day that is not an XNYS session, a price's 1D change is the last session's, labelled with that session's weekday ("Fri"); a market that traded on an XNYS holiday shows its move "since Fri close" (T60).
- **Provenance (P-009, P-022, kept by P-023).** Every figure keeps source, tier, as-of and field in its markup and its accessible label. On screen it shows a tier glyph (● live, ◐ delayed, ○ official) whose CSS tooltip gives field, tier, as-of and source on hover, keyboard focus and tap. Clicking a source opens a details panel with the full lineage. A glyph legend on each page labels the glyphs. The words "proxy", "IEX", "fallback" and "HYPOTHETICAL" always stay visible as text beside the figure, once, never only in a tooltip. Generated markup has no `title` attributes. Hosted mode never shows or reads tier 1.
- **Charts.** Time-series and candle charts use TradingView Lightweight Charts, vendored at a pinned version and served by a custom component with no CDN; every such chart that drew shows the "Charts by TradingView" attribution (on Home at the right of the horizon row). The time axis has no weekend gaps, candles are drawn only from a real open, high and low, and the latest value is a dashed price line. Altair stays for small charts where it is enough.
- **Navigation.** Selecting an instrument or a page happens inside the Streamlit session (`st.navigation`, buttons that set `st.query_params`), never as a full browser reload. `?id=` deep links work. The selected instrument, range, chart style and folded watchlist groups survive a visit to another page.
- Implementers follow the `dataviz` skill for charts.

### 10.3 Pages

1. **Markets (Home; P-023, direction B "editorial calm", the labelled synthetic fixture `tests/fixtures/design/home-mockup-2026-11-23.html`)**
   ```
   Markets  Macro  Cross checks  Data health  Sources  Runs                        (st.navigation)
   Desk Brief  Sat 21 Nov · 10:46 ET     [ Search: 10y, gold, AAPL ]     ● Last run Fri 07:00 · 14 checks ok
   Fri close   S&P fut 6,012 ◐ −0.4%   10Y 4.31% ◐ vs official −3bp   EURUSD 1.0842 ◐ +0.2%   …
   ──────────────────────────────────────────────────────────────────────────────────────────────
   10Y ─────────────────────────── US 10-year Treasury yield   WATCHLIST ──────── 49 instruments
   4.31% ◐  [−3bp 1D · vs 20 Nov official value]                ▾ RATES                       11
   yield · ◐ delayed · 20 Nov 15:50 ET · yahoo                  3M                 3.91% ○  −2bp
   1M 3M 6M 1Y All   Line Candles                     ⋯ More     US 3-month bill yield
            TradingView chart (candles or line)                 10Y 2.1σ           4.31% ◐  −3bp
   ──────────────────────────────────────────────────────────   US 10-year Treasury yield
   1W −8bp  1M +11bp  3M −27bp  YTD …  1Y −41bp   Charts by TradingView   (full length, no inner
   DO THE SOURCES AGREE? ──────  RISK AND RANGE ──────────────   scroll; groups fold)
   ● Agree  0.5 bp apart         Realised vol, 20 days   64 bp
   ○ treasury · official 4.32%   Latest move             +0.6σ
   ◐ yahoo · delayed     4.31%   52-week range ──|──   now 4.31%
                                 Lineage: source, fetch and raw file · Yield curve on Macro
   All values │ Lineage │ Checks │ Corrections ─────────────────────────────────────────────
   local · live+delayed+official    ● live ◐ delayed ○ official    Hover, focus or tap a glyph … (footer)
   ```
   - **Top bar:** brand and date, a compact search (a single match selects it) and one status line that opens Data health. The status names the latest run with checks, the run with the greatest target date on or before today whose check rows were evaluated by now (for example "Last run Fri 07:00 · 14 checks ok"); "No checks yet" only when no such run exists. The page tabs are `st.navigation`'s.
   - **Market strip:** one line of five instruments as plain text: name, value and the change as coloured text, with no tiles, pills or sparklines. A basis shared by the items is said once at the start ("Fri close"); an item with a different basis says its own ("vs official").
   - **Two columns.** On the left the hero: its label, the figure (42 px), one pill holding the 1D change and its basis, a provenance line, range pills (1M 3M 6M 1Y All) and a Candles/Line toggle with Compare (two series rebased to 100) and CSV in "More", the TradingView chart, one row of 1W, 1M, 3M, YTD and 1Y changes with "Charts by TradingView" at its right, a footer line naming the field, tiers, sources and date span, then "Do the sources agree?" and "Risk and range" side by side as flat label-value rows. The hero is a fragment, so a range, style or compare change reruns only the hero.
   - **"Do the sources agree?"** Within 5 bp: "Agree" with the gap (a neutral note when the values are more than 15 minutes apart in time); beyond 5 bp between values more than 15 minutes apart: "Not comparable" (warn) with the time apart; beyond 5 bp at the same moment: "No" (failed). Then a sentence on the last 14 days of cross-checks and each visible tier's latest value with its gap to the official value. **Risk and range:** realised volatility, latest move in σ, max drawdown and a labelled 52-week bar; then links to the lineage panel and to Macro, in their own block under the range.
   - **Watchlist (right, about 350 px):** every instrument grouped by asset class, full length, never scrolling inside itself. Each group header folds the group (kept in the session; groups start open; the selected instrument's row never folds away). Rows show the short name (never wrapping) with a σ tag for an unusual move, the full name under it (truncated with an ellipsis), the value and the change as coloured text. Every row has the same hover content (full name, field, tier, source, as-of) in a CSS tooltip that opens on hover and keyboard focus and is positioned so no column or scroll area clips it; on touch, a tap selects the row and the hero shows the same facts. ETF proxies fold behind one line unless searching.
   - **Below 960 px** the watchlist drops under the hero at full width; **below 640 px** sources and risk stack, and the All values table puts the source and its tier word on a second line of the date cell instead of its own column.
   - **Tabs under the main area:** All values (one line per source, dataset, field and interval, with as-of and fetch age), Lineage (source, fetch, latency, raw key and sha256, parser), Checks (14 days of cross-checks, 14 days of data checks, Known limits) and Corrections (revisions of the last 30 days).
   - **Footer:** display mode and tiers, withheld instruments (hosted), and the glyph legend.
   - The yield curve lives on Macro (linked from Risk and range).
2. **Instrument** (folded into Markets since T36): the three-tier ladder is the "Do the sources agree?" block under the chart, the chart is the hero, and lineage and check history are the Lineage and Checks tabs (see 1).
3. **Cross-checks**: one row per check × group, last 7 days as a compact status strip (pass/warn/fail squares), click → gap chart vs tolerance band.
4. **Data health**: today's DQ results grouped by type; freshness timeline per dataset (expected vs actual arrival); revisions log; quarantine list.
5. **Sources (scorecard)**: per source: uptime, median & p95 latency, median data age, error rate, disagreement rate; 30-day trend. Measured numbers only, with "n days of data" shown.
6. **Runs**: last 14 days of runs (job, scheduled vs actual start delay, status, counts), links to GitHub run; incidents list rendered from INCIDENTS.md.

---

## 11. Security and secrets

| Secret | Where |
|---|---|
| ALPACA_KEY_ID, ALPACA_SECRET_KEY, TWELVEDATA_API_KEY, FRED_API_KEY | GHA secrets; local `.env` (gitignored); Streamlit secrets only if local-mode features used there (they aren't) |
| R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY | GHA (`ci-writer`), Streamlit (`dashboard-reader`) |
| SMTP_USER, SMTP_APP_PASSWORD, REPORT_RECIPIENTS | GHA |
| HEALTHCHECK_URL_MORNING, HEALTHCHECK_URL_EOD | GHA |

Controls: logging redaction filter for `apikey|api_key|token|secret|password` in URLs, params, headers; `gitleaks` in CI; `pytest-socket` blocks network in unit tests; workflow permissions `contents: read` by default; pinned action SHAs; Dependabot for actions and uv.

---

## 12. Observability

- `structlog` JSON logs with `run_id`, `job`, `source`, `fetch_id`. GHA step summary renders a run table (fetches, failures, checks, report link).
- `runs` table + healthchecks.io (dead-man's switch: alerts if morning/eod don't ping on schedule) + `sla.yml`.
- Every real incident → `INCIDENTS.md` entry: date, what happened, detection (which check/alert), impact, fix, follow-up. Injected faults never appear there.

---

## 13. Testing strategy

| Layer | Tests |
|---|---|
| Parsers | Fixture → DataFrame golden tests per source. Official sources: small real captured files (public domain). Commercial providers: schema-faithful synthetic fixtures in `tests/fixtures/synthetic/`, header comment "SYNTHETIC FIXTURE" |
| HttpClient | retry/backoff/429/Retry-After/redaction with `respx` mocks |
| Store | LocalBackend round-trips; write-once enforcement; views; `obs_pit` correctness |
| Checks / cross-checks | Table-driven tests on synthetic clean frames |
| Fault injection (`tests/fault_injection/`, all files prefixed `inj_`) | late file, duplicate rows, truncated CSV, corrupted JSON, stale prices, NaN, unit flip (^TNX ×10), provider 500/429 storm, budget exhaustion — each asserts the run is `degraded` not crashed and the right DQ fail appears |
| Report | BriefModel from fixture store → snapshot HTML; Excel table names/headers contract test (the VBA contract) |
| Dashboard | Query layer unit tests; `streamlit.testing.v1.AppTest` smoke test per page |
| Integration (`-m integration`, not in PR CI) | Live probe per source; nightly workflow optional |

Coverage gate: ≥85% lines on `src/deskbrief` (excluding `cli.py`).

---

## 14. Repository layout

```
desk-brief/
  pyproject.toml  uv.lock  config.yaml  holdings.csv  broker_statement.csv
  README.md  INCIDENTS.md  Makefile  .env.example  .gitleaks.toml
  src/deskbrief/
    __init__.py  cli.py  config.py  models.py  schemas.py  logging.py  timeutil.py  calendars.py  ids.py
    sources/  base.py http.py registry.py treasury.py fred.py ecb.py stooq.py cboe.py alpaca.py twelvedata.py yahoo.py
    store/    backend.py local.py r2.py raw.py datasets.py duck.py compaction.py
    pipeline/ runner.py jobs.py clean.py catchup.py manifest.py serving.py
    checks/   base.py freshness.py completeness.py calendar_check.py validity.py uniqueness.py anomaly.py revision.py
    crosschecks/ base.py iex_sip.py proxy_exact.py fx_ecb.py official_pair.py yahoo_primary.py close_official.py
    scorecard.py  alerts.py  portfolio.py  query.py
    report/   model.py html.py excel.py vba.py notify.py templates/brief.html.j2
  app/  Home.py  pages/{1_Instrument.py,2_Cross_checks.py,3_Data_health.py,4_Sources.py,5_Runs.py}  components/  theme.py
  vba/  modNav.bas modFilter.bas modFormat.bas modCharts.bas modExport.bas  vbaProject.bin  MANIFEST.json
  tests/ unit/ fault_injection/ contract/ fixtures/{real,synthetic}/ integration/ conftest.py
  .github/ workflows/{ci.yml,morning.yml,intraday.yml,eod.yml,sla.yml,backfill.yml,rebuild.yml}  pull_request_template.md  dependabot.yml
  docs/ architecture.md glossary.md agent-log.md (T00–T05 history) agent-log/T{id}.md (P-014) specs/ plan/ process/ tasks/
```

---

## 15. Honesty rules (enforced in review)

Labels everywhere they appear: proxy, delayed (and by how much), IEX single-exchange, fallback source, HYPOTHETICAL portfolio, derived cross rate. README uses only measured numbers (days run, sources, checks, real incidents, tuned false alarms).
