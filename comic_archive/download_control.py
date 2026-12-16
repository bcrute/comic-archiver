"""The account's download: one controller, its state in one small SQLite file beside the worker's queue.

Between two worker tasks it settles the receipt of the task it had out, then asks the library what is next:
episodes waiting are saved first, then each reading list is read, then the round's series are checked, then the
recorded results are checked. It never contacts a site itself; the worker's bounded jobs do. Holds are only for what
the person must fix; anything that may clear by itself is a wait, and progress forgives the tries spent on it.
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3

from . import osdep, sites
from .errors import DownloadSelectionChangeError, LibraryBusy
from .inventory import ASSET_RETRY_COOLDOWN_SECONDS, Inventory, failing
from .locking import LibraryLock, wait_for_library
from .models import ArchiveError
from .queue_client import submit_job, task_status
from .support_log import DOWNLOAD_LOG, describe

LOG = logging.getLogger(DOWNLOAD_LOG)
LOG.addHandler(logging.NullHandler())
STATE_FILE = 'download.sqlite3'
SCHEMA_VERSION = 5
STATUSES = ('running', 'waiting', 'held', 'stopped', 'finished')
STAGES = ('lists', 'series', 'archive', 'verify', 'finished')
# A hold is something the person must fix; each has its reason on its site card (dashboard_model.held_reason).
HOLDS = frozenset({'login_required', 'source_refused', 'source_access_changed', 'no_progress', 'task_failed',
                   'task_result_invalid', 'task_unavailable', 'controller_failed', 'archive_incomplete',
                   'b2_key_permissions', 'b2_bucket_mismatch', 'b2_private_bucket', 'cloud_login_required',
                   'cloud_space', 'cloud_cap', 'cloud_permission', 'cloud_verification', 'cloud_transfer_limit',
                   'cloud_unknown'})
# Cloud troubles that pass by themselves, waited out like the connection.
CLOUD_WAITS = frozenset({'cloud_connection', 'cloud_rate_limited', 'cloud_network_held'})
WAITS = ('connection', 'network_policy', 'source', 'images', 'idle')
# How long each kind of wait lasts, try by try; the last stays for every try after it.
CONNECTION_WAITS = (60, 120, 240, 480, 900)
POLICY_WAIT = 300
POLICY_RECHECK = 5  # A Wi-Fi wait asks the connection again this often, so saving resumes soon after Wi-Fi returns.
IDLE_WAITS = (300, 900, 3600)  # A step that did nothing; the next after the last holds as no_progress.
REFUSAL_WAITS = (300, 900, 3600)  # Refused with nothing to probe; the next after the last holds.
SOURCE_PROBES = 4  # The refused episode tried alone this many times before the download holds.
MIN_SOURCE_DELAY, MAX_SOURCE_DELAY = 30, 1800
FAILED_RETRIES = 1  # A failed, unreadable or vanished step is tried again this many times in a row.
FAILED_WAIT = 300
HISTORY_DAYS = 30
HISTORY_ROWS = 10000
# Each download step's own bounds; the pace (speed, workers, interval, batch bytes) comes from the chosen speed.
DOWNLOAD = {'limit': 100, 'max_pages': 2000, 'max_seconds': 1800}
LIST_READ = {'scan_only': True, 'scan_limit': 1, 'limit': 1, 'max_seconds': 7200}
SERIES_CHECK = {'refresh_lists': False, 'scan_only': True, 'scan_limit': 10, 'limit': 1, 'max_seconds': 900}
MISSING = 'missing_recorded_accessible_episode_count'
# Missing episodes in a form the app cannot save yet: a check finds them again every time, so they never hold a download.
CANNOT_SAVE = 'unsupported_recorded_accessible_episode_count'
AUDIT_ZEROES = (MISSING, 'inventory_index_problem_count', 'unindexed_archive_count')
AUDIT_KEYS = ('verified_inventory_episode_count', 'recorded_archived_episode_count', *AUDIT_ZEROES, CANNOT_SAVE,
              'series_scan_gap_count')
TASK = re.compile(r'job-[a-f0-9]{24}')
# What later versions added to the record's state, for a record an earlier one made. retry_owed: a list round
# began over a check that had found episodes missing, and the next Go still owes them their retry.
# steps_since_start: the list reads and series checks that ended by themselves since the last Go.
ADDED_STATE = (('history_retry', 'TEXT'), ('finished_scope_changed', 'INTEGER NOT NULL DEFAULT 0'),
               ('source_rate_limited', 'INTEGER NOT NULL DEFAULT 0'), ('list_only', 'INTEGER NOT NULL DEFAULT 0 CHECK (list_only IN (0, 1))'),
               ('retry_owed', 'INTEGER NOT NULL DEFAULT 0 CHECK (retry_owed IN (0, 1))'),
               ('steps_since_start', 'INTEGER NOT NULL DEFAULT 0 CHECK (steps_since_start >= 0)'))
# The three records 0.2 kept, moved into this one at the first open after the update (each under its lock).
OLD_FILES = ('account-export.json', 'completion.json', 'backlog.json')
OLD_LOCKS = ('.account-export-state', '.completion-state', '.backlog-state')
OLD_LIMIT = 1024 * 1024
EPISODE = re.compile(r'[1-9][0-9]{0,19}')

SCHEMA = f'''
CREATE TABLE state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  status TEXT NOT NULL CHECK (status IN {STATUSES}),
  code TEXT,
  stage TEXT NOT NULL CHECK (stage IN {STAGES}),
  round_started_at TEXT NOT NULL,
  stretch_started_at TEXT NOT NULL,
  wait_until TEXT,
  go_after TEXT,
  idle_waits INTEGER NOT NULL DEFAULT 0 CHECK (idle_waits >= 0),
  network_waits INTEGER NOT NULL DEFAULT 0 CHECK (network_waits >= 0),
  source_probes INTEGER NOT NULL DEFAULT 0 CHECK (source_probes >= 0),
  source_delay INTEGER NOT NULL DEFAULT {MIN_SOURCE_DELAY} CHECK (source_delay BETWEEN {MIN_SOURCE_DELAY} AND {MAX_SOURCE_DELAY}),
  source_episode TEXT,
  failed_retries INTEGER NOT NULL DEFAULT 0 CHECK (failed_retries >= 0),
  episodes_waiting INTEGER NOT NULL DEFAULT 0 CHECK (episodes_waiting >= 0),
  audit TEXT,
  history_retry TEXT,
  source_rate_limited INTEGER NOT NULL DEFAULT 0,
  finished_scope_changed INTEGER NOT NULL DEFAULT 0,
  list_only INTEGER NOT NULL DEFAULT 0 CHECK (list_only IN (0, 1)),
  retry_owed INTEGER NOT NULL DEFAULT 0 CHECK (retry_owed IN (0, 1)),
  steps_since_start INTEGER NOT NULL DEFAULT 0 CHECK (steps_since_start >= 0),
  trimmed_at TEXT,
  updated_at TEXT NOT NULL,
  CHECK ((status = 'held') = (code IS NOT NULL AND code IN {tuple(sorted(HOLDS))}) OR status = 'waiting'),
  CHECK ((status = 'waiting') = (code IN {WAITS} AND wait_until IS NOT NULL) OR status = 'held'));
CREATE TABLE lists (
  category TEXT PRIMARY KEY,
  read_at TEXT,
  complete INTEGER CHECK (complete IN (0, 1)),
  observed_series_count INTEGER CHECK (observed_series_count >= 0));
CREATE TABLE tasks (
  task_id TEXT PRIMARY KEY CHECK (task_id GLOB 'job-*' AND length(task_id) = 28),
  kind TEXT NOT NULL CHECK (kind IN ('list', 'series', 'download', 'probe', 'audit')),
  operation TEXT NOT NULL CHECK (operation IN ('sync', 'archive_discovered', 'audit_account')),
  options TEXT NOT NULL,
  reserved_at TEXT NOT NULL,
  published_at TEXT,
  finished_at TEXT,
  outcome TEXT,
  pages INTEGER, bytes INTEGER, episodes INTEGER, series_checked INTEGER, progressed INTEGER);
CREATE UNIQUE INDEX one_outstanding ON tasks ((1)) WHERE finished_at IS NULL;
CREATE INDEX tasks_by_finish ON tasks (finished_at);
PRAGMA user_version = {SCHEMA_VERSION};
'''


class Damaged(ArchiveError):
    """The controller's own record cannot be read; the library's record is untouched."""

    def __init__(self):
        super().__init__('The download record is damaged; Continue starts the download again from the saved library.')


class Unavailable(Damaged):
    """The record could not be read just now: it is in use, or the drive failed a read. Nothing says it is
    damaged, so it is never set aside; whatever shows a damaged record shows this until the next look."""

    def __init__(self):
        ArchiveError.__init__(self, 'The download record could not be read just now. Try again in a moment.')


def _unreadable(error):
    """Damaged for what SQLite says is not a database or is malformed, Unavailable for anything else it raises."""
    code = getattr(error, 'sqlite_errorcode', None)
    if code is not None:
        damaged = code & 0xff in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
    else:
        damaged = any(sign in str(error).lower() for sign in ('malformed', 'not a database'))
    return Damaged() if damaged else Unavailable()


def _now():
    return datetime.now(timezone.utc)


def _stamp(value=None):
    return (value or _now()).isoformat()


def _instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('naive time')
    return result.astimezone(timezone.utc)


def lists(session):
    """The account lists Go reads for the site this sign-in belongs to."""
    return sites.of_session(Path(session)).lists


def _keeps_purchase_history(session):
    """Whether the site this sign-in belongs to has a purchase history a round reads."""
    from . import series_scope
    return series_scope.keeps_history(sites.of_session(Path(session)))


def _lists_read(session, library, enrolled=()):
    """The lists a round reads under the present choices: the site's, less the Free Episodes list while the Free
    episode type is switched off, and less the reader's own lists while their purchases stand in (series_scope).
    A library with no record yet reads them all, as does one whose choices cannot be read: reading too much
    loses nothing."""
    categories = lists(session)
    if 'public_catalog' in enrolled and sites.of_session(Path(session)) == sites.DEFAULT:
        categories += ('public_catalog',)
    if not (Path(library) / '.archive-state/inventory.sqlite3').is_file():
        return categories
    from . import series_scope
    site = sites.of_session(Path(session))
    try:
        with Inventory(library, read_only=True) as inventory:
            return tuple(c for c in categories if series_scope.reads(inventory.db, c, site))
    except (ArchiveError, sqlite3.Error, OSError):
        return categories


def _history_owed(session, library, round_id):
    """Whether the purchase history is all this round reads and the round has not begun it. A list read begins
    it otherwise; with no list to read, a series step must."""
    if not _keeps_purchase_history(session) or not (Path(library) / '.archive-state/inventory.sqlite3').is_file():
        return False
    from . import series_scope
    from .purchase_history import state
    try:
        with Inventory(library, read_only=True) as inventory:
            return (series_scope.purchases_only(inventory.db, sites.of_session(Path(session)))
                    and state(inventory).get('round') != round_id)
    except (ArchiveError, sqlite3.Error, OSError):
        return False


def _root(session, library, *, require_queue=True):
    from .state_paths import SESSION_NAME, session_library
    session = Path(session).absolute()
    library = Path(library).absolute()
    if (session.name != SESSION_NAME or library.name != 'Library' or session_library(session) != library
            or any(p.is_symlink() for path in (session, library) for p in (path, *path.parents))):
        raise ArchiveError('Run downloads from the project containing Library and .comic-session.')
    root = session / 'worker'
    if any(p.is_symlink() for path in (root / 'requests', root / 'responses') for p in (path, *path.parents)):
        raise ArchiveError('Download queue folders must not be symlinked.')
    if require_queue and (not (root / 'requests').is_dir() or not (root / 'responses').is_dir()):
        raise ArchiveError('Start the downloader before downloading.')
    return root


def _connect(root, *, create=False):
    """The record, or None when there is none yet and none is to be made."""
    path = root / STATE_FILE
    if path.is_symlink() or root.is_symlink():
        raise ArchiveError('The download record must not be symlinked.')
    if not path.exists():
        if not create:
            return None
        root.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600))
        os.chmod(path, 0o600)
    try:
        db = sqlite3.connect(path, timeout=5, isolation_level=None)
    except sqlite3.DatabaseError as error:
        raise _unreadable(error) from None
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 0 and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            db.executescript('BEGIN;' + SCHEMA + 'COMMIT;')
        elif not 1 <= version <= SCHEMA_VERSION or db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise Damaged()
        elif version != SCHEMA_VERSION:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
                columns = {row[1] for row in db.execute('PRAGMA table_info(state)')}
                for column, definition in ADDED_STATE:
                    if column not in columns:
                        db.execute(f'ALTER TABLE state ADD COLUMN {column} {definition}')
                db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            db.commit()
        return db
    except Damaged:
        db.close()
        raise
    except sqlite3.DatabaseError as error:
        db.close()
        raise _unreadable(error) from None


def _state(db):
    row = db.execute('SELECT * FROM state WHERE id=1').fetchone()
    if row is None:
        return None
    value = dict(row)
    try:
        for key in ('round_started_at', 'stretch_started_at', 'updated_at'):
            _instant(value[key])
        for key in ('wait_until', 'go_after', 'trimmed_at'):
            if value[key] is not None:
                _instant(value[key])
        if value['source_episode'] is not None and not EPISODE.fullmatch(value['source_episode']):
            raise ValueError('episode')
        value['audit'] = None if value['audit'] is None else json.loads(value['audit'])
        if value['audit'] is not None and not isinstance(value['audit'], dict):
            raise ValueError('audit')
    except (TypeError, ValueError):
        raise Damaged() from None
    return value


def _said(status, code, stage):
    return f"{status}{'/' + code if code else ''} at {stage}"


def _save(db, value, why=None):
    """Write the download's state; a change of status, code or stage, or the person's own step (why), is logged."""
    old = db.execute('SELECT status, code, stage FROM state WHERE id=1').fetchone()
    if why or old is None or tuple(old) != (value['status'], value['code'], value['stage']):
        line = f"download: {_said(*old) if old else 'new'} -> {_said(value['status'], value['code'], value['stage'])}"
        if value['wait_until'] and value['status'] == 'waiting':
            line += f", until {value['wait_until']}"
        tries = [f'{key} {value[key]}' for key in ('idle_waits', 'network_waits', 'source_probes', 'failed_retries')
                 if value[key]]
        LOG.info(line + (f", tries: {', '.join(tries)}" if tries else '') + (f' ({why})' if why else ''))
    value = dict(value, updated_at=_stamp())
    value['audit'] = None if value['audit'] is None else json.dumps(value['audit'], sort_keys=True)
    db.execute('UPDATE state SET status=:status, code=:code, stage=:stage, round_started_at=:round_started_at, '
               'stretch_started_at=:stretch_started_at, wait_until=:wait_until, go_after=:go_after, '
               'idle_waits=:idle_waits, network_waits=:network_waits, source_probes=:source_probes, '
               'source_delay=:source_delay, source_episode=:source_episode, failed_retries=:failed_retries, '
               'episodes_waiting=:episodes_waiting, audit=:audit, list_only=:list_only, retry_owed=:retry_owed, '
               'history_retry=:history_retry, finished_scope_changed=:finished_scope_changed, source_rate_limited=:source_rate_limited, '
               'steps_since_start=:steps_since_start, trimmed_at=:trimmed_at, updated_at=:updated_at '
               'WHERE id=1', value)


def _outstanding(db):
    row = db.execute('SELECT * FROM tasks WHERE finished_at IS NULL').fetchone()
    if row is None:
        return None
    value = dict(row)
    try:
        if not TASK.fullmatch(value['task_id']):
            raise ValueError('task')
        value['options'] = json.loads(value['options'])
        if not isinstance(value['options'], dict):
            raise ValueError('options')
    except (TypeError, ValueError):
        raise Damaged() from None
    return value


def _inventory(library, *, all_series=False):
    """What the library has waiting: episodes to save and the round's series still to check."""
    if not (Path(library) / '.archive-state/inventory.sqlite3').is_file():
        return {'pending': 0, 'remaining': 0}  # Nothing saved or found yet: the first list read makes the record.
    with Inventory(library, read_only=True) as inventory:
        status = inventory.status(all_series=True) if all_series else inventory.status()
        from .purchase_history import pending
        from .comic_selection import read
        scope = read(inventory.db)
        none_selected = not scope['default'] and not scope['exceptions']
        rows = inventory.pending()
        return {'pending': len(rows), 'retries': sum(failing(row) for row in rows),
                'remaining': status['scan_remaining_series_count'] + int((all_series or not none_selected) and pending(inventory)),
                'none_selected': none_selected}


