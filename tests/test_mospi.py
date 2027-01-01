"""Tests for the MOSPI (India) CPI data source client
(okama_macro/sources/mospi.py)."""

import calendar

import pandas as pd
import pytest
import requests

from okama_macro.sources import mospi


class FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload
        self.status_code = 200

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        pass


class FakeSession:
    """Routes by endpoint.

    ``getCPIIndex`` (base 2012) returns queued ``index_pages`` in order until an
    empty page. ``getCPIData`` (base 2024) returns the rows registered in
    ``data_by_month`` for the requested years and months, newest first.
    """

    def __init__(self, index_pages=None, data_by_month=None):
        self._index_pages = list(index_pages or [])
        self._data_by_month = data_by_month or {}
        self.calls: list[tuple[str, dict]] = []

    def get(
        self, url: str, params: dict | None = None,
        timeout: int | None = None, **kwargs: object,
    ) -> FakeResponse:
        params = params or {}
        self.calls.append((url, params))
        if url.endswith('getCPIData'):
            months = sorted(self._data_by_month.items(), reverse=True)
            rows = [
                {**row, 'year': str(year), 'month': calendar.month_name[month]}
                for (year, month), group in months
                if str(year) in params['year'].split(',')
                and str(month) in params['month_code'].split(',')
                for row in group
            ]
            return FakeResponse({
                'data': rows, 'statusCode': True, 'msg': 'Data fetched successfully',
                'meta_data': {'page': 1, 'totalPages': 1, 'recordPerPage': 100,
                              'totalRecords': len(rows)},
            })
        payload = self._index_pages.pop(0) if self._index_pages else {'data': []}
        return FakeResponse(payload)


def _row2012(year, month, group='General', index='100.0'):
    return {'baseyear': '2012', 'year': year, 'month': month, 'state': 'All India',
            'sector': 'Combined', 'group': group,
            'subgroup': f'{group}-Overall', 'index': index,
            'inflation': None, 'status': 'F'}


def _row2024(division='CPI (General)', group=None, index='100.0'):
    return {'base_year': '2024', 'series': 'Current', 'state': 'All India',
            'sector': 'Combined', 'division': division, 'group': group,
            'class': None, 'sub_class': None, 'item': None, 'code': None,
            'index': index, 'inflation': None, 'imputation': None}


def test_fetch_base_2012_uses_mospi_limit_and_continues_to_next_page() -> None:
    """MOSPI rejects limits above 200, but its CPI history spans pages."""
    dates = pd.date_range('2010-01-01', periods=201, freq='MS')
    pages = {
        '1': {'data': [_row2012(date.year, date.strftime('%B'), index=str(i))
                       for i, date in enumerate(dates[:200], start=100)]},
        '2': {'data': [_row2012(dates[-1].year, dates[-1].strftime('%B'),
                                index='300.0')]},
        '3': {'data': []},
    }

    class LimitEnforcingSession:
        def __init__(self) -> None:
            self.pages: list[str] = []

        def get(
            self, url: str, params: dict[str, str] | None = None,
            timeout: int | None = None, **kwargs: object,
        ) -> FakeResponse:
            assert params is not None
            assert url == mospi.CPI_INDEX_URL
            assert int(params['limit']) <= 200
            self.pages.append(params['page'])
            return FakeResponse(pages[params['page']])

    session = LimitEnforcingSession()

    series = mospi._fetch_base_2012(session)

    assert len(series) == 201
    assert series.index[0] == pd.Timestamp('2010-01-01')
    assert series.index[-1] == pd.Timestamp('2026-09-01')
    assert session.pages == ['1', '2', '3']


# ---------------------------------------------------------------------------
# _splice — pure function, no wall-clock coupling
# ---------------------------------------------------------------------------

def test_splice_keeps_old_through_anchor_and_appends_rescaled_new():
    old = pd.Series(
        [196.0, 198.0],
        index=pd.to_datetime(['2025-11-01', '2025-12-01']),
    )
    new = pd.Series(
        [104.10, 104.45, 104.57],
        index=pd.to_datetime(['2025-12-01', '2026-01-01', '2026-02-01']),
    )

    s = mospi._splice(old, new)

    # Old side is preserved byte-for-byte up to and including the anchor.
    assert s.loc['2025-11-01'] == 196.0
    assert s.loc['2025-12-01'] == 198.0
    # New months are rescaled onto the old level (factor = 198.0 / 104.10).
    factor = 198.0 / 104.10
    assert s.loc['2026-01-01'] == pytest.approx(104.45 * factor)
    assert s.loc['2026-02-01'] == pytest.approx(104.57 * factor)
    assert list(s.index) == list(pd.to_datetime(
        ['2025-11-01', '2025-12-01', '2026-01-01', '2026-02-01']))


