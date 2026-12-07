import io
import http.client
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import model_catalog  # noqa: E402

OPENROUTER, ZAI, GO = 'openrouter', 'zai-coding-plan', 'opencode-go'
URL = 'https://provider.example/models'
SECRET = 'sk-test-SENTINEL-0f3a9c'
KEYS = ('OPENROUTER_API_KEY', 'ZAI_API_KEY', 'ZHIPU_API_KEY', 'OPENCODE_API_KEY')
OPENROUTER_MODELS = [{'id': 'author/model', 'name': 'Author Model'}]
ZAI_MODELS = [{'id': 'glm-5.4', 'name': 'GLM 5.4'}]
T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
STAMP = '2026-06-01T12:00:00+00:00'
DAY = timedelta(days=1)
MISSING = object()


def env(**values):
    """Isolate the key variables: the ones not given are blanked."""
    return patch.dict(os.environ, {name: '' for name in KEYS if name not in values} | values)


def shown(label, **fields):
    """What snapshot() reports for a provider that has never been refreshed."""
    return {'label': label, 'models': [], 'fetched_at': None, 'refreshing': False, 'error': None,
            'waiting_for_key': False, 'key_configured': None} | fields


def http_date(hours):
    return format_datetime(datetime.now(timezone.utc) + timedelta(hours=hours), usegmt=True)


def about(value, expected):
    """Whether ``value`` is ``expected`` less a few seconds of test runtime."""
    return expected - timedelta(seconds=5) <= value <= expected


class NoNetworkTestCase(unittest.TestCase):
    """Fails any test that tries to open a connection."""

    def setUp(self):
        patcher = patch('socket.create_connection', side_effect=AssertionError('the tests never touch the network'))
        patcher.start()
        self.addCleanup(patcher.stop)


class _Response:
    """The least of an HTTP response that _get uses."""

    def __init__(self, body):
        self.body, self.reads = body, []

    def read(self, size):
        self.reads.append(size)
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Opener:
    """Stands in for urllib's opener: ``open`` answers with ``result`` or raises it."""

    def __init__(self, result):
        self.result, self.requests, self.response = result, [], None

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        self.response = _Response(self.result)
        return self.response


class Clock:
    """Stands in for model_catalog._now; tests move it by hand."""

    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class FakeFetchers:
    """A fetcher per provider that returns (or raises) whatever ``results`` holds and logs every call."""

    def __init__(self, results=None):
        self.results = {OPENROUTER: [], ZAI: []} | (results or {})
        self.calls = []
        self.fetchers = {provider_id: self._fetcher(provider_id) for provider_id in self.results}

    def _fetcher(self, provider_id):
        def fetch():
            self.calls.append(provider_id)
            result = self.results[provider_id]
            if isinstance(result, BaseException):
                raise result
            return [dict(model) for model in result]
        return fetch