def _pace(session):
    from .account_ui import SPEEDS, speed
    from types import SimpleNamespace
    pace = SPEEDS[speed(SimpleNamespace(session=Path(session)))]
    options = DOWNLOAD | {'max_bytes': pace['batch_bytes'], 'request_interval': pace['request_interval'],
                          'free_only': False}
    if pace['download_workers'] != 1:
        options['download_workers'] = pace['download_workers']
    if pace['speed'] != 'normal':
        options['speed'] = pace['speed']
    return options, pace['speed']


def _reserve(db, kind, operation, options):
    """The task's identity is saved before it is published, so a restart publishes the same task, never a second."""
    db.execute('INSERT INTO tasks (task_id, kind, operation, options, reserved_at) VALUES (?,?,?,?,?)',
               ('job-' + secrets.token_hex(12), kind, operation, json.dumps(options, sort_keys=True), _stamp()))


def _wait(value, reason, seconds):
    value.update(status='waiting', code=reason, wait_until=_stamp(_now() + timedelta(seconds=max(1, seconds))))


def _hold(value, code):
    value.update(status='held', code=code, wait_until=None)


def _forgiven(value):
    value.update(idle_waits=0, network_waits=0, source_probes=0, failed_retries=0, source_rate_limited=0)


def _valid(result, task):
    """Whether a download or check receipt can be counted: whole numbers within what the task was allowed."""
    options = task['options']
    return (isinstance(result, dict)
            and all(type(result.get(key)) is int and result[key] >= 0
                    for key in ('downloaded_pages', 'downloaded_bytes', 'pending_episode_count'))
            and isinstance(result.get('archived_episode_ids'), list)
            and all(isinstance(key, str) and EPISODE.fullmatch(key) for key in result['archived_episode_ids'])
            and len(set(result['archived_episode_ids'])) == len(result['archived_episode_ids'])
            and len(result['archived_episode_ids']) <= options.get('limit', 1)
            and result['downloaded_pages'] <= options.get('max_pages', result['downloaded_pages'])
            and result['downloaded_bytes'] <= options.get('max_bytes', result['downloaded_bytes']))


