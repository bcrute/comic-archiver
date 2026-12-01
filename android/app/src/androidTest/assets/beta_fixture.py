"""Disposable-emulator site stand-in; never packaged in the application's APK.

Only HTTPX's socket boundary is replaced. Native cookie authority, Transport,
Tapas parsers, worker, publication and archive bytes remain production code.
Unknown requests fail locally; no request can reach a real provider or account.
"""
import hashlib
import json
import struct
import threading
import time
import zlib

import httpx

_lock = threading.Lock()
_release = threading.Event()
_blocked = threading.Event()
_installed = False
_did_block = False
_upgrade_pending = False
_paid_history = False
_comic_owned = False
_requests = set()
_request_count = 0
_asset_requests = 0
_asset_cookie_leaks = 0
_unexpected = 0
_unexpected_seen = []
_browser_agent_seen = False
_fast_asset_clients = 0
_transfer_gate = {}
_recreation_trace = None


def png(seed):
    """Real, deterministic incompressible pages, large enough to block a SAF pipe."""
    width = height = 512
    pixels = hashlib.shake_256(seed).digest(width * height * 3)
    scanlines = b''.join(b'\0' + pixels[i * width * 3:(i + 1) * width * 3] for i in range(height))

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(scanlines, level=0)) + chunk(b'IEND', b''))


PAGES = (png(b'android-beta-page-one'), png(b'android-beta-page-two'))
ASSETS = tuple(f'https://us-a.tapas.io/pc/integration/{i}.png?signature=FIXTURE' for i in (1, 2))
UPGRADE_ASSETS = tuple(f'https://us-a.tapas.io/pc/integration/upgrade-{i}.png?signature=FIXTURE' for i in (1, 2))
NOVEL_TEXT = 'A silver fixture chapter survives a cold restart.'


def episode(key, *, novel=False, locked=False):
    return {'id': key, 'title': 'Silver Chapter One' if novel else ('Locked Gate' if locked else 'Golden Open'),
            'scene': 3 if key == 9002 else 2 if locked else 1,
            'must_pay': locked, 'scheduled': False, 'book': novel, 'free': not novel and not locked and not (_comic_owned and key == 9001),
            'unlocked': (novel or (_comic_owned and key == 9001)) and not locked, 'closing_date': None}


def series(key):
    if key in (3033, 4044):
        return {'id': key, 'title': 'Sitemap novel' if key == 3033 else 'Mature comic',
                'url': 'sitemap-novel' if key == 3033 else 'mature-comic', 'comic': key == 4044, 'book': key == 3033}
    novel = key == 2002
    return {'id': key, 'title': 'Silver Novel' if novel else 'Golden Comic',
            'url': 'silver-novel' if novel else 'golden-comic', 'comic': not novel, 'book': novel}


def list_page(category, page):
    key, slug, title = (1001, 'golden-comic', 'Golden Comic') if page == 1 else (2002, 'silver-novel', 'Silver Novel')
    kind = '&amp;type=ALL' if category == 'FREE_EPISODES' else ''
    next_page = 2 if page == 1 else page
    more = (f'<section class="paging-wrap"><a class="paging__button--next{ " disabled" if page == 2 else ""}" '
            f'href="/reading-list?category={category}{kind}&amp;pageNumber={next_page}">Next</a></section>')
    tabs = ''.join(f'<a href="/reading-list?category={key}">{key.title()}</a>'
                   for key in ('SUBSCRIBED', 'UPDATED', 'RECENT'))
    filters = ('<nav class="section-filter"><ul><li data-type="FREE_EPISODES" '
               f'class="filter-item{ " on" if category == "FREE_EPISODES" else ""}">'
               '<a class="item-title" href="/reading-list?category=FREE_EPISODES&amp;type=ALL">Free Episodes</a>'
               '</li></ul></nav><nav class="section-sort"><ul><li class="sort-item on">'
               '<a class="item-title">All</a></li></ul></nav>')
    viewport = '' if _native_diagnostic_geometry else '<meta name="viewport" content="width=device-width,initial-scale=1">'
    spacer = '<div style="height:1000px"></div>' if _native_diagnostic_geometry else ''
    return ('<!doctype html><html><head>' + viewport +
            '<style>body{margin:16px}a{display:inline-block;padding:12px}</style></head>'
            f'<body><a href="/reading-list">Library</a>{tabs}{filters}<ul class="content-list-wrap"><li class="content-item" '
            f'data-tiara-event-meta-series-id="{key}"><a href="/series/{slug}">{title}</a>'
            f'</li></ul>{spacer}{more}</body></html>').encode()


