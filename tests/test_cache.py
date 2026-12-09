import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from github_pr_stats.cache import ResponseCache
from github_pr_stats.errors import StatsError


class CacheTests(unittest.TestCase):
    def setUp(self):
        # Inherit the workspace sandbox ACL for this new public-data fixture.
        mkdir = os.mkdir
        if os.name == 'nt':
            with patch('tempfile._os.mkdir', side_effect=lambda p, mode=0o777: mkdir(p, 0o777)):
                self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        else:
            self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.now = 1_800_000_000.0

    def cache(self, principal='secret-token', **kwargs):
        return ResponseCache(self.directory, principal, clock=lambda: self.now, **kwargs)

    def entry(self, **kwargs):
        return {'data': [{'number': 7}], 'headers': {'ETag': '"v1"', 'Set-Cookie': 'secret-cookie'},
                'etag': '"v1"', 'created_at': self.now, **kwargs}

    def files(self):
        return list(self.directory.glob('v1-*.json'))

    def test_round_trip_and_sensitive_headers_removed(self):
        with self.cache() as cache:
            self.assertIsNone(cache.get('absent'))
            cache.put('url', self.entry())
            stored = cache.get('url')
            self.assertEqual(stored['data'], [{'number': 7}])
            self.assertEqual(stored['headers'], {'etag': '"v1"'})
            self.assertEqual(stored['etag'], '"v1"')
            encoded = self.files()[0].read_text(encoding='utf-8')
            self.assertNotIn('secret-token', encoded)
            self.assertNotIn('secret-cookie', encoded)

    def test_context_required(self):
        cache = self.cache()
        with self.assertRaises(StatsError) as caught:
            cache.get('url')
        self.assertEqual(caught.exception.code, 'CACHE_NOT_OPEN')
        self.assertEqual(caught.exception.exit_code, 2)

    def test_hmac_namespaces_isolate_credentials(self):
        with self.cache('one-secret') as cache:
            cache.put('url', self.entry())
            first = self.files()[0].name
        with self.cache('other-secret') as cache:
            self.assertIsNone(cache.get('url'))
            cache.put('url', self.entry(data=[]))
        with self.cache('one-secret') as cache:
            self.assertEqual(cache.get('url')['data'], [{'number': 7}])
        self.assertEqual(len(self.files()), 2)
        self.assertNotIn(hashlib.sha256(b'one-secret').hexdigest(), first)
        for path in self.directory.iterdir():
            self.assertNotIn(b'one-secret', path.read_bytes())
            self.assertNotIn(b'other-secret', path.read_bytes())

    def test_same_instance_reenter_keeps_namespace(self):
        cache = self.cache()
        with cache:
            cache.put('url', self.entry())
        with cache:
            self.assertEqual(cache.get('url')['data'], [{'number': 7}])

    def test_ttl_boundary_and_future_creation_rejected(self):
        with self.cache() as cache:
            cache.put('url', self.entry())
            self.now += 86399
            self.assertIsNotNone(cache.get('url'))
            self.now += 1
            self.assertIsNone(cache.get('url'))
            cache.put('url', self.entry(created_at=self.now + 1))
            self.assertIsNone(cache.get('url'))

    def test_hash_corruption_and_schema_quarantined(self):
        for kind in ['hash', 'schema', 'malformed']:
            with self.subTest(kind=kind), self.cache() as cache:
                cache.put('url', self.entry())
                path = self.files()[0]
                obj = json.loads(path.read_bytes())
                if kind == 'hash':
                    obj['entry']['data'] = []
                elif kind == 'schema':
                    obj['schema'] = 999
                path.write_text('not json' if kind == 'malformed' else json.dumps(obj), encoding='utf-8')
                self.assertIsNone(cache.get('url'))
                self.assertFalse(path.exists())
                self.assertTrue(path.with_suffix('.json.corrupt').exists())

    def test_atomic_replace_failure_leaves_existing_entry(self):
        with self.cache() as cache:
            cache.put('url', self.entry())
            with patch('github_pr_stats.cache.os.replace', side_effect=OSError('secret')):
                with self.assertRaises(StatsError) as caught:
                    cache.put('url', self.entry(data=[]))
            self.assertEqual(caught.exception.code, 'CACHE_IO')
            self.assertNotIn('secret', str(caught.exception))
            self.assertEqual(cache.get('url')['data'], [{'number': 7}])
            self.assertEqual(list(self.directory.glob('.pr-stats-*')), [])

    def test_real_os_lock_busy_then_released_without_removing_lockfile(self):
        with self.cache() as first:
            with self.assertRaises(StatsError) as caught:
                with self.cache():
                    self.fail('second lock must not be acquired')
            self.assertEqual(caught.exception.code, 'CACHE_BUSY')
            self.assertEqual(caught.exception.exit_code, 2)
            first.put('url', self.entry())
        # Persisting the lock file does not create a permanent stale lock.
        self.assertTrue((self.directory / '.github-pr-stats.lock').exists())
        with self.cache() as cache:
            self.assertIsNotNone(cache.get('url'))

    def test_lru_budget_and_foreign_file_preserved(self):
        other = self.directory / 'unrelated.json'
        other.write_text('must survive', encoding='utf-8')
        with self.cache(max_bytes=500) as cache:
            cache.put('one', self.entry(data=[{'x': 'x' * 160}]))
            self.now += 1
            cache.put('two', self.entry(data=[{'x': 'y' * 160}]))
            self.assertLessEqual(sum(p.stat().st_size for p in self.files()), 500)
            self.assertEqual(len(self.files()), 1)
            self.assertIsNotNone(cache.get('two'))
        self.assertEqual(other.read_text(encoding='utf-8'), 'must survive')

    def test_invalid_entry_and_budget_bounds(self):
        with self.cache() as cache:
            for entry in [self.entry(data=None), self.entry(created_at=True), {}, self.entry(data={'x': float('nan')})]:
                with self.subTest(entry=entry), self.assertRaises(StatsError) as caught:
                    cache.put('url', entry)
                self.assertEqual(caught.exception.code, 'CACHE_INVALID')
        for kwargs in [{'ttl_seconds': 0}, {'max_bytes': 0}]:
            with self.assertRaises(StatsError):
                self.cache(**kwargs)

    def test_invalidate_does_not_allow_old_content(self):
        with self.cache() as cache:
            cache.put('url', self.entry())
            cache.invalidate('url')
            self.assertIsNone(cache.get('url'))

    def test_untrusted_marker_rejected(self):
        (self.directory / '.github-pr-stats-cache-v1').write_text('foreign marker', encoding='utf-8')
        with self.assertRaises(StatsError) as caught:
            with self.cache():
                pass
        self.assertEqual(caught.exception.code, 'CACHE_INVALID')


if __name__ == '__main__':
    unittest.main()