def _cancelled(response, task):
    """Whether this is the receipt of a step that was stopped. A check's says only that; a download's must count."""
    result = response.get('result') if isinstance(response, dict) else None
    return (isinstance(result, dict) and response.get('status') == 'ok' and result.get('status') == 'cancelled'
            and (task['kind'] == 'audit' or _valid(result, task)))


def _stopped(value, task):
    # A step stopped by a Pause (or a start of the app) that Go has since overruled leaves the download going.
    overruled = _instant(task['published_at']) < _instant(value['stretch_started_at'])
    if value['status'] in ('running', 'waiting') and not overruled:
        value.update(status='stopped', code=None, wait_until=None)


def progressed(result):
    """Whether a receipt shows its task got something done: episodes saved or settled, or series checked.

    Counts of what is left cannot tell: they also rise when a round of checks starts over or a series appears."""
    refresh = result.get('refresh')
    checked = refresh.get('series_checks_completed') if isinstance(refresh, dict) else None
    history = refresh.get('purchase_history') if isinstance(refresh, dict) else None
    history_pages = history.get('pages_read') if isinstance(history, dict) else None
    history_links = history.get('links_processed') if isinstance(history, dict) else None
    return bool(result.get('archived_episode_ids') or result.get('extras_episode_ids') or result.get('downloaded_pages')
                or type(history_pages) is int and history_pages > 0
                or type(history_links) is int and history_links > 0
                or type(checked) is int and checked > 0
                or any(isinstance(result.get(key), list) and result[key]
                       for key in ('unavailable_episode_ids', 'unsupported_episode_ids', 'not_free_episode_ids',
                                   # One of an episode's few tries used up: the next follows without a wait.
                                   'failed_episode_ids', 'excluded_episode_ids',
                                   'set_aside_episode_ids')))


def _retry_after(result):
    from .retry_after import MAX_RETRY_AFTER
    delay = result.get('retry_after_seconds') if isinstance(result, dict) else None
    return delay if type(delay) is int and 0 <= delay <= MAX_RETRY_AFTER else 0


def _failed(value, code):
    """A step that failed, could not be read or vanished: tried once more, then held for the person."""
    if value['failed_retries'] >= FAILED_RETRIES:
        _hold(value, code)
    else:
        value['failed_retries'] += 1
        if value['status'] == 'running':
            _wait(value, 'idle', FAILED_WAIT if code == 'task_failed' else 1)


def _site_wait(value, seconds):
    """The wait a site or the cloud asked for: kept through Pause, a start of the app and Go, which cannot cut it short."""
    if seconds:
        until = _stamp(_now() + timedelta(seconds=seconds))
        if not value['go_after'] or _instant(value['go_after']) < _instant(until):
            value['go_after'] = until


def _connection(value, result):
    tries = value['network_waits']
    value['network_waits'] += 1
    _site_wait(value, _retry_after(result))
    if value['status'] == 'running':
        _wait(value, 'connection', max(CONNECTION_WAITS[min(tries, len(CONNECTION_WAITS) - 1)], _retry_after(result)))


def _refused(value, task, result):
    value['source_probes'] += 1
    value['source_rate_limited'] = int(isinstance(result, dict) and result.get('source_http_status') == 429)
    episode = result.get('source_retry_episode_id') if isinstance(result, dict) else None
    later = _retry_after(result)
    if (isinstance(episode, str) and EPISODE.fullmatch(episode) and result.get('source_http_status') == 403
            and result.get('source_response_kind') == 'html'):
        if task['options'].get('retry_episode_id') == episode:
            value['source_delay'] = min(MAX_SOURCE_DELAY, value['source_delay'] * 2)
        value['source_episode'] = episode
        if value['source_probes'] > SOURCE_PROBES:
            _hold(value, 'source_refused')
        elif value['status'] == 'running':
            _wait(value, 'source', max(value['source_delay'], later))
    elif value['source_probes'] > len(REFUSAL_WAITS):
        _hold(value, 'source_refused')
    elif value['status'] == 'running':
        _wait(value, 'source', max(REFUSAL_WAITS[value['source_probes'] - 1], later))
    _site_wait(value, later)


