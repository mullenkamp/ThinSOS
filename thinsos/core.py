# -*- coding: utf-8 -*-
"""
Created on Mon Apr 22 09:39:12 2019

@author: michaelek
"""
import datetime
import logging
import urllib3
from urllib3.util import Retry, Timeout
# import requests
import numpy as np
import pandas as pd
from time import sleep
import urllib.parse

logger = logging.getLogger(__name__)

# GetObservation windows longer than this are split into steps of WINDOW_STEP (0.2.0: plain day steps, as pandas 3
# refuses the old '60M' alias)
LONG_WINDOW = pd.Timedelta(days=366 * 24)
WINDOW_STEP = pd.Timedelta(days=1826)

#############################################################
### Errors


class SOSError(ValueError):
    """A request the server refused, or answered with a body ThinSOS cannot read (not JSON, an exception report, a
    stamp without its UTC ``Z``, an observation in neither shape). ``status`` is the HTTP status (None when the error is
    in the body's content) and ``text`` the start of the body. A ``ValueError``, as 0.1.2's errors were, so a caller's
    ``except ValueError`` still catches it."""

    def __init__(self, message, status=None, text=None):
        super().__init__(message)
        self.status = status
        self.text = text


#############################################################
### Functions


def session(max_pool_connections: int = 10, max_attempts: int=3, timeout: int=120):
    """
    Function to setup a urllib3 pool manager for url downloads.

    Parameters
    ----------
    max_pool_connections : int
        The number of simultaneous connections for the S3 connection.
    max_attempts: int
        The number of retries after a failed attempt: connection errors and read timeouts. An HTTP error status is
        returned at once, a 503 with a Retry-After header included (0.2.0: the header is not honoured, as it could
        hold a request for hours).
    timeout: int
        The timeout in seconds.

    Returns
    -------
    Pool Manager object
    """
    timeout = urllib3.util.Timeout(timeout)
    retries = Retry(
        total=max_attempts,
        backoff_factor=1,
        status_forcelist=(),
        respect_retry_after_header=False,
        )
    http = urllib3.PoolManager(num_pools=max_pool_connections, timeout=timeout, retries=retries)

    return http


def foi_parse(foi_dict):
    """
    A feature as ``identifier``, ``name``, ``lat`` and ``lon`` (the server gives the point latitude first). A feature
    without a usable geometry (none, null, or not two coordinates) gets ``lat``/``lon`` NaN (0.2.0; one such feature
    used to stop the whole list).
    """
    foi_dict1 = foi_dict.copy()
    if isinstance(foi_dict1.get('identifier'), dict):
        foi_dict1.update({'identifier': foi_dict1['identifier']['value']})
    geom = foi_dict1.pop('geometry', None)
    coords = geom.get('coordinates') if isinstance(geom, dict) else None
    if isinstance(coords, (list, tuple)) and len(coords) == 2:
        foi_dict1.update({'lat': coords[0], 'lon': coords[1]})
    else:
        foi_dict1.update({'lat': float('nan'), 'lon': float('nan')})

    return foi_dict1


def obs_parse_iter(obs_dict):
    """One observation in the single-measurement shape (``result: {uom, value}``), which 52North serves when a
    window holds one reading. ``time`` is the reading's time (``phenomenonTime``); ``resultTime`` stays the server's
    answer time, as in 0.1.2."""
    obs_dict1 = obs_dict.copy()
    obs_dict2 = foi_parse(obs_dict['featureOfInterest'])
    obs_dict1.update(obs_dict2)
    obs_dict1.pop('featureOfInterest')
    # obs_dict1.pop('phenomenonTime')

    pt = obs_dict1.get('phenomenonTime')
    if not isinstance(pt, str):  # an interval has no single reading time
        raise SOSError(f'a single measurement whose phenomenonTime is not one instant: {pt!r}')
    obs_dict1.update({'time': pt, 'result': obs_dict1['result']['value'], 'uom': obs_dict1['result']['uom']})

    return obs_dict1


