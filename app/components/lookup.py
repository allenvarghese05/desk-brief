"""The Look up page's parts (card T75, ruling P-028): the shared service, the search box and the
result's markup.

* :func:`service`: one :class:`deskbrief.lookup.Lookups` per process (``st.cache_resource``),
  built on one ``DefaultHttpClient(config.sources)``, so every session shares the source rate
  limiters and the lookup caches (the day cache of the SEC ticker list and the hour cache of
  results live in ``Lookups``, never in the page file: the page test requires every
  ``st.cache_data`` under ``app/pages`` to be keyed on the store's data version).
* :func:`throttle`: the session's :class:`deskbrief.lookup.Throttle`.
* :func:`search_box`: a select box whose suggestions are the SEC list's tickers and names; any
  other text can be typed too, and ``?t=`` in the URL opens a lookup.
* the result's markup: :func:`live_line`, :func:`company_html`, :func:`close_html`,
  :func:`filings_html` and :func:`bars_frame` (the daily chart's bars). A failed source shows
  its own "no data" line, never a zero. The filings list is the lookup's own: form, filed date
  and a link to the filing index. It shows no insider or holder line (those come from the store,
  which a lookup never reads).

No CSS of its own: the shared classes in ``app/theme.py`` and ``kit.PAGE_CSS`` draw it.
"""

from __future__ import annotations

import os
from html import escape

import pandas as pd
import streamlit as st
from app.components.data import BAR_COLUMNS
from app.components.values import Provenance, value_cell

from deskbrief import lookup
from deskbrief.config import Config
from deskbrief.lookup import Bar, Company, LookupResult, Lookups, Throttle
from deskbrief.sources.edgar import index_url
from deskbrief.sources.http import DefaultHttpClient
from deskbrief.timeutil import to_et

SEARCH_KEY = "lk-q"
THROTTLE_KEY = "db-lk-throttle"
URL_PARAM = "t"
SEP = " · "
SEARCH_HINT = "Type a ticker or a company name, e.g. EXMP"


@st.cache_resource(show_spinner=False)
def _service(path: str, _config: Config) -> Lookups:
    """One service per config file, for the life of the process."""
    return Lookups(_config, DefaultHttpClient(_config.sources))


def service(config: Config) -> Lookups:
    path = os.environ.get("DESKBRIEF_CONFIG") or "config.yaml"
    return _service(path, config)


def throttle() -> Throttle:
    """This session's throttle (10 new lookups a minute)."""
    t = st.session_state.get(THROTTLE_KEY)
    if not isinstance(t, Throttle):
        t = Throttle()
        st.session_state[THROTTLE_KEY] = t
    return t


def option(c: Company) -> str:
    return f"{c.ticker}{SEP}{c.name}"


def ticker_of(choice: str) -> str:
    """The ticker part of a suggestion (``EXMP · Example Corp``), or the typed text."""
    return choice.split(SEP, 1)[0].strip()


def search_box(svc: Lookups, *, disabled: bool) -> str:
    """The search box; returns the text to look up ("" for none). A pick or a typed ticker is
    kept in the URL as ``?t=``, so a reload or a shared link repeats the lookup."""
    companies = {} if disabled else (svc.ticker_list() or {})
    options = [option(c) for c in companies.values()]
    choice = st.selectbox(
        "Ticker",
        options,
        index=None,
        placeholder=SEARCH_HINT,
        accept_new_options=True,
        disabled=disabled,
        key=SEARCH_KEY,
        label_visibility="collapsed",
    )
    if choice:
        text = ticker_of(str(choice))
        st.query_params[URL_PARAM] = text
        return text
    wanted = st.query_params.get(URL_PARAM, "")
    return str(wanted).strip()


# ---------------------------------------------------------------------------------------------
# the result's markup
# ---------------------------------------------------------------------------------------------


def _and(names: tuple[str, ...]) -> str:
    return " and ".join(names) if len(names) < 3 else ", ".join(names[:-1]) + f" and {names[-1]}"


def live_line(r: LookupResult) -> str:
    """The one line above a result: where it came from, when, and that nothing checked it."""
    when = f"{to_et(r.looked_up_at):%a %d %b %H:%M} ET"
    return (
        f'<p class="db-note db-lk-live">Looked up live from {escape(_and(r.sources))} at '
        f"{escape(when)}. Not part of the morning run; no checks applied.</p>"
    )


def company_html(c: Company) -> str:
    exchange = escape(c.exchange) if c.exchange else "exchange not listed"
    return (
        f'<p><span class="db-xname">{escape(c.name)}</span> '
        f'<span class="db-id">{escape(c.ticker)}</span></p>'
        f'<p class="db-note">{exchange} · CIK {escape(c.cik)} · from the SEC\'s company list</p>'
    )


def no_data(reason: str) -> str:
    return f'<p class="db-unavailable">no data: {escape(reason)}</p>'


def close_provenance(bar: Bar) -> Provenance:
    """A looked-up close: tier 2, source yahoo, as of its bar date (00:00 ET)."""
    return Provenance(
        source=lookup.YAHOO,
        tier=lookup.CLOSE_TIER,
        as_of=f"{bar.day:%a %d %b}",
        field="daily close",
        hover=f"{bar.day:%a %d %b %Y}, bar dated 00:00 ET",
    )


def close_html(r: LookupResult) -> str:
    """The latest completed daily close, or why there is none."""
    if r.prices_note:
        return f'<p class="db-note">{escape(r.prices_note)}</p>'
    if r.prices_error or not r.bars:
        return no_data(r.prices_error or "no completed daily close")
    last = r.bars[-1]
    fig = value_cell(f"{last.close:,.2f}", close_provenance(last))
    return f'<div class="db-kpi-value db-lk-close">{fig}</div>'


def filings_html(r: LookupResult) -> str:
    """The lookup's own list of recent filings: form (a link to the filing index on EDGAR),
    filed date and period. Three columns, so it fits a phone without scrolling."""
    if r.filings_error:
        return no_data(r.filings_error)
    if not r.filings:
        return '<p class="db-note">SEC EDGAR lists no recent filings for this company.</p>'
    rows = "".join(
        f'<tr><td><a href="{escape(index_url(r.company.cik, f.accession))}" target="_blank" '
        f'rel="noopener noreferrer">{escape(f.form)}</a></td><td>{f.filed:%d %b %Y}</td>'
        f"<td>{f'{f.period:%d %b %Y}' if f.period else ''}</td></tr>"
        for f in r.filings
    )
    return (
        '<table class="db-table"><thead><tr><th>Form</th><th>Filed</th><th>Period</th></tr>'
        f"</thead><tbody>{rows}</tbody></table>"
        '<p class="db-note">Each form opens its filing index on SEC EDGAR.</p>'
    )


def bars_frame(r: LookupResult) -> pd.DataFrame:
    """The result's bars in the chart component's shape (``data.BAR_COLUMNS``)."""
    if not r.bars:
        return pd.DataFrame(columns=list(BAR_COLUMNS))
    df = pd.DataFrame(
        {
            "d": pd.to_datetime([b.day for b in r.bars]),
            "open": [b.open for b in r.bars],
            "high": [b.high for b in r.bars],
            "low": [b.low for b in r.bars],
            "close": [b.close for b in r.bars],
            "volume": [b.volume for b in r.bars],
            "tier": lookup.CLOSE_TIER,
            "source": lookup.YAHOO,
            "field": lookup.CLOSE_FIELD,
            "unit": "",
            "interval": "1d",
        }
    )
    for col in ("open", "high", "low", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df[list(BAR_COLUMNS)]