def _settle(db, value, task, response, session):
    """Record what the task did and decide what that means for the download, in the caller's transaction."""
    result = response.get('result') if isinstance(response, dict) else None
    counts = {}
    if isinstance(result, dict):
        refresh = result.get('refresh') if isinstance(result.get('refresh'), dict) else {}
        counts = {'pages': result.get('downloaded_pages'), 'bytes': result.get('downloaded_bytes'),
                  'episodes': len(result['archived_episode_ids']) if isinstance(result.get('archived_episode_ids'), list) else None,
                  'series_checked': refresh.get('series_checks_completed')}
        counts = {key: n if type(n) is int and n >= 0 else None for key, n in counts.items()}
    # Only a receipt that can be counted shows progress; one that cannot never forgives a retry.
    done = isinstance(result, dict) and _valid(result, task) and progressed(result)
    outcome = response.get('status') if isinstance(response, dict) else 'invalid'
    db.execute('UPDATE tasks SET finished_at=?, outcome=?, pages=?, bytes=?, episodes=?, series_checked=?, progressed=? '
               'WHERE task_id=?', (_stamp(), outcome, counts.get('pages'), counts.get('bytes'), counts.get('episodes'),
                                   counts.get('series_checked'), int(done), task['task_id']))
    said = [outcome if isinstance(outcome, str) else 'invalid']
    if isinstance(response, dict) and isinstance(response.get('error_code'), str):
        said.append(response['error_code'])
    if isinstance(result, dict):
        said += [result[key] for key in ('status', 'pause_reason') if isinstance(result.get(key), str)]
    did = [f'{key} {n}' for key, n in counts.items() if n is not None] + (['progressed'] if done else [])
    LOG.info(f"download: step {task['task_id']} ({task['kind']}) ended {' '.join(said)}"
             + (f": {', '.join(did)}" if did else ''))
    if done:
        _forgiven(value)
    if not isinstance(response, dict) or response.get('status') not in ('ok', 'error'):
        _failed(value, 'task_result_invalid')
        return
    if response['status'] == 'error':
        code = response.get('error_code')
        if code == 'login_required':
            _hold(value, 'login_required')
        elif code == 'source_refused' and isinstance(result, dict) and result.get('pause_reason') == 'source_refused':
            _refused(value, task, result)
        elif code in CLOUD_WAITS:
            _connection(value, result)
        elif code in HOLDS and code.startswith(('b2_', 'cloud_')):
            _hold(value, code)
        else:
            _failed(value, 'task_failed')
        return
    if task['kind'] == 'audit':
        if _cancelled(response, task):
            # A check stopped before it ran counted nothing and failed at nothing.
            _stopped(value, task)
            return
        if not isinstance(result, dict) or 'status' in result:
            _failed(value, 'task_result_invalid')
            return
        # Only the ordinary file queue can take on newly missing files. A dedicated
        # history retry must never expand its scope. A second failed check holds.
        repair = (not value['history_retry'] and value['audit'] is None
                  and result.get('completion_check_passed') is False
                  and result.get('inventory_index_problem_count') == 0
                  and type(result.get('repairable_files')) is int and result['repairable_files'] > 0)
        value['history_retry'] = None
        value['audit'] = {key: result[key] for key in AUDIT_KEYS if type(result.get(key)) is int and result[key] >= 0}
        LOG.info('download: the check counted ' + ', '.join(f'{key} {n}' for key, n in sorted(value['audit'].items())))
        value['failed_retries'] = 0
        cannot = value['audit'].get(CANNOT_SAVE, 0)
        # New workers finish from recorded acquisition results. Accept a full
        # audit receipt from an older worker too, without requiring a new read.
        inventory_check = result.get('completion_check_passed') is True
        keys = (MISSING, 'inventory_index_problem_count') if inventory_check else AUDIT_ZEROES
        legacy_check = 'completion_check_passed' not in result and result.get('archive_integrity_passed') is True
        if (inventory_check or legacy_check) and all(
                type(result.get(key)) is int and result[key] == (cannot if key == MISSING else 0) for key in keys):
            value.update(stage='finished', status='finished', code=None, wait_until=None)
        elif repair:
            LOG.info('download: retrying missing saved files once, count=%d', result['repairable_files'])
            value.update(stage='archive', episodes_waiting=result['repairable_files'])
        else:
            _hold(value, 'archive_incomplete')
        return
    if not _valid(result, task) or result.get('status') not in ('finished', 'limited', 'cancelled', 'paused'):
        _failed(value, 'task_result_invalid')
        return
    value['failed_retries'] = 0
    if result['status'] == 'cancelled':
        _stopped(value, task)
        return
    if result['status'] == 'paused':
        reason = result.get('pause_reason')
        if reason == 'network_policy':
            if value['status'] == 'running':
                _wait(value, 'network_policy', POLICY_WAIT)
        elif reason == 'network_unavailable':
            _connection(value, result)
        else:
            _failed(value, 'task_failed')
        return
    if task['kind'] == 'probe':
        episode = task['options']['retry_episode_id']
        value['source_episode'] = None
        if not (result.get('reader_probe_episode_id') == episode and result.get('reader_probe_succeeded') is True):
            _hold(value, 'source_access_changed')
            return
    if task['kind'] in ('list', 'series'):
        value['steps_since_start'] += 1  # Only a read that ended by itself: one stopped or cut short returned above.
    if task['kind'] == 'list':
        refresh = result.get('refresh')
        checks = refresh.get('reading_lists') if isinstance(refresh, dict) else None
        category = task['options']['categories'][0]
        found = [c for c in checks if isinstance(c, dict) and c.get('category') == category] if isinstance(checks, list) else []
        check = found[0] if len(found) == 1 else {}
        count = check.get('observed_series_count')
        if category == 'public_catalog' and (check.get('catalog_pending') is True or not check and result['status'] == 'limited'):
            return  # The worker checkpointed a batch. Leave the source due in this round.
        # A list whose reading could not be confirmed is still read for this round; the next round reads it again.
        db.execute('UPDATE lists SET read_at=?, complete=?, observed_series_count=? WHERE category=?',
                   (_stamp(), int(check.get('complete') is True), count if type(count) is int and count >= 0 else 0,
                    category))
        return
    wait = result.get('asset_retry_after_seconds')
    if (result['status'] == 'limited' and result['pending_episode_count'] > 0 and type(wait) is int
            and 1 <= wait <= ASSET_RETRY_COOLDOWN_SECONDS):
        if value['status'] == 'running':
            _wait(value, 'images', wait)
        return
    if task['kind'] == 'series' and task['options'].get('history_retry') and result['status'] == 'finished':
        return  # A terminal history page can legitimately add zero series.
    if not done and task['kind'] in ('download', 'series', 'probe'):
        if value['idle_waits'] >= len(IDLE_WAITS):
            _hold(value, 'no_progress')
        else:
            value['idle_waits'] += 1
            if value['status'] == 'running':
                _wait(value, 'idle', IDLE_WAITS[value['idle_waits'] - 1])


def _next_history_retry(db, value, session, library):
    from . import purchase_history
    token = value['history_retry']
    list_only = bool(value['list_only'])
    with Inventory(library, read_only=True) as inventory:
        active = inventory.db.execute("SELECT value FROM settings WHERE key='history_retry_id'").fetchone()
        initialized = active is not None and active[0] == token
        checking = (not initialized or purchase_history.pending(inventory)
                    or bool(purchase_history.retry_series(inventory, list_only=list_only)))
        episodes = inventory.pending(history_retry=token) if not checking and not list_only else []
    options, speed = _pace(session)
    value['episodes_waiting'] = len(episodes)
    if checking:
        value['stage'] = 'series'
        _reserve(db, 'series', 'sync', SERIES_CHECK | dict(scan_start=value['stretch_started_at'],
                                                           history_retry=token, history_round=value['round_started_at'],
                                                           all_series=list_only, metadata_speed=speed))
    elif episodes:
        value['stage'] = 'archive'
        options['history_retry'] = token
        if value['source_episode'] and any(row['id'] == value['source_episode'] for row in episodes):
            _reserve(db, 'probe', 'archive_discovered', options | dict(limit=1, retry_episode_id=value['source_episode']))
        else:
            _reserve(db, 'download', 'archive_discovered', options)
    elif list_only or value['finished_scope_changed']:
        value.update(status='stopped', stage='archive', history_retry=None, code=None, wait_until=None, source_episode=None)
    else:
        # Acquisition may have found another inaccessible format or exhausted an episode's retries.
        # The normal local completion check reads the index without opening any archive or provider.
        value['stage'] = 'verify'
        _reserve(db, 'audit', 'audit_account', {})


def _next(db, value, session, library):
    """Reserve the next step, or move the round on; what the library has waiting decides which."""
    if value['history_retry']:
        _next_history_retry(db, value, session, library)
        return
    list_only = bool(value['list_only'])
    waiting = _inventory(library, all_series=True) if list_only else _inventory(library)
    value['episodes_waiting'] = waiting['pending']
    enrolled = dict(db.execute('SELECT category,read_at FROM lists'))
    unread = [c for c in _lists_read(session, library, enrolled) if not enrolled.get(c)]
    if (not unread and (list_only or not waiting.get('none_selected'))
            and _history_owed(session, library, value['round_started_at'])):
        waiting['remaining'] += 1
    if unread and value['stage'] in ('series', 'archive', 'verify'):
        value['stage'] = 'lists'
    if value['stage'] in ('archive', 'verify') and waiting['remaining']:
        value['stage'] = 'series'
    if value['stage'] == 'lists' and not unread:
        value['stage'] = 'series'
    if value['stage'] == 'series' and not waiting['remaining']:
        value['stage'] = 'archive'
    if value['stage'] == 'archive' and not waiting['pending']:
        value['stage'] = 'verify'
    options, speed = _pace(session)
    reading = value['stage'] in ('lists', 'series')
    discovery = ({'history_round': value['round_started_at']}
                 if _keeps_purchase_history(session) and (list_only or not waiting.get('none_selected')) else {})
    if unread and value['stage'] == 'lists' and unread[0] == 'public_catalog':
        discovery['catalog_round'] = value['round_started_at']
    if list_only:
        discovery['all_series'] = True
        if value['stage'] == 'lists':
            _reserve(db, 'list', 'sync', LIST_READ | {'categories': [unread[0]]} | discovery)
        elif value['stage'] == 'series':
            _reserve(db, 'series', 'sync', SERIES_CHECK | {'metadata_speed': speed, 'scan_start': value['stretch_started_at']} | discovery)
        else:
            # The next Go is separate and explicit. No reader or transfer job
            # can be reserved by a discovery-only round, which leaves the refused
            # episode that Go is to try alone as it found it.
            value.update(status='stopped', stage='archive', code=None)
        return
    if value['source_episode'] is not None:
        _reserve(db, 'probe', 'archive_discovered', options | {'limit': 1, 'retry_episode_id': value['source_episode']})
    elif waiting['pending'] > waiting.get('retries', 0) or waiting['pending'] and not reading:
        # An episode that failed is tried again at the end of everything: while lists or series are still to be
        # read, a download step leaves it alone, and with only such episodes waiting the reading goes first.
        _reserve(db, 'download', 'archive_discovered', options | ({'failed_wait': True} if reading and waiting.get('retries') else {}))
    elif value['stage'] == 'lists':
        _reserve(db, 'list', 'sync', LIST_READ | {'categories': [unread[0]]} | discovery)
    elif value['stage'] == 'series':
        _reserve(db, 'series', 'sync', SERIES_CHECK | {'metadata_speed': speed, 'scan_start': value['stretch_started_at']} | discovery)
    else:
        _reserve(db, 'audit', 'audit_account', {})


def _trim(db, value):
    """History is kept for a month and never past a fixed number of steps, however long the download lives."""
    now = _now()
    if value['trimmed_at'] and now - _instant(value['trimmed_at']) < timedelta(days=1):
        return
    db.execute('DELETE FROM tasks WHERE finished_at IS NOT NULL AND finished_at < ?',
               (_stamp(now - timedelta(days=HISTORY_DAYS)),))
    db.execute('DELETE FROM tasks WHERE finished_at IS NOT NULL AND task_id NOT IN '
               '(SELECT task_id FROM tasks ORDER BY reserved_at DESC LIMIT ?)', (HISTORY_ROWS,))
    value['trimmed_at'] = _stamp(now)


