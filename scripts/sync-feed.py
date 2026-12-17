"""Fetch the AIHOT daily RSS and write public/daily-news.json.

Transient upstream failures (timeouts, connection errors, HTTP 408/429 and
5xx, including Cloudflare 522) are retried. If the feed is still unavailable,
an existing valid snapshot or the last published Pages copy is kept and the
process exits 0. With no snapshot, the process still exits 0 and reports
feed_status=unavailable so deployment can be skipped instead of replacing the
live site. Other HTTP 4xx errors fail the process; those are request bugs,
not origin outages. Cached snapshots keep their original fetchedAt.
"""
import http.client
import json
import os
import re
import html
import gzip
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from html.parser import HTMLParser

URL = 'https://aihot.news/feed/daily.xml'
RSS_ACCEPT = 'application/rss+xml, application/xml, text/xml, */*'
JSON_ACCEPT = 'application/json, */*'
# 522/523/524 are Cloudflare's origin timeout statuses. They arrive as HTTP
# errors, not as a hung socket, and they are the failure the hourly deploy hits.
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
ATTEMPTS = 3
# Long enough for a slow but healthy response. Cloudflare 522s return sooner
# than this; a hung socket is cut off here and then retried.
TIMEOUT = 30
RETRY_BACKOFF_SECONDS = (5, 15)


class TransientFeedError(Exception):
    pass


class FatalFeedError(Exception):
    pass


class FeedContentError(Exception):
    pass


class Directory(HTMLParser):
    def __init__(self):
        super().__init__()
        self.entries = []
        self.current = None
    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get('href', '')
        if tag == 'a' and href.startswith('https://aihot.news/items/'):
            self.current = {'title': '', 'url': href}
    def handle_data(self, data):
        if self.current is not None:
            self.current['title'] += data
    def handle_endtag(self, tag):
        if tag == 'a' and self.current is not None:
            self.entries.append(self.current)
            self.current = None

def plain(value):
    return html.unescape(re.sub(r'<[^>]+>', ' ', value or '')).strip()

def default_target():
    return Path(__file__).resolve().parents[1] / 'public' / 'daily-news.json'

def env_int(name, default):
    raw = os.environ.get(name, '').strip()
    return int(raw) if raw.isdigit() else default

def env_backoff():
    raw = os.environ.get('FEED_BACKOFF', '').strip()
    if not raw:
        return RETRY_BACKOFF_SECONDS
    values = []
    for part in raw.split(','):
        part = part.strip()
        if not part:
            continue
        try:
            values.append(float(part))
        except ValueError:
            return RETRY_BACKOFF_SECONDS
    return tuple(values) or RETRY_BACKOFF_SECONDS

def backoff_for(index, backoff):
    if not backoff:
        return 0
    if index < len(backoff):
        return backoff[index]
    return backoff[-1]

def error_detail(error):
    try:
        raw = error.read(500)
    except Exception:
        return ''
    if not raw:
        return ''
    text = raw.decode('utf-8', errors='replace')
    return re.sub(r'\s+', ' ', text).strip()[:180]

def fetch_bytes(url, timeout, opener, accept, accept_encoding):
    # AIHOT rejects identity encoding with HTTP 406 and only sends gzip or brotli.
    headers = {
        'User-Agent': 'EarthOnline/1.0 RSS reader',
        'Accept': accept,
    }
    if accept_encoding:
        headers['Accept-Encoding'] = accept_encoding
    request = urllib.request.Request(url, headers=headers)
    try:
        with opener(request, timeout=timeout) as response:
            payload = response.read(2_000_000)
            encoding = (getattr(response, 'headers', {}) or {}).get('Content-Encoding') or ''
            encoding = encoding.lower()
    except urllib.error.HTTPError as error:
        message = f'HTTP {error.code} {error.reason}'.strip()
        detail = error_detail(error)
        if detail:
            message = f'{message}: {detail}'
        if error.code in TRANSIENT_STATUS or error.code >= 500:
            raise TransientFeedError(message) from error
        raise FatalFeedError(message) from error
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as error:
        reason = getattr(error, 'reason', error)
        raise TransientFeedError(f'connection failed: {reason}') from error
    if 'gzip' in encoding or payload[:2] == b'\x1f\x8b':
        try:
            payload = gzip.decompress(payload)
        except OSError as error:
            raise FeedContentError(f'gzip payload could not be decoded: {error}') from error
    return payload

def items_from_payload(payload):
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as error:
        raise FeedContentError(f'AIHOT RSS was not valid XML: {error}') from error
    items = []
    for item in root.findall('./channel/item')[:30]:
        url = item.findtext('link', '')
        if not url.startswith('https://aihot.news/'):
            continue
        description = item.findtext('description', '')
        # The first paragraph is the publisher's summary, not a generated rewrite.
        first = re.search(r'<p>(.*?)</p>', description, re.S)
        directory = Directory()
        directory.feed(description)
        items.append(dict(title=plain(item.findtext('title')), url=url,
                          entries=directory.entries,
                          summary=plain(first.group(1) if first else description),
                          publishedAt=item.findtext('pubDate', '')))
    if not items:
        raise FeedContentError('AIHOT RSS returned no valid items; refusing an empty deployment')
    return items

def safe_aihot_url(url):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or '').lower()
    return parsed.scheme == 'https' and host == 'aihot.news' and not parsed.username and not parsed.password

