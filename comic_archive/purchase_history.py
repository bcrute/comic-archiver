"""Bounded purchase discovery with an account-bound, transactional inbox.

History discovers candidates. The normal episode reader still verifies access.
Only the normal history pager's verified index may be retained as a cursor.
"""
import hashlib
import json
import logging
import re

from .errors import AuthenticationError, MetadataError, NetworkUnavailable
from .inventory import observation_epoch, timestamp
from .models import ArchiveError

KEY = 'purchase_history_v1'
LOG = logging.getLogger('comic_archive.download')
LINK = re.compile(r'https://tapas\.io/(?:series/[A-Za-z0-9_-]{1,100}(?:/info)?|episode/[1-9][0-9]{0,19})')
MAX_PAGES = 10000
CODES = {None, 'history_reader_unavailable', 'history_view_unverified', 'history_rows_unverified', 'history_overlap',
         'history_page_repeated', 'history_continuation_unverified', 'history_association_unresolved'}
DIAGNOSTIC_REASONS = {'history_shifted', 'metadata_unverified', 'page_records_unverified', 'page_identity_unverified',
                      'unexpected_page_result', 'account_scope_unverified', 'page_index_mismatch',
                      'page_repeated', 'page_rows_repeated', 'continuation_unverified', 'authentication_required',
                      'network_unavailable', 'request_failed'}


def _diagnostic_fields(value):
    """Only fixed reason codes and bounded numbers are safe in a support attachment."""
    from .adapters.tapas_history import REASONS
    if not isinstance(value, dict) or not isinstance(value.get('reason'), str):
        return {}
    if value['reason'] not in DIAGNOSTIC_REASONS | REASONS:
        return {}
    result = {'reason': value['reason']}
    for name, low, high in (('page_index', 0, MAX_PAGES - 1), ('request_page_index', 0, MAX_PAGES - 1),
                            ('http_status', 100, 599), ('response_code', 100, 599),
                            ('record_count', 0, 1000), ('link_count', 0, 1000)):
        number = value.get(name)
        if type(number) is int and low <= number <= high:
            result[name] = number
    for name in ('pager_replayed', 'browser_pager_attempted', 'next_page_offered', 'boundary_verified', 'empty_verified'):
        if type(value.get(name)) is bool:
            result[name] = value[name]
    recorded = value.get('recorded_at')
    if isinstance(recorded, str) and re.fullmatch(r'[0-9T:.+Z-]{20,40}', recorded):
        result['recorded_at'] = recorded
    return result


def _record_failure(value, reason, error=None):
    cursor = value.get('cursor')
    detail = {'reason': reason, 'page_index': 0 if cursor is None else cursor['index'],
              'request_page_index': getattr(error, 'history_request_page', None),
              'http_status': getattr(error, 'source_http_status', None),
              'response_code': getattr(error, 'history_response_code', None),
              'pager_replayed': getattr(error, 'history_replayed', None),
              'browser_pager_attempted': getattr(error, 'history_browser_attempted', None),
              'recorded_at': timestamp()}
    value['last_failure'] = _diagnostic_fields(detail)


def support_diagnostic(inventory):
    return _diagnostic_fields(state(inventory).get('last_failure'))


def continuation_url(cursor):
    """The provider's normal pager uses an integer index, not a navigable link."""
    if (not isinstance(cursor, dict) or set(cursor) != {'contract', 'index'}
            or cursor['contract'] != 'tapas-transactions-index-v1'
            or type(cursor['index']) is not int or not 0 <= cursor['index'] < MAX_PAGES):
        raise MetadataError('The saved history continuation is invalid.')
    index = cursor['index']
    return f"https://tapas.io/profile/transactions?to_prev={'false' if index == 0 else 'true'}&index={index}"