def obs_parse_bulk(obs_dict):
    """One observation in the bulk shape (``result: {fields, values}``). ``time`` is each reading's time; so is
    ``resultTime``, as in 0.1.2 (kept for compatibility: in the single shape ``resultTime`` is the answer time, so read
    ``time``)."""
    obs_dict1 = obs_dict.copy()
    obs_dict2 = foi_parse(obs_dict['featureOfInterest'])
    obs_dict1.update(obs_dict2)
    obs_dict1.pop('featureOfInterest')

    obs_dict1['uom'] = obs_dict1['result']['fields'][1]['uom']
    values = obs_dict1['result']['values']
    obs_dict1.pop('phenomenonTime')
    obs_dict1.pop('result')

    lst1 = []
    for v in values:
        new_dict1 = obs_dict1.copy()
        new_dict1.update({'time': v[0], 'resultTime': v[0], 'result': v[1]})
        lst1.append(new_dict1)

    return lst1


def utc_stamps(stamps):
    """Served stamps as UTC times. Every stamp must end in ``Z``: a stamp without it is in an unknown zone, so the whole
    answer is refused (``SOSError``). Stamps with and without fractional seconds may be mixed."""
    s = pd.Series(stamps, dtype=object).astype(str)
    bad = ~s.str.endswith('Z')
    if bad.any():
        msg = f'{int(bad.sum())} stamp(s) without the UTC suffix Z, e.g. {s[bad].iloc[0]!r}'
        raise SOSError(msg)
    return pd.to_datetime(s, utc=True, format='ISO8601')


def obs_process(obs_list):
    """The observations of one GetObservation answer as one DataFrame. Each observation is parsed by its own shape, so
    an answer mixing the bulk and the single shape is read whole. ``time`` (UTC) is each reading's time in both shapes;
    ``result`` holds the values as served (``'EMPTY'`` included); ``uom`` is per row."""
    lst1 = []
    for j in obs_list:
        if not isinstance(j, dict):
            continue
        res = j.get('result')
        if isinstance(res, dict) and 'values' in res:
            lst1.extend(obs_parse_bulk(j))
        elif isinstance(res, dict) and 'value' in res:
            lst1.append(obs_parse_iter(j))
        else:
            keys = sorted(res) if isinstance(res, dict) else type(res).__name__
            raise SOSError(f'an observation in neither the bulk nor the single shape (result: {keys})')

    df1 = pd.DataFrame(lst1)
    if df1.empty:
        return df1
    df1['time'] = utc_stamps(df1['time'])
    df1['resultTime'] = pd.to_datetime(df1['resultTime'], utc=True, format='ISO8601')
    if 'phenomenonTime' in df1:
        df1['phenomenonTime'] = pd.to_datetime(df1['phenomenonTime'], utc=True, format='ISO8601')

    return df1


def utc_naive(d, name='date'):
    """A request date as a naive UTC Timestamp. Accepts a str (naive means UTC; ``Z`` or an offset is converted), a
    Timestamp, a datetime or a datetime64; anything else raises ``TypeError`` (0.1.2 silently used the listing's range
    for a non-string)."""
    if not isinstance(d, (str, pd.Timestamp, datetime.datetime, np.datetime64)):
        raise TypeError(f'{name} must be a str, Timestamp, datetime or datetime64, not {type(d).__name__}')
    ts = pd.Timestamp(d)
    if pd.isna(ts):
        raise ValueError(f'{name} is not a time: {d!r}')
    if ts.tzinfo is not None:
        ts = ts.tz_convert('UTC').tz_localize(None)
    return ts


def _read(resp, key):
    """The ``key`` member of a JSON answer, or ``SOSError``: an HTTP error, a body that is not JSON, or JSON without
    ``key`` (52North answers some failures with HTTP 200 and an exception report)."""
    data = resp.data or b''
    text = data[:2000].decode('utf-8', 'replace')
    if resp.status != 200:
        raise SOSError(f'HTTP {resp.status}: {text[:300]}', resp.status, text)
    try:
        js = resp.json()
    except ValueError as e:  # JSONDecodeError and UnicodeDecodeError
        raise SOSError(f'the answer is not JSON: {text[:300]}', resp.status, text) from e
    if not isinstance(js, dict) or key not in js:
        raise SOSError(f'the answer has no {key!r} (an exception report?): {text[:300]}', resp.status, text)
    return js[key]