class PageStream(httpx.SyncByteStream):
    def __init__(self, data, block):
        self.data, self.block = data, block

    def __iter__(self):
        for offset in range(0, len(self.data), 65536):
            yield self.data[offset:offset + 65536]
            if self.block and offset == 0:
                with _lock:
                    _transfer_gate.update(started=time.monotonic(), timed_out=False)
                _blocked.set()
                try:
                    if not _release.wait(120):
                        with _lock:
                            _transfer_gate['timed_out'] = True
                        raise httpx.ReadTimeout('The stand-in transfer was not released.')
                finally:
                    with _lock:
                        _transfer_gate['finished'] = time.monotonic()
                    _blocked.clear()


def serve(request):
    global _request_count, _asset_requests, _asset_cookie_leaks, _unexpected, _browser_agent_seen, _did_block
    host, path = request.url.host, request.url.path
    with _lock:
        _request_count += 1
        _requests.add((host, path, str(request.url.query, 'ascii')))
        _browser_agent_seen |= request.headers.get('User-Agent', '').startswith('Mozilla/')
    if request.method != 'GET':
        with _lock:
            _unexpected += 1
            _unexpected_seen.append(f'{request.method} {host}{path}'[:120])
        return httpx.Response(405)
    if host == 'story-api.tapas.io' and path == '/cosmos/api/v1/landing/genre':
        cards = []
        if _native_diagnostic_geometry and request.url.params.get('category_type') == 'MATURE_COMIC':
            cards.append({'seriesId': 4044, 'title': 'Mature comic', 'category': {'key': 'MATURE_COMIC'}})
        return httpx.Response(200, json={'data': {'items': cards, 'selectedGenre': {'value': 'All'},
            'selectedBm': {'key': 'ALL'}}, 'meta': {'pagination': {'page': 0, 'size': 25, 'totalCount': len(cards), 'last': True}}})
    if host == 'tapas.io' and path in ('/sitemap.xml', '/sitemap-comic.xml', '/sitemap-novel.xml'):
        namespace = 'http://www.sitemaps.org/schemas/sitemap/0.9'
        if path == '/sitemap.xml':
            entries = ''.join(f'<sitemap><loc>https://tapas.io/sitemap-{kind}.xml</loc></sitemap>'
                              for kind in ('comic', 'novel'))
            xml = f'<sitemapindex xmlns="{namespace}">{entries}</sitemapindex>'
        else:
            slug = 'golden-comic' if path == '/sitemap-comic.xml' else 'silver-novel'
            if _native_diagnostic_geometry and path == '/sitemap-novel.xml':
                slug = 'sitemap-novel'
            xml = f'<urlset xmlns="{namespace}"><url><loc>https://tapas.io/series/{slug}</loc></url></urlset>'
        return httpx.Response(200, text=xml)
    if host == 'us-a.tapas.io' and path in {httpx.URL(url).path for url in (*ASSETS, *UPGRADE_ASSETS)}:
        with _lock:
            _asset_requests += 1
            if request.headers.get('Cookie'):
                _asset_cookie_leaks += 1
                return httpx.Response(403)
            block = path.endswith(('/1.png', '/upgrade-1.png')) and not _did_block
            if block:
                _did_block = True
        return httpx.Response(200, headers={'Content-Type': 'image/png'},
                              stream=PageStream(PAGES[0 if path.endswith(('/1.png', '/upgrade-1.png')) else 1], block))
    if host in {'m.tapas.io', 'tapas.io'}:
        authenticated = any(value.strip() == 'fixture_session=READY'
                            for value in request.headers.get('Cookie', '').split(';'))
        if path == '/who-am-i':
            return httpx.Response(200, json={'data': {'user': {'id': 4242}} if authenticated else {}})
        if not authenticated:
            return httpx.Response(401)
        if path == '/' and host == 'tapas.io':
            return httpx.Response(200, html='<html><body><a href="/reading-list">Library</a></body></html>')
        if path == '/profile/transactions' and host == 'tapas.io':
            body = ('<div class="tr"><div>Episode unlock</div><a href="/series/silver-novel">Novel</a></div>'
                    if _paid_history else '')
            return httpx.Response(200, json={'code': 200, 'data': {'pagination': {'index': 0, 'has_next': False},
                                                                   'body': body}})
        if path == '/reading-list':
            category = request.url.params.get('category', 'UPDATED')
            page = request.url.params.get('pageNumber', '1')
            if category in {'SUBSCRIBED', 'UPDATED', 'RECENT', 'FREE_EPISODES'} and page in {'1', '2'}:
                return httpx.Response(200, content=list_page(category, int(page)),
                                      headers={'Content-Type': 'text/html'})
        for key in ((1001, 2002, 3033, 4044) if _native_diagnostic_geometry else (1001, 2002)):
            info = series(key)
            if path == f'/series/{key}':
                return httpx.Response(200, json={'data': info})
            if path == f'/series/{key}/episodes':
                episodes = [episode(9100, novel=True)] if key == 2002 else [episode(9001), episode(9003, locked=True)]
                if key in (3033, 4044):
                    episodes = [episode(key + 10, novel=key == 3033) | {'free': True, 'unlocked': False}]
                if key == 1001 and _upgrade_pending:
                    episodes.append(episode(9002))
                return httpx.Response(200, json={'data': {'pagination': {'total': len(episodes), 'has_next': False},
                                                         'episodes': episodes}})
            if path in {f'/series/{info["url"]}', f'/series/{info["url"]}/info'}:
                return httpx.Response(200, html=f'<html><script>var seriesId={key};</script>'
                                      '<div class="js-series-description"><span class="description__body">'
                                      'Offline integration fixture.</span></div></html>')
        for key in (9001, 9002, 9003, 9100):
            if path == f'/episode/{key}/info':
                return httpx.Response(200, json={'data': episode(key, novel=key == 9100, locked=key == 9003)})
        if path in {'/episode/9001', '/episode/9002'}:
            key = path.rsplit('/', 1)[-1]
            urls = UPGRADE_ASSETS if key == '9002' else ASSETS
            images = ''.join(f'<img class="content__img" data-src="{url}">' for url in urls)
            return httpx.Response(200, html='<script>var seriesId=1001;</script>'
                                  f'<div id="episode-{key}"><article>{images}</article></div>')
        if path == '/episode/9100':
            return httpx.Response(200, html='<script>var seriesId=2002;</script>'
                                  f'<div id="episode-9100"><div id="epub-9100" class="ep-epub-content"><p>{NOVEL_TEXT}</p>'
                                  '<p><em>Comics and novels use the real writers.</em></p></div></div>')
    with _lock:
        _unexpected += 1
        _unexpected_seen.append(f'{request.method} {host}{path}?{str(request.url.query, "ascii")}'[:120])
    return httpx.Response(404, text='Unmapped stand-in request; external networking is disabled.')