def _publishable(root, library):
    """The worker is free, nothing else is queued, and no other writer has the library."""
    try:
        worker = json.loads(osdep.read_text(root / 'status.json'))
    except (OSError, ValueError):
        return False
    if not isinstance(worker, dict) or worker.get('state') != 'ready' or any((root / 'requests').glob('*.json')):
        return False
    try:
        with LibraryLock(library):
            return True
    except LibraryBusy:
        return False


def _step(db, root, session, library):
    """One pass; True when another pass may go further (a receipt settled or a step reserved)."""
    value = _state(db)
    if value is None:
        return False
    task = _outstanding(db)
    if task is not None:
        request = root / 'requests' / f"{task['task_id']}.json"
        receipt = root / 'responses' / f"{task['task_id']}.json"
        if task['published_at'] is None and value['status'] != 'running' and not _sent(db, root, session, task):
            return False  # It never went out.
        if task['published_at'] is None:
            if not request.exists() and not receipt.exists() and not _publishable(root, library):
                return False
            submit_job(session, task['operation'], task['options'], _task_id=task['task_id'])
            db.execute('UPDATE tasks SET published_at=? WHERE task_id=?', (_stamp(), task['task_id']))
            LOG.info(f"download: step {task['task_id']} ({task['kind']}) sent")
            return False
        if not request.exists() and not receipt.exists():
            if value['failed_retries'] >= FAILED_RETRIES or value['status'] != 'running':
                db.execute("UPDATE tasks SET finished_at=?, outcome='vanished' WHERE task_id=?",
                           (_stamp(), task['task_id']))
                LOG.info(f"download: step {task['task_id']} ({task['kind']}) vanished")
                _failed(value, 'task_unavailable')
            elif _publishable(root, library):
                value['failed_retries'] += 1
                submit_job(session, task['operation'], task['options'], _task_id=task['task_id'])
                LOG.info(f"download: step {task['task_id']} ({task['kind']}) vanished and was sent again")
            _save(db, value)
            return False
        try:
            response = task_status(session, task['task_id'])
        except ArchiveError:
            response = None  # A receipt that cannot be read is settled as one.
        if response is not None and response['status'] in ('queued', 'running'):
            if response['status'] == 'queued' and value['status'] != 'running':
                # Sent before a Pause or a start of the app could see it: stopped before a downloader takes it up.
                from .task_cancellation import request_running_stop
                try:
                    request_running_stop(session, task['task_id'], include_queued=True)
                except (ArchiveError, OSError):
                    pass  # Asked again at the next look.
            return False
        _settle(db, value, task, response, session)
        _save(db, value)
        return True
    if value['status'] == 'waiting':
        if _now() < _instant(value['wait_until']) and not (
                value['code'] == 'network_policy' and _connection_allowed(root, library)):
            return False
        value.update(status='running', code=None, wait_until=None)
    if value['status'] != 'running':
        return False
    _trim(db, value)
    _next(db, value, session, library)
    _save(db, value)
    return True


_policy_asked = {}


def _connection_allowed(root, library):
    """Whether the connection rule allows transfers now, so a Wi-Fi wait can end before its time.

    Asked at most every POLICY_RECHECK seconds: a computer runs its route probe for each answer."""
    now = _now()
    last = _policy_asked.get(root)
    if last is not None and timedelta(0) <= now - last < timedelta(seconds=POLICY_RECHECK):
        return False
    _policy_asked[root] = now
    from .network import status as network_status
    try:
        return network_status(Path(library).absolute())['allowed'] is True
    except (ArchiveError, OSError):
        return False


def worker_tick(session, library=Path('Library')):
    """One look between worker tasks; a failure it did not expect holds the download, never the worker."""
    try:
        root = _root(session, library)
    except ArchiveError:
        return
    if not (root / STATE_FILE).exists():
        return
    try:
        with LibraryLock(root / '.download-state'):
            db = _connect(root)
            if db is None:
                return
            try:
                for _ in range(3):  # Settle, reserve, publish: each committed before the next.
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        more = _step(db, root, session, library)
                        db.execute('COMMIT')
                    except BaseException:
                        db.execute('ROLLBACK')
                        raise
                    if not more:
                        break
            finally:
                db.close()
    except LibraryBusy:
        return
    except Damaged:
        return  # The page shows the damage as a hold; Go sets the record aside.
    except Exception as error:
        LOG.error(f'download: the controller failed: {describe(error)}')
        _mark_failed(root)


def _mark_failed(root):
    try:
        with LibraryLock(root / '.download-state'):
            db = _connect(root)
            if db is None:
                return
            try:
                db.execute("UPDATE state SET status='held', code='controller_failed', wait_until=NULL WHERE id=1")
            finally:
                db.close()
    except (ArchiveError, OSError, sqlite3.Error):
        pass


def _set_aside(root):
    """A damaged record is kept beside the new one for a look later; only the newest three are kept."""
    stamp = _now().strftime('%Y%m%dT%H%M%SZ')
    for suffix in ('', '-wal', '-shm'):
        path = root / (STATE_FILE + suffix)
        if path.exists():
            # On Windows a file something else is reading cannot be renamed at once.
            osdep.replace_file(path, root / f'{STATE_FILE}.damaged-{stamp}{suffix}')
    kept = sorted(root.glob(f'{STATE_FILE}.damaged-*'), reverse=True)
    stamps = sorted({p.name.split('.damaged-', 1)[1][:16] for p in kept}, reverse=True)
    for path in kept:
        if path.name.split('.damaged-', 1)[1][:16] not in stamps[:3]:
            path.unlink(missing_ok=True)


def _old(path):
    """An old controller's record as far as it can be read; one that cannot be is moved aside unread."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > OLD_LIMIT:
            return {}
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _old_task(session, root, pending):
    """The step an old controller had sent out, as this one's task; None when it was only reserved."""
    if not isinstance(pending, dict):
        return None
    task_id, operation, options = pending.get('task_id'), pending.get('operation', 'sync'), pending.get('options')
    if (not isinstance(task_id, str) or not TASK.fullmatch(task_id) or not isinstance(options, dict)
            or operation not in ('sync', 'archive_discovered', 'audit_account')):
        return None
    if not any((root / folder / f'{task_id}.json').exists() for folder in ('requests', 'responses')):
        return None
    if operation == 'audit_account':
        kind = 'audit'
    elif operation == 'archive_discovered':
        episode = options.get('retry_episode_id')
        kind = 'probe' if isinstance(episode, str) and EPISODE.fullmatch(episode) else 'download'
    else:
        categories = options.get('categories')
        kind = 'list' if isinstance(categories, list) and len(categories) == 1 and categories[0] in lists(session) else 'series'
    return {'task_id': task_id, 'kind': kind, 'operation': operation, 'options': options}