#def send_request(body, url, token):
#    """
#    Sends a request to a SOS using POST method.
#
#    Parameters
#    -----------
#    body : dict
#        body of the request.
#    token: str
#        Authorization Token for an existing SOS.
#    url: str
#        URL to the endpoint where the SOS can be accessed
#
#    Returns
#    -------
#    requests response
#        Server response to response formatted as JSON
#    """
#
#
##    headers = {'Authorization': str(token), 'Accept': 'application/json'}
#    body.update({'responseFormat': 'application/json'})
##    response = requests.post(url, headers=headers, data=body)
#    response = requests.get(url, params=body)
#
#    response.raise_for_status()  # raise HTTP errors
#
#    return response


######################################
### Main class


class SOS(object):
    """
    SOS class specifically for 52 North SOS. Initialised with a url string.
    """
    def __init__(self, url, token=''):
        """

        """
        self.url = url
        self.token = str(token)
        self.headers = {'Authorization': str(token), 'Accept': 'application/json'}
        self.body_base = {"service": "SOS", "version": "2.0.0"}
        self._session = session()
        self.capabilities = self.get_capabilities()
        self.data_availability = self.get_data_availability()


    def _url_convert(self, body):
        """
        Sends a request to a SOS using GET method.

        Parameters
        -----------
        body : dict
            body of the request.
        url: str
            URL to the endpoint where the SOS can be accessed

        Returns
        -------
        requests response
            Server response to response formatted as JSON
        """
        # new_body = [k+'='+body[k] for k in body]
        new_body = urllib.parse.urlencode(body, quote_via=urllib.parse.quote)

        if self.url.endswith('/'):
            url = self.url[:-1]
        else:
            url = self.url

        new_url = url + '/?' + new_body

        return new_url


    def filters(self, foi=None, procedure=None, observed_property=None, from_date=None, to_date=None):
        """

        """
        da1 = self.data_availability.copy()
        body = self.body_base.copy()

        if isinstance(foi, str):
            da1 = da1[da1.featureOfInterest == foi]
            if da1.empty:
                raise ValueError('foi does not exist')
            body.update({'featureOfInterest': foi})
        if isinstance(observed_property, str):
            da1 = da1[da1.observedProperty == observed_property]
            if da1.empty:
                raise ValueError('observedProperty does not exist')
            body.update({'observedProperty': observed_property})
        if isinstance(procedure, str):
            da1 = da1[da1.procedure == procedure]
            if da1.empty:
                raise ValueError('procedure does not exist')
            body.update({'procedure': procedure})
        if self.request == 'GetObservation':
            if isinstance(from_date, str):
                from_date1 = pd.Timestamp(from_date).isoformat() + 'Z'
            else:
                from_date1 = da1.fromDate.min().strftime('%Y-%m-%dT%H:%M:%SZ')
            if isinstance(to_date, str):
                to_date1 = pd.Timestamp(to_date).isoformat() + 'Z'
            else:
                to_date1 = da1.toDate.min().strftime('%Y-%m-%dT%H:%M:%SZ')

#            tf = {"temporalFilter": {
#                    "during": {
#                        "ref": "om:phenomenonTime",
#                        "value": [
#                            from_date1,
#                            to_date1
#                            ]
#                        }
#                    }
#                }
            tf = {"temporalFilter": "om:phenomenonTime," + from_date1 + '/' + to_date1}
            body.update(tf)
