import io
import json
import os
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from pathlib import Path
import tempfile

from github_pr_stats.errors import StatsError
from github_pr_stats.cache import ResponseCache
from github_pr_stats.transport import Transport, MAX_RESPONSE_BYTES, API_VERSION


def temporary_directory():
    # Python 3.13's Windows mkdir(0700) drops the sandbox SID. New public test
    # fixtures inherit the workspace ACL; never modify an existing directory ACL.
    mkdir = os.mkdir
    if os.name == 'nt':
        with patch('tempfile._os.mkdir', side_effect=lambda p, mode=0o777: mkdir(p, 0o777)):
            return tempfile.TemporaryDirectory(dir=Path(__file__).parent)
    return tempfile.TemporaryDirectory(dir=Path(__file__).parent)


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0
        self.waits = []
    def __call__(self):
        return self.now
    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


class TransportTests(unittest.TestCase):
    path = '/repos/example/project/pulls'

    def make(self, responses, token='secret-token', **kwargs):
        self.clock = Clock()
        self.requests = []
        responses = iter(responses)
        def sender(request, timeout):
            self.requests.append((request, timeout, self.clock()))
            result = next(responses)
            if isinstance(result, BaseException):
                raise result
            return result
        return Transport(token, clock=self.clock, sleep=self.clock.sleep,
                         sender=sender, jitter=lambda: 0, **kwargs)

    def assert_error(self, code, operation, exit_code=None):
        with self.assertRaises(StatsError) as caught:
            operation()
        self.assertEqual(caught.exception.code, code)
        if exit_code is not None:
            self.assertEqual(caught.exception.exit_code, exit_code)
        self.assertNotIn('secret-token', str(caught.exception))
        return caught.exception

    def test_json_headers_and_fixed_platform_contract(self):
        t = self.make([(200, {'ETag': '"one"'}, b'[{"n":1}]')])
        self.assertEqual(t.get(self.path, {'page': 1, 'per_page': 100}), ([{'n': 1}], {'etag': '"one"'}))
        req, timeout, _ = self.requests[0]
        self.assertEqual(req.get_method(), 'GET')
        self.assertEqual(req.full_url, 'https://api.github.com/repos/example/project/pulls?page=1&per_page=100')
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers['x-github-api-version'], API_VERSION)
        self.assertEqual(headers['authorization'], 'Bearer secret-token')
        self.assertEqual(timeout, 30)
        self.assertEqual(t.metrics['requests_total'], {'200': 1})
        self.assertEqual(t.spans[0]['attempt'], 1)
        self.assertNotIn('secret-token', repr(t.metrics) + repr(t.spans))

    def test_default_sender_passes_timeout_by_keyword_and_verified_tls(self):
        response = Mock(status=200, headers={})
        response.read.return_value = b'{}'
        with patch('github_pr_stats.transport.build_opener') as build:
            build.return_value.open.return_value = response
            transport = Transport(None, timeout=17)
            self.assertEqual(transport.get('/rate_limit')[0], {})
            self.assertEqual(build.return_value.open.call_args.kwargs, {'timeout': 17})
            import ssl
            https_handler = build.call_args.args[1]
            self.assertEqual(https_handler._context.minimum_version, ssl.TLSVersion.TLSv1_2)
            self.assertEqual(https_handler._context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(https_handler._context.check_hostname)

    def test_thread_wait_accounting_is_worker_local(self):
        import threading
        t = self.make([(200, {}, b'[]')])
        t._cooldown(75)
        t.get(self.path)
        self.assertEqual(t.thread_wait_seconds(), 75)
        other = []
        worker = threading.Thread(target=lambda: other.append(t.thread_wait_seconds()))
        worker.start()
        worker.join()
        self.assertEqual(other, [0])

    def test_bad_content_length_and_header_injection_are_typed(self):
        for length in ['invalid', '-1']:
            response = Mock(status=200, headers={'Content-Length': length})
            t = self.make([response])
            self.assert_error('SCHEMA_INVALID', lambda: t.get(self.path))
            response.close.assert_called_once()
        t = self.make([(200, {'ETag': '"v1"\r\nAuthorization: secret-token'}, b'[]')])
        self.assert_error('SCHEMA_INVALID', lambda: t.get(self.path))

    def test_anonymous_no_authorization(self):
        sender = Mock(return_value=(200, {}, b'{}'))
        Transport(None, sender=sender).get('/rate_limit')
        self.assertNotIn('authorization', {k.lower() for k, _ in sender.call_args.args[0].header_items()})

    def test_safe_absolute_pagination(self):
        t = self.make([(200, {'Link': '<https://api.github.com/repos/example/project/pulls?page=2>; rel="next"'}, b'[]'),
                       (200, {}, b'[]')])
        _, headers = t.get(self.path)
        self.assertIn('link', headers)
        t.get('https://api.github.com/repos/example/project/pulls?page=2')
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.clock.waits, [1])

    def test_numeric_canonical_pagination_aliases_require_observed_id(self):
        repo_body = json.dumps({'id': 1076721820, 'full_name': 'example/project', 'private': False}).encode()
        org_body = json.dumps([{'id': 42, 'full_name': 'example/sub',
                                'owner': {'login': 'example', 'id': 9001}}]).encode()
        t = self.make([
            (200, {}, repo_body),
            (200, {'Link': '<https://api.github.com/repositories/1076721820/pulls?page=2>; rel="next"'}, b'[]'),
            (200, {'Link': '<https://api.github.com/organizations/9001/repos?page=2>; rel="next"'}, org_body),
            (200, {'Link': '<https://api.github.com/repositories/42/pulls/7/files?page=2>; rel="next"'}, b'[]'),
            (200, {'Link': '<https://api.github.com/repositories/999999/pulls?page=2>; rel="next"'}, b'[]'),
        ])
        t.get('/repos/example/project')
        _, headers = t.get(self.path)
        self.assertIn('<https://api.github.com/repos/example/project/pulls?page=2>; rel="next"', headers['link'])
        _, org_headers = t.get('/orgs/example/repos')
        self.assertIn('<https://api.github.com/orgs/example/repos?page=2>; rel="next"', org_headers['link'])
        _, file_headers = t.get('/repos/example/sub/pulls/7/files')
        self.assertIn('<https://api.github.com/repos/example/sub/pulls/7/files?page=2>; rel="next"', file_headers['link'])
        self.assert_error('URL_REJECTED', lambda: t.get(self.path), 4)

    def test_url_attack_matrix_before_send(self):
        targets = ['https://evil.test/repos/a/b', '//evil.test/repos/a/b',
                   'http://api.github.com/repos/a/b', 'https://api.github.com:443/repos/a/b',
                   'https://x@api.github.com/repos/a/b', '/repos/a/b/../b/pulls',
                   '/repos/a/b%2fpulls', '/repos/a/b/pulls\\x', '/repos/a/b/pulls#x',
                   '/repos/a/b/pulls\n', '/repos/a/../pulls', '/search/issues',
                   '/repos/a/b/pulls?access_token=secret-token', '/repos/a/b/pulls?page=1&page=2',
                   '/repos/a/b/pulls?per_page=101', '/repos/a/b/pulls?page=0',
                   '/repos/a/b/pulls?base=%0aX-Evil%3Ayes']
        for target in targets:
            with self.subTest(target=target):
                t = self.make([])
                self.assert_error('URL_REJECTED', lambda: t.get(target), 4)
                self.assertEqual(self.requests, [])

    def test_param_injection_is_encoded_not_a_path(self):
        t = self.make([(200, {}, b'[]')])
        t.get(self.path, {'base': 'release/x&access_token=not-a-token'})
        self.assertIn('base=release%2Fx%26access_token%3Dnot-a-token', self.requests[0][0].full_url)

    def test_link_attack_matrix(self):
        for target in ['https://evil.test/repos/example/project/pulls?page=2',
                       '/repos/example/project/pulls/1/files?page=2',
                       '/repos/example/project/../project/pulls?page=2',
                       'https://api.github.com/repos/example/project/pulls?access_token=x']:
            with self.subTest(target=target):
                t = self.make([(200, {'Link': f'<{target}>; rel="last"'}, b'[]')])
                self.assert_error('URL_REJECTED', lambda: t.get(self.path), 4)
                self.assertEqual(len(self.requests), 1)

    def test_redirect_never_forwards_to_disallowed_origin(self):
        t = self.make([(302, {'Location': 'https://evil.test/repos/a/b'}, b'')])
        self.assert_error('URL_REJECTED', lambda: t.get(self.path), 4)
        self.assertEqual(len(self.requests), 1)

    def test_safe_redirect_is_manual_and_bounded(self):
        t = self.make([(301, {'Location': '/repos/example/renamed/pulls'}, b''), (200, {}, b'[]')])
        self.assertEqual(t.get(self.path)[0], [])
        self.assertEqual(len(self.requests), 2)
        t = self.make([(302, {'location': self.path}, b'')] * 5)
        self.assert_error('RETRIES_EXHAUSTED', lambda: t.get(self.path))
        self.assertEqual(len(self.requests), 5)

    def test_permissions_typed_no_body_echo(self):
        for status, headers, expected in [(401, {}, 'AUTH_INVALID'), (403, {}, 'FORBIDDEN'),
                                          (403, {'X-GitHub-SSO': 'required; url=secret-token'}, 'AUTH_SSO_REQUIRED'),
                                          (404, {}, 'SCOPE_UNAVAILABLE')]:
            with self.subTest(status=status, headers=headers):
                t = self.make([(status, headers, b'{"message":"secret-token"}')])
                self.assert_error(expected, lambda: t.get(self.path), 4)
                self.assertEqual(len(self.requests), 1)

    def test_success_with_sso_partial_results_is_not_complete(self):
        t = self.make([(200, {'X-GitHub-SSO': 'partial-results; organizations=123'}, b'[]')])
        self.assert_error('SCOPE_UNAVAILABLE', lambda: t.get('/orgs/example/repos'), 4)
        self.assertEqual(len(self.requests), 1)

    def test_five_total_attempts_exponential_server_retry(self):
        t = self.make([(503, {}, b'secret-token')] * 5)
        self.assert_error('RETRIES_EXHAUSTED', lambda: t.get(self.path))
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(self.clock.waits, [1, 2, 4, 8])
        self.assertEqual(t.metrics['retry_total'], {'server': 4})
        self.assertEqual(len(t.spans), 5)

    def test_network_retries(self):
        t = self.make([URLError('secret-token'), TimeoutError('secret-token'), (200, {}, b'{}')])
        self.assertEqual(t.get('/rate_limit')[0], {})
        self.assertEqual(self.clock.waits, [1, 2])
        self.assertEqual(t.metrics['requests_total']['network_error'], 2)

    def test_secondary_403_backoff_and_429(self):
        t = self.make([(403, {}, b'{"message":"You have exceeded a secondary rate limit."}'),
                       (403, {}, b'{"message":"secondary rate limit"}'), (200, {}, b'[]')])
        t.get(self.path)
        self.assertEqual(self.clock.waits, [60, 120])
        t = self.make([(429, {'Retry-After': '120'}, b'{}'), (200, {}, b'[]')])
        t.get(self.path)
        self.assertEqual(self.clock.waits, [120])

    def test_retry_after_http_date(self):
        from email.utils import formatdate
        t = self.make([])
        header = formatdate(self.clock.now + 180, usegmt=True)
        t = self.make([(429, {'Retry-After': header}, b'{}'), (200, {}, b'[]')])
        t.get(self.path)
        self.assertEqual(self.clock.waits, [180])

    def test_budget_prevents_an_extra_attempt(self):
        t = self.make([(429, {}, b'{}')], max_wait_seconds=59)
        self.assert_error('RATE_BUDGET_EXCEEDED', lambda: t.get(self.path))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.clock.waits, [])

    def test_shared_gate_cooldown_affects_next_get(self):
        t = self.make([(200, {}, b'[]')])
        t._cooldown(75)
        t.get(self.path)
        self.assertEqual(self.clock.waits, [75])
        self.assertEqual(self.requests[0][2], 1_800_000_075)

    def test_cooldown_extension_during_wait_rechecked(self):
        t = self.make([(200, {}, b'[]')])
        t._cooldown(60)
        original = self.clock.sleep
        def sleep(seconds):
            original(seconds)
            if len(self.clock.waits) == 1:
                t._cooldown(120)
        t._sleep = sleep
        t.get(self.path)
        self.assertEqual(self.clock.waits, [60, 120])

    def test_dynamic_margin_anonymous_one_authenticated_fifty(self):
        for limit, remaining, expected in [(60, 2, 100), (60, 1, 101), (5000, 51, 100), (5000, 50, 101)]:
            with self.subTest(limit=limit, remaining=remaining):
                t = self.make([(200, {'X-RateLimit-Limit': str(limit), 'X-RateLimit-Remaining': str(remaining),
                                      'X-RateLimit-Reset': '1800000100'}, b'[]'), (200, {}, b'[]')])
                t.get(self.path)
                t.get(self.path)
                self.assertEqual(sum(self.clock.waits), expected)

    def test_primary_rate_limit_waits_until_reset(self):
        t = self.make([(403, {'X-RateLimit-Limit': '60', 'X-RateLimit-Remaining': '0',
                              'X-RateLimit-Reset': '1800001000'}, b'{}'), (200, {}, b'[]')])
        t.get(self.path)
        self.assertEqual(self.clock.waits, [1001])

    def test_low_margin_does_not_convert_permission_403_to_rate_error(self):
        t = self.make([(403, {'X-RateLimit-Limit': '5000', 'X-RateLimit-Remaining': '40',
                              'X-RateLimit-Reset': '1800001000'}, b'{}')])
        self.assert_error('FORBIDDEN', lambda: t.get(self.path), 4)
        self.assertEqual(len(self.requests), 1)

    def test_invalid_scalar_deep_and_nonfinite_json(self):
        for body in [b'broken secret-token', b'null', b'1', b'"str"', b'{"n":NaN}', b'[' * 66 + b']' * 66]:
            with self.subTest(body=body[:20]):
                t = self.make([(200, {}, body)])
                self.assert_error('SCHEMA_INVALID', lambda: t.get(self.path))

    def test_size_limit_for_bytes_and_stream(self):
        t = self.make([(200, {}, b' ' * (MAX_RESPONSE_BYTES + 1))])
        self.assert_error('RESOURCE_LIMIT', lambda: t.get(self.path))
        response = Mock(status=200, headers={'content-length': str(MAX_RESPONSE_BYTES + 1)})
        t = self.make([response])
        self.assert_error('RESOURCE_LIMIT', lambda: t.get(self.path))
        response.read.assert_not_called()
        response.close.assert_called_once()

    def test_urllib_http_error_is_not_network_error(self):
        error = HTTPError('https://api.github.com/rate_limit', 401, 'secret-token', {}, io.BytesIO(b'{}'))
        t = self.make([error])
        self.assert_error('AUTH_INVALID', lambda: t.get('/rate_limit'), 4)

    def test_configuration_validation(self):
        for kwargs in [{'rate': 0}, {'rate': float('nan')}, {'max_wait_seconds': -1}, {'timeout': 0}]:
            with self.subTest(kwargs=kwargs):
                self.assert_error('CONFIG_INVALID', lambda: Transport(None, **kwargs), 2)
        self.assert_error('AUTH_INVALID', lambda: Transport('secret-token\n'), 4)

    def test_cache_conditional_revalidation_and_no_permission_fallback(self):
        with temporary_directory() as temp:
            clock = Clock()
            with ResponseCache(Path(temp), 'anonymous', clock=clock) as cache:
                t = self.make([(200, {'ETag': '"v1"'}, b'[{"number":7}]'),
                               (304, {'ETag': '"v1"'}, b''), (403, {}, b'{}'),
                               (304, {}, b'')], cache=cache, refresh=True, token=None)
                t.public_repo_paths.add('example/project')
                self.assertEqual(t.get(self.path)[0], [{'number': 7}])
                self.assertEqual(t.get(self.path)[0], [{'number': 7}])
                headers = {k.lower(): v for k, v in self.requests[1][0].header_items()}
                self.assertEqual(headers['if-none-match'], '"v1"')
                self.assert_error('FORBIDDEN', lambda: t.get(self.path), 4)
                self.assert_error('SCHEMA_INVALID', lambda: t.get(self.path))
                self.assertEqual(t.metrics['cache_revalidated_total'], 1)
                self.assertEqual(len(self.requests), 4)

    def test_cache_only_allowlisted_public_pull_resources(self):
        cache = Mock()
        cache.get.return_value = None
        paths = ['/orgs/example/repos', '/repos/example/project', '/rate_limit', '/repos/private/project/pulls']
        t = self.make([(200, {}, b'{}')] * len(paths), cache=cache, token=None)
        t.public_repo_paths = {'example/project'}
        for path in paths:
            t.get(path)
        cache.get.assert_not_called()
        cache.put.assert_not_called()
        t = self.make([(200, {}, b'[]')], cache=cache, token=None)
        t.public_repo_paths = {'example/project'}
        t.get(self.path)
        cache.get.assert_called_once()
        cache.put.assert_called_once()

    def test_authenticated_allowlisted_requests_never_use_public_cache(self):
        cache = Mock()
        cache.get.return_value = {'data': [], 'headers': {}, 'etag': '"stale"', 'created_at': 0}
        t = self.make([(200, {'X-RateLimit-Limit': '5000', 'X-RateLimit-Remaining': '4999',
                              'X-RateLimit-Reset': '1800003600'}, b'[]')], cache=cache)
        t.public_repo_paths = {'example/project'}
        self.assertEqual(t.get(self.path)[0], [])
        cache.get.assert_not_called()
        cache.put.assert_not_called()
        headers = {k.lower(): v for k, v in self.requests[0][0].header_items()}
        self.assertEqual(headers['authorization'], 'Bearer secret-token')
        self.assertNotIn('if-none-match', headers)
        self.assertEqual(t.metrics['cache_hit_total'], 0)

    def test_private_repository_hint_never_persisted_even_if_allowlisted(self):
        for token in [None, 'secret-token']:
            for data in [{'base': {'repo': {'private': True}}},
                         [{'number': 1, 'base': {'repo': {'private': True}}}],
                         {'base': {'repo': {'visibility': 'internal'}}}]:
                with self.subTest(token_present=token is not None, data=data):
                    cache = Mock()
                    cache.get.return_value = None
                    t = self.make([(200, {'ETag': '"v1"'}, json.dumps(data).encode())],
                                  cache=cache, token=token)
                    t.public_repo_paths = {'example/project'}
                    self.assertEqual(t.get(self.path)[0], data)
                    cache.put.assert_not_called()
                    if token is None:
                        cache.get.assert_called_once()
                        cache.invalidate.assert_called_once()
                    else:
                        cache.get.assert_not_called()

    def test_private_hint_in_old_cache_is_evicted_not_conditionally_reused(self):
        cache = Mock()
        private = {'base': {'repo': {'private': True}}}
        cache.get.return_value = {'data': private, 'headers': {}, 'etag': '"private"', 'created_at': 0}
        t = self.make([(200, {}, b'[]')], cache=cache, token=None)
        t.public_repo_paths = {'example/project'}
        self.assertEqual(t.get(self.path)[0], [])
        cache.invalidate.assert_called_once()
        headers = {k.lower(): v for k, v in self.requests[0][0].header_items()}
        self.assertNotIn('if-none-match', headers)
        self.assertEqual(t.metrics['cache_hit_total'], 0)

    def test_cached_network_failure_does_not_fallback(self):
        cache = Mock()
        cache.get.return_value = {'data': [{'secret': 'do not return'}], 'headers': {}, 'etag': '"x"', 'created_at': 0}
        t = self.make([URLError('failed')] * 5, cache=cache, token=None)
        t.public_repo_paths = {'example/project'}
        self.assert_error('RETRIES_EXHAUSTED', lambda: t.get(self.path))
        self.assertEqual(len(self.requests), 5)


if __name__ == '__main__':
    unittest.main()