def client():
    return httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=False)


def browser_asset_client(fast):
    global _fast_asset_clients
    if fast:
        with _lock:
            _fast_asset_clients += 1
    return client()


def browser_response(url, cookie, method='GET'):
    """Only the native test WebView calls this network-response seam.

    Cookie is read from its actual bound profile, not installed by the fixture.
    This qualifies profile authority and browser execution, not a TLS wire capture.
    """
    parsed = httpx.URL(url)
    if parsed.scheme != 'https' or parsed.host != 'tapas.io':
        return json.dumps({'status': 403, 'type': 'text/plain', 'body': 'External networking is disabled.'})
    response = serve(httpx.Request(method, url, headers={'Cookie': cookie or ''}))
    response.read()
    return json.dumps({'status': response.status_code,
        'type': response.headers.get('Content-Type', 'text/plain').split(';')[0], 'body': response.text})


_native_diagnostic_geometry = False
_native_library_diagnostics = []
_native_operation_counts = {}
_native_failures = []


def enable_paid_history(comic_owned=False):
    # Purchase history names only the novel. The comic can have a permanent unlock found through lists.
    global _paid_history, _comic_owned
    _paid_history = True
    _comic_owned = comic_owned


def enable_native_discovery_diagnostic():
    global _native_diagnostic_geometry
    _native_diagnostic_geometry = True


def install_native_discovery_observation():
    """Observe actual fixture-only native/DOM calls; never replace their result."""
    from comic_archive import android_browser
    inspect = android_browser.AndroidTapasBrowserAdapter.inspect_library
    invoke = android_browser._Surface.invoke

    def observed_invoke(surface, operation, *arguments):
        with _lock:
            _native_operation_counts[operation] = _native_operation_counts.get(operation, 0) + 1
        try:
            return invoke(surface, operation, *arguments)
        except Exception as error:
            cause = error.__context__
            native_failure = None
            if cause is not None and hasattr(cause, 'getFailure'):
                try:
                    value = str(cause.getFailure().name())
                    if value in {'NOT_READY', 'CHANGED', 'CLOSED', 'CANCELLED', 'TIMEOUT', 'BUSY', 'TOO_LARGE', 'SCRIPT'}:
                        native_failure = value
                except Exception:
                    pass
            with _lock:
                _native_failures.append({'operation': operation, 'exception_class': type(error).__name__,
                    'native_failure': native_failure})
                del _native_failures[:-16]
            raise

    def observed_inspect(adapter, *args, **kwargs):
        result = inspect(adapter, *args, **kwargs)
        fields = ('scope', 'complete', 'membership_verified', 'blocker', 'filter_clicked',
                  'navigation_failure', 'selection_structure', 'observed_series_count', 'pages')
        record = {'category': kwargs.get('category', 'subscribed')}
        record.update({key: result[key] for key in fields if key in result})
        with _lock:
            _native_library_diagnostics.append(record)
            del _native_library_diagnostics[:-8]
        return result

    android_browser._Surface.invoke = observed_invoke
    android_browser.AndroidTapasBrowserAdapter.inspect_library = observed_inspect