#        if isinstance(bbox, list):
#            sf = {'spatialFilter': {
#                    'bbox': {
#                            "ref": "om:featureOfInterest/sams:SF_SpatialSamplingFeature/sams:shape",
#                            'lowerCorner': bbox[0],
#                            'upperCorner': bbox[1]
#                            }
#                    }
#                }
#            body.update(sf)

        return body



    def get_capabilities(self, level='all'):
        """
        Retrives the capabilites of an existing SOS, formatted as JSON.

        Parameters
        ----------
        level: str
            Level of details in the capabilities of an SOS. Possible values: 'service', 'content', 'operations', 'all', and 'minimal'.

        Returns
        -------
        Capabilities of an SOS formatted as JSON
        """

        # classified level of detail based by requesting selected sections
        section_levels = {"service": [
            "ServiceIdentification", "ServiceProvider"
            ],
            "content": ["Contents"],
            "operations": ["OperationsMetadata"],
            "all": [
                "ServiceIdentification",
                "ServiceProvider",
                "OperationsMetadata",
                "FilterCapabilities",
                "Contents"
            ]
        }

        # Test for valid values for 'level' parameter:
        valid_levels = ['service', 'content', 'operations', 'all', 'minimal']
        if level in valid_levels:  # if parameter is in valid_levels

            if level != 'minimal':
                request_body = {"request": "GetCapabilities",
                                "sections": ','.join(section_levels[level])
                                }
            else:  # for level 'minimal'
                request_body = {"request": "GetCapabilities",
                                }

            body = self.body_base.copy()
            body.update(request_body)

            new_url = self._url_convert(body)

            resp = self._session.request('get', new_url, headers=self.headers)

            if resp.status != 200:
                raise ValueError(resp.json())

            return resp.json()

        else: # When no level input value matches
            print('--->> Error: The value for the "level" parameter is not valid!!')
            print("------>>> Valid values are: 'service', 'content', 'operations', 'all', and 'minimal'")
            return None


    def get_data_availability(self, foi=None, procedure=None, observed_property=None):
        """

        """
        if (foi is None) & (procedure is None) & (observed_property is None):
            body = self.body_base.copy()
        else:
            body = self.filters(foi, procedure, observed_property)
        body.update({'request': 'GetDataAvailability'})

        new_url = self._url_convert(body)

        resp = self._session.request('get', new_url, headers=self.headers)

        if resp.status != 200:
            raise ValueError(resp.json())

        json1 = resp.json()['dataAvailability']

        df1 = pd.DataFrame(json1)
        df1[['fromDate', 'toDate']] = pd.DataFrame(df1['phenomenonTime'].values.tolist(), columns=['fromDate', 'toDate'])
        df1.fromDate = pd.to_datetime(df1.fromDate)
        df1.toDate = pd.to_datetime(df1.toDate)

        return df1.drop('phenomenonTime', axis=1)


    def get_foi(self, foi=None, bbox=None):
        """

        """
        if (foi is None):
            body = self.body_base.copy()
        else:
            body = self.filters(foi)
        body.update({'request': 'GetFeatureOfInterest'})

        new_url = self._url_convert(body)

        resp = self._session.request('get', new_url, headers=self.headers)

        if resp.status != 200:
            raise ValueError(resp.json())

        json1 = resp.json()['featureOfInterest']

        lst1 = [foi_parse(j) for j in json1 if isinstance(j, dict)]
        df1 = pd.DataFrame(lst1)

        ## bbox select
        if isinstance(bbox, list):
            df1 = df1[(df1.lon >= bbox[0][0]) & (df1.lat >= bbox[0][1]) & (df1.lon <= bbox[1][0]) & (df1.lat <= bbox[1][1])].copy()

        return df1


    def get_observation(self, foi, observed_property, procedure=None, from_date=None, to_date=None, retries=5):
        """

        """
        ### Chunk up the requests for the sake of the source server
        da1 = self.data_availability.copy()
        da1 = da1[(da1.featureOfInterest == foi) & (da1.observedProperty == observed_property)].iloc[0]

        if isinstance(from_date, str):
            from_date1 = pd.Timestamp(from_date)
        else:
            from_date1 = da1.fromDate.tz_localize(None)
        if isinstance(to_date, str):
            to_date1 = pd.Timestamp(to_date)
        else:
            to_date1 = da1.toDate.tz_localize(None)

        # 0.2.0: 5-year day steps (pandas 3 refuses '60M'), as SOSish
        edges = [from_date1]
        if to_date1 - from_date1 >= LONG_WINDOW:
            while edges[-1] + WINDOW_STEP < to_date1:
                edges.append(edges[-1] + WINDOW_STEP)
        edges.append(to_date1)
        dr2 = [str(d) for d in edges]

        ### Iterate through each date range
        self.request = 'GetObservation'

        df_list = []
        for i, d in enumerate(dr2[:-1]):
            logger.debug('GetObservation %s %s %s/%s', foi, observed_property, d, dr2[i + 1])
            from1 = d
            to1 = dr2[i+1]

            body = self.filters(foi, procedure, observed_property, from1, to1)
            body.update({'request': 'GetObservation'})

            new_url = self._url_convert(body)

            resp = self._session.request('get', new_url, headers=self.headers)

            if resp.status != 200:
                raise ValueError(resp.json())

            json1 = resp.json()['observations']

            if json1:
                df1 = obs_process(json1)
                df_list.append(df1)

        if df_list:
            big_df1 = pd.concat(df_list, ignore_index=True)
            # 0.2.0: on `time`, the reading's time in both shapes (0.1.2 keyed on phenomenonTime when any single-shape
            # row was present, which collapsed the bulk rows of a mixed answer)
            big_df = big_df1.drop_duplicates('time')
        else:
            big_df = pd.DataFrame()

        return big_df