class ResponseParsingTest(NoNetworkTestCase):
    # --- _retry_after / NoRedirect ------------------------------------------

    def test_retry_after_reads_seconds_or_an_http_date(self):
        later = http_date(3)
        cases = [(None, None), ('', None), ('120', timedelta(minutes=2)), (120, timedelta(minutes=2)),
                 (' 3600 ', timedelta(hours=1)), ('soon', None), ('1.5', None), ('Wed, 99 Foo 2026 00:00:00 GMT', None),
                 ('100000000000000', None), (10 ** 20, None)]                 # more seconds than a timedelta can hold
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(model_catalog._retry_after(value), expected)
        self.assertTrue(about(model_catalog._retry_after(later), timedelta(hours=3)))

    def test_redirects_are_refused(self):
        handler = model_catalog.NoRedirect()
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.assertIsNone(handler.redirect_request(None, None, code, 'Moved', {}, 'https://other.example/'))
        kinds = [type(item) for item in urllib.request.build_opener(handler).handlers]
        self.assertIn(model_catalog.NoRedirect, kinds)                  # it replaces the handler that follows redirects
        self.assertNotIn(urllib.request.HTTPRedirectHandler, kinds)

    # --- OpenRouter lists ---------------------------------------------------

    def test_openrouter_keeps_models_that_can_answer_in_text(self):
        data = [{'id': 'author/model', 'name': 'Author Model'},
                {'id': 'author/multimodal', 'name': 'Multimodal', 'architecture': {'output_modalities': ['text', 'image']}},
                {'id': 'author/text', 'name': 'Text', 'architecture': {'output_modalities': ['text']}},
                {'id': 'author/legacy', 'name': 'Legacy', 'architecture': {'output_modalities': []}},
                {'id': 'author/unknown', 'name': 'Unknown', 'architecture': None},
                {'id': 'author/plain', 'name': 'Plain'}]
        self.assertEqual(model_catalog._openrouter({'data': data}),
                         [{'id': item['id'], 'name': item['name']} for item in data])

    def test_openrouter_drops_unusable_entries(self):
        for dropped in (None, 'author/model', 7, [], {'name': 'No id'}, {'id': 7}, {'id': None}, {'id': 'glm-5.4'},
                        {'id': 'author/my model'}, {'id': 'a/b/c'}, {'id': 'a//b'}, {'id': 'https://x.dev/y'},
                        {'id': 'a/' + 'b' * 201},
                        {'id': 'author/image', 'architecture': {'output_modalities': ['image']}},
                        {'id': 'author/audio', 'architecture': {'output_modalities': ['audio', 'image']}}):
            with self.subTest(dropped=dropped):
                self.assertEqual(model_catalog._openrouter({'data': [dropped]}), [])
        twice = [{'id': 'author/model', 'name': 'First'}, {'id': 'author/model', 'name': 'Second'}]
        self.assertEqual(model_catalog._openrouter({'data': twice}), [{'id': 'author/model', 'name': 'First'}])

    def test_openrouter_falls_back_to_the_id_for_a_missing_name(self):
        cases = [('Author Model', 'Author Model'), ('x' * 200, 'x' * 200), (None, 'author/model'), ('', 'author/model'),
                 (5, 'author/model'), ('x' * 201, 'author/model'), (MISSING, 'author/model')]
        for name, expected in cases:
            with self.subTest(name=repr(name)[:30]):
                entry = {} if name is MISSING else {'name': name}
                self.assertEqual(model_catalog._openrouter({'data': [{'id': 'author/model'} | entry]}),
                                 [{'id': 'author/model', 'name': expected}])

    def test_openrouter_rejects_a_payload_without_a_data_list(self):
        for payload in (None, [], 'text', {}, {'data': None}, {'data': {}}, {'models': []}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                model_catalog._openrouter(payload)

    # --- OpenCode Go lists --------------------------------------------------

    def test_opencode_go_keeps_plain_model_ids(self):
        payload = {'data': [{'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek V4.1 Flash'},
                            {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash'},
                            {'id': 'not an id'}, {'id': 'a//b'}, {'id': 7}, None]}
        self.assertEqual(model_catalog._opencode_go(payload),
                         [{'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek V4.1 Flash'},
                          {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash'}])
        self.assertEqual(model_catalog._opencode_go(payload['data']), model_catalog._opencode_go(payload))
        for value in (None, 'text', {}, {'data': None}, {'data': 'x'}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                model_catalog._opencode_go(value)

    # --- Z.AI lists ---------------------------------------------------------

    def test_zai_accepts_a_data_object_or_a_bare_list(self):
        self.assertEqual(model_catalog._zai({'data': ZAI_MODELS}), ZAI_MODELS)
        self.assertEqual(model_catalog._zai(ZAI_MODELS), ZAI_MODELS)

    def test_zai_takes_ids_from_strings_and_skips_unusable_entries(self):
        payload = {'data': ['glm-5.4', '  glm-4.6  ', {'id': 'vendor/model'}, None, 7, {'name': 'No id'}, {'id': 7},
                           {'id': 'not an id'}, {'id': 'a//b'}, {'id': ''}, {'id': 'https://api.z.ai/x'}, 'glm-5.4',
                           {'id': ' glm-5.4 ', 'name': 'Again'}]}
        self.assertEqual(model_catalog._zai(payload), [{'id': 'glm-5.4', 'name': 'glm-5.4'},
                                                       {'id': 'glm-4.6', 'name': 'glm-4.6'},
                                                       {'id': 'vendor/model', 'name': 'vendor/model'}])

    def test_zai_names_a_model_from_name_then_display_name_then_id(self):
        payload = {'data': [{'id': 'a', 'name': 'Name', 'display_name': 'Display'},
                            {'id': 'b', 'display_name': 'Display'},
                            {'id': 'c', 'name': '', 'display_name': 'Display'},
                            {'id': 'd', 'name': None, 'display_name': 'Display'},
                            {'id': 'e'}]}
        self.assertEqual(model_catalog._zai(payload), [{'id': 'a', 'name': 'Name'}, {'id': 'b', 'name': 'Display'},
                                                       {'id': 'c', 'name': 'Display'}, {'id': 'd', 'name': 'Display'},
                                                       {'id': 'e', 'name': 'e'}])

    def test_zai_rejects_a_payload_without_a_list(self):
        for payload in (None, 'glm-5.4', 5, {}, {'data': None}, {'data': 'glm-5.4'}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                model_catalog._zai(payload)


class FetchTest(NoNetworkTestCase):
    # --- _get ---------------------------------------------------------------

    def get(self, result, key=SECRET):
        """Run _get against a fake opener: returns (value, error, opener)."""
        opener = _Opener(result)
        with patch('urllib.request.build_opener', return_value=opener) as build:
            try:
                value, error = model_catalog._get(URL, key), None
            except model_catalog.CatalogError as exc:
                value, error = None, exc
        build.assert_called_once()
        (handler,) = build.call_args.args
        self.assertIsInstance(handler, model_catalog.NoRedirect)
        return value, error, opener

    def test_get_sends_the_key_only_when_one_is_given(self):
        for key in ('', SECRET):
            with self.subTest(key=key):
                value, error, opener = self.get(b'{"data": []}', key=key)
                self.assertEqual((value, error), ({'data': []}, None))
                ((request, timeout),) = opener.requests
                self.assertEqual((request.full_url, request.get_method(), timeout), (URL, 'GET', model_catalog.TIMEOUT))
                headers = {name.lower(): text for name, text in request.headers.items()}
                expected = {'accept': 'application/json', 'user-agent': 'tokens-4-patches'}
                self.assertEqual(headers, expected | ({'authorization': f'Bearer {key}'} if key else {}))
                self.assertEqual(opener.response.reads, [model_catalog.MAX_RESPONSE + 1])

    def test_get_turns_http_errors_into_safe_messages(self):
        three_hours = timedelta(hours=3)
        cases = [(401, {'Retry-After': '120'}, 'The provider rejected the API key (HTTP 401).', timedelta(minutes=2)),
                 (403, None, 'The provider rejected the API key (HTTP 403).', None),
                 (500, {'Retry-After': http_date(3)}, 'The provider returned HTTP 500.', three_hours),
                 (429, {'Retry-After': 'soon'}, 'The provider returned HTTP 429.', None),
                 (302, {'Location': 'https://other.example/'}, 'The provider returned HTTP 302.', None)]
        for code, headers, message, retry_after in cases:
            with self.subTest(code=code):
                body = io.BytesIO(SECRET.encode())
                value, error, _ = self.get(urllib.error.HTTPError(URL, code, SECRET, headers, body))
                self.assertIsNone(value)
                self.assertEqual(str(error), message)                 # the sentinel reason stays out of it
                if retry_after == three_hours:
                    self.assertTrue(about(error.retry_after, three_hours), error.retry_after)
                else:
                    self.assertEqual(error.retry_after, retry_after)
                self.assertTrue(body.closed)                          # the body is released, never shown

    def test_get_hides_transport_failures_and_response_bodies(self):
        unreachable = [urllib.error.URLError(SECRET), OSError(SECRET), ConnectionResetError(SECRET), TimeoutError(SECRET),
                       ValueError(SECRET), http.client.IncompleteRead(SECRET.encode()), http.client.BadStatusLine(SECRET),
                       http.client.LineTooLong(SECRET)]                        # a truncated or malformed response
        unexpected = [('<html>' + SECRET + '</html>').encode(), b'\xff\xfe', b'']
        cases = [(result, 'Could not reach the provider.') for result in unreachable]
        cases += [(body, 'The provider returned an unexpected response.') for body in unexpected]
        for result, message in cases:
            with self.subTest(result=repr(result)[:40]):
                value, error, _ = self.get(result)
                self.assertIsNone(value)
                self.assertEqual((str(error), error.retry_after), (message, None))

    def test_get_reads_at_most_max_response_bytes(self):
        size = model_catalog.MAX_RESPONSE
        value, error, opener = self.get(b'[]' + b' ' * (size - 2))     # exactly the limit is fine
        self.assertEqual((value, error, opener.response.reads), ([], None, [size + 1]))
        value, error, opener = self.get(b'[' + SECRET.encode() + b']' + b' ' * size)
        self.assertEqual((value, str(error), opener.response.reads),
                         (None, "The provider's response was too large.", [size + 1]))

    # --- fetchers -----------------------------------------------------------

    def test_fetch_openrouter_needs_no_key(self):
        with patch.object(model_catalog, '_get', return_value={'data': OPENROUTER_MODELS}) as get:
            self.assertEqual(model_catalog.fetch_openrouter(''), OPENROUTER_MODELS)
        get.assert_called_once_with(model_catalog.OPENROUTER_URL, '')

    def test_fetch_zai_requires_a_key_before_any_request(self):
        with patch.object(model_catalog, '_get') as get:
            with self.assertRaises(model_catalog.KeyRequired):
                model_catalog.fetch_zai('')
            get.assert_not_called()
            get.return_value = {'data': [{'id': 'glm-5.4', 'name': 'GLM 5.4'}]}
            self.assertEqual(model_catalog.fetch_zai(SECRET), ZAI_MODELS)
        get.assert_called_once_with(model_catalog.ZAI_URL, SECRET)

    def test_fetch_reports_an_unexpected_model_list(self):
        cases = [(model_catalog.fetch_openrouter, '', 'OpenRouter returned an unexpected model list.',
                  [{'data': None}, [], 'unexpected']),
                 (model_catalog.fetch_zai, SECRET, 'Z.AI returned an unexpected model list.',
                  [{'data': None}, None, 'unexpected'])]
        for fetch, key, message, payloads in cases:
            for payload in payloads:
                with self.subTest(fetch=fetch.__name__, payload=payload), \
                        patch.object(model_catalog, '_get', return_value=payload) as get:
                    with self.assertRaises(model_catalog.CatalogError) as caught:
                        fetch(key)
                    self.assertEqual((str(caught.exception), caught.exception.retry_after), (message, None))
                    get.assert_called_once()

    def test_default_fetchers_read_each_key_when_they_run(self):
        fetchers = model_catalog.default_fetchers()                     # created before any key is set
        self.assertEqual(sorted(fetchers), sorted([OPENROUTER, ZAI, GO]))
        with env(), patch.object(model_catalog, '_get', return_value={'data': OPENROUTER_MODELS}) as get:
            self.assertEqual(fetchers[OPENROUTER](), OPENROUTER_MODELS)
            get.assert_called_with(model_catalog.OPENROUTER_URL, '')
            with self.assertRaises(model_catalog.KeyRequired):
                fetchers[ZAI]()
        with env(OPENROUTER_API_KEY=' ' + SECRET + ' ', ZHIPU_API_KEY=SECRET, OPENCODE_API_KEY=SECRET), \
                patch.object(model_catalog, '_get', return_value={'data': OPENROUTER_MODELS}) as get:
            fetchers[OPENROUTER]()
            get.assert_called_with(model_catalog.OPENROUTER_URL, SECRET)    # stripped, when it runs
            fetchers[ZAI]()
            get.assert_called_with(model_catalog.ZAI_URL, SECRET)
            fetchers[GO]()
            get.assert_called_with(model_catalog.OPENCODE_GO_URL, SECRET)

    def test_default_configured_reports_each_key(self):
        configured = model_catalog.default_configured()
        self.assertEqual(sorted(configured), sorted([OPENROUTER, ZAI, GO]))
        with env():
            self.assertEqual([configured[OPENROUTER](), configured[ZAI](), configured[GO]()], [False, False, False])
        with env(ZAI_API_KEY=SECRET):
            self.assertEqual([configured[OPENROUTER](), configured[ZAI](), configured[GO]()], [False, True, False])
        with env(OPENCODE_API_KEY=SECRET):
            self.assertEqual([configured[OPENROUTER](), configured[ZAI](), configured[GO]()], [False, False, True])


class CatalogTest(NoNetworkTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = model_catalog.default_path(self.root)
        self.clock = Clock()
        for patcher in (patch.object(model_catalog, '_now', self.clock),
                        patch.object(model_catalog.random, 'uniform', return_value=3600.0)):   # one hour of jitter
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fakes = FakeFetchers({OPENROUTER: OPENROUTER_MODELS, ZAI: ZAI_MODELS})

    def catalog(self, **options):
        return model_catalog.Catalog(self.path, self.fakes.fetchers, **options)

    def entry(self, catalog, provider_id=OPENROUTER):
        """The internal record behind a snapshot: due_at, failures, last_attempt."""
        return catalog._entries[provider_id]

    def make_due(self, catalog, provider_id=OPENROUTER):
        with catalog._lock:
            self.entry(catalog, provider_id)['due_at'] = self.clock.now - timedelta(seconds=1)

    # --- reading ------------------------------------------------------------

    def test_default_path_and_the_snapshot_before_any_fetch(self):
        self.assertEqual(self.path, self.root / 'state' / 'model-catalog.json')
        self.assertEqual(model_catalog.default_path(str(self.root)), self.path)
        self.assertEqual(model_catalog.read_snapshot(self.root), {'providers': {}})
        # Every provider starts empty; due_at, failures and last_attempt stay internal.
        self.assertEqual(self.catalog().snapshot(),
                         {'providers': {OPENROUTER: shown('OpenRouter'), ZAI: shown('Z.AI Coding Plan')}})

    def test_the_first_refresh_fetches_every_provider_once_a_day(self):
        catalog = self.catalog()
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [OPENROUTER, ZAI])
        snapshot = catalog.snapshot()['providers']
        self.assertEqual(snapshot[OPENROUTER], shown('OpenRouter', models=OPENROUTER_MODELS, fetched_at=STAMP))
        self.assertEqual(snapshot[ZAI], shown('Z.AI Coding Plan', models=ZAI_MODELS, fetched_at=STAMP))
        self.assertEqual(datetime.fromisoformat(snapshot[ZAI]['fetched_at']), T0)
        snapshot[OPENROUTER]['models'].clear()                          # a copy: readers cannot edit the catalog
        self.assertEqual(catalog.snapshot()['providers'][OPENROUTER]['models'], OPENROUTER_MODELS)
        self.assertFalse(catalog.refresh_due())                          # nothing is due for a day plus jitter
        self.clock.now = T0 + model_catalog.REFRESH_INTERVAL
        self.assertFalse(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [OPENROUTER, ZAI])
        self.clock.now += timedelta(hours=1)
        self.assertTrue(catalog.refresh_due())
        self.assertFalse(catalog.refresh_due())
        self.make_due(catalog, ZAI)                                      # or once its due date is moved into the past
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [OPENROUTER, ZAI] * 2 + [ZAI])

    # --- failures -----------------------------------------------------------

    def test_a_failed_refresh_backs_off_and_keeps_the_last_good_list(self):
        catalog = self.catalog()
        catalog.refresh_due()
        self.fakes.results[OPENROUTER] = model_catalog.CatalogError('The provider returned HTTP 500.')
        delays = [timedelta(hours=hours) for hours in (1, 2, 4, 8, 16)] + [DAY, DAY, DAY]
        for failures, delay in enumerate(delays, start=1):
            with self.subTest(failures=failures):
                self.clock.now = self.entry(catalog)['due_at']          # due exactly at due_at
                self.assertTrue(catalog.refresh_due())
                self.assertEqual((self.entry(catalog)['failures'], self.entry(catalog)['due_at']),
                                 (failures, self.clock.now + delay))
                self.assertEqual(catalog.snapshot()['providers'][OPENROUTER],
                                 shown('OpenRouter', models=OPENROUTER_MODELS, fetched_at=STAMP,
                                       error='The provider returned HTTP 500.'))
                self.assertFalse(catalog.refresh_due())                 # not again before the delay has passed
        self.assertEqual(self.fakes.calls.count(OPENROUTER), 9)
        self.fakes.results[OPENROUTER] = [{'id': 'author/new', 'name': 'New'}]
        self.clock.now = self.entry(catalog)['due_at']
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(catalog.snapshot()['providers'][OPENROUTER],
                         shown('OpenRouter', models=[{'id': 'author/new', 'name': 'New'}],
                               fetched_at=self.clock.now.isoformat(timespec='seconds')))
        self.assertEqual((self.entry(catalog)['failures'], self.entry(catalog)['due_at']),
                         (0, self.clock.now + timedelta(hours=25)))

    def test_an_unexpected_error_backs_off_and_keeps_the_worker_alive(self):
        stop = threading.Event()
        stop.set()
        catalog = self.catalog()
        catalog.refresh_due()
        self.fakes.results[OPENROUTER] = RecursionError(SECRET)       # anything a fetcher was not written to raise
        self.make_due(catalog)
        catalog.run(stop)                                             # the worker survives it
        self.assertEqual(catalog.snapshot()['providers'][OPENROUTER],
                         shown('OpenRouter', models=OPENROUTER_MODELS, fetched_at=STAMP,
                               error='The provider returned an unexpected response.'))
        self.assertEqual((self.entry(catalog)['failures'], self.entry(catalog)['due_at']), (1, T0 + timedelta(hours=1)))
        self.assertNotIn(SECRET, self.path.read_text())

    def test_a_longer_retry_after_wins_over_the_backoff(self):
        catalog = self.catalog()
        self.fakes.results[OPENROUTER] = model_catalog.CatalogError('The provider returned HTTP 429.', timedelta(hours=6))
        catalog.refresh_due()
        self.assertEqual(self.entry(catalog)['due_at'], T0 + timedelta(hours=6))
        self.fakes.results[OPENROUTER] = model_catalog.CatalogError('The provider returned HTTP 429.', timedelta(minutes=10))
        self.clock.now += timedelta(hours=6)
        catalog.refresh_due()                                           # second failure: two hours, not ten minutes
        self.assertEqual(self.entry(catalog)['due_at'], T0 + timedelta(hours=8))

    def test_a_provider_waiting_for_a_key_is_always_due(self):
        attempts = []

        def zai():
            attempts.append(1)
            if not os.environ.get('ZAI_API_KEY', ''):
                raise model_catalog.KeyRequired()
            return ZAI_MODELS

        catalog = model_catalog.Catalog(self.path, {OPENROUTER: self.fakes.fetchers[OPENROUTER], ZAI: zai},
                                        model_catalog.default_configured())
        with env():
            catalog.refresh_due()
            self.assertEqual(catalog.snapshot()['providers'][ZAI],
                             shown('Z.AI Coding Plan', waiting_for_key=True, key_configured=False))
            self.assertTrue(catalog.refresh_due())                      # still due; checking costs nothing
            self.assertEqual((attempts, self.fakes.calls, self.entry(catalog, ZAI)['failures']), ([1, 1], [OPENROUTER], 0))
        with env(ZAI_API_KEY=SECRET):                                   # the key appears: no restart needed
            self.assertTrue(catalog.refresh_due())
            self.assertEqual(catalog.snapshot()['providers'][ZAI],
                             shown('Z.AI Coding Plan', models=ZAI_MODELS, fetched_at=STAMP, key_configured=True))
            self.assertNotIn(SECRET, self.path.read_text())

    def test_key_configured_follows_the_configured_callables(self):
        catalog = self.catalog(configured={OPENROUTER: lambda: True, ZAI: lambda: False})
        catalog.refresh_due()
        snapshot = catalog.snapshot()['providers']
        self.assertEqual((snapshot[OPENROUTER]['key_configured'], snapshot[ZAI]['key_configured']), (True, False))

    # --- requesting / worker ------------------------------------------------

    def test_request_makes_only_that_provider_due(self):
        catalog = self.catalog()
        catalog.refresh_due()
        self.fakes.calls.clear()
        catalog.request(ZAI)
        self.assertTrue(catalog._wake.is_set())                         # the worker is woken for it
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [ZAI])
        catalog.request('nope')                                         # unknown providers are ignored
        self.assertFalse(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [ZAI])

    def test_a_forced_request_is_rate_limited(self):
        catalog = self.catalog()
        catalog.request(OPENROUTER, force=True)
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [OPENROUTER, ZAI])           # Z.AI only because it was never fetched
        catalog.request(OPENROUTER, force=True)                         # within a minute of the last attempt
        self.assertFalse(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [OPENROUTER, ZAI])
        self.clock.now += model_catalog.FORCED_LIMIT
        catalog.request(OPENROUTER, force=True)
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(self.fakes.calls, [OPENROUTER, ZAI, OPENROUTER])

    def test_a_provider_is_never_fetched_twice_at_once(self):
        seen = {}

        def slow_fetch():
            seen['refreshing'] = catalog.snapshot()['providers'][OPENROUTER]['refreshing']
            seen['second pass'] = catalog.refresh_due()                 # another pass while this one runs
            return OPENROUTER_MODELS

        catalog = model_catalog.Catalog(self.path, {OPENROUTER: slow_fetch, ZAI: self.fakes.fetchers[ZAI]})
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(seen, {'refreshing': True, 'second pass': False})
        self.assertFalse(catalog.snapshot()['providers'][OPENROUTER]['refreshing'])

    def test_run_refreshes_once_and_stops_when_asked(self):
        stop = threading.Event()
        stop.set()
        self.catalog().run(stop)
        self.assertEqual(self.fakes.calls, [OPENROUTER, ZAI])

    def test_start_runs_a_single_daemon_worker(self):
        catalog = self.catalog()
        started, release = threading.Event(), threading.Event()

        def worker(_):
            started.set()
            release.wait(5)                                             # never holds the test for long

        with patch.object(model_catalog.Catalog, 'run', worker):
            catalog.start()
            self.assertTrue(started.wait(5))
            thread = catalog._thread
            self.assertEqual((thread.name, thread.daemon), ('model-catalog', True))
            catalog.start()                                             # idempotent while the worker runs
            self.assertIs(catalog._thread, thread)
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    # --- persistence --------------------------------------------------------

    def test_the_cache_holds_state_only_never_a_key(self):
        with env(OPENROUTER_API_KEY=SECRET, ZAI_API_KEY=SECRET):
            self.catalog(configured=model_catalog.default_configured()).refresh_due()
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved['version'], sorted(saved['providers'])), (1, sorted([OPENROUTER, ZAI])))
        for provider_id, saved_entry in saved['providers'].items():
            with self.subTest(provider_id=provider_id):
                self.assertEqual(sorted(saved_entry), ['due_at', 'error', 'failures', 'fetched_at', 'key_configured',
                                                       'last_attempt', 'models', 'waiting_for_key'])
                self.assertEqual((saved_entry['fetched_at'], saved_entry['key_configured']), (STAMP, True))
        self.assertEqual(saved['providers'][ZAI]['models'], ZAI_MODELS)
        self.assertNotIn(SECRET, self.path.read_text())

    def test_a_new_catalog_and_the_dashboard_read_the_cache(self):
        self.catalog().refresh_due()
        fresh = FakeFetchers({OPENROUTER: OPENROUTER_MODELS, ZAI: ZAI_MODELS})
        catalog = model_catalog.Catalog(self.path, fresh.fetchers)
        self.assertEqual(catalog.snapshot()['providers'][OPENROUTER],
                         shown('OpenRouter', models=OPENROUTER_MODELS, fetched_at=STAMP))
        self.assertEqual(self.entry(catalog)['due_at'], T0 + timedelta(hours=25))
        self.assertFalse(catalog.refresh_due())                         # nothing is fetched until due
        self.assertEqual(fresh.calls, [])
        self.make_due(catalog, ZAI)
        self.assertTrue(catalog.refresh_due())
        self.assertEqual(fresh.calls, [ZAI])
        readers = model_catalog.read_snapshot(self.root)['providers']   # the dashboard has no fetchers at all
        self.assertEqual(readers[OPENROUTER], shown('OpenRouter', models=OPENROUTER_MODELS, fetched_at=STAMP))
        self.assertEqual((readers[ZAI]['label'], readers[ZAI]['models'], readers[ZAI]['refreshing']),
                         ('Z.AI Coding Plan', ZAI_MODELS, False))

    def test_a_saved_provider_without_a_fetcher_is_read_but_never_refreshed(self):
        self.catalog().refresh_due()
        fresh = FakeFetchers()
        catalog = model_catalog.Catalog(self.path, {OPENROUTER: fresh.fetchers[OPENROUTER]})
        self.make_due(catalog, ZAI)
        self.assertFalse(catalog.refresh_due())                       # only a catalog that holds its fetcher refreshes it
        self.assertEqual((fresh.calls, catalog.snapshot()['providers'][ZAI]['models']), ([], ZAI_MODELS))
        catalog.request(ZAI)
        self.assertFalse(catalog.refresh_due())
        self.assertEqual(fresh.calls, [])
        self.make_due(catalog)
        self.assertTrue(catalog.refresh_due())                        # the provider it can fetch still refreshes
        self.assertEqual(fresh.calls, [OPENROUTER])

    def test_a_corrupt_cache_is_ignored(self):
        wrong_types = {'models': [5, {'id': 7}, {'name': 'No id'}, 'author/model',
                                 {'id': 'author/model', 'name': 'Author Model'}],
                       'fetched_at': 5, 'due_at': [], 'last_attempt': 'garbage', 'error': 5, 'failures': 'many',
                       'waiting_for_key': 'yes', 'key_configured': 1}
        blank = {OPENROUTER: shown('OpenRouter'), ZAI: shown('Z.AI Coding Plan')}
        cases = [('invalid json', '{not json', blank),
                 ('a list', '[1, 2]', blank),
                 ('no providers', '{"version": 1, "providers": []}', blank),
                 ('unknown provider', '{"providers": {"nope": {"models": [{"id": "author/model"}]}}}', blank),
                 ('entries that are not objects', '{"providers": {"openrouter": "nope", "zai-coding-plan": 42}}', blank),
                 ('models that are not a list', '{"providers": {"openrouter": {"models": null}, "zai-coding-plan": {"models": "author/model"}}}',
                  blank),
                 ('wrong field types', json.dumps({'providers': {'openrouter': wrong_types}}),
                  blank | {OPENROUTER: shown('OpenRouter', models=[{'id': 'author/model', 'name': 'Author Model'}])})]
        self.path.parent.mkdir(parents=True)
        for name, text, expected in cases:
            with self.subTest(cache=name):
                self.path.write_text(text)
                self.assertEqual(self.catalog().snapshot(), {'providers': expected})
        self.assertTrue(self.catalog().refresh_due())                   # whatever was wrong, a refresh rewrites it
        self.assertEqual(json.loads(self.path.read_text())['version'], 1)

    def test_save_replaces_the_cache_atomically(self):
        with patch.object(os, 'replace', wraps=os.replace) as replace:
            self.catalog().refresh_due()
        self.assertTrue(replace.call_args_list, 'the cache was never replaced atomically')
        for (scratch, target) in (call.args for call in replace.call_args_list):
            with self.subTest(scratch=scratch):
                self.assertEqual((Path(scratch).parent, Path(scratch).name[:len(self.path.name) + 1], target),
                                 (self.path.parent, self.path.name + '.', self.path))
                self.assertFalse(Path(scratch).exists())
        self.assertEqual([item.name for item in self.path.parent.iterdir()], [self.path.name])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)

    def test_a_failed_save_keeps_the_old_cache_and_leaves_no_scratch_file(self):
        catalog = self.catalog()
        catalog.refresh_due()
        good = self.path.read_text()
        self.make_due(catalog)
        with patch.object(os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                catalog.refresh_due()
        self.assertEqual(self.path.read_text(), good)
        self.assertEqual([item.name for item in self.path.parent.iterdir()], [self.path.name])


class MainTest(NoNetworkTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'data'

    def main(self, *arguments):
        """Run the command line with these arguments: returns its exit status and output."""
        output = io.StringIO()
        with patch('sys.argv', ['model-catalog.py', '--data-root', str(self.root), *arguments]), redirect_stdout(output):
            status = model_catalog.main()
        return status, output.getvalue()

    def test_json_prints_the_saved_lists_without_fetching(self):
        fakes = FakeFetchers({OPENROUTER: OPENROUTER_MODELS})
        model_catalog.Catalog(model_catalog.default_path(self.root), fakes.fetchers).refresh_due()
        with patch.object(model_catalog, '_get') as get, patch.object(model_catalog, 'default_fetchers') as fetchers:
            status, output = self.main('--json')
        self.assertEqual(status, 0)
        get.assert_not_called()
        fetchers.assert_not_called()
        saved = json.loads(output)
        self.assertEqual(saved, model_catalog.read_snapshot(self.root))
        self.assertEqual(saved['providers'][OPENROUTER]['models'], OPENROUTER_MODELS)
        self.assertEqual(sorted(saved['providers']), sorted([OPENROUTER, ZAI]))

    def test_without_json_it_refreshes_what_is_due(self):
        with env(), patch.object(model_catalog, '_get', return_value={'data': OPENROUTER_MODELS}) as get:
            self.assertEqual(self.main(), (0, ''))
        # Both public lists are refreshed; Z.AI needs a key and waits.
        self.assertEqual(get.call_args_list, [
            unittest.mock.call(model_catalog.OPENROUTER_URL, ''),
            unittest.mock.call(model_catalog.OPENCODE_GO_URL, ''),
        ])
        saved = model_catalog.read_snapshot(self.root)['providers']
        self.assertEqual(saved[OPENROUTER]['models'], OPENROUTER_MODELS)
        self.assertEqual(saved[OPENROUTER]['key_configured'], False)
        self.assertEqual(saved[GO]['models'], OPENROUTER_MODELS)
        self.assertEqual(saved[GO]['key_configured'], False)
        self.assertEqual(saved[ZAI], shown('Z.AI Coding Plan', waiting_for_key=True, key_configured=False))
        status, output = self.main('--json')
        self.assertEqual((status, json.loads(output)['providers'][OPENROUTER]['models']), (0, OPENROUTER_MODELS))

    def test_the_script_prints_the_saved_lists_as_json(self):
        script = Path(__file__).resolve().parents[1] / 'scripts' / 'model_catalog.py'
        completed = subprocess.run([sys.executable, str(script), '--data-root', str(self.root), '--json'],
                                   capture_output=True, text=True, check=True, timeout=60)
        self.assertEqual(json.loads(completed.stdout), {'providers': {}})


if __name__ == '__main__':
    unittest.main()
