"""Offline tests of SOSish (0.2.0): a double of the urllib3 pool serves answers rebuilt from a real 52North server's
(ORC, 2026-12-20; `data/make_fixtures.py`), so ThinSOS's own request and parsing code runs. No test makes a request."""

import copy
import datetime
import json
import pathlib
import socket
import threading
import time
import types
import urllib.parse

import numpy as np
import pandas as pd
import pytest
import urllib3

from thinsos import SOSError, SOSish, core

DATA = pathlib.Path(__file__).parent / 'data'
URL = 'http://sos.example/service'


def load(name):
    return json.loads((DATA / name).read_text())


class Resp:
    def __init__(self, status, body):
        self.status = status
        self.data = body if isinstance(body, bytes) else json.dumps(body).encode()

    def json(self):
        return json.loads(self.data.decode('utf-8'))


class Pool:
    """Answers by request type; `observations` maps an offering to a function of the query giving the answer."""

    def __init__(self, observations=None, availability=None):
        self.availability = availability or load('availability.json')
        self.observations = observations or {}
        self.queries = []

    def request(self, method, url, headers=None):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.queries.append(q)
        if q['request'] == 'GetDataAvailability':
            return Resp(200, self.availability)
        if q['request'] == 'GetFeatureOfInterest':
            return Resp(200, load('foi.json'))
        if q['request'] == 'GetCapabilities':
            return Resp(200, {'version': '2.0.0'})
        answer = self.observations.get(q.get('offering') or q.get('featureOfInterest'))  # SOSish by offering, SOS by foi
        return answer(q) if callable(answer) else Resp(200, {'observations': []})


@pytest.fixture
def pool(monkeypatch):
    p = Pool()
    calls = []

    def fake_session(**kwargs):
        calls.append(kwargs)
        return p

    monkeypatch.setattr(core, 'session', fake_session)
    p.session_calls = calls
    return p


def obs_queries(pool):
    return [q for q in pool.queries if q['request'] == 'GetObservation']


def test_bulk_time_is_each_reading_and_empty_is_served_as_is(pool):
    pool.observations['Discharge.Master@EM140'] = lambda q: Resp(200, load('bulk_EM140.json'))
    df = SOSish(URL).get_observation('Discharge.Master@EM140', '2026-12-17 23:50', '2026-12-18 00:50')
    served = load('bulk_EM140.json')['observations'][0]['result']['values']
    assert isinstance(df['time'].dtype, pd.DatetimeTZDtype) and str(df['time'].dt.tz) == 'UTC'  # unit varies by pandas
    assert [t.strftime('%Y-%m-%dT%H:%M:%S.000Z') for t in df['time']] == [s for s, _v in served]
    assert list(df['result']) == [v for _s, v in served]  # 'EMPTY' passed through
    assert (df['resultTime'] == df['time']).all()  # 0.1.2's bulk resultTime, kept
    assert set(df['uom']) == {'m^3/s'}


def test_single_time_is_the_reading_not_the_answer_time(pool):
    pool.observations['Discharge.Master@EM131'] = lambda q: Resp(200, load('single_EM131.json'))
    df = SOSish(URL).get_observation('Discharge.Master@EM131', '2026-12-20 00:00', '2026-12-20 00:00')
    assert list(df['time']) == [pd.Timestamp('2026-12-20T00:00:00Z')]
    assert list(df['resultTime']) == [pd.Timestamp('2026-12-20T21:18:19.511Z')]  # unchanged from 0.1.2
    assert list(df['result']) == [0.644]


def test_one_reading_reads_the_same_in_both_shapes(pool):
    single = load('single_EM131.json')
    bulk = copy.deepcopy(load('bulk_EM140.json'))
    o = bulk['observations'][0]
    o['featureOfInterest'] = single['observations'][0]['featureOfInterest']
    o['result']['values'] = [['2026-12-20T00:00:00.000Z', 0.644]]
    o['phenomenonTime'] = ['2026-12-20T00:00:00.000Z', '2026-12-20T00:00:00.000Z']
    o['resultTime'] = '2026-12-20T21:18:23.660Z'
    pool.observations['A@EM131'] = lambda q: Resp(200, single)
    pool.observations['B@EM131'] = lambda q: Resp(200, bulk)
    s = SOSish(URL)
    a = s.get_observation('A@EM131', '2026-12-20', '2026-12-20 01:00')
    b = s.get_observation('B@EM131', '2026-12-20', '2026-12-20 01:00')
    assert list(a['time']) == list(b['time'])
    assert list(a['result']) == list(b['result'])


def test_an_answer_mixing_both_shapes_is_read_whole(pool):
    mixed = {'observations': load('bulk_EM140.json')['observations'] + load('single_EM131.json')['observations']}
    pool.observations['M@X'] = lambda q: Resp(200, mixed)
    df = SOSish(URL).get_observation('M@X', '2026-12-17', '2026-12-21', dedupe=False)
    assert len(df) == 8
    assert df['time'].notna().all()