def _move_old(session, library, root):
    """The first open after the update: the download the old controllers left becomes this one's record.

    Only its place is carried: whether it finished or needs a sign-in, which lists were read, the step that is
    out, and the reader's learned delay. Anything else was going stops, and Go continues it. The old files are
    kept in worker/legacy for a look later; going back to an older version starts that one's download afresh."""
    path = root / STATE_FILE
    if path.exists() or path.is_symlink() or not any((root / name).exists() or (root / name).is_symlink()
                                                     for name in OLD_FILES):
        return
    if (root / 'legacy').is_symlink():
        raise ArchiveError('The download record must not be symlinked.')
    with ExitStack() as locks:
        for name in ('.download-state', *OLD_LOCKS):
            locks.enter_context(LibraryLock(root / name))
        if path.exists() or path.is_symlink():
            return  # Another process moved it first.
        export, backlog = _old(root / 'account-export.json'), _old(root / 'backlog.json')
        now = _stamp()
        value = {'status': 'stopped', 'code': None, 'stage': 'lists', 'round_started_at': now,
                 'stretch_started_at': now, 'wait_until': None, 'go_after': None, 'idle_waits': 0, 'network_waits': 0,
                 'source_probes': 0, 'source_delay': MIN_SOURCE_DELAY, 'source_episode': None, 'failed_retries': 0,
                 'episodes_waiting': 0, 'audit': None, 'history_retry': None, 'finished_scope_changed': 0, 'source_rate_limited': 0, 'list_only': 0, 'retry_owed': 0, 'steps_since_start': 0,
                 'trimmed_at': None}
        try:
            if _instant(export['started_at']) <= _now():
                value['round_started_at'] = export['started_at']
        except (KeyError, TypeError, ValueError):
            pass
        categories = lists(session)
        checks = export.get('list_checks') if isinstance(export.get('list_checks'), list) else []
        checks = {c['category']: c for c in checks if isinstance(c, dict) and c.get('category') in categories}
        phase, read = export.get('phase'), []
        if export.get('status') == 'finished':
            value.update(status='finished', stage='finished')
            audit = export.get('audit') if isinstance(export.get('audit'), dict) else {}
            value['audit'] = {key: audit[key] for key in AUDIT_KEYS if type(audit.get(key)) is int and audit[key] >= 0}
            read = categories
        elif phase in ('series', 'archive', 'verify', 'finished'):
            value['stage'] = 'verify' if phase == 'finished' else phase
            read = categories
        elif phase == 'lists':
            read = [c for c in categories if c in checks and checks[c].get('complete') is True]
        if export.get('status') == 'held' and export.get('code') == 'login_required':
            value.update(status='held', code='login_required')
        delay, episode = backlog.get('source_recovery_delay'), backlog.get('source_recovery_episode')
        if type(delay) is int and MIN_SOURCE_DELAY <= delay <= MAX_SOURCE_DELAY:
            value['source_delay'] = delay
        if isinstance(episode, str) and EPISODE.fullmatch(episode):
            value['source_episode'] = episode
        try:
            value['episodes_waiting'] = _inventory(library)['pending']
        except (ArchiveError, OSError, sqlite3.Error):
            pass  # The first tick after Go counts them.
        rows = []
        for category in categories:
            check = checks.get(category, {})
            count = check.get('observed_series_count')
            rows.append((category, now, None if 'complete' not in check else int(check['complete'] is True),
                         count if type(count) is int and count >= 0 else None) if category in read
                        else (category, None, None, None))
        tasks = [task for task in (_old_task(session, root, export.get('pending')),
                                   _old_task(session, root, backlog.get('pending'))) if task]
        if len(tasks) == 2 and tasks[0]['task_id'] == tasks[1]['task_id']:
            tasks.pop()
        fresh = root / (STATE_FILE + '.moving')
        try:
            # A log left without its record would be read into the new one.
            for name in (fresh, fresh.with_name(fresh.name + '-journal'), path.with_name(STATE_FILE + '-wal'),
                         path.with_name(STATE_FILE + '-shm')):
                name.unlink(missing_ok=True)
            os.close(os.open(fresh, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600))
            db = sqlite3.connect(fresh, isolation_level=None)
            try:
                db.executescript('BEGIN;' + SCHEMA + 'COMMIT;')
                db.execute('BEGIN')
                db.execute("INSERT INTO state (id, status, stage, round_started_at, stretch_started_at, updated_at) "
                           "VALUES (1, 'stopped', 'lists', ?, ?, ?)", (now, now, now))
                _save(db, value, 'carried over from the earlier version')
                db.executemany('INSERT INTO lists (category, read_at, complete, observed_series_count) VALUES (?,?,?,?)',
                               rows)
                for task in tasks[:1]:
                    db.execute('INSERT INTO tasks (task_id, kind, operation, options, reserved_at, published_at) '
                               'VALUES (?,?,?,?,?,?)', (task['task_id'], task['kind'], task['operation'],
                                                        json.dumps(task['options'], sort_keys=True), now, now))
                db.execute('COMMIT')
            finally:
                db.close()
            for task in tasks[1:]:
                # Only one step can be out; the other, if still queued, is ended unrun as a start of the app ends it.
                _end_unrun(session, library, root, task['task_id'])
            os.replace(fresh, path)
            place = root / 'legacy' / _now().strftime('%Y%m%dT%H%M%SZ')
            place.mkdir(parents=True, exist_ok=True)
            for folder in (root / 'legacy', place):
                folder.chmod(0o700)
            for name in (*OLD_FILES, 'backlog-history'):
                if (root / name).exists() or (root / name).is_symlink():
                    (root / name).replace(place / name)
        except (OSError, sqlite3.Error):
            fresh.unlink(missing_ok=True)
            raise ArchiveError('Comic Archiver could not move the download to its new record. '
                               'Check that the library folder can be written to.') from None


def _end_unrun(session, library, root, task_id):
    from .task_cancellation import end_unstarted
    try:
        worker = json.loads(osdep.read_text(root / 'status.json'))
    except (OSError, ValueError):
        worker = {}
    if isinstance(worker, dict) and worker.get('state') == 'busy' and worker.get('task_id') == task_id:
        return  # It is running; it ends by itself and its receipt is not read.
    try:
        end_unstarted(session, library, task_id)
    except (ArchiveError, OSError):
        pass


def _controller_lock(root):
    # Reopening a fresh library or changing settings can precede the first worker.
    # Create its private parents explicitly before the lock creates its own files.
    from .archive_paths import directory
    directory(root.parent, mode=0o700)
    directory(root, mode=0o700)
    return wait_for_library(root / '.download-state', 5)


def _transaction(session, library, action, *, create=False, require_queue=True):
    """Run one change under the record's lock. With `create` (Go), a damaged record is set aside and begun anew."""
    root = _root(session, library, require_queue=require_queue)
    with _controller_lock(root):
        _move_old(session, library, root)
        for attempt in range(2):
            try:
                db = _connect(root, create=create)
                if db is None:
                    return action(None, None, root)
                try:
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        result = action(db, _state(db), root)
                        db.execute('COMMIT')
                        return result
                    except BaseException:
                        if db.in_transaction:  # SQLite has already undone it after some errors.
                            db.execute('ROLLBACK')
                        raise
                finally:
                    db.close()
            except (Damaged, sqlite3.DatabaseError) as error:
                if isinstance(error, sqlite3.DatabaseError):
                    error = _unreadable(error)
                if not create or attempt or isinstance(error, Unavailable):
                    raise error from None
                _set_aside(root)


def _completion_retry(library):
    """Make ready what a held completion check found missing. The downloader can have the library for a moment
    just then, finishing a step; that is waited for, briefly, since the record's own change is open meanwhile."""
    with wait_for_library(library, 3), Inventory(library) as inventory:
        return inventory.prepare_completion_retry()


def _restart_series_checks(library, must):
    """A round that starts anew checks every series again, whatever an earlier round or a choice left open.

    A list round must: it reports its list ready only on the strength of these checks, so it is refused while
    something else (an upload, say) is writing the library. An ordinary Go is never refused for that: it starts
    as before, and at worst goes by the checks a round left open."""
    if not (Path(library) / '.archive-state/inventory.sqlite3').is_file():
        return  # Nothing found yet: the first list read makes the record and starts its checks.
    try:
        with wait_for_library(library, 3 if must else 0):
            with Inventory(library) as inventory:
                inventory.restart_scan_cycle()
    except sqlite3.DatabaseError:
        pass  # A library record that cannot be opened is the first step's to report; this record is not at fault.
    except LibraryBusy:
        if must:
            raise


def retry_purchase_history(session, library):
    from .purchase_history import summary
    if sites.of_session(Path(session)) != sites.DEFAULT:
        raise ArchiveError('Purchase history is unavailable for this site.')

    def begin(db, value, root):
        if value and value['history_retry']:
            return
        if (not value or _outstanding(db) or not (value['status'] == 'finished' or
                value['status'] == 'stopped' and (value['list_only'] or value['finished_scope_changed']) and value['stage'] == 'archive')):
            raise LibraryBusy('Finish the current round before retrying purchase history.')
        with Inventory(library, read_only=True) as inventory:
            if summary(inventory).get('status') == 'checked':
                return
        _forgiven(value)
        value.update(history_retry=secrets.token_hex(12), status='running', stage='series', code=None,
                     wait_until=None, stretch_started_at=_stamp())
        if value['go_after'] and _instant(value['go_after']) > _now():
            value.update(status='waiting', code='source', wait_until=value['go_after'])
        _save(db, value, 'Retry purchase history')
    _transaction(session, library, begin)



