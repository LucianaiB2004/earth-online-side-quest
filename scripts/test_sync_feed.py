"""Failure handling for scripts/sync-feed.py. No live network."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).with_name('sync-feed.py')

spec = importlib.util.spec_from_file_location('sync_feed', SCRIPT)
sync_feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync_feed)

RSS = '''<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<item>
  <title>AIHOT 日报 · 2026-12-17 — 新模型</title>
  <link>https://aihot.news/daily/2026-12-17</link>
  <pubDate>Wed, 17 Dec 2026 00:00:00 GMT</pubDate>
  <description><![CDATA[<p>来源摘要</p><a href="https://aihot.news/items/abc123">事件</a>]]></description>
</item>
<item>
  <title>忽略</title>
  <link>https://evil.test/news</link>
  <description><![CDATA[<p>nope</p>]]></description>
</item>
</channel></rss>
'''.encode()

CACHE = {
    'source': 'https://aihot.news/feed/daily.xml',
    'fetchedAt': '2020-01-02T03:04:05+00:00',
    'items': [{
        'title': '缓存日报',
        'summary': '缓存摘要',
        'url': 'https://aihot.news/daily/2020-01-02',
        'publishedAt': 'Thu, 02 Jan 2020 00:00:00 GMT',
        'entries': [],
    }],
}


class Body:
    def __init__(self, payload, headers=None):
        self.payload = payload
        self.headers = headers or {}

    def read(self, _limit=-1):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def http_error(code, reason, body=b''):
    return urllib.error.HTTPError(
        sync_feed.URL, code, reason, hdrs={'Content-Type': 'text/plain'}, fp=io.BytesIO(body),
    )


def scripted(*results):
    queue = list(results)

    def opener(request, timeout):
        opener.calls.append((request.full_url, timeout))
        if not queue:
            raise AssertionError('unexpected request ' + request.full_url)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    opener.calls = []
    return opener


class SyncFeedTests(unittest.TestCase):
    def sync(self, target, opener, **kwargs):
        slept = []
        kwargs.setdefault('backoff', sync_feed.RETRY_BACKOFF_SECONDS)
        kwargs.setdefault('attempts', 3)
        kwargs.setdefault('timeout', 20)
        kwargs.setdefault('fallback_url', '')
        status = sync_feed.sync(
            target=target,
            opener=opener,
            sleep=slept.append,
            **kwargs,
        )
        return status, slept

    def test_retries_then_syncs_fresh_feed(self):
        opener = scripted(
            http_error(522, 'Connection Timeout with Origin Server'),
            Body(RSS),
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            status, slept = self.sync(target, opener)
            data = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual(status, 'fresh')
        self.assertEqual(slept, [5])
        self.assertEqual(data['source'], sync_feed.URL)
        self.assertEqual(len(data['items']), 1)
        self.assertEqual(data['items'][0]['title'], 'AIHOT 日报 · 2026-12-17 — 新模型')
        self.assertEqual(data['items'][0]['summary'], '来源摘要')
        self.assertEqual(data['items'][0]['url'], 'https://aihot.news/daily/2026-12-17')
        self.assertEqual(data['items'][0]['entries'], [{'title': '事件', 'url': 'https://aihot.news/items/abc123'}])
        self.assertTrue(data['fetchedAt'])
        self.assertEqual([url for url, _timeout in opener.calls], [sync_feed.URL, sync_feed.URL])

    def test_gzip_rss_syncs(self):
        opener = scripted(Body(sync_feed.gzip.compress(RSS), {'Content-Encoding': 'gzip'}))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            status, slept = self.sync(target, opener, attempts=1)
            data = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual(status, 'fresh')
        self.assertEqual(slept, [])
        self.assertEqual(data['items'][0]['summary'], '来源摘要')

    def test_http_522_keeps_existing_snapshot_without_rewriting_it(self):
        opener = scripted(
            http_error(522, 'Connection Timeout with Origin Server'),
            http_error(522, 'Connection Timeout with Origin Server'),
            http_error(522, 'Connection Timeout with Origin Server'),
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            target.write_text(json.dumps(CACHE, ensure_ascii=False), encoding='utf-8')
            original = target.read_bytes()
            status, slept = self.sync(target, opener, fallback_url='https://example.test/daily-news.json')
            self.assertEqual(target.read_bytes(), original)
        self.assertEqual(status, 'cached')
        self.assertEqual(slept, [5, 15])
        self.assertEqual(len(opener.calls), 3)

    def test_timeout_restores_published_snapshot_without_changing_fetched_at(self):
        fallback = 'https://lucianaib2004.github.io/earth-online-side-quest/daily-news.json'
        payload = json.dumps(CACHE, ensure_ascii=False).encode()
        opener = scripted(
            urllib.error.URLError(TimeoutError('timed out')),
            urllib.error.URLError(TimeoutError('timed out')),
            urllib.error.URLError(TimeoutError('timed out')),
            Body(payload, {'Content-Type': 'application/json'}),
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            status, _slept = self.sync(target, opener, fallback_url=fallback)
            data = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual(status, 'cached')
        self.assertEqual(data['fetchedAt'], '2020-01-02T03:04:05+00:00')
        self.assertEqual(data['items'][0]['title'], '缓存日报')
        self.assertEqual(opener.calls[-1][0], fallback)

    def test_outage_without_cache_is_unavailable(self):
        opener = scripted(
            TimeoutError('The read operation timed out'),
            TimeoutError('The read operation timed out'),
            TimeoutError('The read operation timed out'),
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            status, _slept = self.sync(target, opener, fallback_url='http://example.test/daily-news.json')
            self.assertFalse(target.exists())
        self.assertEqual(status, 'unavailable')
        self.assertEqual(len(opener.calls), 3)

    def test_empty_or_malformed_feed_uses_cache_instead_of_failing(self):
        empty = b'<?xml version="1.0"?><rss><channel></channel></rss>'
        opener = scripted(Body(empty), Body(b'<not xml'))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            target.write_text(json.dumps(CACHE), encoding='utf-8')
            original = target.read_bytes()
            status, _slept = self.sync(target, opener, attempts=2)
            self.assertEqual(target.read_bytes(), original)
        self.assertEqual(status, 'cached')

    def test_http_406_still_fails_without_touching_the_cache(self):
        opener = scripted(http_error(406, 'Not Acceptable', b'identity encoding is refused'))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            with self.assertRaises(sync_feed.FatalFeedError) as caught:
                self.sync(target, opener, fallback_url='https://example.test/daily-news.json')
            self.assertFalse(target.exists())
        self.assertIn('HTTP 406', str(caught.exception))
        self.assertEqual(len(opener.calls), 1)

    def test_invalid_local_cache_is_replaced_by_a_published_snapshot(self):
        bad_local = dict(CACHE)
        bad_local['items'] = [dict(CACHE['items'][0], url='https://evil.test/x')]
        opener = scripted(
            http_error(522, 'Connection Timeout with Origin Server'),
            Body(json.dumps(CACHE, ensure_ascii=False).encode()),
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            target.write_text(json.dumps(bad_local), encoding='utf-8')
            status, _slept = self.sync(
                target, opener, attempts=1,
                fallback_url='https://example.test/daily-news.json',
            )
            data = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual(status, 'cached')
        self.assertEqual(data['fetchedAt'], '2020-01-02T03:04:05+00:00')
        self.assertEqual(data['items'][0]['url'], 'https://aihot.news/daily/2020-01-02')

    def test_unsafe_cached_snapshot_is_rejected(self):
        bad_local = dict(CACHE)
        bad_local['items'] = [dict(CACHE['items'][0], url='javascript:alert(1)')]
        bad_remote = dict(CACHE)
        bad_remote['items'] = [dict(CACHE['items'][0], url='https://user:password@aihot.news/daily/2020-01-02')]
        opener = scripted(
            http_error(503, 'Service Unavailable'),
            Body(json.dumps(bad_remote).encode()),
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            target.write_text(json.dumps(bad_local), encoding='utf-8')
            status, _slept = self.sync(
                target, opener, attempts=1,
                fallback_url='https://example.test/daily-news.json',
            )
            self.assertFalse(sync_feed.local_snapshot_usable(target))
        self.assertEqual(status, 'unavailable')

    def test_run_writes_github_output_and_client_errors_exit(self):
        output = tempfile.NamedTemporaryFile(delete=False)
        output.close()
        previous = os.environ.get('GITHUB_OUTPUT')
        original_sync = sync_feed.sync
        os.environ['GITHUB_OUTPUT'] = output.name
        try:
            sync_feed.sync = lambda: 'cached'
            self.assertEqual(sync_feed.run(), 'cached')
            self.assertIn('feed_status=cached\n', Path(output.name).read_text(encoding='utf-8'))

            def boom():
                raise sync_feed.FatalFeedError('HTTP 406 Not Acceptable')

            sync_feed.sync = boom
            with self.assertRaises(SystemExit) as caught:
                sync_feed.run()
            self.assertIn('AIHOT RSS request failed: HTTP 406', str(caught.exception))
        finally:
            sync_feed.sync = original_sync
            if previous is None:
                os.environ.pop('GITHUB_OUTPUT', None)
            else:
                os.environ['GITHUB_OUTPUT'] = previous
            Path(output.name).unlink(missing_ok=True)

    def test_workflow_publishes_only_with_a_usable_feed(self):
        workflow = (ROOT / '.github' / 'workflows' / 'deploy.yml').read_text(encoding='utf-8')
        self.assertIn("cron: '17 * * * *'", workflow)
        self.assertIn('python scripts/sync-feed.py', workflow)
        self.assertIn('FEED_FALLBACK_URL:', workflow)
        self.assertIn("feed_status == 'fresh'", workflow)
        self.assertIn("feed_status == 'cached'", workflow)
        self.assertIn("python -m unittest discover -s scripts -p 'test_*.py'", workflow)
        self.assertNotIn('feed_status != ', workflow)


def handler_for(status):
    reason = 'Connection Timeout with Origin Server' if status == 522 else 'Not Acceptable'

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'upstream unavailable'
            self.send_response(status, reason)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    return Handler


class CommandTests(unittest.TestCase):
    def run_script(self, status, target, seed=None):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(status))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        output = tempfile.NamedTemporaryFile(delete=False)
        output.close()
        if seed is not None:
            target.write_text(seed, encoding='utf-8')
            before = target.read_bytes()
        else:
            before = None
        env = os.environ.copy()
        env.update({
            'FEED_URL': f'http://127.0.0.1:{server.server_address[1]}/feed',
            'FEED_TARGET': str(target),
            'FEED_ATTEMPTS': '3',
            'FEED_BACKOFF': '0,0',
            'FEED_TIMEOUT': '5',
            'GITHUB_OUTPUT': output.name,
        })
        env.pop('FEED_FALLBACK_URL', None)
        started = time.monotonic()
        try:
            completed = subprocess.run(
                [sys.executable, str(SCRIPT)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
        elapsed = time.monotonic() - started
        github_output = Path(output.name).read_text(encoding='utf-8')
        Path(output.name).unlink(missing_ok=True)
        return completed, github_output, before, elapsed

    def test_cli_http_522_keeps_the_cached_file_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            seed = json.dumps(CACHE, ensure_ascii=False)
            completed, github_output, before, elapsed = self.run_script(522, target, seed)
            self.assertEqual(target.read_bytes(), before)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn('HTTP 522 Connection Timeout with Origin Server', completed.stdout)
        self.assertIn('feed_status=cached', completed.stdout)
        self.assertIn('feed_status=cached', github_output)
        self.assertLess(elapsed, 10)

    def test_cli_timeouts_without_a_cache_skip_publish_and_exit_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            completed, github_output, _before, elapsed = self.run_script(522, target)
            self.assertFalse(target.exists())
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn('feed_status=unavailable', completed.stdout)
        self.assertIn('feed_status=unavailable', github_output)
        self.assertLess(elapsed, 10)

    def test_cli_http_406_still_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'daily-news.json'
            completed, github_output, _before, _elapsed = self.run_script(406, target)
            self.assertFalse(target.exists())
        self.assertEqual(completed.returncode, 1, completed.stdout)
        self.assertIn('AIHOT RSS request failed: HTTP 406', completed.stderr)
        self.assertNotIn('feed_status=', github_output)


if __name__ == '__main__':
    unittest.main()
