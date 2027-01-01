"""MOSPI (India) Consumer Price Index client.

Fetches the headline General All-India Combined CPI as a monthly index-level
series from India's National Statistical Office open API. Callers derive
month-on-month inflation by ``pct_change()`` on the index, which is
base-invariant, so MOSPI's periodic rebasings do not affect the m/m fractions.

**Two bases, one continuous series.** In 2026 MOSPI rebased CPI from base 2012
to base 2024 and moved the live feed to a new endpoint with a new hierarchy:

* **base 2012** — ``getCPIIndex``: the historical series, frozen at 2025-12
  (``group_code=0`` General, ``state_code=99`` All-India, ``sector_code=3``
  Combined). Never updates again.
* **base 2024** — ``getCPIData``: the live series from 2026-01 onward, with
  renumbered codes (All-India is ``state_code=1``) and a division hierarchy
  (the headline index is ``division="CPI (General)"`` with ``group=None``,
  filtered by ``division_code=0``). Request several years together, then
  check that the monthly history is continuous from the splice month.

We keep base 2012 for months through its frozen tail (the anchor, 2025-12,
which base 2024 also carries) and splice the rescaled base-2024 series on top
for months past the anchor — so stored history is unchanged and only new months
are added. See okama-API#50.

Two MOSPI-specific quirks, both handled here:

* **TLS.** ``api.mospi.gov.in`` presents a chain that OpenSSL rejects
  ("self-signed certificate in certificate chain") and needs legacy server
  renegotiation. We mount an adapter with ``OP_LEGACY_SERVER_CONNECT`` and
  disable verification (``verify=False`` / ``CERT_NONE``) — the same workaround as
  MOSPI's own reference client (``nso-india/esankhyiki-mcp``, MIT). The adapter is
  provided by the shared ``_http.legacy_tls_session()`` helper.
* **No key.** The endpoint is keyless (the swagger's Bearer scheme is optional and
  the reference client sends none).

Proxying is chosen per request by ``_http.get(..., use_proxy=True)``: the request
goes through the local HAProxy on the production server when ``PROXY_*`` env vars
are set and the host is not listed in ``no_proxy``, else direct (e.g. tests).
"""

import logging
import math

import pandas as pd
import requests

from okama_macro import _http

info_logger = logging.getLogger('okama_macro.mospi')

CPI_INDEX_URL = 'https://api.mospi.gov.in/api/cpi/getCPIIndex'  # base 2012 (frozen)
CPI_DATA_URL = 'https://api.mospi.gov.in/api/cpi/getCPIData'    # base 2024 (live)
API_TIMEOUT = 60  # seconds
_PAGE_SIZE = 200
# A filtered year contains at most 12 headline records. Keep each request
# within one page even for long histories.
_DATA_PAGE_SIZE = 100
# The India CPI publishes monthly with a ~1.5-month lag. A last month older
# than this many days means the feed stalled (e.g. base 2024 stopped and the
# spliced tail fell back to the frozen 2025-12 anchor) — fail the nightly
# update loudly instead of silently republishing a stale month. See okama-API#50.
_STALE_DAYS = 120
# Fallback anchor when base 2012 returns nothing: the last frozen 2012 month,
# which base 2024 also carries, so the splice can still rescale onto it.
_DEFAULT_ANCHOR = pd.Timestamp('2025-12-01')

# General All-India Combined index on the frozen 2012 base.
_GENERAL_PARAMS_2012 = {
    'base_year': '2012',
    'series': 'Current',
    'state_code': '99',   # All India (base-2012 numbering)
    'sector_code': '3',   # Combined (1 Rural, 2 Urban, 3 Combined)
    'group_code': '0',    # General
    'Format': 'JSON',
}

# General All-India Combined index on the live 2024 base.
_GENERAL_PARAMS_2024 = {
    'base_year': '2024',
    'series': 'Current',
    'division_code': '0',  # CPI (General)
    'month_code': ','.join(str(month) for month in range(1, 13)),
    'state_code': '1',    # All India (base-2024 renumbering)
    'sector_code': '3',   # Combined
    'limit': str(_DATA_PAGE_SIZE),
    'page': '1',
}


def _gateway_error(response: requests.Response) -> bool:
    """An unchanged live CPI request can succeed after this nginx reply."""
    media_type = response.headers.get('Content-Type', '').partition(';')[0]
    return (
        response.status_code == 400
        and media_type.strip().lower() == 'text/html'
        and b'<h1>400 Bad Request</h1>' in response.content
        and b'<center>nginx</center>' in response.content
    )


def _get(
    session: requests.Session, url: str, params: dict[str, str],
) -> requests.Response:
    """Preserve the shared timeout, proxy and bounded retry policy."""
    return _http.get(
        url, params=params, timeout=API_TIMEOUT, session=session,
        use_proxy=True, label='MOSPI CPI request',
        retry_response=_gateway_error if url == CPI_DATA_URL else None,
    )