@pytest.mark.parametrize('stamp', ['2026-12-18T00:45:00.000', '2026-12-18T00:45:00+12:00', '2026-12-18 00:45'])
def test_a_stamp_without_z_refuses_the_answer(pool, stamp):
    bulk = load('bulk_EM140.json')
    bulk['observations'][0]['result']['values'][5][0] = stamp
    pool.observations['Discharge.Master@EM140'] = lambda q: Resp(200, bulk)
    with pytest.raises(SOSError, match='without the UTC suffix Z'):
        SOSish(URL).get_observation('Discharge.Master@EM140', '2026-12-17', '2026-12-19')


def test_stamps_with_and_without_fractions_mix(pool):
    bulk = load('bulk_EM140.json')
    bulk['observations'][0]['result']['values'][5][0] = '2026-12-18T00:45:00Z'
    pool.observations['Discharge.Master@EM140'] = lambda q: Resp(200, bulk)
    df = SOSish(URL).get_observation('Discharge.Master@EM140', '2026-12-17', '2026-12-19')
    assert df['time'].iloc[5] == pd.Timestamp('2026-12-18T00:45:00Z')


WANT = 'om:phenomenonTime,2026-12-20T00:00:00Z/2026-12-20T01:00:00Z'


@pytest.mark.parametrize('a, b', [
    ('2026-12-20 00:00', '2026-12-20 01:00'),
    ('2026-12-20T00:00:00Z', '2026-12-20T01:00:00Z'),
    ('2026-12-20T13:00:00+13:00', '2026-12-20T14:00:00+13:00'),
    (pd.Timestamp('2026-12-20 00:00'), pd.Timestamp('2026-12-20 01:00', tz='UTC')),
    (np.datetime64('2026-12-20T00:00'), np.datetime64('2026-12-20T01:00')),
    (datetime.datetime(2026, 12, 20, 13, tzinfo=datetime.timezone(datetime.timedelta(hours=13))),
     datetime.datetime(2026, 12, 20, 1)),
])
def test_every_date_form_gives_one_utc_filter(pool, a, b):
    SOSish(URL).get_observation('Discharge.Master@EM140', a, b)
    assert [q['temporalFilter'] for q in obs_queries(pool)] == [WANT]


def test_an_unknown_date_type_or_one_date_alone_raises(pool):
    s = SOSish(URL)
    with pytest.raises(TypeError, match='from_date must be'):
        s.get_observation('Discharge.Master@EM140', 1766188800, '2026-12-20')
    with pytest.raises(ValueError, match='give both'):
        s.get_observation('Discharge.Master@EM140', to_date='2026-12-20')
    with pytest.raises(ValueError, match='give both'):
        s.get_observation('Discharge.Master@EM140', from_date='2026-12-20')
    assert obs_queries(pool) == []


def test_with_both_dates_an_unlisted_offering_is_requested(pool):
    s = SOSish(URL)
    assert 'New.Label@ZZ1' not in set(s.data_availability.offering)
    s.get_observation('New.Label@ZZ1', '2026-12-20', '2026-12-20 01:00')
    assert [q['offering'] for q in obs_queries(pool)] == ['New.Label@ZZ1']
    with pytest.raises(ValueError, match='not in the availability listing'):
        s.get_observation('New.Label@ZZ1')


def test_without_dates_the_listing_range_is_used(pool):
    SOSish(URL).get_observation('Rainfall.Master@GT187')
    assert [q['temporalFilter'] for q in obs_queries(pool)] == [
        'om:phenomenonTime,2022-05-20T00:00:09Z/2026-11-30T16:00:01Z']


def test_a_window_over_24_years_is_requested_in_contiguous_steps(pool):
    SOSish(URL).get_observation('Discharge.Master@EM131', '1981-04-09 02:45', '2026-11-30 00:15')
    spans = [q['temporalFilter'].split(',')[1].split('/') for q in obs_queries(pool)]
    assert len(spans) == 10
    assert spans[0][0] == '1981-04-09T02:45:00Z' and spans[-1][1] == '2026-11-30T00:15:00Z'
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))


def test_an_empty_window_gives_an_empty_frame(pool):
    df = SOSish(URL).get_observation('Discharge.Master@EM140', '2026-12-20 00:02', '2026-12-20 00:04')
    assert df.empty


@pytest.mark.parametrize('resp, status, match', [
    (Resp(503, b'<html><body>Service Unavailable</body></html>'), 503, 'HTTP 503'),
    (Resp(200, b'<html>not json</html>'), 200, 'not JSON'),
    (Resp(200, {'exceptions': [{'code': 'InvalidParameterValue', 'text': 'offering unknown'}]}), 200,
     "no 'observations'"),
])
def test_server_failures_raise_sos_error_with_status_and_text(pool, resp, status, match):
    pool.observations['Discharge.Master@EM140'] = lambda q: resp
    with pytest.raises(SOSError, match=match) as e:
        SOSish(URL).get_observation('Discharge.Master@EM140', '2026-12-17', '2026-12-19')
    assert e.value.status == status
    assert e.value.text


