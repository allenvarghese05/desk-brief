"""The Look up page (card T75, ruling P-028): ``app/pages/7_Look_up.py`` and
``app/components/lookup.py``.

Named ``test_lookup_page_t75.py``, not ``test_lookup_t75.py`` as the card lists: pytest's default
import mode refuses two test modules with one basename (``tests/unit/test_lookup_t75.py`` holds
the module tests), and ``tests/unit/app`` is not a package.

SYNTHETIC FIXTURE: the store is ``brief_synth``'s (made-up values); every company, CIK, filing
and price comes from ``lookup_fakes_t75`` (invented "Example Corp (EXMP)" and friends). SEC calls
go to a fake ``HttpClient`` and yfinance is a fake module. No network.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # lookup_fakes_t75 is in tests/unit
from lookup_fakes_t75 import (
    DAYS,
    EXFG_CIK,
    FAKE_UA,
    FakeHttp,
    FakeYf,
    base_config,
    sec_routes,
    service,
)

from deskbrief import lookup
from deskbrief.config import Config, FilingsCompany
from deskbrief.lookup import Lookups
from deskbrief.sources import yahoo
from deskbrief.store.local import LocalBackend

REPO = Path(__file__).resolve().parents[3]
PAGE = "pages/7_Look_up.py"
Run = Callable[..., AppTest]


@pytest.fixture
def fake_yf(monkeypatch: pytest.MonkeyPatch) -> FakeYf:
    fake = FakeYf(DAYS)
    monkeypatch.setattr(yahoo, "yf", fake)
    return fake


@pytest.fixture
def http() -> FakeHttp:
    return FakeHttp(sec_routes())


def wired(config: Config) -> Config:
    """EXFG's invented CIK names the synthetic store's SPY, so the tearsheet link has a target."""
    return config.model_copy(
        update={
            "filings": config.filings.model_copy(
                update={"companies": (FilingsCompany(instrument="SPY", cik=EXFG_CIK),)}
            )
        }
    )


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch, http: FakeHttp, fake_yf: FakeYf) -> Callable[..., Lookups]:
    """Point the page at a service built on the fakes (``ui.service`` is what the page calls).
    ``svc(**kw)`` rebuilds it with other settings."""
    from app.components import lookup as ui

    holder: dict[str, Lookups] = {}

    def make(**kw: object) -> Lookups:
        holder["svc"] = service(http, config=wired(base_config(**kw)))  # type: ignore[arg-type]
        return holder["svc"]

    make()
    monkeypatch.setattr(ui, "service", lambda _config: holder["svc"])
    return make


def open_page(run_home: Run, mode: str, ticker: str | None = None) -> AppTest:
    at = run_home(mode)
    if ticker is not None:
        at.query_params["t"] = ticker
    return at.switch_page(PAGE).run()


def page(at: AppTest) -> str:
    return "\n".join(m.value for m in at.markdown if "<style>" not in m.value)


def visible(at: AppTest) -> str:
    parts = [m.value for m in at.markdown if "<style>" not in m.value]
    parts += [c.value for c in at.caption] + [b.label for b in at.button]
    return "\n".join(parts)


# --- a lookup on the page ---------------------------------------------------------------------


def test_found_in_local_mode(run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf) -> None:
    at = open_page(run_home, "local", "exmp")
    assert not at.exception
    t = page(at)
    assert "Looked up live from SEC EDGAR and Yahoo at Tue 01 Dec 15:00 ET." in t
    assert "Not part of the morning run; no checks applied." in t
    assert "Example Corp" in t
    assert "Nasdaq" in t
    assert "CIK 0009999999" in t
    # the latest completed close (today's is left out), through value_cell: tier 2, yahoo, bar date
    close = re.search(r'<div class="db-kpi-value db-lk-close">(.*?)</div>', t, flags=re.S)
    assert close is not None
    fig = close.group(1)
    assert '<span class="db-val">12.00</span>' in fig  # the 30 Nov bar of the invented series
    assert 'data-tier="2"' in fig
    assert "yahoo" in fig
    assert "Mon 30 Nov" in fig
    assert "daily close" in fig
    # the daily chart through the existing chart component
    assert any("Daily closes" in c.value and "yahoo" in c.value for c in at.caption)
    # the filings list with links built by edgar.index_url
    assert "<th>Form</th>" in t
    assert "https://www.sec.gov/Archives/edgar/data/9999999/" in t
    assert 'rel="noopener noreferrer"' in t
    assert [s for s, _ in fake_yf.calls] == ["EXMP"]


def test_search_box_suggests_the_list(run_home: Run, svc: Callable[..., Lookups]) -> None:
    at = open_page(run_home, "local")
    box = at.selectbox(key="lk-q")
    assert "EXMP · Example Corp" in box.options
    assert "EXMQ-B · Example Holdings" in box.options
    at = box.set_value("EXMQ-B · Example Holdings").run()
    assert not at.exception
    assert at.query_params["t"] in ("EXMQ-B", ["EXMQ-B"])
    assert "Example Holdings" in page(at)


def test_not_in_the_list(run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf) -> None:
    at = open_page(run_home, "local", "nope")
    assert "NOPE is not in the SEC&#x27;s company list." in page(at)
    assert fake_yf.calls == []


def test_path_characters_are_rejected(
    run_home: Run, svc: Callable[..., Lookups], http: FakeHttp
) -> None:
    at = open_page(run_home, "local", "../EXMP")
    assert not at.exception
    assert "Type a ticker" in page(at)
    assert all("EXMP" not in u and ".." not in u for u in http.urls())


def test_one_source_failing_while_the_other_shows(
    run_home: Run, svc: Callable[..., Lookups], http: FakeHttp
) -> None:
    http.routes["https://data.sec.gov/submissions/CIK0009999999.json"] = (503, b"")
    t = page(open_page(run_home, "local", "EXMP"))
    assert '<p class="db-unavailable">no data: SEC EDGAR sent HTTP 503</p>' in t
    assert "db-lk-close" in t  # the prices still show
    assert ">0<" not in t
    assert ">0.00<" not in t


def test_yahoo_failing_shows_its_own_no_data_line(
    run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf
) -> None:
    fake_yf.fail = True
    t = page(open_page(run_home, "local", "EXMP"))
    assert '<p class="db-unavailable">no data: Yahoo sent no daily closes</p>' in t
    assert "<th>Form</th>" in t


def test_filings_list_has_no_insider_holder_or_stored_wording(
    run_home: Run, svc: Callable[..., Lookups]
) -> None:
    t = visible(open_page(run_home, "local", "EXMP")).lower()
    for word in ("insider", "holder", "13f holder", "stored", "form 4 ·", "10b5-1"):
        assert word not in t, word


# --- setup ------------------------------------------------------------------------------------


def test_no_user_agent_fetches_nothing(
    run_home: Run,
    svc: Callable[..., Lookups],
    http: FakeHttp,
    fake_yf: FakeYf,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.components import lookup as ui

    empty = Lookups(wired(base_config()), http, env={})
    monkeypatch.setattr(ui, "service", lambda _config: empty)
    at = open_page(run_home, "local", "EXMP")
    assert not at.exception
    t = page(at)
    assert "needs the SEC contact User-Agent (DESKBRIEF_SEC_USER_AGENT, H14)" in t
    assert "no data" not in t
    assert at.selectbox(key="lk-q").disabled
    assert http.calls == []
    assert fake_yf.calls == []


def test_edgar_disabled_fetches_nothing(
    run_home: Run, svc: Callable[..., Lookups], http: FakeHttp, fake_yf: FakeYf
) -> None:
    svc(edgar=False)
    at = open_page(run_home, "local", "EXMP")
    t = page(at)
    assert "The SEC source is off" in t
    assert "no data" not in t
    assert http.calls == []
    assert fake_yf.calls == []


def test_real_config_has_edgar_off_and_the_page_says_so(run_home: Run) -> None:
    """No fakes: ``config.yaml`` keeps ``edgar`` off until H11, so the real service fetches
    nothing (the HTTP client would refuse anyway) and the page says why."""
    at = open_page(run_home, "local", "EXMP")
    assert not at.exception
    assert "The SEC source is off" in page(at)


def test_user_agent_never_on_the_page(run_home: Run, svc: Callable[..., Lookups]) -> None:
    for mode in ("local", "hosted"):
        at = open_page(run_home, mode, "EXMP")
        assert FAKE_UA not in visible(at)
        assert FAKE_UA not in str(at.query_params)


# --- hosted mode ------------------------------------------------------------------------------


def test_hosted_shows_filings_no_prices_and_no_yahoo_call(
    run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf
) -> None:
    assert lookup.HOSTED_LOOKUP_PRICES is False
    at = open_page(run_home, "hosted", "EXMP")
    assert not at.exception
    t = page(at)
    assert "<th>Form</th>" in t
    assert "Prices for looked-up companies show only in local mode." in t
    assert "db-lk-close" not in t
    assert "db-val" not in t
    assert "Looked up live from SEC EDGAR at" in t
    assert fake_yf.calls == []
    assert 'data-tier="1"' not in t
    mode_line = re.search(r'<span class="db-mode">([^<]*)</span>', t)
    assert mode_line is not None
    assert mode_line.group(1).startswith("hosted mode · shows ")
    assert "live (tier 1)" not in mode_line.group(1)
    legend = t.split('class="db-glyphs"', 1)[1].split("</div>", 1)[0]
    assert ">live<" not in legend


def test_hosted_after_local_never_shows_the_local_prices(
    run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf
) -> None:
    assert "db-lk-close" in page(open_page(run_home, "local", "EXMP"))
    t = page(open_page(run_home, "hosted", "EXMP"))
    assert "db-lk-close" not in t
    assert len(fake_yf.calls) == 1


def test_yahoo_switched_off(run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf) -> None:
    svc(yahoo_on=False)
    t = page(open_page(run_home, "local", "EXMP"))
    assert '<p class="db-unavailable">no data: the Yahoo source is off</p>' in t
    assert fake_yf.calls == []


# --- configured instruments -------------------------------------------------------------------


def test_configured_instrument_by_cik_opens_its_tearsheet(
    run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf, http: FakeHttp
) -> None:
    at = open_page(run_home, "local", "EXFG")
    assert not at.exception
    t = page(at)
    assert "SPY is a configured instrument" in t
    assert "<th>Form</th>" not in t
    assert "db-lk-close" not in t
    assert http.urls() == [lookup.TICKERS_URL]
    assert fake_yf.calls == []
    at.button(key="lk-open-SPY").click().run()
    assert not at.exception
    assert at.query_params["id"] in ("SPY", ["SPY"])
    assert at.session_state["db-keep-id"] == "SPY"
    assert "Example Fund Group" not in page(at)  # Markets, not the lookup page


def test_configured_instrument_by_yahoo_feed_symbol(
    run_home: Run, svc: Callable[..., Lookups], fake_yf: FakeYf
) -> None:
    at = open_page(run_home, "hosted", "exqy")
    assert "EXQY is a configured instrument" in page(at)
    assert at.button(key="lk-open-EXQY").label == "Open EXQY on Markets"
    assert fake_yf.calls == []


def test_no_title_or_self_target_anywhere(run_home: Run, svc: Callable[..., Lookups]) -> None:
    for ticker in ("EXMP", "EXFG"):
        t = page(open_page(run_home, "local", ticker))
        assert 'target="_self"' not in t
        assert re.search(r"<[^>]*\stitle\s*=", t, flags=re.I) is None


# --- the throttle and the cache ---------------------------------------------------------------


def test_throttle_asks_the_user_to_wait(
    run_home: Run, svc: Callable[..., Lookups], monkeypatch: pytest.MonkeyPatch
) -> None:
    at = open_page(run_home, "local")
    t = lookup.Throttle(limit=2)
    at.session_state["db-lk-throttle"] = t
    for ticker in ("EXMP", "EXMQ-B"):
        at.query_params["t"] = ticker
        at.run()
        assert "Looked up live" in page(at)
    at.query_params["t"] = "EXMP"  # cached: does not count
    at.run()
    assert "Looked up live" in page(at)
    at.query_params["t"] = "NOPE"
    at.run()
    assert "new lookups in a minute. Wait" in page(at)


def test_hour_cache_serves_a_repeat(
    run_home: Run, svc: Callable[..., Lookups], http: FakeHttp, fake_yf: FakeYf
) -> None:
    open_page(run_home, "local", "EXMP")
    n_http, n_yf = len(http.calls), len(fake_yf.calls)
    open_page(run_home, "local", "exmp")
    assert (len(http.calls), len(fake_yf.calls)) == (n_http, n_yf)


# --- nothing stored ---------------------------------------------------------------------------


def test_a_store_whose_writes_raise_is_never_written_to(
    run_home: Run, svc: Callable[..., Lookups], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("a lookup wrote to the store")

    at = run_home("local")  # the synthetic store is written here, before the lookup
    monkeypatch.setattr(LocalBackend, "put_bytes", boom)
    monkeypatch.setattr(LocalBackend, "delete", boom)
    at.query_params["t"] = "EXMP"
    at.switch_page(PAGE).run()
    assert not at.exception
    assert "Looked up live" in page(at)


# --- the page's shape -------------------------------------------------------------------------


def test_page_uses_the_standard_layout(run_home: Run, svc: Callable[..., Lookups]) -> None:
    t = page(open_page(run_home, "local", "EXMP"))
    assert '<span class="db-brand">Look up</span>' in t
    assert 'class="db-ct">Look up a company<' in t
    assert '<div class="db-pfoot"><span class="db-mode">local mode · shows ' in t


def test_page_file_has_no_style_and_no_cache_data() -> None:
    src = (REPO / "app" / PAGE).read_text(encoding="utf-8")
    assert "<style" not in src
    assert "cache_data" not in src
    assert "cache_resource" not in src
    comp = (REPO / "app" / "components" / "lookup.py").read_text(encoding="utf-8")
    assert "<style" not in comp
    assert "@st.cache_data" not in comp


def test_every_stylesheet_the_page_renders_is_flat(
    run_home: Run, svc: Callable[..., Lookups], flat_css: Callable[[str], list[str]]
) -> None:
    at = open_page(run_home, "local", "EXMP")
    sheets = [str(m.value) for m in at.markdown if "<style>" in m.value]
    assert sheets
    for css in sheets:
        assert flat_css(css) == []