def test_splice_boundary_mom_matches_base_2024_internal_ratio():
    # The whole point: the Jan-2026 m/m must be the base-2024 internal ratio,
    # not a spurious jump from the 198 -> 104 level change.
    old = pd.Series([198.0], index=pd.to_datetime(['2025-12-01']))
    new = pd.Series([104.10, 104.45],
                    index=pd.to_datetime(['2025-12-01', '2026-01-01']))

    s = mospi._splice(old, new)
    mom_jan = s.pct_change().loc['2026-01-01']

    assert mom_jan == pytest.approx(104.45 / 104.10 - 1)


def test_splice_returns_old_when_new_is_empty():
    old = pd.Series([198.0], index=pd.to_datetime(['2025-12-01']))
    empty = pd.Series(dtype='float64')

    s = mospi._splice(old, empty)

    assert list(s.index) == list(old.index)
    assert s.loc['2025-12-01'] == 198.0


# ---------------------------------------------------------------------------
# _fetch_base_2024 — filtered getCPIData history
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _fixed_release_month(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a known publication window for the live feed and staleness checks."""
    monkeypatch.setattr(pd.Timestamp, 'today', lambda: pd.Timestamp('2026-12-31'))


def test_fetch_base_2024_batches_general_indices_from_anchor() -> None:
    start = pd.Timestamp('2025-12-01')
    data = {
        (2025, 11): [_row2024(index='104.01')],  # before the splice
        (2025, 12): [_row2024(index='104.10')],
        (2026, 1): [_row2024(index='104.45')],
        (2026, 2): [_row2024(index='104.57')],
    }
    session = FakeSession(data_by_month=data)

    s = mospi._fetch_base_2024(session, start=start)

    assert list(s.index) == list(pd.to_datetime(
        ['2025-12-01', '2026-01-01', '2026-02-01']))
    assert s.loc['2025-12-01'] == 104.10
    assert s.loc['2026-02-01'] == 104.57
    # Requests carry the base-2024 param shape (renumbered codes, new endpoint).
    url, p = session.calls[0]
    assert url.endswith('getCPIData')
    assert p['base_year'] == '2024'
    assert p['series'] == 'Current'
    assert p['division_code'] == '0'
    assert p['state_code'] == '1'       # All India (renumbered from 99)
    assert p['sector_code'] == '3'      # Combined
    assert p['year'] == '2025,2026'
    assert p['month_code'] == '1,2,3,4,5,6,7,8,9,10,11,12'
    assert len(session.calls) == 1


def test_fetch_base_2024_keeps_only_general_division() -> None:
    start = pd.Timestamp('2026-01-01')
    data = {
        (2026, 1): [
            _row2024(division='Food and beverages', group=None, index='106.9'),
            {**_row2024(), 'sector': 'Rural'},
            {**_row2024(), 'state': 'Delhi'},
            {**_row2024(), 'series': 'Back'},
            _row2024(division='CPI (General)', group=None, index='104.45'),
            _row2024(division='CPI (General)', group='Food', index='999.0'),
        ],
    }
    session = FakeSession(data_by_month=data)

    s = mospi._fetch_base_2024(session, start=start)

    assert len(s) == 1
    assert s.loc['2026-01-01'] == 104.45


# ---------------------------------------------------------------------------
# get_general_cpi — orchestration (2012 pages + 2024 history + splice)
# ---------------------------------------------------------------------------

def _recent_months(n):
    """The n most recent whole months ending last month (always fresh)."""
    last = pd.Timestamp.today().normalize().replace(day=1) - pd.DateOffset(months=1)
    return list(pd.date_range(end=last, periods=n, freq='MS'))


def test_get_general_cpi_splices_2012_history_with_live_2024():
    # base 2012: old history + the Dec-2025 anchor (frozen feed).
    anchor = pd.Timestamp('2025-12-01')
    page = {'data': [
        _row2012(2013, 'December', index='118.7'),
        _row2012(anchor.year, anchor.strftime('%B'), index='198.0'),
        _row2012(2025, 'December', group='Housing', index='185.2'),  # dropped
    ]}
    # base 2024: contiguous anchor -> recent, so the spliced tail is fresh.
    span = pd.date_range(start=anchor, end=_recent_months(1)[-1], freq='MS')
    data = {(d.year, d.month): [_row2024(index=f'{104.0 + i * 0.3:.2f}')]
            for i, d in enumerate(span)}
    session = FakeSession(index_pages=[page], data_by_month=data)

    s = mospi.get_general_cpi(session=session)

    assert s.name == 'INR.INFL'
    # 2012 history preserved on its own level.
    assert s.loc['2013-12-01'] == 118.7
    assert s.loc['2025-12-01'] == 198.0
    # The live 2024 tail is appended past the anchor and reaches a fresh month.
    assert s.index[-1] == span[-1]
    assert s.index[-1] > anchor


def test_get_general_cpi_raises_when_series_is_stale():
    # base 2024 never publishes past the anchor -> spliced tail stuck at Dec 2025.
    anchor = pd.Timestamp('2025-12-01')
    page = {'data': [_row2012(anchor.year, anchor.strftime('%B'), index='198.0')]}
    data = {(anchor.year, anchor.month): [_row2024(index='104.10')]}
    session = FakeSession(index_pages=[page], data_by_month=data)

    with pytest.raises(RuntimeError, match='stale'):
        mospi.get_general_cpi(session=session)


class FlakySession(FakeSession):
    """Times out on the first ``timeouts`` requests, then behaves like FakeSession."""

    def __init__(self, timeouts: int, **kwargs):
        super().__init__(**kwargs)
        self._timeouts = timeouts

    def get(self, url, params=None, timeout=None, **kwargs):
        if self._timeouts:
            self._timeouts -= 1
            self.calls.append((url, params or {}))
            raise requests.ReadTimeout('Read timed out. (read timeout=60)')
        return super().get(url, params=params, timeout=timeout, **kwargs)


def test_fetch_base_2024_retries_a_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single stalled MOSPI response must not fail the whole INR.INFL update."""
    monkeypatch.setattr(mospi._http.time, 'sleep', lambda *a: None)
    data = {(2026, 1): [_row2024(index='101.0')]}
    session = FlakySession(timeouts=1, data_by_month=data)

    s = mospi._fetch_base_2024(session, start=pd.Timestamp('2026-01-01'))

    assert s.tolist() == [101.0]
    assert len(session.calls) == 2
    assert session.calls[0] == session.calls[1]


def test_fetch_base_2012_retries_a_read_timeout(monkeypatch):
    monkeypatch.setattr(mospi._http.time, 'sleep', lambda *a: None)
    page = {'data': [_row2012(2025, 'December', index='200.0')]}
    session = FlakySession(timeouts=1, index_pages=[page])

    s = mospi._fetch_base_2012(session)

    assert s.tolist() == [200.0]


def test_persistent_timeout_fails_after_bounded_attempts(monkeypatch):
    monkeypatch.setattr(mospi._http.time, 'sleep', lambda *a: None)
    session = FlakySession(timeouts=99)

    with pytest.raises(RuntimeError, match='MOSPI'):
        mospi._fetch_base_2024(session, start=pd.Timestamp('2026-01-01'))
    assert len(session.calls) == 3


def test_mospi_requests_ask_for_the_env_proxy(monkeypatch):
    """MOSPI opts into PROXY_* per request, so no_proxy can exempt it."""
    seen = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return FakeResponse({'data': []})

    monkeypatch.setattr(mospi._http, 'get', fake_get)

    mospi._get(object(), mospi.CPI_DATA_URL, {})

    assert seen['use_proxy'] is True


@pytest.mark.parametrize('months', [
    {},
    {(2026, 1): [_row2024()]},  # missing anchor
    {(2025, 12): [_row2024()], (2026, 2): [_row2024()]},  # gap
    {(2025, 12): [_row2024(), _row2024()]},  # duplicate
    {(2025, 12): [_row2024(index='0')]},
    {(2025, 12): [_row2024(index='NaN')]},
])
def test_live_cpi_rejects_unusable_history(months: dict) -> None:
    with pytest.raises(RuntimeError, match='MOSPI'):
        mospi._fetch_base_2024(FakeSession(data_by_month=months),
                               start=pd.Timestamp('2025-12-01'))


def test_live_cpi_rejects_a_truncated_page(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession(data_by_month={(2025, 12): [_row2024()]})
    get = session.get

    def truncated(*args: object, **kwargs: object) -> FakeResponse:
        response = get(*args, **kwargs)
        response.json()['meta_data']['totalRecords'] = 2
        return response

    monkeypatch.setattr(session, 'get', truncated)
    with pytest.raises(RuntimeError, match='MOSPI'):
        mospi._fetch_base_2024(session, start=pd.Timestamp('2025-12-01'))


_GATEWAY_ERROR = (
    b'<html>\r\n<head><title>400 Bad Request</title></head>\r\n<body>\r\n'
    b'<center><h1>400 Bad Request</h1></center>\r\n'
    b'<hr><center>nginx</center>\r\n</body>\r\n</html>\r\n'
)


def _bad_request(body: bytes, content_type: str = 'text/html') -> requests.Response:
    response = requests.Response()
    response.status_code = 400
    response.headers['Content-Type'] = content_type
    response._content = body
    return response


def test_live_cpi_recovers_from_html_400(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mospi._http.time, 'sleep', lambda _: None)
    session = FakeSession(data_by_month={(2025, 12): [_row2024(index='104.10')]})
    get = session.get
    requests_made = []

    def flaky(url: str, **kwargs: object) -> requests.Response | FakeResponse:
        requests_made.append((url, kwargs['params']))
        if len(requests_made) <= 2:
            return _bad_request(_GATEWAY_ERROR)
        return get(url, **kwargs)

    monkeypatch.setattr(session, 'get', flaky)
    series = mospi._fetch_base_2024(session, start=pd.Timestamp('2025-12-01'))
    assert series.tolist() == [104.10]
    assert len(requests_made) == 3
    assert requests_made[0] == requests_made[1] == requests_made[2]


@pytest.mark.parametrize(('url', 'body', 'kind', 'attempts'), [
    (mospi.CPI_DATA_URL, _GATEWAY_ERROR, 'text/html', 3),
    (mospi.CPI_DATA_URL, b'{"error":"Invalid limit"}', 'application/json', 1),
    (mospi.CPI_DATA_URL, b'<html>Invalid query</html>', 'text/html', 1),
    (mospi.CPI_INDEX_URL, _GATEWAY_ERROR, 'text/html', 1),
])
def test_mospi_keeps_bounded_400_policy(
    monkeypatch: pytest.MonkeyPatch, url: str, body: bytes, kind: str, attempts: int,
) -> None:
    monkeypatch.setattr(mospi._http.time, 'sleep', lambda _: None)
    session = FakeSession()
    calls = []

    def failing(endpoint: str, **kwargs: object) -> requests.Response:
        calls.append(endpoint)
        return _bad_request(body, kind)

    monkeypatch.setattr(session, 'get', failing)
    with pytest.raises(RuntimeError, match='400'):
        mospi._get(session, url, {})
    assert calls == [url] * attempts


@pytest.mark.parametrize('published', [False, True])
def test_cpi_rollover_does_not_require_a_published_january(
    monkeypatch: pytest.MonkeyPatch, published: bool,
) -> None:
    """The ninth year may have no levels yet when the December index is current."""
    monkeypatch.setattr(pd.Timestamp, 'today', lambda: pd.Timestamp('2033-02-01'))
    end = '2033-01-01' if published else '2032-12-01'
    expected = pd.date_range('2025-12-01', end, freq='MS')
    data = {(date.year, date.month): [_row2024()] for date in expected}
    session = FakeSession(data_by_month=data)

    series = mospi._fetch_base_2024(session, start=pd.Timestamp('2025-12-01'))

    assert series.index.equals(expected)
    assert len(session.calls) == 2
    requested = [params['year'].split(',') for _, params in session.calls]
    assert all(len(batch) <= 8 for batch in requested)
    assert sorted(year for batch in requested for year in batch) == [
        '2025', '2026', '2027', '2028', '2029', '2030', '2031', '2032', '2033',
    ]


def test_get_general_cpi_rejects_empty_feeds() -> None:
    with pytest.raises(RuntimeError, match='MOSPI'):
        mospi.get_general_cpi(session=FakeSession())


def test_live_cpi_mixed_failures_share_one_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mospi._http.time, 'sleep', lambda _: None)
    session = FakeSession()
    unavailable = requests.Response()
    unavailable.status_code = 503
    errors = iter([requests.ReadTimeout(), _bad_request(_GATEWAY_ERROR), unavailable])

    def failing(url: str, **kwargs: object) -> requests.Response:
        failure = next(errors)
        if isinstance(failure, requests.ReadTimeout):
            raise failure
        return failure

    monkeypatch.setattr(session, 'get', failing)
    with pytest.raises(RuntimeError, match='503'):
        mospi._get(session, mospi.CPI_DATA_URL, {})
