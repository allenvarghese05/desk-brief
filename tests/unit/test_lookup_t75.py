"""Look up any company by ticker (card T75, ruling P-028): ``deskbrief.lookup``.

SYNTHETIC FIXTURE: every company, CIK, filing and price is invented (``lookup_fakes_t75``). SEC
calls go to a fake ``HttpClient``; yfinance is replaced by a fake module. No network.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from lookup_fakes_t75 import (
    DAYS,
    EXMP_CIK,
    EXMP_SUBMISSIONS,
    FAKE_UA,
    NOW,
    ROOT,
    TODAY,
    UA_ENV,
    FakeHttp,
    FakeYf,
    base_config,
    sec_routes,
    service,
    ticker_list,
)

from deskbrief import lookup
from deskbrief.lookup import (
    LookupResult,
    Lookups,
    Notice,
    Throttle,
    normalize,
    parse_ticker_list,
    yahoo_symbol,
)
from deskbrief.sources import yahoo
from deskbrief.sources.base import ParseError


@pytest.fixture
def fake_yf(monkeypatch: pytest.MonkeyPatch) -> FakeYf:
    fake = FakeYf(DAYS)
    monkeypatch.setattr(yahoo, "yf", fake)
    return fake


def throttle() -> Throttle:
    return Throttle(limit=1000)


def found(r: LookupResult | Notice) -> LookupResult:
    assert isinstance(r, LookupResult), r
    return r


# --- tickers ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "want"),
    [("exmp", "EXMP"), (" Exmp ", "EXMP"), ("exmq-b", "EXMQ-B"), ("EXMQ.b", "EXMQ-B"),
     ("e2", "E2")],
)  # fmt: skip
def test_typed_tickers_match_case_insensitively(typed: str, want: str) -> None:
    assert normalize(typed) == want


@pytest.mark.parametrize(
    "typed",
    ["", "   ", "../EXMP", "EXMP/../x", "EX/MP", "EXMP?x=1", "EXMP#a", "EX%2FMP", "EX MP", "a..b",
     ".EXMP", "EXMP-", "EXMP\\x", "https://x", "EXMPEXMPEXMPEXMP"],
)  # fmt: skip
def test_a_ticker_with_path_characters_is_rejected(typed: str) -> None:
    assert normalize(typed) is None


def test_sec_class_separator_maps_to_the_yahoo_symbol() -> None:
    assert yahoo_symbol("EXMQ-B") == "EXMQ-B"  # Yahoo writes a share class with "-" too
    assert yahoo_symbol("exmq.b") == "EXMQ-B"


def test_parse_ticker_list() -> None:
    got = parse_ticker_list(ticker_list())
    assert got["EXMP"] == lookup.Company("EXMP", EXMP_CIK, "Example Corp", "Nasdaq")
    assert got["EXFG"].exchange is None
    assert got["EXMQ-B"].cik == "0004444444"
    assert len(got) == 4  # the duplicate EXMP row: the first wins


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"fields": ["x"], "data": []}'])
def test_parse_ticker_list_refuses_another_shape(body: bytes) -> None:
    with pytest.raises(ParseError):
        parse_ticker_list(body)


# --- a lookup -----------------------------------------------------------------------------


def test_found_in_local_mode(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    r = found(service(http).lookup("exmp", "local", throttle()))
    assert r.company.name == "Example Corp"
    assert r.company.exchange == "Nasdaq"
    assert r.company.cik == EXMP_CIK
    assert r.configured is None
    assert r.sources == ("SEC EDGAR", "Yahoo")
    assert r.filings
    assert r.filings_error is None
    filed = [f.filed for f in r.filings]
    assert filed == sorted(filed, reverse=True)  # newest first
    assert len(r.filings) <= lookup.FILINGS_SHOWN
    assert [b.day for b in r.bars] == DAYS[:-1]  # today's bar (ET) is still forming
    assert r.prices_error is None
    assert r.prices_note is None
    # one SEC list request, one submissions request, built from the list's CIK
    assert http.urls() == [
        lookup.TICKERS_URL,
        "https://data.sec.gov/submissions/CIK0009999999.json",
    ]
    assert [s for s, _ in fake_yf.calls] == ["EXMP"]  # one Yahoo history call, the list's ticker


def test_each_close_is_dated_by_its_bar_at_midnight_et(fake_yf: FakeYf) -> None:
    r = found(service().lookup("EXMP", "local", throttle()))
    for bar in r.bars:
        local = bar.as_of.astimezone(lookup.ET)
        assert (local.date(), local.hour, local.minute) == (bar.day, 0, 0)
        assert bar.as_of.tzinfo is not None
    assert lookup.CLOSE_TIER == 2


def test_more_than_twenty_filings_keeps_the_twenty_newest(fake_yf: FakeYf) -> None:
    doc = json.loads(EXMP_SUBMISSIONS.read_bytes())
    n = 30
    doc["filings"]["recent"] = {
        "accessionNumber": [f"0009999999-26-{i:06d}" for i in range(n)],
        "form": ["8-K"] * n,
        "filingDate": [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)],
        "reportDate": [""] * n,
        "primaryDocument": ["doc.htm"] * n,
    }
    routes = sec_routes()
    routes["https://data.sec.gov/submissions/CIK0009999999.json"] = (200, json.dumps(doc).encode())
    r = found(service(FakeHttp(routes)).lookup("EXMP", "local", throttle()))
    assert len(r.filings) == 20
    assert r.filings[0].filed == date(2026, 1, 30)


def test_not_in_the_list(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    r = service(http).lookup("NOPE", "local", throttle())
    assert isinstance(r, Notice)
    assert r.kind == "not_listed"
    assert r.text == "NOPE is not in the SEC's company list."
    assert http.urls() == [lookup.TICKERS_URL]
    assert fake_yf.calls == []


def test_invalid_text_fetches_nothing(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    r = service(http).lookup("../EXMP", "local", throttle())
    assert isinstance(r, Notice)
    assert r.kind == "invalid"
    assert http.calls == []
    assert fake_yf.calls == []


def test_typed_text_never_reaches_a_url(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    found(service(http).lookup("exmq.b", "local", throttle()))
    for call in http.calls:
        assert "exmq" not in call["url"].lower()
        assert "exmq.b" not in str(call["req"]).lower()
    assert http.urls()[1].endswith("CIK0004444444.json")  # the list's CIK
    assert [s for s, _ in fake_yf.calls] == ["EXMQ-B"]  # the list's ticker, Yahoo's format


def test_sec_failing_still_shows_prices(fake_yf: FakeYf) -> None:
    routes = sec_routes()
    routes["https://data.sec.gov/submissions/CIK0009999999.json"] = (503, b"")
    r = found(service(FakeHttp(routes)).lookup("EXMP", "local", throttle()))
    assert r.filings == ()
    assert r.filings_error == "SEC EDGAR sent HTTP 503"
    assert r.bars
    assert r.prices_error is None


def test_yahoo_failing_still_shows_filings(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeYf(DAYS, fail=True)
    monkeypatch.setattr(yahoo, "yf", fake)
    r = found(service().lookup("EXMP", "local", throttle()))
    assert r.filings
    assert r.filings_error is None
    assert r.bars == ()
    assert r.prices_error == "Yahoo sent no daily closes"
    assert fake.config.debug.hide_exceptions is True  # restored after the call


def test_only_todays_bar_is_no_completed_close(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(yahoo, "yf", FakeYf([TODAY]))
    r = found(service().lookup("EXMP", "local", throttle()))
    assert r.bars == ()
    assert r.prices_error == "Yahoo sent no completed daily closes"


def test_the_ticker_list_failing_is_a_notice(fake_yf: FakeYf) -> None:
    http = FakeHttp({lookup.TICKERS_URL: (500, b"")})
    svc = service(http)
    r = svc.lookup("EXMP", "local", throttle())
    assert isinstance(r, Notice)
    assert r.kind == "list_failed"
    assert "HTTP 500" in r.text
    svc.lookup("EXMP", "local", throttle())  # within LIST_RETRY: not asked again
    assert http.urls() == [lookup.TICKERS_URL]


# --- setup --------------------------------------------------------------------------------


def test_no_user_agent_fetches_nothing(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    svc = service(http, env={})
    r = svc.lookup("EXMP", "local", throttle())
    assert isinstance(r, Notice)
    assert r.kind == "no_user_agent"
    assert UA_ENV in r.text
    assert "H14" in r.text
    assert svc.ticker_list() is None
    assert http.calls == []
    assert fake_yf.calls == []


def test_edgar_disabled_fetches_nothing(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    svc = service(http, config=base_config(edgar=False))
    r = svc.lookup("EXMP", "local", throttle())
    assert isinstance(r, Notice)
    assert r.kind == "edgar_off"
    assert "SEC source is off" in r.text
    assert svc.ticker_list() is None
    assert http.calls == []
    assert fake_yf.calls == []


def test_user_agent_only_in_secret_headers(
    fake_yf: FakeYf, caplog: pytest.LogCaptureFixture
) -> None:
    http = FakeHttp(sec_routes())
    r = found(service(http).lookup("EXMP", "local", throttle()))
    assert http.calls
    for call in http.calls:
        assert call["secret_headers"] == {"User-Agent": FAKE_UA}
        assert FAKE_UA not in call["url"]
        assert FAKE_UA not in json.dumps(call["params"]) + json.dumps(call["headers"])
        assert FAKE_UA not in repr(call["req"])
    assert FAKE_UA not in repr(r)
    assert FAKE_UA not in caplog.text


def test_user_agent_is_read_from_the_configured_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(UA_ENV, FAKE_UA)
    svc = Lookups(base_config(), FakeHttp(sec_routes()))  # env=None: the process environment
    assert svc.setup_notice() is None
    monkeypatch.delenv(UA_ENV)
    notice = svc.setup_notice()
    assert notice is not None
    assert notice.kind == "no_user_agent"


# --- hosted mode and the Yahoo switch -----------------------------------------------------


def test_hosted_shows_filings_and_no_prices_and_makes_no_yahoo_call(fake_yf: FakeYf) -> None:
    assert lookup.HOSTED_LOOKUP_PRICES is False
    r = found(service().lookup("EXMP", "hosted", throttle()))
    assert r.filings
    assert r.bars == ()
    assert r.prices_error is None
    assert r.prices_note == "Prices for looked-up companies show only in local mode."
    assert r.sources == ("SEC EDGAR",)
    assert fake_yf.calls == []


def test_hosted_prices_switch(fake_yf: FakeYf, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "HOSTED_LOOKUP_PRICES", True)
    r = found(service().lookup("EXMP", "hosted", throttle()))
    assert r.bars
    assert r.prices_note is None


def test_yahoo_disabled_makes_no_yahoo_call(fake_yf: FakeYf) -> None:
    svc = service(config=base_config(yahoo_on=False))
    r = found(svc.lookup("EXMP", "local", throttle()))
    assert r.filings
    assert r.bars == ()
    assert r.prices_error == "the Yahoo source is off"
    assert r.sources == ("SEC EDGAR",)
    assert fake_yf.calls == []


def test_a_lookup_never_fetches_tier_1(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    found(service(http).lookup("EXMP", "local", throttle()))
    assert {c["req"].source for c in http.calls} == {"edgar"}
    tier1 = {f.source for i in base_config().instruments for f in i.feeds if f.tier == 1}
    assert "yahoo" not in tier1
    assert "edgar" not in tier1


# --- configured instruments ---------------------------------------------------------------


def test_configured_by_cik_fetches_nothing_more(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    cfg = base_config()
    r = found(service(http, config=cfg).lookup("exfg", "local", throttle()))
    assert r.configured == cfg.filings.companies[0].instrument
    assert http.urls() == [lookup.TICKERS_URL]
    assert fake_yf.calls == []
    assert r.filings == ()
    assert r.bars == ()


def test_configured_by_yahoo_feed_symbol(fake_yf: FakeYf) -> None:
    http = FakeHttp(sec_routes())
    r = found(service(http).lookup("EXQY", "hosted", throttle()))
    assert r.configured == "EXQY"
    assert http.urls() == [lookup.TICKERS_URL]
    assert fake_yf.calls == []


# --- caches and the throttle --------------------------------------------------------------


def test_hour_cache(fake_yf: FakeYf) -> None:
    http, clock = FakeHttp(sec_routes()), [NOW]
    svc = service(http, clock=clock)
    first = found(svc.lookup("EXMP", "local", throttle()))
    clock[0] = NOW + timedelta(minutes=59)
    assert svc.lookup("exmp", "local", throttle()) is first  # cached: no new request
    assert len(http.calls) == 2
    assert len(fake_yf.calls) == 1
    clock[0] = NOW + timedelta(minutes=61)
    again = found(svc.lookup("EXMP", "local", throttle()))
    assert again is not first
    # the list is still in its day cache: one more submissions request only
    assert http.urls()[2:] == ["https://data.sec.gov/submissions/CIK0009999999.json"]
    assert len(fake_yf.calls) == 2


def test_day_cache_of_the_ticker_list(fake_yf: FakeYf) -> None:
    http, clock = FakeHttp(sec_routes()), [NOW]
    svc = service(http, clock=clock)
    assert svc.ticker_list() is not None
    clock[0] = NOW + timedelta(hours=23)
    assert svc.ticker_list() is not None
    assert http.urls() == [lookup.TICKERS_URL]
    clock[0] = NOW + timedelta(hours=25)
    assert svc.ticker_list() is not None
    assert http.urls() == [lookup.TICKERS_URL] * 2


def test_cache_is_keyed_on_mode_so_local_prices_never_reach_hosted(fake_yf: FakeYf) -> None:
    svc = service()
    local = found(svc.lookup("EXMP", "local", throttle()))
    assert local.bars
    hosted = found(svc.lookup("EXMP", "hosted", throttle()))
    assert hosted is not local
    assert hosted.bars == ()
    assert hosted.prices_note is not None
    assert len(fake_yf.calls) == 1  # the hosted lookup made no Yahoo call
    assert svc.lookup("EXMP", "local", throttle()) is local


def test_a_result_with_a_failed_source_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeYf(DAYS, fail=True)
    monkeypatch.setattr(yahoo, "yf", fake)
    svc = service()
    first = found(svc.lookup("EXMP", "local", throttle()))
    assert first.prices_error is not None
    fake.fail = False
    second = found(svc.lookup("EXMP", "local", throttle()))
    assert second.bars


def test_throttle_ten_new_lookups_a_minute(fake_yf: FakeYf) -> None:
    mono = [0.0]
    t = Throttle(monotonic=lambda: mono[0])
    svc = service()
    for i in range(10):
        assert isinstance(svc.lookup(f"NOPE{i}", "local", t), Notice)
    cached = found(svc.lookup("EXMP", "local", Throttle()))  # another session's lookup
    assert svc.lookup("EXMP", "local", t) is cached  # cached results don't count
    r = svc.lookup("EXMQ-B", "local", t)
    assert isinstance(r, Notice)
    assert r.kind == "wait"
    assert "Wait 60 s" in r.text
    mono[0] = 59.0
    assert isinstance(svc.lookup("EXMQ-B", "local", t), Notice)
    mono[0] = 60.5
    assert isinstance(svc.lookup("EXMQ-B", "local", t), LookupResult)


# --- the Yahoo race (review point 5) ------------------------------------------------------


def test_concurrent_lookups_never_interleave_yahoo_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """``YahooSource._collect`` flips yfinance's global ``hide_exceptions``; the lookup lock
    keeps two Yahoo calls from overlapping, so the flag is always restored."""
    fake = FakeYf(DAYS)
    inside: list[int] = []
    overlap: list[bool] = []
    real = fake.Ticker

    def slow(symbol: str) -> SimpleNamespace:
        t = real(symbol)
        history = t.history

        def wrapped(**kwargs: Any) -> pd.DataFrame:
            inside.append(1)
            overlap.append(len(inside) > 1)
            time.sleep(0.02)
            inside.pop()
            return history(**kwargs)

        return SimpleNamespace(history=wrapped, history_metadata={})

    fake.Ticker = slow  # type: ignore[method-assign]
    monkeypatch.setattr(yahoo, "yf", fake)
    svc = service()
    tickers = ["EXMP", "EXMQ-B"]
    threads = [
        threading.Thread(target=svc.lookup, args=(t, "local", throttle())) for t in tickers * 3
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert overlap
    assert not any(overlap)
    assert fake.config.debug.hide_exceptions is True


# --- nothing stored -----------------------------------------------------------------------


def test_lookup_module_never_touches_the_store() -> None:
    src = (ROOT / "src" / "deskbrief" / "lookup.py").read_text(encoding="utf-8")
    for word in ("store", "put_bytes", "write_table", "StorageBackend", "pipeline"):
        assert f"import {word}" not in src
        assert f"deskbrief.{word}" not in src