def start(session, library=Path('Library'), *, list_only=False):
    """Go: continue from wherever the download stopped, start a new round after a finished one, or begin."""
    def go(db, value, root):
        outstanding = _outstanding(db)  # A damaged step is part of the controller record.
        if value and value['history_retry'] and list_only == bool(value['list_only']):
            if value['status'] not in ('running', 'waiting'):
                _forgiven(value)
                value.update(status='running', stretch_started_at=_stamp(), code=None, wait_until=None)
                if value['go_after'] and _instant(value['go_after']) > _now():
                    value.update(status='waiting', code='source', wait_until=value['go_after'])
                _save(db, value, 'Continue purchase history')
            return
        if list_only and (outstanding is not None or value is not None and value['status'] in ('running', 'waiting')):
            raise LibraryBusy('Pause this provider and wait for the current step before getting its episode list.')
        now = _stamp()
        if value is None:
            db.execute('INSERT INTO state (id, status, stage, round_started_at, stretch_started_at, updated_at, list_only) '
                       "VALUES (1, 'running', 'lists', ?, ?, ?, ?)", (now, now, now, int(list_only)))
            db.executemany('INSERT INTO lists (category) VALUES (?)', [(c,) for c in lists(session)])
            if sites.of_session(Path(session)) == sites.DEFAULT:
                db.execute("INSERT INTO lists(category) VALUES ('public_catalog')")
            if list_only:
                _restart_series_checks(library, True)
            LOG.info('download: begun (Go)')
            return
        db.executemany('INSERT OR IGNORE INTO lists (category) VALUES (?)', [(c,) for c in lists(session)])
        if value['status'] in ('running', 'waiting'):
            LOG.info(f"download: Go while already {value['status']}")
            return
        if value['history_retry'] and outstanding is not None:
            raise LibraryBusy('Wait for the current purchase-history check to stop before switching download modes.')
        # A mode change ends the dedicated retry. The history checkpoint in the library remains available
        # to the normal round, which can save its already eligible episodes first.
        resume_list = value['list_only'] and value['stage'] in ('lists', 'series')
        # A list round saves nothing, so the retry a held check is owed waits for the Go after it.
        owed = bool(value['retry_owed']) or value['code'] == 'archive_incomplete'
        if value['status'] == 'finished' or list_only and not resume_list:
            if sites.of_session(Path(session)) == sites.DEFAULT:
                db.execute("INSERT OR IGNORE INTO lists(category) VALUES ('public_catalog')")
            value.update(stage='lists', round_started_at=now, audit=None)
            db.execute('UPDATE lists SET read_at=NULL, complete=NULL, observed_series_count=NULL')
            if outstanding is None:
                _restart_series_checks(library, list_only)
        elif not list_only and owed:
            value['audit'] = None  # Audited again from where it stopped; the last counts no longer stand.
            if _outstanding(db) is None:
                gaps, episodes = _completion_retry(library)
                if gaps:
                    value['stage'] = 'series'
                elif episodes:
                    value['stage'] = 'archive'
        value.update(status='running', code=None, wait_until=None, finished_scope_changed=0, stretch_started_at=now, idle_waits=0,
                     list_only=int(list_only), history_retry=None, retry_owed=int(list_only and owed), steps_since_start=0,
                     network_waits=0, source_probes=0, failed_retries=0)
        if value['go_after'] and _now() < _instant(value['go_after']):
            # The site's own wait still runs; Go cannot cut it short, only start when it ends. It is kept, so a
            # Pause or a start of the app before it ends does not lose it either.
            value.update(status='waiting', code='source', wait_until=value['go_after'])
        else:
            value['go_after'] = None
        _save(db, value, 'Go')
    _transaction(session, library, go, create=True)



def change_speed(session, library, save, wait, can_resume, *, selection=False, require_paused=False):
    """Replace a paced step only after its real terminal receipt, retaining progress and retry state.

    The controller lock prevents another task being reserved during the change. The
    durable stop is committed before cancellation; interruption or failure leaves it paused.
    """
    root = _root(session, library, require_queue=False)
    with _controller_lock(root):
        def stop(db, value, root):
            if value is None:
                return None
            # A stale settings dialog must never cancel a newly started step or its automatic retry.
            if require_paused and value['status'] in ('running', 'waiting'):
                raise DownloadSelectionChangeError('running')
            task = _outstanding(db)
            if not selection and task is not None and task['kind'] not in ('download', 'probe', 'series'):
                return None  # List discovery and local verification do not use the chosen pace.
            previous = dict(value)
            if task is not None and task['published_at'] is None and not _sent(db, root, session, task):
                task = None  # Never sent; the next reservation reads the new pace.
            if value['status'] in ('running', 'waiting'):
                # Even if this change fails, an explicit Continue must respect an existing wait.
                deadlines = [v for v in (value['go_after'], value['wait_until']) if v]
                value.update(status='stopped', code=None, wait_until=None,
                             go_after=max(deadlines, key=_instant) if deadlines else None)
                _save(db, value, 'changing download choices' if selection else 'changing speed')
            return previous, task
        paused = _transaction(session, library, stop, require_queue=False)
        if paused is None:
            if not can_resume():
                raise ArchiveError('The app is closing. The setting was not changed.')
            save()
            return
        previous, task = paused
        response = wait(task['task_id']) if task is not None else None
        if not can_resume():
            raise ArchiveError('The app is closing. The download remains paused.')
        save()  # Failure leaves the committed stop and the previous speed in place.

        def finish(db, value, root):
            current = _outstanding(db)
            if ((task is None and current is not None)
                    or (task is not None and (current is None or current['task_id'] != task['task_id']))):
                raise ArchiveError('The download changed while stopping. It was not restarted.')
            resume = previous['status'] in ('running', 'waiting') and can_resume()
            if resume:
                value.update(status='running', code=None, wait_until=None, go_after=previous['go_after'])
            if task is not None:
                _settle(db, value, current, response, session)
                result = response.get('result')
                if _cancelled(response, current):
                    if not progressed(result):
                        value['failed_retries'] = previous['failed_retries']
                    if resume:
                        value.update(status='running', code=None, wait_until=None)
            if resume and value['status'] in ('running', 'waiting') and previous['status'] == 'waiting':
                deadlines = [v for v in (previous['wait_until'], value['wait_until']) if v]
                until = max(deadlines, key=_instant) if deadlines else None
                if until and _now() < _instant(until):
                    value.update(status='waiting', code=value['code'] or previous['code'], wait_until=until)
            deadlines = [v for v in (previous['go_after'], value['go_after'],
                                     previous['wait_until'] if previous['status'] == 'waiting' else None) if v]
            value['go_after'] = max(deadlines, key=_instant) if deadlines else None
            if not can_resume() and value['status'] in ('running', 'waiting'):
                deadlines = [v for v in (value['go_after'], value['wait_until']) if v]
                value.update(status='stopped', code=None, wait_until=None,
                             go_after=max(deadlines, key=_instant) if deadlines else None)
            if selection:
                if value['status'] == 'finished':
                    value['finished_scope_changed'] = 1
                value['audit'] = None  # Completion must reflect the newly selected scope.
                audit_cancelled = task is not None and task['kind'] == 'audit' and _cancelled(response, current)
                if (value['status'] == 'finished' or value['code'] == 'archive_incomplete' or audit_cancelled):
                    value.update(status='running' if resume and can_resume() else 'stopped', stage='archive',
                                 code=None, wait_until=None)
                if previous['code'] == 'archive_incomplete':
                    # Saving choices must not erase the recovery that Continue
                    # would have prepared for the held completion check.
                    gaps, _ = _completion_retry(library)
                    if gaps:
                        value['stage'] = 'series'
            _save(db, value, 'download choices changed' if selection else 'speed changed')
        _transaction(session, library, finish, require_queue=False)


def _sent(db, root, session, task):
    """Whether a step not yet recorded as sent went out all the same; one that did not is forgotten.

    Its request may have been written just before the record of sending it was cut short. Such a step is
    recorded as sent, so it is stopped or ended like any other, never left for a downloader to run unasked."""
    from .monitoring import _read
    from .task_cancellation import admission_lock
    with admission_lock(session):
        worker = _read(root / 'status.json')
        files = [root / kind / (task['task_id'] + '.json') for kind in ('requests', 'responses')]
        if (any(path.exists() or path.is_symlink() for path in files)
                or worker.get('state') == 'busy' and worker.get('task_id') == task['task_id']):
            task['published_at'] = task['reserved_at']
            db.execute('UPDATE tasks SET published_at=? WHERE task_id=?', (task['published_at'], task['task_id']))
            return True
        db.execute('DELETE FROM tasks WHERE task_id=?', (task['task_id'],))
        return False


def request_stop(session, library=Path('Library')):
    """Pause: nothing more is asked for until Go. The task already out is cancelled by the caller."""
    def forget_unsent(db, root, task):
        if task is not None and task['published_at'] is None:
            _sent(db, root, session, task)

    def stop(db, value, root):
        if value is None or value['status'] not in ('running', 'waiting'):
            return
        task = _outstanding(db)
        try:
            forget_unsent(db, root, task)
        except LibraryBusy:
            pass  # A downloader is taking a task up just now: paused all the same, and the next look settles the step.
        value.update(status='stopped', code=None, wait_until=None)
        _save(db, value, 'Pause')
    try:
        _transaction(session, library, stop, require_queue=False)
    except (Damaged, sqlite3.DatabaseError):
        pass  # Nothing runs from a damaged record; the task already out is still cancelled by the caller.