def install():
    """Called by the emulator-only test Application, after real native bootstrap."""
    global _installed
    if _installed:
        return
    from comic_archive import android_adapter, android_browser, android_readers, android_transport
    base = android_transport.AndroidTransport

    class FixtureTransport(base):
        def __init__(self, *args, **kwargs):
            if kwargs.get('client') is None:
                kwargs['client'] = client()
            super().__init__(*args, **kwargs)

    android_transport.AndroidTransport = FixtureTransport
    android_adapter.AndroidTransport = FixtureTransport
    android_readers.AndroidTransport = FixtureTransport
    android_browser._asset_client = browser_asset_client
    install_native_discovery_observation()
    _installed = True


def release_transfer():
    with _lock:
        _transfer_gate['release_requested'] = time.monotonic()
    _release.set()


def begin_recreation_watch():
    """Dump actual Python threads if native Activity recreation stalls; no timeout change."""
    import faulthandler
    from pathlib import Path
    global _recreation_trace
    _recreation_trace = Path(__file__).with_name('recreation-python.txt').open('w')
    faulthandler.dump_traceback_later(15, repeat=True, file=_recreation_trace)


def end_recreation_watch():
    import faulthandler
    global _recreation_trace
    faulthandler.cancel_dump_traceback_later()
    if _recreation_trace is not None:
        _recreation_trace.close()
        _recreation_trace = None


def pause_requested(root):
    """Observe the production Pause action's durable cancellation; never create it."""
    from pathlib import Path
    from comic_archive import task_cancellation, worker_host
    session = Path(root) / '.comic-session'
    task = worker_host.status(session).get('task_id')
    return isinstance(task, str) and task_cancellation.queued_stop_requested(session, task)


def observation():
    with _lock:
        return json.dumps({'native_library_diagnostics': list(_native_library_diagnostics),
                           'native_operation_counts': dict(_native_operation_counts),
                           'native_failures': list(_native_failures), 'blocked_transfer': _blocked.is_set(),
                           'transfer_gate': dict(_transfer_gate), 'asset_requests': _asset_requests, 'request_count': _request_count,
                           'asset_cookie_leaks': _asset_cookie_leaks, 'unexpected_requests': _unexpected,
                           'unexpected_seen': _unexpected_seen[:20],
                           'browser_agent_seen': _browser_agent_seen,
                           'fast_asset_clients': _fast_asset_clients,
                           'locked_reader_requested': any(path == '/episode/9003' for host, path, query in _requests),
                           'subscribed_pages': sorted({query for host, path, query in _requests
                                                       if path == '/reading-list' and 'SUBSCRIBED' in query}),
                           'purchase_history_pages': sum(path == '/profile/transactions' for _, path, _ in _requests),
                           'recent_pages': sorted({query for host, path, query in _requests
                                                   if path == '/reading-list' and 'RECENT' in query}),
                           'free_pages': sorted({query for host, path, query in _requests
                                                 if path == '/reading-list' and 'FREE_EPISODES' in query}),
                           'page_hashes': [hashlib.sha256(page).hexdigest() for page in PAGES],
                           'novel_text': NOVEL_TEXT})


def catalog_only_episodes(root):
    from pathlib import Path
    from comic_archive.inventory import Inventory
    with Inventory(Path(root) / 'Library', read_only=True) as inv:
        return sum('public_catalog' in json.loads(origins) and
                   not set(json.loads(origins)).intersection({'recent','subscribed','updated','free_episodes','wait_until_free'})
                   for origins, in inv.db.execute("SELECT s.provenance FROM series s JOIN episodes e ON s.id=e.series_id "
                                                  "WHERE e.id IN ('3043','4054') AND e.access_state='tapas_free'"))