def _fetch_base_2012(session) -> pd.Series:
    """The frozen base-2012 General All-India Combined index (2013-01 → 2025-12)."""
    records: list[dict] = []
    page = 1
    while True:
        params = {**_GENERAL_PARAMS_2012, 'limit': str(_PAGE_SIZE), 'page': str(page)}
        response = _get(session, CPI_INDEX_URL, params)
        data = response.json().get('data') or []
        if not data:
            break
        records.extend(data)
        page += 1
    records = [r for r in records if r.get('group') == 'General']
    if not records:
        return pd.Series(dtype='float64')
    df = pd.DataFrame(records)
    df['date'] = pd.to_datetime(
        df['year'].astype(int).astype(str) + '-' + df['month'],
        format='%Y-%B',
    )
    s = df.set_index('date')['index'].astype(float)
    return s.sort_index()


def _fetch_base_2024(session: requests.Session, start: pd.Timestamp) -> pd.Series:
    """Read every published headline level from the splice month onward."""
    last_month = pd.Timestamp.today().replace(day=1) - pd.DateOffset(months=1)
    years = range(start.year, last_month.year + 1)
    batch = _DATA_PAGE_SIZE // 12
    levels: list[tuple[pd.Timestamp, float]] = []
    # Keep the newest year with previous years while January is unpublished.
    for end in range(len(years), 0, -batch):
        window = years[max(0, end - batch):end]
        params = {**_GENERAL_PARAMS_2024, 'year': ','.join(map(str, window))}
        page = _get(session, CPI_DATA_URL, params).json()
        rows = page.get('data') or []
        meta = page.get('meta_data') or {}
        if (page.get('statusCode') is not True or not rows
                or meta.get('page') != 1 or meta.get('totalPages') != 1
                or meta.get('totalRecords') != len(rows)):
            raise RuntimeError('MOSPI returned an incomplete CPI page')
        for row in rows:
            if (row['base_year'] != '2024' or row['series'] != 'Current'
                    or row['state'] != 'All India' or row['sector'] != 'Combined'
                    or row['division'] != 'CPI (General)' or row['group'] is not None):
                continue
            date = pd.to_datetime(f"{row['year']}-{row['month']}", format='%Y-%B')
            if date >= start:
                levels.append((date, float(row['index'])))
    if not levels or any(not math.isfinite(v) or v <= 0 for _, v in levels):
        raise RuntimeError('MOSPI returned missing or invalid CPI levels')
    levels.sort()
    dates = pd.DatetimeIndex([date for date, _ in levels])
    expected = pd.date_range(start, dates[-1], freq='MS')
    if dates[-1] > last_month or not dates.equals(expected):
        raise RuntimeError('MOSPI CPI months are missing, duplicated or out of range')
    return pd.Series([value for _, value in levels], index=dates, dtype='float64')


def _splice(old: pd.Series, new: pd.Series) -> pd.Series:
    """Splice the live ``new`` series onto the frozen ``old`` at their overlap.

    ``new`` is rescaled by ``old[anchor] / new[anchor]`` (anchor = latest common
    month) so the two index levels line up; ``old`` is kept through the anchor
    and rescaled ``new`` is appended past it. m/m across the boundary is then the
    base-2024 internal ratio, and ``old``'s stored history is untouched.
    """
    if new.empty:
        return old
    if old.empty:
        return new
    overlap = old.index.intersection(new.index)
    if overlap.empty:
        return old
    anchor = overlap.max()
    factor = old.loc[anchor] / new.loc[anchor]
    rescaled = new * factor
    combined = pd.concat([old[old.index <= anchor], rescaled[rescaled.index > anchor]])
    return combined.sort_index()


def get_general_cpi(session: requests.Session | None = None) -> pd.Series:
    """Return the India General CPI (Combined) index level as a monthly Series.

    The index is a first-of-month ``DatetimeIndex`` named ``date`` sorted
    ascending, with the CPI level as float, spliced across the base-2012 and
    base-2024 feeds (see the module docstring). An empty or incomplete live
    history or a stale latest observation raises ``RuntimeError``.
    """
    if session is None:
        session = _http.legacy_tls_session()
    info_logger.info('Loading India General CPI via MOSPI (base 2012 + base 2024)')
    base_2012 = _fetch_base_2012(session)
    anchor = base_2012.index[-1] if len(base_2012) else _DEFAULT_ANCHOR
    base_2024 = _fetch_base_2024(session, start=anchor)
    s = _splice(base_2012, base_2024)
    s.name = 'INR.INFL'
    lag_days = (pd.Timestamp.today().normalize() - s.index[-1]).days
    if lag_days > _STALE_DAYS:
        raise RuntimeError(
            f'MOSPI CPI series is stale: last month {s.index[-1].date()} is '
            f'{lag_days} days old (limit {_STALE_DAYS}) - the base-2024 feed may '
            f'have moved again; see okama-API#50'
        )
    return s