def state(inventory):
    row = inventory.db.execute('SELECT value FROM settings WHERE key=?', (KEY,)).fetchone()
    if row is None:
        return {}
    try:
        if len(row[0]) > 16384:
            raise ValueError
        value = json.loads(row[0])
        if (not isinstance(value, dict) or value.get('version') != 1
                or value.get('status') not in {'pending', 'partial', 'checked'}
                or not isinstance(value.get('round'), str) or not 0 < len(value['round']) <= 100
                or not isinstance(value.get('binding'), str) or not re.fullmatch(r'[a-f0-9]{64}', value['binding'])
                or any(type(value.get(key)) is not int or value[key] < 0 for key in ('pages', 'discovered', 'unresolved'))
                or type(value.get('unresolved_rows', 0)) is not int or value.get('unresolved_rows', 0) < 0
                or type(value.get('page_retry_exhausted', False)) is not bool
                or type(value.get('history_gap_seen', False)) is not bool
                or type(value.get('identified_prefix', False)) is not bool
                or type(value.get('overlaps', 0)) is not int or value.get('overlaps', 0) < 0
                or type(value.get('repeated_rows_seen', False)) is not bool
                or value.get('terminal_status') not in {None, 'partial', 'checked'} or value.get('code') not in CODES):
            raise ValueError
        if value.get('cursor') is not None:
            continuation_url(value['cursor'])
        return value
    except (ValueError, TypeError):
        raise MetadataError('The saved purchase-history checkpoint is invalid; it has been retained.') from None


def _page_work_left(value):
    return value.get('status') == 'pending' or (
        value.get('status') == 'partial' and value.get('code') == 'history_rows_unverified'
        and not value.get('page_retry_exhausted', False))


def pending(inventory):
    return _page_work_left(state(inventory))


def _unverified_page(value, reason, error=None):
    _record_failure(value, reason, error)
    # Retry the same checkpoint once on a later step, including checkpoints
    # written by older versions. A second unverified read ends this round.
    value.update(page_retry_exhausted=value['status'] == 'partial',
                 status='partial', code='history_rows_unverified')


def _read_history_page(adapter, value, on_replay):
    options = {'on_replay': on_replay} if getattr(adapter, 'supports_history_replay', False) is True else {}
    if getattr(adapter, 'supports_history_timing', False) is True:
        options['round_started_at'] = value['round']
    try:
        return adapter.purchase_history_page(value['cursor'], **options)
    except MetadataError as error:
        browser_page = getattr(adapter, 'purchase_history_browser_page', None)
        if (value['status'] != 'partial' or not callable(browser_page)
                or getattr(error, 'history_reason', None) != 'pagination_index_mismatch'):
            raise
        # The site's own pager can be read only where the browser hands over response contents.
        if getattr(adapter, 'supports_history_browser_pager', True) is False:
            error.history_browser_attempted = False
            raise
        try:
            page = browser_page(value['cursor'], **options)
        except MetadataError:
            page = None
        except ArchiveError:
            # A stop, a time limit, a lost sign-in and a refusal by the site keep their own handling.
            raise
        except Exception as failure:
            # Anything else the browser raises means no page was read. Its text can name an address.
            LOG.info('purchase history: browser_pager=failed error=%s', type(failure).__name__)
            page = None
        if page is not None:
            return page
        error.history_browser_attempted = True
        raise


def summary(inventory):
    value = state(inventory)
    return {key: value[key] for key in ('status', 'code', 'pages', 'discovered', 'unresolved', 'checked_at') if key in value}