def working_library_facts(root):
    """Test-only readback; no account salt, binding or source URL leaves the target."""
    from pathlib import Path
    from comic_archive.inventory import Inventory
    with Inventory(Path(root) / 'Library', read_only=True) as inventory:
        binding = dict(inventory.db.execute("SELECT key,value FROM settings WHERE key IN ('account_salt','account_binding')"))
        counts = dict(inventory.db.execute('SELECT status,COUNT(*) FROM episodes GROUP BY status'))
    return json.dumps({'binding_fields': len(binding),
                       'binding_digest': hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest(),
                       'archived': counts.get('archived', 0),
                       'not_archived': sum(count for status, count in counts.items() if status != 'archived')})



def set_upgrade_pending(block):
    global _upgrade_pending, _did_block
    with _lock:
        _upgrade_pending = True
        _did_block = False
        _transfer_gate.clear()
        if block:
            _release.clear()
        else:
            _release.set()


def upgrade_inventory(root):
    from pathlib import Path
    from comic_archive.inventory import Inventory

    with Inventory(Path(root) / 'Library', read_only=True) as inventory:
        rows = dict(inventory.db.execute('SELECT id,status FROM episodes ORDER BY id'))
    return json.dumps(rows)



def seed_remaining_work(root):
    """A known queue plus independently unchecked series for the dashboard layout journey."""
    from pathlib import Path
    from comic_archive import estimate, sites
    from comic_archive.inventory import Inventory
    from comic_archive.locking import wait_for_library

    library = Path(root) / 'Library'
    with wait_for_library(library, 30), Inventory(library) as inventory:
        for index in range(618):
            inventory.observe(str(3000 + index), 'Unchecked', [], 'subscribed')
        inventory.observe('1001', 'Known purchases', [
            {'id': str(20000 + i), 'order': i + 1, 'title': 'Purchased episode', 'access_state': sites.DEFAULT.unlocked}
            for i in range(8824)], 'episode_check')
        inventory.record_series_scan('1001')
        estimate.record_duration(inventory.db, 'check', 12)
        estimate.record_duration(inventory.db, 'save', 7.4)


def seed_upgrade_episode(root):
    """Record a newly eligible synthetic episode without creating its archive."""
    from pathlib import Path
    from comic_archive import sites
    from comic_archive.inventory import Inventory
    from comic_archive.locking import wait_for_library

    library = Path(root) / 'Library'
    with wait_for_library(library, 30), Inventory(library) as inventory:
        inventory.observe('1001', 'Golden Comic', [{
            'id': '9002', 'title': 'Golden Open', 'order': 3, 'access_state': sites.DEFAULT.free,
        }], 'episode_check')



def upgrade_selected(root, series_id):
    from pathlib import Path
    from comic_archive import comic_selection
    from comic_archive.inventory import Inventory

    with Inventory(Path(root) / 'Library', read_only=True) as inventory:
        return comic_selection.includes(comic_selection.read(inventory.db), series_id)

def seed_partial_list_receipt(root, count=16):
    """A finished file round whose Recent list returned a partial page."""
    from pathlib import Path
    from comic_archive import download_control
    library = Path(root) / 'Library'
    session = library.parent / '.comic-session'
    from comic_archive import sites
    from comic_archive.inventory import Inventory
    with Inventory(library) as inventory:
        inventory.observe('1516', 'Format example', [
            dict(id=str(16000 + i), title=f'Episode {i + 1}', order=i + 1, access_state=sites.DEFAULT.free)
            for i in range(count)], 'subscribed')
        with inventory.db:
            inventory.db.execute("UPDATE episodes SET status='unsupported',error_code='content_unsupported' WHERE series_id='1516'")
    def seed(db, value, worker):
        now = download_control._stamp()
        db.execute("INSERT OR REPLACE INTO state (id,status,stage,round_started_at,stretch_started_at,updated_at) "
                   "VALUES (1,'finished','finished',?,?,?)", (now, now, now))
        for category in download_control.lists(session):
            db.execute('INSERT OR REPLACE INTO lists VALUES (?,?,?,?)', (category, now, int(category != 'recent'), 1))
    download_control._transaction(session, library, seed, create=True, require_queue=False)


def seed_known_free_novel(root):
    """The last round saw the novel as free. The next history page reports its purchase."""
    from pathlib import Path
    from comic_archive import download_selection
    from comic_archive.inventory import Inventory
    with Inventory(Path(root) / 'Library') as inventory:
        download_selection.save(inventory.db, dict(bought=True, free=False, limited=False, unclassified=False))
        inventory.observe('2002', 'Silver Novel', [dict(id='9100', title='Silver Chapter One', order=1,
                          access_state='tapas_free')], 'subscribed')
    enable_paid_history()