def snapshot_usable(data):
    """Match the checks loadBulletin applies, so a restored file still renders."""
    if not isinstance(data, dict):
        return False
    fetched_at = data.get('fetchedAt')
    items = data.get('items')
    if not isinstance(fetched_at, str) or not fetched_at:
        return False
    try:
        datetime.fromisoformat(fetched_at.replace('Z', '+00:00'))
    except ValueError:
        return False
    if not isinstance(items, list) or not items:
        return False
    for item in items:
        if not isinstance(item, dict):
            return False
        url = item.get('url')
        title = item.get('title')
        summary = item.get('summary')
        if not isinstance(url, str) or not safe_aihot_url(url):
            return False
        if not isinstance(title, str) or not title:
            return False
        if not isinstance(summary, str):
            return False
        entries = item.get('entries', [])
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            return False
    return True

def local_snapshot_usable(path):
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f'Ignoring unreadable feed cache {path}: {error}')
        return False
    if not snapshot_usable(data):
        print(f'Ignoring invalid feed cache {path}')
        return False
    return True

def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not text.endswith('\n'):
        text += '\n'
    temporary = path.with_name(path.name + '.tmp')
    try:
        temporary.write_text(text, encoding='utf-8')
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

def write_snapshot(path, items):
    payload = dict(source=URL, fetchedAt=datetime.now(timezone.utc).isoformat(), items=items)
    write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))

def load_remote_snapshot(url, timeout, opener, attempts, sleep, backoff):
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != 'https' or not parsed.hostname:
        print(f'Ignoring feed fallback URL that is not https: {url}')
        return None
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            payload = fetch_bytes(url, timeout, opener, JSON_ACCEPT, None)
            data = json.loads(payload.decode('utf-8-sig'))
        except FatalFeedError as error:
            print(f'Cached feed attempt {attempt}/{attempts} failed: {error}')
            return None
        except (TransientFeedError, FeedContentError, json.JSONDecodeError, UnicodeError) as error:
            last_error = error
            print(f'Cached feed attempt {attempt}/{attempts} failed: {error}')
            if attempt < attempts:
                sleep(backoff_for(0, backoff))
            continue
        if not snapshot_usable(data):
            print(f'Cached feed at {url} is not a usable AIHOT snapshot')
            return None
        return payload.decode('utf-8-sig')
    print(f'No published feed could be restored ({last_error})')
    return None

def sync(url=None, target=None, fallback_url=None, attempts=None, timeout=None, sleep=None, opener=None, backoff=None):
    """Return fresh, cached, or unavailable. FatalFeedError means the run must fail."""
    if url is None:
        url = os.environ.get('FEED_URL', URL)
    if target is None:
        env_target = os.environ.get('FEED_TARGET', '').strip()
        target = Path(env_target) if env_target else default_target()
    else:
        target = Path(target)
    if fallback_url is None:
        fallback_url = os.environ.get('FEED_FALLBACK_URL', '').strip()
    if attempts is None:
        attempts = env_int('FEED_ATTEMPTS', ATTEMPTS)
    attempts = max(1, int(attempts))
    if timeout is None:
        timeout = env_int('FEED_TIMEOUT', TIMEOUT)
    if sleep is None:
        sleep = time.sleep
    if opener is None:
        opener = urllib.request.urlopen
    if backoff is None:
        backoff = env_backoff()
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            payload = fetch_bytes(url, timeout, opener, RSS_ACCEPT, 'gzip')
            items = items_from_payload(payload)
        except FatalFeedError:
            raise
        except (TransientFeedError, FeedContentError) as error:
            last_error = error
            print(f'AIHOT RSS attempt {attempt}/{attempts} failed: {error}')
            if attempt < attempts:
                sleep(backoff_for(attempt - 1, backoff))
            continue
        write_snapshot(target, items)
        print(f'Synced {len(items)} AIHOT daily issues')
        return 'fresh'
    if local_snapshot_usable(target):
        print(f'AIHOT RSS unavailable ({last_error}). Keeping existing {target.name}.')
        print('::notice title=AIHOT RSS::Upstream feed is unavailable. Keeping the existing daily-news.json.')
        return 'cached'
    restored = load_remote_snapshot(fallback_url, timeout, opener, attempts=min(2, attempts), sleep=sleep, backoff=backoff)
    if restored is not None:
        write_text(target, restored)
        print(f'AIHOT RSS unavailable ({last_error}). Restored the last published feed from {fallback_url}.')
        print('::notice title=AIHOT RSS::Upstream feed is unavailable. Publishing the last cached daily-news.json.')
        return 'cached'
    print(f'AIHOT RSS unavailable ({last_error}). No cached feed; this run will not publish a new site.')
    print('::warning title=AIHOT RSS::Upstream feed is unavailable and no cached snapshot exists. Skipping Pages deployment so the last published site stays online.')
    return 'unavailable'

def publish_status(status):
    print(f'feed_status={status}')
    output = os.environ.get('GITHUB_OUTPUT')
    if not output:
        return
    with open(output, 'a', encoding='utf-8') as handle:
        handle.write(f'feed_status={status}\n')

def run():
    try:
        status = sync()
    except FatalFeedError as error:
        raise SystemExit(f'AIHOT RSS request failed: {error}') from error
    publish_status(status)
    return status

if __name__ == '__main__':
    run()