#####################################################
### Crappy non-standard SOS service by ORC...


class SOSish(object):
    """
    SOS class for 52North SOS servers that are reached by offering (Aquarius's ``<Parameter>.<Label>@<Location>``).
    Initialised with a url string; constructing it makes one GetDataAvailability request (``data_availability``).

    Parameters
    ----------
    url : str
        The service endpoint.
    timeout : float
        Seconds per request attempt (connect and read).
    retries : int
        Retries after a failed attempt (connection errors and read timeouts; an HTTP error status is not retried). A
        server that accepts and never answers costs (retries + 1) x timeout plus the backoff.
    on_response : callable or None
        Called with each urllib3 response (for counting requests and bytes).
    """
    def __init__(self, url, extra_params={"service": "SOS", "version": "2.0.0"}, token='', timeout=120, retries=3,
                 on_response=None):
        """

        """
        self.url = url
        self.token = str(token)
        self.headers = {'Authorization': str(token), 'Accept': 'application/json'}
        self.body_base = extra_params
        self.on_response = on_response
        self._session = session(max_attempts=retries, timeout=timeout)
        self.data_availability = self.get_data_availability()

    def _get(self, body, key):
        """One GET request; the answer's ``key`` member (``_read``)."""
        resp = self._session.request('get', self._url_convert(body), headers=self.headers)
        if self.on_response is not None:
            self.on_response(resp)
        return _read(resp, key)


    def _url_convert(self, body):
        """
        Sends a request to a SOS using GET method.

        Parameters
        -----------
        body : dict
            body of the request.
        url: str
            URL to the endpoint where the SOS can be accessed

        Returns
        -------
        requests response
            Server response to response formatted as JSON
        """
        new_body = urllib.parse.urlencode(body, quote_via=urllib.parse.quote)

        if self.url.endswith('/'):
            url = self.url[:-1]
        else:
            url = self.url

        new_url = url + '/?' + new_body

        return new_url


    def filters(self, offering=None, from_date=None, to_date=None):
        """

        """
        da1 = self.data_availability.copy()
        body = self.body_base.copy()

        if isinstance(offering, str):
            da1 = da1[da1.offering == offering]
            if da1.empty:
                raise ValueError('offering does not exist')
            body.update({'offering': offering})
        if self.request == 'GetObservation':
            if isinstance(from_date, str):
                from_date1 = pd.Timestamp(from_date).isoformat() + 'Z'
            else:
                from_date1 = da1.fromDate.min().strftime('%Y-%m-%dT%H:%M:%SZ')
            if isinstance(to_date, str):
                to_date1 = pd.Timestamp(to_date).isoformat() + 'Z'
            else:
                to_date1 = da1.toDate.min().strftime('%Y-%m-%dT%H:%M:%SZ')

