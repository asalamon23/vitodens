import os
import sqlite3
import hashlib
import tempfile
import unittest
from contextlib import closing
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from werkzeug.serving import WSGIRequestHandler

_test_database = tempfile.TemporaryDirectory()
os.environ['SCHEDULE_DB'] = os.path.join(_test_database.name, 'test.sqlite3')

import app as app_module
import scheduler


FEATURES = [
    {
        'feature': 'heating.gas.consumption.heating',
        'isEnabled': True,
        'properties': {
            'day': {'type': 'array', 'unit': 'cubicMeter', 'value': [0.2, 0.4]},
            'dayValueReadAt': {'type': 'string', 'value': '2026-01-02T14:00:00Z'},
            'month': {'type': 'array', 'value': [1.5, 2.5]},
            'unit': {'type': 'string', 'value': 'cubicMeter'},
        },
    },
    {
        'feature': 'heating.gas.consumption.dhw',
        'isEnabled': True,
        'properties': {
            'day': {'type': 'array', 'unit': 'kilowattHour', 'value': [1.0, 3.0]},
            'dayValueReadAt': {'type': 'string', 'value': '2026-01-02T14:00:00Z'},
        },
    },
    {
        'feature': 'heating.burners.0.statistics',
        'properties': {'hours': {'value': 42}},
    },
]