def save(inventory, value):
    inventory.db.execute('INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (KEY, json.dumps(value, sort_keys=True)))
    inventory.db.commit()


def validate_retry(options, operation):
    token = options.get('history_retry')
    if token is None:
        return
    if (not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{24}', token)
            or operation == 'sync' and (options.get('refresh_lists') is not False
                                        or options.get('scan_only') is not True or not options.get('history_round'))):
        raise ArchiveError('Invalid purchase-history retry.')


def retry_series(inventory, *, list_only):
    """Only matches resolved by this recovery, including known series with a new unlock."""
    from .comic_selection import clause
    selection = clause(inventory.db, 's') if not list_only else '1'
    if selection != '1':
        selection = ('(' + selection + ' OR EXISTS (SELECT 1 FROM episodes e WHERE e.series_id=s.id AND '  # noqa: S608 -- fixed selection predicates
                     + clause(inventory.db) + '))')
    return [dict(row) for row in inventory.db.execute(
        'SELECT s.id,s.title FROM history_retry_series r JOIN series s ON s.id=r.id '  # noqa: S608 -- selection contains only application SQL
        'WHERE r.checked=0 AND ' + selection + ' ORDER BY s.id')]


def prepare_retry(inventory, token, round_id, value, binding):
    from .download_selection import clause
    db = inventory.db
    active = db.execute("SELECT value FROM settings WHERE key='history_retry_id'").fetchone()
    if active and active[0] == token:
        return value
    # Preserve a verified cursor while retrying its page. Earlier skipped rows or an
    # unverified boundary require a new pass of history, reusing resolved links.
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS history_retry_series (id TEXT PRIMARY KEY, checked INTEGER DEFAULT 0)')
        db.execute('CREATE TABLE IF NOT EXISTS history_retry_existing (id TEXT PRIMARY KEY)')
        db.execute('DELETE FROM history_retry_series')
        db.execute('DELETE FROM history_retry_existing')
        # Previously saved files and the existing selected backlog belong to the normal round.
        # A known episode may first qualify when this retry discovers a permanent purchase.
        db.execute("INSERT INTO history_retry_existing SELECT e.id FROM episodes e WHERE e.status='archived' "  # noqa: S608 -- fixed selection predicate
                   "OR (e.status IN ('queued','failed') AND " + clause(db) + ")")
        db.execute("INSERT OR REPLACE INTO settings VALUES ('history_retry_id',?)", (token,))
        db.execute('UPDATE purchase_history_links SET resolved=0 WHERE binding=? AND resolved<0', (binding,))
        same_round = value.get('round') == round_id
        if same_round and value.get('code') == 'history_association_unresolved' and not value.get('unresolved_rows'):
            value.update(status='pending', terminal_status='checked', code=None)
        elif (same_round and value.get('cursor') and not value.get('history_gap_seen') and not value.get('overlaps')
              and not value.get('repeated_rows_seen') and not value.get('unresolved_rows')
              and value.get('code') in (None, 'history_rows_unverified', 'history_view_unverified', 'history_page_repeated')):
            value.update(status='pending', code=None, page_retry_exhausted=False)
        else:
            db.execute('DELETE FROM purchase_history_pages')
            db.execute('DELETE FROM purchase_history_transactions')
            count = db.execute('SELECT COUNT(*) FROM purchase_history_links WHERE binding=?', (binding,)).fetchone()[0]
            value = dict(version=1, round=round_id, binding=binding, status='pending', cursor=None,
                         pages=0, discovered=count, unresolved=0)
        save(inventory, value)
    return value



def _checked_unlock(db, key, round_id):
    """Only a completed check with permanent access in this same scan can stand."""
    start = observation_epoch(round_id)
    if start is None:
        return False
    row = db.execute("""SELECT sc.observed_at, cycle.value FROM series_scans sc
        JOIN settings cycle ON cycle.key='scan_cycle_started'
        WHERE sc.series_id=? AND NOT EXISTS
        (SELECT 1 FROM series_scan_gaps g WHERE g.series_id=sc.series_id)""", (key,)).fetchone()
    if not row:
        return False
    checked, cycle = map(observation_epoch, row)
    if checked is None or cycle is None:
        return False
    since = max(start, cycle)
    if checked < since:
        return False
    unlocks = db.execute("""SELECT e.observed_at FROM episodes e
        WHERE e.series_id=? AND e.access_state='tapas_unlocked' AND e.status IN ('queued','archived')
        AND NOT EXISTS (SELECT 1 FROM episode_expirations x WHERE x.episode_id=e.id)""", (key,))
    return any(when is not None and since <= when <= checked
               for when in (observation_epoch(r[0]) for r in unlocks))


def _enqueue_links(db, binding, urls, predates_round=False):
    # The inbox survives a restart. Keep one decision bit, never transaction dates.
    rows = [(binding, url) for url in urls]
    if not rows:
        return 0
    inserted = db.executemany(
        'INSERT OR IGNORE INTO purchase_history_links(binding,url,predates_round) VALUES (?,?,?)',
        [(account, url, int(predates_round)) for account, url in rows]).rowcount
    if not predates_round:
        # A later page can name the same series with a newer or undated purchase.
        # Reopen only a shortcut taken on earlier evidence, once per matching link.
        db.executemany('UPDATE purchase_history_links SET resolved=0,predates_round=0 '
                       'WHERE binding=? AND url=? AND predates_round=1', rows)
    return inserted


def _transaction_keys(page):
    keys = page.get('transaction_keys')
    if (isinstance(keys, list) and 0 < len(keys) == len(page['record_ids'])
            and all(isinstance(key, str) and re.fullmatch('[0-9a-f]{64}', key) for key in keys)
            and len(set(keys)) == len(keys)):
        return keys
    return []


def _track_transactions(db, value, page, index, *, replay=False):
    """Compare complete passes across page boundaries, including after a restart.

    A replay from zero starts a new pass. All previously seen purchases remain
    owed until encountered again, including those pushed onto a later page.
    Only the current round's salted digests and one presence bit are retained.
    """
    keys = _transaction_keys(page)
    if replay and index == 0:
        db.execute('UPDATE purchase_history_transactions SET seen=0')
        value['overlaps'] = 0
    if not keys:
        if not page.get('empty_verified'):
            value['identified_prefix'] = False
        return False
    if not replay and index == 0:
        value['identified_prefix'] = True
    salt = value['binding'] + ':' + value['round'] + ':'
    rows = [(hashlib.sha256((salt + key).encode()).digest(),) for key in keys]
    fresh = db.executemany('INSERT INTO purchase_history_transactions VALUES (?,1) '
                           'ON CONFLICT(fingerprint) DO UPDATE SET seen=1 WHERE seen=0', rows).rowcount
    if fresh < len(rows):
        value['overlaps'] = value.get('overlaps', 0) + len(rows) - fresh
        LOG.info('purchase history: page_index=%d overlapping_rows=%d replay=%s', index, len(rows) - fresh, replay)
    return True


def reconcile(adapter, inventory, round_id, check, *, pages=2, links=20, retry=None, progress=None):
    """Commit each page before resolving its links; a fresh worker can resume it.

    A blocked cursor ends this round's history attempt, not the normal downloads.
    Source/network errors propagate to the existing controller's cooldown logic.
    """
    if not isinstance(round_id, str) or not round_id or len(round_id) > 100:
        raise MetadataError('Purchase history needs an explicit download-round identity.')
    if type(pages) is not int or not 1 <= pages <= 10 or type(links) is not int or not 1 <= links <= 100:
        raise MetadataError('Purchase-history page and association budgets must be bounded positive integers.')
    binding = inventory.db.execute("SELECT value FROM settings WHERE key='account_binding'").fetchone()
    if binding is None:
        raise AuthenticationError('Purchase history requires a library bound to the signed-in account.')
    inventory.db.executescript('''CREATE TABLE IF NOT EXISTS purchase_history_links (
        binding TEXT NOT NULL, url TEXT NOT NULL, resolved INTEGER NOT NULL DEFAULT 0,
        predates_round INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(binding,url));
        CREATE INDEX IF NOT EXISTS purchase_history_inbox ON purchase_history_links(binding,resolved,url);
        CREATE TABLE IF NOT EXISTS purchase_history_transactions (
        fingerprint BLOB PRIMARY KEY, seen INTEGER NOT NULL) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS purchase_history_pages (
        round_id TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(round_id,fingerprint));''')
    from . import tapas_catalog
    tapas_catalog.list_matches_table(inventory.db)
    if 'predates_round' not in {row[1] for row in inventory.db.execute('PRAGMA table_info(purchase_history_links)')}:
        inventory.db.execute('ALTER TABLE purchase_history_links ADD COLUMN predates_round INTEGER NOT NULL DEFAULT 0')
    value = state(inventory)
    if value and value.get('binding') != binding[0]:
        raise AuthenticationError('Purchase-history progress belongs to another account.')
    if value.get('round') != round_id:
        inventory.db.execute('UPDATE purchase_history_links SET predates_round=0 WHERE binding=? AND predates_round=1',
                             (binding[0],))
    if retry:
        value = prepare_retry(inventory, retry, round_id, value, binding[0])
    if value.get('round') != round_id:
        previous_failure = _diagnostic_fields(value.get('last_failure'))
        inventory.db.execute('DELETE FROM purchase_history_pages')
        inventory.db.execute('DELETE FROM purchase_history_transactions')
        inventory.db.execute('UPDATE purchase_history_links SET resolved=0 WHERE binding=? AND resolved<0', (binding[0],))
        value = {'version': 1, 'binding': binding[0], 'round': round_id, 'status': 'pending',
                 'cursor': None, 'pages': 0, 'discovered': 0, 'unresolved': 0}
        if previous_failure:
            value['last_failure'] = previous_failure
        value['discovered'] = inventory.db.execute('SELECT COUNT(*) FROM purchase_history_links WHERE binding=?',
                                                  (binding[0],)).fetchone()[0]
        save(inventory, value)
    if not _page_work_left(value):
        return summary(inventory) | {'pages_read': 0, 'series_added': 0}
    if not callable(getattr(adapter, 'purchase_history_page', None)):
        value.update(status='partial', code='history_reader_unavailable', checked_at=timestamp())
        save(inventory, value)
        LOG.info('purchase history: status=partial code=history_reader_unavailable')
        return summary(inventory) | {'pages_read': 0, 'series_added': 0}
    pages_read = added = processed = reused = retained = 0

    def resolve():
        nonlocal added, processed, reused, retained
        rows = inventory.db.execute('SELECT url,predates_round FROM purchase_history_links WHERE binding=? AND resolved=0 LIMIT ?',
                                    (binding[0], links)).fetchall()
        for url, predates_round in rows:
            check()
            match = None if retry else tapas_catalog.current_list_identity(inventory.db, round_id, url)
            try:
                identity = match or adapter.purchase_series_identity(url)
            except ArchiveError as error:
                if not isinstance(error, MetadataError) and getattr(error, 'source_http_status', None) not in {404, 410}:
                    raise
                LOG.info('purchase history: association=unresolved code=history_association_invalid')
                identity = None
            if identity is None:
                inventory.db.execute('UPDATE purchase_history_links SET resolved=-1 WHERE binding=? AND url=?',
                                     (binding[0], url))
            else:
                key, title = identity.get('source_series_id'), identity.get('title')
                if not isinstance(key, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', key) or not isinstance(title, str):
                    raise MetadataError('Purchase history returned an invalid series association.')
                known = inventory.db.execute('SELECT 1 FROM series WHERE id=?', (key,)).fetchone()
                inventory.observe(key, title, [], 'transaction_history')
                reused += int(match is not None)
                keep = match is not None and predates_round == 1 and _checked_unlock(inventory.db, key, round_id)
                if retry:
                    inventory.db.execute('INSERT INTO history_retry_series(id) VALUES (?) ON CONFLICT(id) DO UPDATE SET checked=0', (key,))
                if keep:
                    retained += 1
                else:
                    inventory.db.execute('DELETE FROM series_scans WHERE series_id=?', (key,))
                inventory.db.execute('UPDATE purchase_history_links SET resolved=1,predates_round=? WHERE binding=? AND url=?',
                                     (int(keep), binding[0], url))
                added += int(known is None)
            inventory.db.commit()
            processed += 1
        return bool(inventory.db.execute('SELECT 1 FROM purchase_history_links WHERE binding=? AND resolved=0',
                                         (binding[0],)).fetchone())

    replayed = changed = 0

    def on_replay(index, page):
        # The adapter has verified this earlier index. Never advance the durable cursor here.
        # Reconcile displaced transactions at the end, after the older pages have arrived.
        nonlocal replayed, changed
        check()
        replayed += 1
        if progress:
            progress(index + 1, value['pages'])
        identified = _track_transactions(inventory.db, value, page, index, replay=True)
        fingerprint = hashlib.sha256(json.dumps([page['page_identity'], page['record_ids']]).encode()).hexdigest()
        same = inventory.db.execute(
                'SELECT 1 FROM purchase_history_pages WHERE round_id=? AND fingerprint=?',
                (round_id, fingerprint)).fetchone()
        if not same:
            changed += 1
        if (page['next_cursor'] is None or page.get('unresolved_rows')
                or not same and not (identified and value.get('identified_prefix'))):
            value['history_gap_seen'] = True
            _record_failure(value, 'history_shifted')
            value['last_failure'].update(request_page_index=index, pager_replayed=True)
        value['discovered'] += _enqueue_links(inventory.db, binding[0],
                                             (url for url in page['links'] if LINK.fullmatch(url)),
                                             predates_round=not retry and page.get('predates_round') is True)
        save(inventory, value)
        if page['next_cursor'] is None:
            raise MetadataError('The purchase history ended before the saved position.')

    inbox_pending = resolve()
    if not inbox_pending and value.get('terminal_status'):
        value['status'] = value.pop('terminal_status')
    elif not inbox_pending:
        for _ in range(pages):
            check()
            try:
                page = _read_history_page(adapter, value, on_replay)
            except MetadataError as error:
                from .adapters.tapas_history import REASONS
                reason = getattr(error, 'history_reason', None)
                reason = reason if isinstance(reason, str) and reason in REASONS else 'metadata_unverified'
                expected_index = 0 if value['cursor'] is None else value['cursor']['index']
                status = getattr(error, 'source_http_status', None)
                status = status if type(status) is int and 100 <= status <= 599 else None
                LOG.info('purchase history: page_read=unverified page_index=%s reason=%s http=%s committed_pages=%s',
                         expected_index, reason, status, value['pages'])
                _unverified_page(value, reason, error)
                break
            except ArchiveError as error:
                reason = ('authentication_required' if isinstance(error, AuthenticationError)
                          else 'network_unavailable' if isinstance(error, NetworkUnavailable) else 'request_failed')
                _record_failure(value, reason, error)
                save(inventory, value)
                raise
            if not isinstance(page, dict):
                _unverified_page(value, 'unexpected_page_result')
                break
            if page.get('authenticated') is not True:
                _record_failure(value, 'authentication_required')
                save(inventory, value)
                raise AuthenticationError('Purchase history could not verify the signed-in account.')
            if page.get('scope_verified') is not True:
                _record_failure(value, 'account_scope_unverified')
                value.update(status='partial', code='history_view_unverified')
                break
            found, identifiers = page.get('links'), page.get('record_ids')
            # A page may have no recognizable rows even though the signed-in pager
            # offers an older page. Retry once, then keep looking without certifying
            # the skipped page. Never synthesize a continuation from its index.
            unreadable = identifiers == [] and page.get('empty_verified') is not True
            skip_rows = (unreadable and found == [] and value.get('status') == 'partial'
                         and value.get('last_failure', {}).get('reason') == 'page_records_unverified'
                         and page.get('next_cursor') is not None and page.get('boundary_verified') is False)
            if (not isinstance(found, list) or len(found) > 1000 or any(not isinstance(url, str) or not LINK.fullmatch(url) for url in found)
                    or not isinstance(identifiers, list) or (unreadable and not skip_rows)
                    or len(identifiers) > 1000
                    or any(not isinstance(key, str) or not key or len(key) > 200 for key in identifiers)):
                LOG.info('purchase history: page_read=unverified reason=page_records_unverified '
                         'records=%s links=%s verified_empty=%s committed_pages=%s',
                         len(identifiers) if isinstance(identifiers, list) else -1,
                         len(found) if isinstance(found, list) else -1,
                         page.get('empty_verified') is True, value['pages'])
                _unverified_page(value, 'page_records_unverified')
                value['last_failure'] = _diagnostic_fields(dict(value['last_failure'],
                    record_count=len(identifiers) if isinstance(identifiers, list) else None,
                    link_count=len(found) if isinstance(found, list) else None,
                    next_page_offered=page.get('next_cursor') is not None,
                    empty_verified=page.get('empty_verified'), boundary_verified=page.get('boundary_verified')))
                break
            page_identity = page.get('page_identity')
            if not isinstance(page_identity, str) or not re.fullmatch(r'index:(?:0|[1-9][0-9]{0,3})', page_identity):
                LOG.info('purchase history: page_read=unverified reason=page_identity_unverified committed_pages=%s',
                         value['pages'])
                _unverified_page(value, 'page_identity_unverified')
                break
            expected_index = 0 if value['cursor'] is None else value['cursor']['index']
            if page_identity != f'index:{expected_index}':
                _record_failure(value, 'page_index_mismatch')
                value.update(status='partial', code='history_page_repeated')
                break
            fingerprint = hashlib.sha256(json.dumps([page_identity, identifiers]).encode()).hexdigest()
            if inventory.db.execute('SELECT 1 FROM purchase_history_pages WHERE round_id=? AND fingerprint=?',
                                    (round_id, fingerprint)).fetchone():
                _record_failure(value, 'page_repeated')
                value.update(status='partial', code='history_page_repeated')
                break
            transactions = page.get('transaction_fingerprint')
            receipt = (f'transactions:{transactions}' if isinstance(transactions, str)
                       and re.fullmatch(r'[a-f0-9]{64}', transactions) else None)
            if receipt and not _transaction_keys(page) and inventory.db.execute(
                    'SELECT 1 FROM purchase_history_pages WHERE round_id=? AND fingerprint=?',
                    (round_id, receipt)).fetchone():
                if value['status'] != 'partial':
                    _unverified_page(value, 'page_rows_repeated')
                    break
                # Coverage is incomplete, but a verified continuation can
                # still lead to genuine older pages.
                value['repeated_rows_seen'] = True
                _record_failure(value, 'page_rows_repeated')
            cursor = page.get('next_cursor')
            if cursor is not None:
                try:
                    continuation_url(cursor)
                    if cursor['index'] != expected_index + 1:
                        raise MetadataError('History pagination did not advance by one page.')
                except MetadataError:
                    # Retain this page's candidates, but never follow an
                    # unverified continuation or treat a cap as the boundary.
                    cursor = None
                    page = page | {'boundary_verified': False}
            if skip_rows:
                if cursor is None:
                    _unverified_page(value, 'continuation_unverified')
                    break
                value['history_gap_seen'] = True
            missing = page.get('unresolved_rows', 0)
            if type(missing) is not int or missing < 0 or missing > len(identifiers):
                raise MetadataError('History returned an invalid unresolved-row count.')
            # Inbox and page acknowledgement share a commit. A crash during
            # resolution can repeat an idempotent association, never lose a page.
            _track_transactions(inventory.db, value, page, expected_index)
            inventory.db.execute('INSERT INTO purchase_history_pages VALUES (?,?)', (round_id, fingerprint))
            if receipt:
                inventory.db.execute('INSERT OR IGNORE INTO purchase_history_pages VALUES (?,?)', (round_id, receipt))
            inserted = _enqueue_links(inventory.db, binding[0], found,
                                      predates_round=not retry and page.get('predates_round') is True)
            if page.get('boundary_verified') is not True and cursor is None:
                _record_failure(value, 'continuation_unverified')
            value.update(status='pending', code=None, cursor=cursor, pages=value['pages'] + 1)
            value.pop('page_retry_exhausted', None)
            value['unresolved_rows'] = value.get('unresolved_rows', 0) + missing
            pages_read += 1
            value['discovered'] += inserted
            if page.get('boundary_verified') is True and cursor is None:
                absent = inventory.db.execute('SELECT COUNT(*) FROM purchase_history_transactions WHERE seen=0').fetchone()[0]
                LOG.info('purchase history: boundary_pages=%d overlapping_rows=%d missing_from_pass=%d',
                         value['pages'], value.get('overlaps', 0), absent)
                if value.get('history_gap_seen') or absent:
                    if absent:
                        _record_failure(value, 'history_shifted')
                    value.update(status='partial', code='history_rows_unverified', page_retry_exhausted=True)
                elif value.get('overlaps'):
                    _record_failure(value, 'page_rows_repeated')
                    value.update(status='partial', code='history_overlap')
                elif value.get('repeated_rows_seen'):
                    value.update(status='partial', code='history_page_repeated')
                else:
                    value.update(status='checked', code=None)
            elif cursor is None or value['pages'] >= MAX_PAGES:
                value.update(status='partial', code='history_continuation_unverified')
            if value['status'] != 'pending':
                # Terminal coverage is published only after the durable inbox
                # drains, including after a crash immediately after this save.
                value['terminal_status'] = value['status']
                value['status'] = 'pending'
            save(inventory, value)
            if progress and replayed:
                progress(0, 0)
            if resolve() or value.get('terminal_status'):
                break
    unresolved = inventory.db.execute('SELECT COUNT(*) FROM purchase_history_links WHERE binding=? AND resolved<0',
                                      (binding[0],)).fetchone()[0]
    inbox = inventory.db.execute('SELECT COUNT(*) FROM purchase_history_links WHERE binding=? AND resolved=0',
                                 (binding[0],)).fetchone()[0]
    unresolved += value.get('unresolved_rows', 0)
    value['unresolved'] = unresolved
    if inbox and value['status'] != 'pending':
        value['terminal_status'] = value['status']
        value['status'] = 'pending'
    if not inbox and value.get('terminal_status'):
        value['status'] = value.pop('terminal_status')
    if unresolved and value['status'] == 'checked':
        value.update(status='partial', code='history_association_unresolved')
    value['checked_at'] = timestamp()
    save(inventory, value)
    if processed:
        LOG.info('purchase history: links_processed=%d list_matches=%d series_checks_reused=%d',
                 processed, reused, retained)
    if replayed:
        LOG.info('purchase history: replayed_pages=%d changed_pages=%d', replayed, changed)
    LOG.info('purchase history: status=%s code=%s pages=%s new_pages=%s links=%s unresolved=%s new_series=%s',
             value['status'], value.get('code'), value['pages'], pages_read, value['discovered'], unresolved, added)
    return summary(inventory) | {'pages_read': pages_read, 'series_added': added, 'links_processed': processed}
