"""Fakes for the T75 lookup tests (importable as ``lookup_fakes_t75``).

SYNTHETIC FIXTURE: every company, CIK, filing and price here is invented. "Example Corp (EXMP)"
has the invented CIK 0009999999 and its submissions are the invented file
``tests/fixtures/synthetic/edgar/submissions_0009999999.json``. "Example Holdings" (EXMQ-B),
"Example Fund Group" (EXFG) and "Example Quarry" (EXQY) are invented too. SEC calls go to a
fake ``HttpClient``; yfinance is replaced by a fake module. No network.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd

from config_support import enable_all_sources
from deskbrief import lookup
from deskbrief.config import Config, FilingsCompany, load_config
from deskbrief.ids import new_id
from deskbrief.lookup import Lookups
from deskbrief.models import FetchRequest, RawResponse
from deskbrief.sources.yahoo import YahooSource

ROOT = Path(__file__).resolve().parents[2]
EXMP_SUBMISSIONS = (
    ROOT / "tests" / "fixtures" / "synthetic" / "edgar" / "submissions_0009999999.json"
)
EXMP_CIK = "0009999999"
EXFG_CIK = "0005555555"
#: Tue 1 Dec 2026, 15:00 ET (the session is still open)
NOW = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
TODAY = date(2026, 12, 1)
FAKE_UA = " ".join(["Invented", "Tester", "tester@example.invalid"])
UA_ENV = "DESKBRIEF_SEC_USER_AGENT"


def ticker_list() -> bytes:
    """The SEC list's shape (``fields`` + ``data`` rows), with invented companies only."""
    return json.dumps(
        {
            "fields": ["cik", "name", "ticker", "exchange"],
            "data": [
                [9999999, "Example Corp", "EXMP", "Nasdaq"],
                [4444444, "Example Holdings", "EXMQ-B", "NYSE"],
                [5555555, "Example Fund Group", "EXFG", None],
                [6666666, "Example Quarry", "EXQY", "NYSE"],
                [9999999, "Example Corp duplicate row", "EXMP", "NYSE"],
            ],
        }
    ).encode()


class FakeHttp:
    """A fake ``HttpClient``: records every call; ``routes`` maps a URL to (status, body)."""

    def __init__(self, routes: Mapping[str, tuple[int, bytes]] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        req: FetchRequest,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        secret_params: Mapping[str, str] | None = None,
        secret_headers: Mapping[str, str] | None = None,
        units: int = 1,
    ) -> RawResponse:
        self.calls.append({
            "req": req, "url": url, "params": dict(params or {}),
            "headers": dict(headers or {}), "secret_headers": dict(secret_headers or {}),
        })  # fmt: skip
        status, body = self.routes.get(url, (404, b""))
        return RawResponse(
            request=req, fetch_id=new_id(), requested_at=NOW, responded_at=NOW,
            http_status=status, content_type="application/json", body=body,
            error=None if status == 200 else f"HTTP {status}", url_redacted=url,
        )  # fmt: skip

    def urls(self) -> list[str]:
        return [c["url"] for c in self.calls]


def sec_routes() -> dict[str, tuple[int, bytes]]:
    return {
        lookup.TICKERS_URL: (200, ticker_list()),
        "https://data.sec.gov/submissions/CIK0009999999.json": (200, EXMP_SUBMISSIONS.read_bytes()),
        "https://data.sec.gov/submissions/CIK0004444444.json": (200, EXMP_SUBMISSIONS.read_bytes()),
    }


class FakeYf:
    """Stands in for the ``yfinance`` module inside ``deskbrief.sources.yahoo``."""

    __version__ = "9.9.9"

    def __init__(self, days: list[date], fail: bool = False) -> None:
        self.config = SimpleNamespace(debug=SimpleNamespace(hide_exceptions=True))
        self.days, self.fail = days, fail
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def Ticker(self, symbol: str) -> SimpleNamespace:  # noqa: N802 - mirrors yfinance
        def history(**kwargs: Any) -> pd.DataFrame:
            self.calls.append((symbol, kwargs))
            if self.fail:
                raise RuntimeError("invented outage")
            idx = pd.DatetimeIndex([pd.Timestamp(d, tz="America/New_York") for d in self.days])
            close = [10.0 + i for i in range(len(self.days))]  # invented prices
            return pd.DataFrame(
                {"Open": close, "High": close, "Low": close, "Close": close,
                 "Volume": [1000.0] * len(close)},
                index=idx,
            )  # fmt: skip

        return SimpleNamespace(history=history, history_metadata={})


DAYS = [date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30), TODAY]


def base_config(*, edgar: bool = True, yahoo_on: bool = True) -> Config:
    cfg = enable_all_sources(load_config(ROOT / "config.yaml"))
    sources = dict(cfg.sources)
    sources["edgar"] = sources["edgar"].model_copy(update={"enabled": edgar})
    sources["yahoo"] = sources["yahoo"].model_copy(update={"enabled": yahoo_on})
    # an invented configured stock "EXQY" (Yahoo feed symbol EXQY), copied from a real entry
    stock = next(i for i in cfg.instruments if i.kind == "stock")
    exqy = stock.model_copy(update={
        "id": "EXQY", "name": "Example Quarry (invented)",
        "feeds": tuple(f.model_copy(update={"symbol": "EXQY"}) for f in stock.feeds),
    })  # fmt: skip
    filings = cfg.filings.model_copy(
        update={"companies": (FilingsCompany(instrument=stock.id, cik=EXFG_CIK),)}
    )
    return cfg.model_copy(
        update={"sources": sources, "instruments": (*cfg.instruments, exqy), "filings": filings}
    )


def service(
    http: FakeHttp | None = None,
    *,
    config: Config | None = None,
    env: Mapping[str, str] | None = None,
    clock: list[datetime] | None = None,
) -> Lookups:
    cfg = config or base_config()
    now = clock or [NOW]
    return Lookups(
        cfg,
        http or FakeHttp(sec_routes()),
        yahoo=YahooSource(cfg, sleep=lambda _: None, now=lambda: now[0]),
        now=lambda: now[0],
        env={UA_ENV: FAKE_UA} if env is None else env,
    )