class GasHistoryTests(unittest.TestCase):
    def setUp(self):
        scheduler.DB = os.environ['SCHEDULE_DB']
        with closing(scheduler.connection()) as connection, connection:
            connection.execute('DELETE FROM consumption_samples')
            connection.execute('DELETE FROM consumption_feature_status')
            connection.execute('DELETE FROM oauth_transactions')
        app_module.TOKENS.clear()
        app_module.app.config.update(TESTING=True)

    def _client_for(self, owner='owner-1'):
        client = app_module.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session['uid'] = owner
        app_module.TOKENS[owner] = {}
        return client

    def test_saves_only_gas_features_with_reported_units_and_deduplicates(self):
        captured = '2026-01-02T15:00:00+00:00'
        self.assertEqual(3, scheduler.save_consumption_samples('owner-1', FEATURES, captured))
        self.assertEqual(0, scheduler.save_consumption_samples('owner-1', FEATURES, captured))

        start, end = scheduler.history_range('2026-01-02', '2026-01-02')
        samples = scheduler.consumption_history('owner-1', start, end)
        self.assertEqual(3, len(samples))
        self.assertEqual(
            {'heating.gas.consumption.heating', 'heating.gas.consumption.dhw'},
            {sample['feature'] for sample in samples},
        )
        self.assertEqual({'cubicMeter', 'kilowattHour'}, {sample['unit'] for sample in samples if sample['period'] == 'day'})
        self.assertEqual([0.2, 0.4], next(sample for sample in samples if sample['feature'].endswith('.heating') and sample['period'] == 'day')['values'])

    def test_rejects_non_numeric_values_without_saving_them(self):
        invalid = [{
            'feature': 'heating.gas.consumption.heating',
            'properties': {'day': {'value': [1.0, True, 2.0]}},
        }]
        self.assertEqual([], scheduler.extract_consumption_samples(invalid, '2026-01-02T15:00:00+00:00'))
        unavailable = [{
            'feature': 'heating.gas.consumption.heating',
            'isEnabled': True,
            'isReady': False,
            'properties': {'day': {'value': [1.0]}},
        }]
        self.assertEqual([], scheduler.extract_consumption_samples(unavailable, '2026-01-02T15:00:00+00:00'))

    def test_date_range_filters_capture_time_and_owner(self):
        scheduler.save_consumption_samples('owner-1', FEATURES, '2026-01-02T15:00:00+00:00')
        scheduler.save_consumption_samples('owner-1', FEATURES, '2026-01-03T15:00:00+00:00')
        scheduler.save_consumption_samples('owner-2', FEATURES, '2026-01-02T15:00:00+00:00')

        client = self._client_for()
        response = client.get('/api/history?start=2026-01-02&end=2026-01-02')
        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertEqual(3, len(payload['samples']))
        self.assertEqual('Europe/Bucharest', payload['timezone'])
        self.assertTrue(all(sample['captured_at'].startswith('2026-01-02') for sample in payload['samples']))

    def test_status_fetch_persists_history_and_feature_availability(self):
        client = self._client_for()
        with patch.object(app_module, 'get_features', return_value=FEATURES):
            response = client.get('/api/status')

        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertTrue(payload['connected'])
        self.assertIsNone(payload['history_error'])
        self.assertTrue(payload['consumption_support']['heating.gas.consumption.heating'])
        self.assertTrue(payload['consumption_support']['heating.gas.consumption.dhw'])

    def test_history_storage_error_does_not_hide_live_status(self):
        client = self._client_for()
        with patch.object(app_module, 'get_features', return_value=FEATURES), \
                patch.object(scheduler, 'save_consumption_samples', side_effect=sqlite3.OperationalError('disk full')):
            response = client.get('/api/status')

        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertTrue(payload['connected'])
        self.assertEqual(FEATURES, payload['features'])
        self.assertIn('saving historical', payload['history_error'])

    def test_invalid_date_range_is_rejected(self):
        client = self._client_for()
        self.assertEqual(400, client.get('/api/history?start=2026-01-03&end=2026-01-02').status_code)
        self.assertEqual(400, client.get('/api/history?start=not-a-date&end=2026-01-02').status_code)

    def test_history_requires_connection_and_signing_key_is_persistent(self):
        client = app_module.app.test_client()
        self.assertEqual(401, client.get('/api/history?start=2026-01-02&end=2026-01-02').status_code)
        self.assertEqual(scheduler.session_secret(), scheduler.session_secret())

    def test_dashboard_renders_history_panel_and_chart_script(self):
        client = app_module.app.test_client()
        response = client.get('/', base_url='http://localhost:5000')
        self.assertEqual(200, response.status_code)
        self.assertIn(b'Gas consumption history', response.data)
        self.assertIn(b'/static/history.js', response.data)
        self.assertIn(b'id="historyStart"', response.data)
        static_response = client.get('/static/history.js', base_url='http://localhost:5000')
        try:
            self.assertEqual(200, static_response.status_code)
            self.assertIn(b'drawSnapshots', static_response.get_data())
        finally:
            static_response.close()

    def test_local_alias_redirects_to_oauth_origin_and_roundtrips_state(self):
        client = app_module.app.test_client()
        token_response = Mock(ok=True)
        token_response.json.return_value = {'access_token': 'test-token', 'expires_in': 3600}
        with patch.object(app_module, 'CLIENT_ID', 'test-client-id'), \
                patch.object(app_module, 'REDIRECT', 'http://localhost:5000/callback'), \
                patch.object(app_module.requests, 'post', return_value=token_response):
            home = client.get('/', base_url='http://127.0.0.1:5000')
            self.assertEqual('http://localhost:5000/', home.location)

            login_alias = client.get('/login', base_url='http://127.0.0.1:5000')
            self.assertEqual('http://localhost:5000/login', login_alias.location)
            with closing(scheduler.connection()) as connection:
                self.assertEqual(0, connection.execute(
                    'SELECT COUNT(*) FROM oauth_transactions'
                ).fetchone()[0])

            login = client.get('/login', base_url='http://localhost:5000')
            self.assertEqual(302, login.status_code)
            authorization = parse_qs(urlsplit(login.location).query)
            with client.session_transaction() as browser_session:
                self.assertNotIn('oauth_state', browser_session)
                self.assertNotIn('pkce', browser_session)
            callback = client.get(
                '/callback',
                base_url='http://localhost:5000',
                query_string={'code': 'test-code', 'state': authorization['state'][0]},
            )
            replay = client.get(
                '/callback',
                base_url='http://localhost:5000',
                query_string={'code': 'test-code', 'state': authorization['state'][0]},
            )

        self.assertEqual(302, callback.status_code)
        self.assertEqual(400, replay.status_code)
        self.assertTrue(app_module.TOKENS)

    def test_multiple_oauth_attempts_keep_separate_server_side_verifiers(self):
        client = app_module.app.test_client()
        token_response = Mock(ok=True)
        token_response.json.return_value = {'access_token': 'test-token', 'expires_in': 3600}
        with patch.object(app_module, 'CLIENT_ID', 'test-client-id'), \
                patch.object(app_module, 'REDIRECT', 'http://localhost:5000/callback'), \
                patch.object(app_module.requests, 'post', return_value=token_response) as token_exchange:
            first = parse_qs(urlsplit(client.get('/login', base_url='http://localhost:5000').location).query)
            second = parse_qs(urlsplit(client.get('/login', base_url='http://localhost:5000').location).query)

            first_state = first['state'][0]
            second_state = second['state'][0]
            self.assertNotEqual(first_state, second_state)
            with closing(scheduler.connection()) as connection:
                stored_hashes = {row[0] for row in connection.execute(
                    'SELECT state_hash FROM oauth_transactions'
                )}
            self.assertEqual({
                hashlib.sha256(first_state.encode('utf-8')).hexdigest(),
                hashlib.sha256(second_state.encode('utf-8')).hexdigest(),
            }, stored_hashes)
            for attempt in (second, first):
                response = client.get(
                    '/callback',
                    base_url='http://localhost:5000',
                    query_string={'code': 'test-code', 'state': attempt['state'][0]},
                )
                self.assertEqual(302, response.status_code)

        used_verifiers = [call.kwargs['data']['code_verifier'] for call in token_exchange.call_args_list]
        self.assertEqual({first['code_challenge'][0], second['code_challenge'][0]},
                         {app_module.challenge(value) for value in used_verifiers})
        with closing(scheduler.connection()) as connection:
            self.assertEqual(0, connection.execute(
                'SELECT COUNT(*) FROM oauth_transactions'
            ).fetchone()[0])

    def test_oauth_transaction_expires_and_is_bound_to_browser_session(self):
        scheduler.save_oauth_transaction('expiring-state', 'owner-1', 'pkce-verifier', now=1_000)
        verifier, result = scheduler.consume_oauth_transaction('expiring-state', 'owner-1', now=1_600)
        self.assertIsNone(verifier)
        self.assertEqual('expired', result)

        scheduler.save_oauth_transaction('bound-state', 'owner-1', 'bound-verifier', now=2_000)
        verifier, result = scheduler.consume_oauth_transaction('bound-state', 'owner-2', now=2_001)
        self.assertIsNone(verifier)
        self.assertEqual('browser_mismatch', result)
        verifier, result = scheduler.consume_oauth_transaction('bound-state', 'owner-1', now=2_001)
        self.assertEqual('bound-verifier', verifier)
        self.assertEqual('ok', result)
        verifier, result = scheduler.consume_oauth_transaction('bound-state', 'owner-1', now=2_002)
        self.assertIsNone(verifier)
        self.assertEqual('not_found', result)

    def test_oauth_callback_reports_missing_or_invalid_state_without_logging_values(self):
        state = 'state-that-must-not-be-logged'
        with self.assertLogs(app_module.app.logger, level='WARNING') as logs:
            response = app_module.app.test_client().get(
                '/callback',
                base_url='http://localhost:5000',
                query_string={'state': state},
            )

        self.assertEqual(400, response.status_code)
        self.assertNotIn(state, '\n'.join(logs.output))

    def test_callback_redirects_to_configured_origin_before_consuming_state(self):
        client = app_module.app.test_client()
        with patch.object(app_module, 'REDIRECT', 'http://localhost:5000/callback'):
            response = client.get(
                '/callback?code=opaque-code&state=opaque-state',
                base_url='http://127.0.0.1:5000',
            )

        self.assertEqual('http://localhost:5000/callback?code=opaque-code&state=opaque-state',
                         response.location)

    def test_werkzeug_callback_access_log_redacts_oauth_query(self):
        handler = object.__new__(app_module.OAuthSafeRequestHandler)
        handler.path = '/callback?code=secret-code&state=secret-state'
        handler.requestline = 'GET /callback?code=secret-code&state=secret-state HTTP/1.1'
        handler.command = 'GET'
        handler.request_version = 'HTTP/1.1'
        logged_requestlines = []

        with patch.object(
            WSGIRequestHandler,
            'log_request',
            autospec=True,
            side_effect=lambda instance, code='-', size='-': logged_requestlines.append(instance.requestline),
        ):
            handler.log_request(302, 0)

        self.assertEqual(['GET /callback [OAuth query redacted] HTTP/1.1'], logged_requestlines)


if __name__ == '__main__':
    unittest.main()