def test_an_observation_in_neither_shape_raises(pool):
    bad = load('single_EM131.json')
    bad['observations'][0]['result'] = {'uom': 'm^3/s'}
    pool.observations['X@Y'] = lambda q: Resp(200, bad)
    with pytest.raises(SOSError, match='neither the bulk nor the single shape'):
        SOSish(URL).get_observation('X@Y', '2026-12-20', '2026-12-21')


def test_dedupe_false_keeps_both_readings_of_one_stamp(pool):
    bulk = load('bulk_EM140.json')
    values = bulk['observations'][0]['result']['values']
    values.insert(1, [values[0][0], 5.0])  # a second, different value at the first stamp
    pool.observations['Discharge.Master@EM140'] = lambda q: Resp(200, bulk)
    s = SOSish(URL)
    kept = s.get_observation('Discharge.Master@EM140', '2026-12-17', '2026-12-19')
    every = s.get_observation('Discharge.Master@EM140', '2026-12-17', '2026-12-19', dedupe=False)
    assert len(every) == len(kept) + 1
    assert list(every['result'][:2]) == [8.82, 5.0]
    assert kept['result'].iloc[0] == 8.82  # the first, as in 0.1.2


def test_timeout_retries_and_the_response_hook_reach_the_session(pool):
    seen = []
    s = SOSish(URL, timeout=7, retries=1, on_response=lambda r: seen.append(len(r.data)))
    s.get_observation('Discharge.Master@EM140', '2026-12-17', '2026-12-19')
    assert pool.session_calls == [{'max_attempts': 1, 'timeout': 7}]
    assert len(seen) == 2 and all(n > 0 for n in seen)  # the listing and the observation


def test_a_server_that_never_answers_costs_retries_plus_one_attempts():
    """Against a local socket that accepts and never replies (the real urllib3 pool)."""
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(8)
    conns = []
    threading.Thread(target=lambda: [conns.append(srv.accept()[0]) for _ in range(8)], daemon=True).start()
    t0 = time.monotonic()
    with pytest.raises(urllib3.exceptions.MaxRetryError):
        core.session(max_attempts=1, timeout=0.2).request('get', f'http://127.0.0.1:{srv.getsockname()[1]}/')
    assert len(conns) == 2
    assert time.monotonic() - t0 < 3


def test_a_503_with_retry_after_is_returned_at_once():
    """A Retry-After header is not honoured (it could hold a request for hours): one request, the 503 returned."""
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(8)
    seen = []

    def serve():
        for _ in range(4):
            c, _a = srv.accept()
            seen.append(c.recv(4096))
            c.sendall(b'HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\nContent-Length: 2\r\nConnection: close'
                      b'\r\n\r\n{}')  # fmt: skip
            c.close()

    threading.Thread(target=serve, daemon=True).start()
    t0 = time.monotonic()
    resp = core.session(max_attempts=3, timeout=2).request('get', f'http://127.0.0.1:{srv.getsockname()[1]}/')
    assert resp.status == 503 and len(seen) == 1 and time.monotonic() - t0 < 0.9
    with pytest.raises(SOSError, match='HTTP 503'):
        core._read(resp, 'observations')


def test_the_sos_class_reads_a_mixed_answer_without_collapsing_it(pool):
    # 0.2.0's obs_process reads a mixed answer; the SOS class then deduped on phenomenonTime, which the bulk rows lack,
    # and kept 2 of 8 readings (review sos-adapter-code-1, finding D)
    mixed = {'observations': load('bulk_EM140.json')['observations'] + load('single_EM131.json')['observations']}
    pool.observations['EM140'] = lambda q: Resp(200, mixed)
    df = core.SOS(URL).get_observation('EM140', 'Discharge', from_date='2026-12-17', to_date='2026-12-21')
    assert len(df) == 8 and df['time'].notna().all()


def test_a_feature_or_listing_entry_without_its_geometry_or_range_is_kept_without_one(pool):
    foi = load('foi.json')
    foi['featureOfInterest'][0].pop('geometry')
    foi['featureOfInterest'][1]['geometry'] = None
    pool.availability['dataAvailability'][0].pop('phenomenonTime')
    real = Pool.request

    def request(self, method, url, headers=None):
        if 'GetFeatureOfInterest' in url:
            return Resp(200, foi)
        return real(self, method, url, headers)

    pool.request = types.MethodType(request, pool)
    s = SOSish(URL)
    df = s.get_foi()
    assert len(df) == 3 and df['lat'].isna().sum() == 2 and df['lon'].isna().sum() == 2
    assert s.data_availability['fromDate'].isna().sum() == 1 and len(s.data_availability) == 3


def test_errors_are_value_errors_and_dedupe_is_keyword_only(pool):
    assert issubclass(SOSError, ValueError)  # 0.1.2 raised ValueError: an `except ValueError` caller still catches it
    with pytest.raises(TypeError):
        SOSish(URL).get_observation('Discharge.Master@EM140', '2026-12-17', '2026-12-19', False)