#            tf = {"temporalFilter": {
#                    "during": {
#                        "ref": "om:phenomenonTime",
#                        "value": [
#                            from_date1,
#                            to_date1
#                            ]
#                        }
#                    }
#                }
            tf = {"temporalFilter": "om:phenomenonTime," + from_date1 + '/' + to_date1}
            body.update(tf)

        return body


    def get_data_availability(self, foi=None, procedure=None, observed_property=None):
        """

        """
        if (foi is None) & (procedure is None) & (observed_property is None):
            body = self.body_base.copy()
        else:
            body = self.filters(foi, procedure, observed_property)
        body.update({'request': 'GetDataAvailability'})

        json1 = self._get(body, 'dataAvailability')

        df1 = pd.DataFrame(json1)
        if 'phenomenonTime' not in df1:
            df1['phenomenonTime'] = None
        # an entry without a two-stamp range keeps NaT (0.2.0; one such entry used to stop the whole listing)
        ranges = [pt if isinstance(pt, (list, tuple)) and len(pt) == 2 else [None, None] for pt in df1['phenomenonTime']]
        df1[['fromDate', 'toDate']] = pd.DataFrame(ranges, columns=['fromDate', 'toDate'], index=df1.index)
        df1.fromDate = pd.to_datetime(df1.fromDate, utc=True, format='ISO8601')
        df1.toDate = pd.to_datetime(df1.toDate, utc=True, format='ISO8601')

        return df1.drop('phenomenonTime', axis=1)


    def get_foi(self, foi=None, bbox=None):
        """
        Every feature of interest (``foi=None``). Filtering by ``foi`` does not work with SOSish (it is looked up as an
        offering), nor does ``get_data_availability`` with arguments; both are left as in 0.1.2.
        """
        if (foi is None):
            body = self.body_base.copy()
        else:
            body = self.filters(foi)
        body.update({'request': 'GetFeatureOfInterest'})

        json1 = self._get(body, 'featureOfInterest')

        lst1 = [foi_parse(j) for j in json1 if isinstance(j, dict)]
        df1 = pd.DataFrame(lst1)

        ## bbox select
        if isinstance(bbox, list):
            df1 = df1[(df1.lon >= bbox[0][0]) & (df1.lat >= bbox[0][1]) & (df1.lon <= bbox[1][0]) & (df1.lat <= bbox[1][1])].copy()

        return df1


    def get_observation(self, offering, from_date=None, to_date=None, *, dedupe=True):
        """
        The readings of one offering over ``[from_date, to_date]`` (both ends included), as one DataFrame: ``time``
        (UTC, each reading's time), ``result`` as served (``'EMPTY'`` marks a gap), ``uom`` per row, plus the
        feature's fields. An empty window gives an empty DataFrame.

        Give both dates (str, Timestamp, datetime or datetime64; naive means UTC): the offering is then requested
        whether or not ``data_availability`` lists it, as the listing is a snapshot that can lag by weeks. Give neither
        to take the listing's range. One alone raises ``ValueError``. Windows over 24 years are requested in 5-year
        steps.

        ``dedupe``: drop a second reading at one ``time`` (the first is kept, as in 0.1.2). Pass False to see every
        reading as served, conflicts included.
        """
        if (from_date is None) != (to_date is None):
            raise ValueError('give both from_date and to_date, or neither (the listing range)')
        if from_date is None:
            da1 = self.data_availability[self.data_availability.offering == offering]
            if da1.empty:
                raise ValueError(f'offering {offering!r} is not in the availability listing; give both dates')
            from_date, to_date = da1.fromDate.iloc[0], da1.toDate.iloc[0]
        from_date1 = utc_naive(from_date, 'from_date')
        to_date1 = utc_naive(to_date, 'to_date')

        ### Chunk up the requests for the sake of the source server
        edges = [from_date1]
        if to_date1 - from_date1 >= LONG_WINDOW:
            while edges[-1] + WINDOW_STEP < to_date1:
                edges.append(edges[-1] + WINDOW_STEP)
        edges.append(to_date1)

        df_list = []
        for from1, to1 in zip(edges[:-1], edges[1:]):
            logger.debug('GetObservation %s %s/%s', offering, from1, to1)
            body = self.body_base.copy()
            body.update({'request': 'GetObservation', 'offering': offering,
                         'temporalFilter': f'om:phenomenonTime,{from1.isoformat()}Z/{to1.isoformat()}Z'})

            json1 = self._get(body, 'observations')

            if json1:
                df1 = obs_process(json1)
                df_list.append(df1)

        if df_list:
            big_df = pd.concat(df_list, ignore_index=True)
            if dedupe:
                big_df = big_df.drop_duplicates('time')
        else:
            big_df = pd.DataFrame()

        return big_df