def reopen(session, library=Path('Library'), *, idle=True):
    """A start of the app: a download that was going waits for Go. True when one was going.

    With no downloader running, a task left queued would be run by the next one unasked; it is ended unrun."""
    from .task_cancellation import end_unstarted

    def stopped(db, value, root):
        if value is None:
            return False
        going = value['status'] in ('running', 'waiting')
        if going:
            value.update(status='stopped', code=None, wait_until=None)
            _save(db, value, 'the app started')
        task = _outstanding(db)
        try:
            if idle and task is not None and (task['published_at'] is not None or _sent(db, root, session, task)):
                end_unstarted(session, library, task['task_id'])
        except LibraryBusy:
            pass  # Something holds the queue just now: it waits for Go all the same, and the next look stops the step.
        return going
    try:
        return _transaction(session, library, stopped, require_queue=False)
    except (Damaged, sqlite3.DatabaseError):
        return False


def outstanding(session, library=Path('Library')):
    """The id of the task the download has out (published or about to be), or None."""
    root = _root(session, library, require_queue=False)
    try:
        db = _connect(root)
        if db is None:
            return None
        try:
            task = _outstanding(db)
            return task['task_id'] if task else None
        finally:
            db.close()
    except (Damaged, sqlite3.DatabaseError):
        return None


def forget_empty_list_reads(session, library=Path('Library')):
    """Lists recorded as read but empty and unconfirmed are read again at the next Go (the phone's old reader)."""
    def forget(db, value, root):
        if value is None or value['stage'] != 'lists' or value['status'] not in ('held', 'stopped'):
            return
        task = _outstanding(db)
        if task is not None and task['published_at'] is not None:
            if task_status(session, task['task_id'])['status'] not in ('ok', 'error'):
                raise ArchiveError('The previous download is still stopping; try Go again shortly.')
        db.execute('UPDATE lists SET read_at=NULL, complete=NULL, observed_series_count=NULL '
                   'WHERE complete=0 AND observed_series_count=0')
    _transaction(session, library, forget, require_queue=False)


def status(session, library=Path('Library')):
    """The download as the apps see it (account_ui adds the speed and the clocks). Never raises for its record."""
    root = _root(session, library, require_queue=False)
    try:
        _move_old(session, library, root)
        db = _connect(root)
    except LibraryBusy:
        db = None  # Another process is moving or reading the old record; the next look shows it.
    except ArchiveError:
        return {'configured': True, 'status': 'held', 'phase': 'lists', 'code': 'controller_failed'}
    if db is None:
        return {'configured': False}
    try:
        db.execute('BEGIN')  # The completed total and outstanding task must describe the same instant.
        value = _state(db)
        if value is None:
            return {'configured': False}
        rows = {row['category']: row for row in db.execute('SELECT * FROM lists')}
        task = _outstanding(db)
        completed_bytes = db.execute(
            'SELECT COALESCE(SUM(bytes), 0) FROM tasks WHERE finished_at IS NOT NULL '
            'AND published_at >= ? AND bytes >= 0', (value['round_started_at'],)).fetchone()[0]
    except (Damaged, sqlite3.DatabaseError):
        return {'configured': True, 'status': 'held', 'phase': 'lists', 'code': 'controller_failed'}
    finally:
        db.close()
    now = _now()
    result = {'configured': True, 'status': 'running' if value['status'] == 'waiting' else value['status']}
    categories = _lists_read(session, library, rows)
    read = [c for c in categories if c in rows and rows[c]['read_at'] is not None]
    stage = value['stage']
    result['phase'] = ('existing_backlog' if stage == 'lists' and not read and value['episodes_waiting']
                       and not value['list_only'] else stage)
    if value['finished_scope_changed'] and value['status'] == 'stopped':
        result['finished_scope_changed'] = True
    if value['history_retry']:
        result['history_retry_active'] = True
        result['phase'] = stage
    if task is not None and task['kind'] in ('download', 'probe') and result['phase'] != 'existing_backlog':
        result['phase'] = 'archive'
    result['lists'] = {'checked': len(read), 'total': len(categories), 'since_start': value['steps_since_start']}
    partial_lists = [category for category in read if rows[category]['complete'] != 1]
    if partial_lists and value['status'] in ('finished', 'stopped'):
        result['lists']['partial'] = partial_lists
    if value['list_only']:
        result['list_only'] = True
        result['episode_list_ready'] = stage == 'archive' and value['status'] == 'stopped'
        result['episode_list_partial'] = bool(partial_lists)
    if stage == 'lists' and len(read) < len(categories):
        result['lists']['current'] = next(c for c in categories if c not in read)
    if value['code'] in ('source', 'source_refused') and value['source_rate_limited']:
        result['source_rate_limited'] = True
    if value['status'] == 'held':
        result['code'] = value['code']
    if value['status'] == 'waiting':
        left = math.ceil((_instant(value['wait_until']) - now).total_seconds())
        reason = 'connection' if value['code'] in ('connection', 'network_policy') else value['code']
        if left > 0:  # A wait that is over is acted on at the next tick.
            result['retry'] = {'reason': reason, 'seconds': left}
    if value['go_after'] and value['status'] in ('held', 'stopped'):
        left = math.ceil((_instant(value['go_after']) - now).total_seconds())
        if left > 0:
            result['go_after_seconds'] = left
    result['started_at'] = _instant(value['stretch_started_at']).timestamp()
    result['_transfer'] = {'scope': result['started_at'], 'completed_bytes': completed_bytes}
    if task is not None and task['kind'] in ('download', 'probe') and task['published_at']:
        result['_transfer']['task'] = {'id': task['task_id'],
                                       'published_at': _instant(task['published_at']).timestamp()}
    if value['audit'] is not None:
        result['audit'] = value['audit']
    if (Path(library) / '.archive-state/inventory.sqlite3').is_file():
        from .purchase_history import summary
        try:
            with Inventory(library, read_only=True) as inventory:
                if result.get('retry', {}).get('reason') == 'images' and inventory.only_one_page_waiting():
                    result['retry']['pages_left'] = 1
                if 'public_catalog' in partial_lists:
                    from .tapas_catalog import coverage
                    issues = coverage(inventory.db, value['round_started_at'])
                    if issues:
                        result['catalog_issues'] = issues
                        if all(issue['reason'] == 'directory_cap' for issue in issues):
                            partial_lists.remove('public_catalog')
                            if not partial_lists:
                                result['lists'].pop('partial', None)
                            if value['list_only']:
                                result['episode_list_partial'] = bool(partial_lists)
                purchase = summary(inventory)
                if (sites.of_session(Path(session)) == sites.DEFAULT and not value['history_retry'] and task is None
                        and (value['status'] == 'finished' or result.get('episode_list_ready') or result.get('finished_scope_changed'))
                        and purchase.get('status') != 'checked'):
                    result['can_retry_history'] = True
                if result.get('episode_list_ready') and inventory.scan_gaps(all_series=True):
                    result['episode_list_partial'] = True
        except (ArchiveError, sqlite3.DatabaseError):
            purchase = {'status': 'partial', 'code': 'history_checkpoint_unreadable'}
        if purchase:
            result['purchase_history'] = purchase
            if result.get('episode_list_ready') and purchase.get('status') != 'checked':
                result['episode_list_partial'] = True
    result['outstanding'] = task['task_id'] if task else None
    return result


def history(session, library=Path('Library'), limit=300):
    """(state, steps) for a log saved for support: the download as it stands and its last steps, oldest first.

    None when there is no download yet. Raises Damaged when its record cannot be read."""
    root = _root(session, library, require_queue=False)
    db = _connect(root)
    if db is None:
        return None
    try:
        value = _state(db)
        if value is not None:
            value['account_lists'] = [dict(row) for row in db.execute(
                'SELECT category, read_at, complete, observed_series_count FROM lists')]
        steps = [dict(row) for row in db.execute(
            'SELECT * FROM (SELECT task_id, kind, reserved_at, published_at, finished_at, outcome, pages, bytes, episodes, '
            'series_checked, progressed FROM tasks ORDER BY reserved_at DESC LIMIT ?) ORDER BY reserved_at', (limit,))]
    except sqlite3.DatabaseError:
        raise Damaged() from None
    finally:
        db.close()
    return None if value is None else (value, steps)


def source_recovery(session, library=Path('Library')):
    """The reader retry the download is waiting on, for the monitor; None when there is none."""
    root = _root(session, library, require_queue=False)
    try:
        db = _connect(root)
    except Damaged:
        return None
    if db is None:
        return None
    try:
        value = _state(db)
    except Damaged:
        return None
    finally:
        db.close()
    if (not value or value['source_episode'] is None or value['code'] != 'source' or value['status'] != 'waiting'
            or value['list_only']):
        return None  # A list round keeps the refused episode for the Go after it, and tries nothing itself.
    return {'episode_id': value['source_episode'], 'retry_at': value['wait_until'], 'attempts': value['source_probes'],
            'limit': SOURCE_PROBES, 'learned_delay_seconds': value['source_delay'], 'automatic': True}
