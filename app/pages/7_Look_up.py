"""Look up (card T75, ruling P-028): any US-listed company by ticker, live and on demand.

The page template's blocks: the search box, then for a found company one line saying where the
result came from ("Looked up live from ... Not part of the morning run; no checks applied."),
the company (name, exchange, CIK), the latest daily close with a daily chart, and its recent
filings; then the page footer with the display mode and the glyph legend.

Nothing here is stored: a lookup never writes to the store, never runs in a job, and gets no
sigma, ranking, cross-check or note. The service, its caches and the throttle are in
``deskbrief.lookup`` and ``app/components/lookup.py``. A configured instrument is not looked
up: a button opens its tearsheet and Company section on Markets in this session
(``st.switch_page``, as Macro does). Hosted mode shows filings, and no looked-up prices until
``lookup.HOSTED_LOOKUP_PRICES`` is turned on.
"""

from __future__ import annotations

import sys
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import streamlit as st  # noqa: E402
from app import Home  # noqa: E402
from app.components import chart, macro  # noqa: E402
from app.components import kit as _kit  # noqa: E402
from app.components import lookup as ui  # noqa: E402

from deskbrief.lookup import LookupResult, Notice  # noqa: E402


def _html(body: str) -> None:
    st.markdown(body, unsafe_allow_html=True)


def _open(iid: str) -> None:
    """Open ``iid`` on Markets in this session (no browser reload, no ``target="_self"``)."""
    st.session_state[macro.MARKETS_KEEP_ID] = iid
    st.switch_page(Home.pages()[0], query_params={"id": iid})


ctx = _kit.context("Look up")
svc = ui.service(ctx.config)
setup = svc.setup_notice()

with _kit.card("lk-search", "Look up a company", "Any company on the SEC's list, by ticker"):
    text = ui.search_box(svc, disabled=setup is not None)
    if setup is not None:
        _html(f'<p class="db-note">{escape(setup.text)}</p>')

outcome: LookupResult | Notice | None = None
if setup is None and text:
    outcome = svc.lookup(text, ctx.mode, ui.throttle())

if isinstance(outcome, Notice):
    _html(f'<p class="db-note">{escape(outcome.text)}</p>')
elif isinstance(outcome, LookupResult) and outcome.configured is not None:
    iid = outcome.configured
    with _kit.card("lk-configured", "Company"):
        _html(ui.company_html(outcome.company))
        _html(
            f'<p class="db-note">{escape(iid)} is a configured instrument: its tearsheet and '
            "Company section are on Markets.</p>"
        )
        if st.button(f"Open {iid} on Markets", key=f"lk-open-{iid}"):
            _open(iid)
elif isinstance(outcome, LookupResult):
    r = outcome
    _html(ui.live_line(r))
    with _kit.card("lk-company", "Company"):
        _html(ui.company_html(r.company))
    price_note = "" if r.prices_note else "Yahoo · delayed daily bars; today's is left out"
    with _kit.card("lk-price", "Daily close", price_note):
        _html(ui.close_html(r))
        bars = ui.bars_frame(r)
        if not bars.empty:
            chart.price_panel(bars, name=r.company.ticker, last=None, key="lk-tv")
    filings_note = f"SEC EDGAR · the {len(r.filings)} newest" if r.filings else "SEC EDGAR"
    with _kit.card("lk-filings", "Recent filings", filings_note):
        _html(ui.filings_html(r))

_kit.page_footer(ctx)
