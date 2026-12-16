"""Private SQLite inventory and durable queue; portable exports stay CBZ/EPUB/JSON."""
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from . import sites
from .archive import directory, verify_episode, episode_archives, sidecar_path
from .discovery import observed_id
from .errors import AuthenticationError, MetadataError
from .estimate import pace
from .locking import LibraryLock
from .models import ArchiveError
from .osdep import anchored
ASSET_RETRY_COOLDOWN_SECONDS = 300
# The wait after each try of an episode whose image could not be read; the last is used for every try after it.
ASSET_RETRY_DELAYS = (30, 120, ASSET_RETRY_COOLDOWN_SECONDS)
# An episode gets this many such tries (waits of 30, 120, 300 and 300 seconds between them), then is held as
# failed: an image the server never serves again must not keep a download waiting and trying for ever.
MAX_ASSET_READ_TRIES = 5
# Raise when an update changes how a series check sorts its episodes: a round of
# checks begun under older rules starts over, so series it already checked are
# checked again and their earlier refusals are corrected (0.2.3's access_denied).
SCAN_RULES = '2'
# An episode a job failed on this many times is held as failed, so the queue goes on past it.
MAX_FAILED_ATTEMPTS = 3
UNSUPPORTED_REASONS=frozenset({'scheduled','novel','temporary_access','order_unverified',
                              'reader_manifest_incomplete','novel_manifest_incomplete','content_unsupported','ordering_unverified'})


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def observation_time(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None:
            raise ValueError
        return result
    except (ValueError, TypeError, AttributeError):
        raise MetadataError("Access observations require a timestamp with a timezone.") from None


def observation_epoch(value):
    """Nullable chronological key for validated dates in the private index."""
    try:return observation_time(value).timestamp()
    except (MetadataError,OverflowError,OSError):return None


def valid_order(value):
    return type(value) is int and value > 0


def failing(row):
    """An episode a job failed on is tried after the rest of the queue."""
    return row.get('status') == 'failed' and row.get('error_code') == 'job_failed'


def file_signature(path):
    a, b = path.stat(), sidecar_path(path).stat()
    return json.dumps([a.st_size, a.st_mtime_ns, b.st_size, b.st_mtime_ns])


# Reuse each archive identity while both the public and private records are unchanged.
IDENTITY_KEYS = ('source', 'source_episode_id', 'source_series_id', 'series_id', 'format')
IDENTITIES_KEPT = 200_000
_identities = {}


def _stamp(path):
    value = os.lstat(path)  # A link put in a record's place is another file, and is read, and refused, as one.
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


# A list that twice ended at the same count below the site's own: recorded, and no longer a gap.
COUNT_DIFFERS = 'reported_count_differs'
# A series whose own data could not be read: set aside so the rest are checked, then checked again after them.
SET_ASIDE = 'series_set_aside'

class Inventory:
    def __init__(self, root, read_only=False):
        self.root = Path(root).absolute()
        from .site_layout import require_location
        require_location(self.root)
        self.lock = None
        self.db = None
        self._series_batch = False
        state = self.root / ".archive-state"
        path = state / "inventory.sqlite3"
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ArchiveError("Refusing a symlink in inventory output.")
        if read_only:
            if not path.is_file():
                raise ArchiveError("Inventory is not initialized; run archive-discovered or sync first.")
            self.db = sqlite3.connect(f"file:{quote(str(path), safe='/')}?mode=ro", uri=True, timeout=2)
        else:
            self.lock = LibraryLock(self.root)
            self.lock.__enter__()
            try:
                directory(state).chmod(0o700)
                self.db = sqlite3.connect(path, timeout=2)
                path.chmod(0o600)
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.executescript("""
                    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS series_links (url TEXT PRIMARY KEY,series_id TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS series_scans (series_id TEXT PRIMARY KEY,observed_at TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS series_scan_gaps (series_id TEXT PRIMARY KEY,
                        observed_at TEXT NOT NULL,code TEXT NOT NULL,observed_count INTEGER,reported_count INTEGER);
                    CREATE TABLE IF NOT EXISTS series (
                        id TEXT PRIMARY KEY, title TEXT NOT NULL, provenance TEXT NOT NULL,
                        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS episodes (
                        id TEXT PRIMARY KEY, series_id TEXT NOT NULL, title TEXT NOT NULL,
                        episode_order INTEGER, access_state TEXT NOT NULL, observed_at TEXT NOT NULL,
                        status TEXT NOT NULL, error_code TEXT, archive_path TEXT, file_signature TEXT,
                        attempts INTEGER NOT NULL DEFAULT 0);
                    CREATE INDEX IF NOT EXISTS episodes_by_series ON episodes(series_id);
                    CREATE TABLE IF NOT EXISTS observations (
                        episode_id TEXT NOT NULL, observed_at TEXT NOT NULL, access_state TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
                        status TEXT NOT NULL, summary TEXT);
                    CREATE TABLE IF NOT EXISTS asset_deferrals (
                        episode_id TEXT PRIMARY KEY, retry_after TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS reader_denials (
                        episode_id TEXT PRIMARY KEY, access_hint TEXT NOT NULL, cycle TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS episode_expirations (
                        episode_id TEXT PRIMARY KEY, expires_at TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS download_paid_series (series_id TEXT PRIMARY KEY);
                    CREATE TABLE IF NOT EXISTS novel_failures (
                        episode_id TEXT PRIMARY KEY, reason TEXT, tag TEXT, recorded_at TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS novel_failure_context (
                        episode_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, context TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS download_failures (
                        episode_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, exception_class TEXT NOT NULL,
                        module TEXT, line INTEGER, os_error INTEGER);
                """)
                if not self.db.execute("SELECT 1 FROM settings WHERE key='download_paid_series_seeded'").fetchone():
                    from .download_selection import remember_paid_series
                    remember_paid_series(self.db)
                    self.db.execute("INSERT INTO settings VALUES ('download_paid_series_seeded','1')")
                columns = {row[1] for row in self.db.execute('PRAGMA table_info(asset_deferrals)')}
                for column, definition in (('failures', 'INTEGER NOT NULL DEFAULT 1'),
                                           ('failed_page', 'INTEGER'), ('last_page_left', 'INTEGER NOT NULL DEFAULT 0')):
                    if column not in columns:
                        self.db.execute(f'ALTER TABLE asset_deferrals ADD COLUMN {column} {definition}')
                # Upgrade existing typed deferrals without restarting their wait.
                for key, seen in self.db.execute("SELECT id,observed_at FROM episodes WHERE error_code='asset_read_unavailable'").fetchall():
                    after = observation_time(seen) + timedelta(seconds=ASSET_RETRY_COOLDOWN_SECONDS)
                    self.db.execute('INSERT OR IGNORE INTO asset_deferrals (episode_id,retry_after) VALUES (?,?)', (key, after.isoformat()))
                self.db.execute("UPDATE episodes SET status='queued', error_code='interrupted' WHERE status='downloading'")
                self.db.execute("UPDATE runs SET status='interrupted', finished_at=? WHERE finished_at IS NULL", (timestamp(),))
                # Earlier Tapas readers missed HTML chapters without a numbered EPUB container.
                # Selection and fresh reader access still govern which candidates can be saved.
                if self.db.execute("INSERT OR IGNORE INTO settings VALUES ('tapas_html_chapter_recheck','1')").rowcount:
                    self.db.execute("UPDATE episodes SET status='queued',error_code=NULL,attempts=0 "
                                    "WHERE status='unsupported' AND error_code='novel_manifest_incomplete' "
                                    "AND access_state IN ('tapas_free','tapas_unlocked','tapas_limited','tapas_readable') "
                                    "AND id IN (SELECT episode_id FROM novel_failures WHERE reason='missing_chapter_body')")
                # Earlier diagnostics identified the anchor tag, without recording its attributes.
                if self.db.execute("INSERT OR IGNORE INTO settings VALUES ('tapas_bare_anchor_recheck','1')").rowcount:
                    self.db.execute("UPDATE episodes SET status='queued',error_code=NULL,attempts=0 "
                                    "WHERE status='unsupported' AND error_code='novel_manifest_incomplete' "
                                    "AND access_state IN ('tapas_free','tapas_unlocked','tapas_limited','tapas_readable') "
                                    "AND id IN (SELECT episode_id FROM novel_failures WHERE reason='unsupported_tag' AND tag='a')")
                # Older hidden-content holds lack the detail that identifies the hidden element.
                if self.db.execute("INSERT OR IGNORE INTO settings VALUES ('tapas_hidden_context_recheck','1')").rowcount:
                    self.db.execute("""UPDATE episodes SET status='queued', error_code=NULL, attempts=0
                        WHERE status='unsupported' AND error_code='novel_manifest_incomplete'
                        AND access_state IN ('tapas_free','tapas_unlocked','tapas_limited','tapas_readable')
                        AND id IN (SELECT f.episode_id FROM novel_failures f
                            LEFT JOIN novel_failure_context c ON c.episode_id=f.episode_id AND c.recorded_at=f.recorded_at
                            WHERE f.reason='hidden_content' AND c.episode_id IS NULL)""")
                # Older footer heuristics rejected complete image streams. Old
                # untyped failures cannot identify the affected images: give
                # exhausted accessible failures one new bounded cycle, once.
                if not self.db.execute("SELECT 1 FROM settings WHERE key='image_structure_recheck'").fetchone():
                    self.db.execute("UPDATE episodes SET status='queued',error_code=NULL,attempts=0 "
                                    "WHERE status='failed' AND error_code='job_failed' "
                                    "AND access_state IN " + sites.sql_list(sites.DOWNLOAD_ACCESS) + " AND attempts>=?", (MAX_FAILED_ATTEMPTS,))
                    self.db.execute("INSERT INTO settings VALUES ('image_structure_recheck','1')")
                # Earlier versions counted every start. Starts that did not end in a failure of the episode's
                # own are forgotten once, so one later failure does not set the episode aside.
                if not self.db.execute("SELECT 1 FROM settings WHERE key='attempts_count_failures'").fetchone():
                    # Never-tried Tappytoon seeds are still told from tried ones by this count until that
                    # one-time correction has run.
                    seeds = ('' if self.db.execute(
                        "SELECT 1 FROM settings WHERE key='tappytoon_entitlement_discovery_enabled'").fetchone()
                        else " AND access_state!='tappytoon_readable'")
                    self.db.execute("UPDATE episodes SET attempts=0 WHERE attempts>0 "
                                    "AND NOT (status='failed' AND error_code='job_failed')" + seeds)
                    self.db.execute("INSERT INTO settings VALUES ('attempts_count_failures','1')")
                self.db.commit()
            except BaseException:
                self.close()
                raise
        self.db.row_factory = sqlite3.Row
        self.db.create_function('observation_epoch',1,observation_epoch,deterministic=True)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.lock is not None:
            self.lock.__exit__(None, None, None)
            self.lock = None

    def bind_account(self, identity):
        if not isinstance(identity, str) or not identity:
            raise AuthenticationError("No verified account identity; log in before starting a job.")
        salt = self.db.execute("SELECT value FROM settings WHERE key='account_salt'").fetchone()
        if salt is None:
            salt_value = secrets.token_hex(32)
            self.db.execute("INSERT INTO settings VALUES ('account_salt', ?)", (salt_value,))
        else:
            salt_value = salt[0]
        binding = hmac.new(bytes.fromhex(salt_value), identity.encode(), hashlib.sha256).hexdigest()
        old = self.db.execute("SELECT value FROM settings WHERE key='account_binding'").fetchone()
        if old is not None and not hmac.compare_digest(old[0], binding):
            raise AuthenticationError("This library belongs to another account; use its session or a separate output library.")
        self.db.execute("INSERT OR IGNORE INTO settings VALUES ('account_binding', ?)", (binding,))
        self.db.commit()

    def account_binding_state(self,identity):
        """Check the binding without creating one or changing private state."""
        if not isinstance(identity,str) or not identity:
            raise AuthenticationError('No verified account identity; log in before checking the session.')
        settings=dict(self.db.execute("SELECT key,value FROM settings WHERE key IN ('account_salt','account_binding')"))
        if not settings:
            return 'unbound'
        try:
            salt=bytes.fromhex(settings['account_salt'])
            previous=settings['account_binding']
            if len(salt)!=32 or not re.fullmatch(r'[a-f0-9]{64}',previous):
                raise ValueError
        except (KeyError,ValueError,TypeError):
            raise MetadataError('Account binding is incomplete or invalid; existing state is retained.') from None
        binding=hmac.new(salt,identity.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(previous,binding):
            raise AuthenticationError('This library belongs to another account; use its session or a separate output library.')
        return 'matches'

    @contextmanager
    def series_batch(self):
        """Keep one bounded group private until its closing account check passes."""
        if self.db.in_transaction:
            raise ArchiveError('Cannot start a series batch during another inventory update.')
        with self.db:
            self.db.execute('BEGIN')
            self._series_batch = True
            try:
                yield
            finally:
                self._series_batch = False

    @contextmanager
    def series_write(self):
        # A malformed series must still roll back independently inside a batch.
        if not self._series_batch:
            with self.db:
                yield
            return
        self.db.execute('SAVEPOINT series_write')
        try:
            yield
        except BaseException:
            self.db.execute('ROLLBACK TO series_write')
            raise
        finally:
            self.db.execute('RELEASE series_write')

    def _commit_series(self):
        if not self._series_batch:
            self.db.commit()

    def observe(self, series_id, title, episodes, provenance, observed_at=None):
        if not observed_id(series_id) or not isinstance(title, str):
            raise MetadataError("Inventory needs an observed numeric series ID and title.")
        seen = observed_at or timestamp()
        seen_time = observation_time(seen)
        old = self.db.execute("SELECT provenance,last_seen,title FROM series WHERE id=?", (series_id,)).fetchone()
        origins = sorted(set(json.loads(old[0]) if old else []) | {provenance})
        last_seen = seen
        if old and observation_time(old['last_seen']) > seen_time:
            last_seen, title = old['last_seen'], old['title']
        with self.series_write():
            self.db.execute("""INSERT INTO series VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title, provenance=excluded.provenance, last_seen=excluded.last_seen""",
                (series_id, title, json.dumps(origins), seen, last_seen))
            seen_ids = set()
            from .download_selection import remember_paid_series
            remember_paid_series(self.db, series_id)
            for item in episodes:
                key = item.get("id")
                access = item.get("access_state")
                order = item.get("order")
                if (not observed_id(key) or key in seen_ids or not isinstance(item.get("title"), str)
                        or access not in sites.ACCESS | {"unavailable_or_unverified"}
                        or (order is not None and not valid_order(order))):
                    raise MetadataError("Inventory received invalid episode metadata.")
                seen_ids.add(key)
                old_episode = self.db.execute("SELECT * FROM episodes WHERE id=?", (key,)).fetchone()
                if old_episode is not None and old_episode["series_id"] != series_id:
                    raise MetadataError("Episode identity changed series during inventory refresh.")
                if old_episode is not None and observation_time(old_episode['observed_at']) > seen_time:
                    continue  # A dated seed must not overwrite a fresher access check.
                # Negative bulk hints cannot erase an already queued positive
                # candidate. Its reader can still establish a genuine refusal.
                if (provenance != 'episode_check' and (access not in sites.ACCESS or access in sites.READABLE)
                        and old_episode is not None and old_episode['status'] in {'queued','failed','downloading','archived'}
                        and old_episode['access_state'] in sites.ACCESS):
                    access = old_episode['access_state']
                    # An inconclusive bulk hint must not erase a known type or
                    # turn a rental into a permanent purchase by dropping expiry.
                    item = dict(item)
                    item.pop('access_expires_at', None)
                status = "queued" if access in sites.ACCESS else "unavailable"
                error = None
                reason=item.get('authorization_reason')
                if access=='unavailable_or_unverified' and isinstance(reason,str):
                    if reason == 'novel':
                        status,error='unsupported',reason
                    elif reason=='access_denied':
                        error='access_denied'
                if status == "queued" and order is None:
                    status, error = "unsupported", "ordering_unverified"
                if old_episode is not None and old_episode["status"] == "archived":
                    status = "archived"
                elif (old_episode is not None and status == 'queued'
                        and old_episode['access_state'] == access
                        and old_episode['error_code'] == 'asset_read_unavailable'):
                    # An unchanged discovery refresh must not move a failing
                    # original ahead of the remaining healthy candidates.
                    error = 'asset_read_unavailable'
                elif (old_episode is not None and status == 'queued'
                        and old_episode['access_state'] == access and failing(dict(old_episode))):
                    status, error = 'failed', 'job_failed'  # Nor reset its failed tries.
                denial = self.db.execute('SELECT access_hint,cycle FROM reader_denials WHERE episode_id=?', (key,)).fetchone()
                if (status in {'queued','failed'} and denial is not None
                        and denial['cycle'] == self.reader_cycle() and denial['access_hint'] == access):
                    status, error = 'unavailable', 'access_denied'
                self.db.execute("""INSERT INTO episodes
                    (id,series_id,title,episode_order,access_state,observed_at,status,error_code)
                    VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title, episode_order=excluded.episode_order,
                    access_state=excluded.access_state, observed_at=excluded.observed_at,
                    status=excluded.status, error_code=excluded.error_code""",
                    (key, series_id, item["title"], order, access, seen, status, error))
                if 'access_expires_at' in item:
                    from .expiry import observed_expiration
                    expires=observed_expiration(item['access_expires_at'])
                    if expires is not None and access in sites.ACCESS:
                        self.db.execute('INSERT INTO episode_expirations VALUES (?,?) ON CONFLICT(episode_id) DO UPDATE SET expires_at=excluded.expires_at',(key,expires))
                    else:
                        self.db.execute('DELETE FROM episode_expirations WHERE episode_id=?',(key,))
                if old_episode is None or old_episode["access_state"] != access:
                    self.db.execute("INSERT INTO observations VALUES (?,?,?)", (key, seen, access))
                if status in {'archived','unavailable','unsupported'} or (old_episode is not None and old_episode['access_state'] != access):
                    self.db.execute('DELETE FROM asset_deferrals WHERE episode_id=?', (key,))
            remember_paid_series(self.db, series_id)

    def reader_cycle(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone()
        return row[0] if row else 'initial'

    def record_reader_denial(self, key):
        """An actual reader refusal suppresses unchanged candidates this scan round."""
        row = self.db.execute('SELECT access_state FROM episodes WHERE id=?', (key,)).fetchone()
        if row is None:
            raise MetadataError('Reader refusal does not match an inventoried episode.')
        with self.db:
            self.db.execute('INSERT INTO reader_denials VALUES (?,?,?) ON CONFLICT(episode_id) DO UPDATE SET '
                            'access_hint=excluded.access_hint,cycle=excluded.cycle', (key,row[0],self.reader_cycle()))
        logging.getLogger('comic_archive.download').info('reader access: denied retry=next_scan_round_or_changed_hint')

    def record_access(self, key, access, *, expires_at=None, reader_confirmed=False):
        row = self.db.execute('SELECT * FROM episodes WHERE id=?',(key,)).fetchone()
        if row is None:
            raise MetadataError('Access check does not match an inventoried episode.')
        if reader_confirmed and access in sites.ACCESS:
            self.db.execute('DELETE FROM reader_denials WHERE episode_id=?', (key,))
        series = self.db.execute('SELECT title FROM series WHERE id=?',(row['series_id'],)).fetchone()
        self.observe(row['series_id'],series['title'],[{'id':key,'title':row['title'],
                     'order':row['episode_order'],'access_state':access,'access_expires_at':expires_at}], 'episode_check')

    def queue_priority(self):
        row=self.db.execute("SELECT value FROM settings WHERE key='queue_priority'").fetchone()
        from .expiry import queue_priority
        return queue_priority(row[0] if row else 'expiring_first')

    def enable_series_header_fallback(self):
        """Reconsider old header-only gaps once; successful scan/reader still required."""
        if self.db.execute("SELECT 1 FROM settings WHERE key='series_header_fallback_enabled'").fetchone():
            return
        with self.db:
            self.db.execute("DELETE FROM series_scans WHERE series_id IN "
                            "(SELECT series_id FROM series_scan_gaps WHERE code IN ('metadata_http_404','metadata_http_410'))")
            recovered = self.db.execute("DELETE FROM series_scan_gaps WHERE code IN ('metadata_http_404','metadata_http_410')").rowcount
            self.db.execute("INSERT INTO settings VALUES ('series_header_fallback_enabled','1')")
        if recovered:
            logging.getLogger('comic_archive.download').info(
                'inventory recovery: reason=series_header_unavailable series=%s once=true', recovered)

    def enable_novels(self):
        """Recheck old content holds without asserting that a chapter is readable."""
        with self.db:
            self.db.execute("UPDATE episodes SET status='queued',error_code='novel_access_unverified' "
                            "WHERE status='unsupported' AND error_code='novel'")
            self.db.execute("DELETE FROM series_scans WHERE series_id IN "
                            "(SELECT series_id FROM series_scan_gaps WHERE code='unsupported_novel_series')")
            self.db.execute("DELETE FROM series_scan_gaps WHERE code='unsupported_novel_series'")

    def enable_temporary_access(self):
        """One-time recheck of old holds; fresh authorization still decides access."""
        if self.db.execute("SELECT 1 FROM settings WHERE key='temporary_access_recheck_enabled'").fetchone(): return
        with self.db:
            self.db.execute("UPDATE episodes SET status='queued',error_code='temporary_access_recheck' WHERE status='unsupported' AND error_code='temporary_access'")
            self.db.execute("INSERT INTO settings VALUES ('temporary_access_recheck_enabled','1')")

    def known_series_link(self,url):
        row=self.db.execute('SELECT s.id,s.title FROM series_links l JOIN series s ON s.id=l.series_id WHERE l.url=?',(url,)).fetchone()
        return {'source_series_id':row['id'],'title':row['title']} if row else None

    def remember_series_link(self,url,key):
        if not observed_id(key):
            raise MetadataError('A series link needs a verified numeric identity.')
        old=self.db.execute('SELECT series_id FROM series_links WHERE url=?',(url,)).fetchone()
        if old and old[0]!=key:
            raise MetadataError('A known public series link changed identity; inspection is required.')
        self.db.execute('INSERT OR IGNORE INTO series_links VALUES (?,?)',(url,key))
        self.db.commit()

    def ingest_report(self, path):
        path = Path(path)
        if path.is_symlink() or path.stat().st_size > 16 * 1024 * 1024:
            raise MetadataError("Discovery report is unsupported or too large.")
        try:
            value = json.loads(path.read_text())
            if value.get("source") not in sites.KEYS or value.get("schema_version") != 1:
                raise ValueError
            for series in value["series"]:
                self.observe(series["source_series_id"], series["title"], series["accessible_episodes"],
                             "discovery_report", series["checked_at"])
        except (ValueError, KeyError, TypeError, AttributeError):
            raise MetadataError("Discovery report has an unsupported schema.") from None

    def mark(self, key, status, error=None, path=None, attempted=False, *, novel_failure=None, asset_failure=None,
             download_failure=None):
        """Record an episode's state. True when an image failure was its last try and it was set aside instead."""
        relative = path.relative_to(self.root).as_posix() if path is not None else None
        signature = file_signature(path) if path is not None and path.is_file() and status == "archived" else None
        self.db.execute("""UPDATE episodes SET status=?, error_code=?,
            archive_path=COALESCE(?,archive_path), file_signature=COALESCE(?,file_signature),
            attempts=attempts+? WHERE id=?""", (status, error, relative, signature, int(attempted), key))
        set_aside = False
        if status == 'queued' and error == 'asset_read_unavailable':
            previous = self.db.execute('SELECT failures FROM asset_deferrals WHERE episode_id=?', (key,)).fetchone()
            failures = previous[0] + 1 if previous else 1
            set_aside = failures >= MAX_ASSET_READ_TRIES
            if set_aside:
                # Held as an episode a job failed on for the last time: the queue goes on past it, the check
                # counts it as missing, and the Go that clears that starts its tries again from none.
                self.db.execute("UPDATE episodes SET status='failed',error_code='job_failed',attempts=MAX(attempts,?) "
                                'WHERE id=?', (MAX_FAILED_ATTEMPTS, key))
                self.db.execute('DELETE FROM asset_deferrals WHERE episode_id=?', (key,))
            else:
                delay = ASSET_RETRY_DELAYS[min(failures, len(ASSET_RETRY_DELAYS)) - 1]
                after = observation_time(timestamp()) + timedelta(seconds=delay)
                self.db.execute('INSERT OR REPLACE INTO asset_deferrals '
                                '(episode_id,retry_after,failures,failed_page,last_page_left) VALUES (?,?,?,?,?)',
                                (key, after.isoformat(), failures, getattr(asset_failure, 'page_order', None),
                                 int(getattr(asset_failure, 'last_page_left', False))))
        elif status not in {'queued','failed','downloading'}:
            self.db.execute('DELETE FROM asset_deferrals WHERE episode_id=?', (key,))
        failure = asset_failure if set_aside else download_failure
        if failure is not None:
            from .support_log import failure_location
            self.db.execute(
                'INSERT OR REPLACE INTO download_failures VALUES (?, ?, ?, ?, ?, ?)',
                (key, timestamp(), *failure_location(failure)))
        elif status == 'archived' or status == 'failed' and error == 'job_failed':
            self.db.execute('DELETE FROM download_failures WHERE episode_id=?', (key,))
        if novel_failure is not None and status == 'unsupported' and error == 'novel_manifest_incomplete':
            recorded = timestamp()
            self.db.execute('INSERT INTO novel_failures VALUES (?, ?, ?, ?) '
                            'ON CONFLICT(episode_id) DO UPDATE SET reason=excluded.reason, tag=excluded.tag, '
                            'recorded_at=excluded.recorded_at',
                            (key, novel_failure.get('reason'), novel_failure.get('tag'), recorded))
            self.db.execute('DELETE FROM novel_failure_context WHERE episode_id=?', (key,))
            if novel_failure.get('context'):
                self.db.execute('INSERT INTO novel_failure_context VALUES (?,?,?)', (key, recorded, novel_failure['context']))
        elif status == 'archived':
            self.db.execute('DELETE FROM novel_failures WHERE episode_id=?', (key,))
            self.db.execute('DELETE FROM novel_failure_context WHERE episode_id=?', (key,))
        self.db.commit()
        return set_aside

    def portable_archive_path(self,relative):
        if not isinstance(relative,str) or '\0' in relative:
            return None
        path=Path(relative)
        if (anchored(path) or len(path.parts)!=2 or not (path.suffix in {'.cbz', '.epub'} or path.name.endswith('.tar.zst'))
                or any(part in {'.','..'} or part.startswith('.') for part in path.parts)):
            return None
        result=self.root/path
        if any(p.is_symlink() for p in (result,*result.parents)):
            return None
        return result

    def archive_metadata(self,path):
        from .publication import import_metadata
        return import_metadata(sidecar_path(path))

    def archive_identity(self, path):
        """The parts of archive_metadata that say whose a saved episode is and what kind of file it is: read again
        only when the record, or the private file it was checked against, is not the file it was."""
        from .publication import import_record
        sidecar = sidecar_path(path)
        key, stamp = str(sidecar), _stamp(sidecar)
        kept = _identities.get(key)
        if kept is not None and kept[0] == stamp and (kept[1] is None or _stamp(kept[1]) == kept[2]):
            return kept[3]
        _identities.pop(key, None)
        metadata, private = import_record(sidecar)
        identity = {name: metadata[name] for name in IDENTITY_KEYS if name in metadata}
        if len(_identities) >= IDENTITIES_KEPT:
            _identities.clear()
        _identities[key] = (stamp, private, None if private is None else _stamp(private), identity)
        return identity

    @staticmethod
    def archive_matches_row(metadata,row):
        return (metadata.get('source') in sites.KEYS and metadata.get('source_episode_id')==row['id']
                and str(metadata.get('source_series_id',metadata.get('series_id')))==row['series_id'])

    def reconcile(self, full=False, *, progress=None):
        """Check pinned records and discover renamed or interrupted publications under the writer lock."""
        started = time.monotonic_ns()
        last = last_log = 0
        log = logging.getLogger('comic_archive.download')

        def report(stage, count, total=0):
            nonlocal last, last_log
            now = time.monotonic_ns()
            if not last_log or now - last_log >= 60_000_000_000:
                log.info('saved files: stage=%s processed=%d elapsed_ms=%d',
                         stage, count, (now - started) // 1_000_000)
                last_log = now
            if progress and (count == 0 or now - last >= 1_000_000_000):
                progress(dict(phase='verify', status='running', audit_stage=stage,
                              archives_checked=count, archives_total=total,
                              audit_elapsed_seconds=(now - started) // 1_000_000_000))
                last = now

        checked = 0
        # Check pinned archives first: malformed sidecars must not leave a row
        # marked archived merely because both files still exist.
        pinned = self.db.execute("SELECT * FROM episodes WHERE status='archived'").fetchall()
        for index, row in enumerate(pinned):
            if index % 128 == 0:
                report('records', index, len(pinned))
            path = self.portable_archive_path(row['archive_path'])
            if path is None:
                self.mark(row['id'],'queued','archive_path_invalid')
                continue
            if not path.is_file() or not sidecar_path(path).is_file():
                if self.cloud_archive_matches(path, row):
                    continue
                self.mark(row["id"], "queued", "archive_missing")
                continue
            try:
                metadata=self.archive_identity(path)
            except (ArchiveError,OSError,ValueError,TypeError):
                self.mark(row['id'],'queued','archive_corrupt')
                continue
            if not self.archive_matches_row(metadata,row):
                self.mark(row['id'],'queued','archive_identity_mismatch')
                continue
            if full or row["file_signature"] != file_signature(path):
                checked += 1
                if verify_episode(path):
                    self.mark(row["id"], "queued", "archive_corrupt")
                else:
                    self.mark(row["id"], "archived", path=path)
        count = len(pinned)
        del pinned
        found = 0
        if count:
            report('folders', 0)
        public_series=(folder for folder in self.root.iterdir()
                       if not folder.name.startswith('.') and not folder.is_symlink() and folder.is_dir())
        for path in (archive for folder in public_series for archive in episode_archives(folder)):
            found += 1
            if found % 128 == 0:
                report('folders', found)
            if self.portable_archive_path(path.relative_to(self.root).as_posix()) is None:
                continue
            try:
                meta = self.archive_identity(path)
                key = meta.get("source_episode_id")
                if not observed_id(key):
                    continue
                row = self.db.execute("SELECT * FROM episodes WHERE id=?", (key,)).fetchone()
                if row is None or not self.archive_matches_row(meta,row):
                    continue
                signature = file_signature(path)
                if not full and row["status"] == "archived" and row["file_signature"] == signature:
                    continue
                checked += 1
                if verify_episode(path):
                    self.mark(key, "queued", "archive_corrupt")
                else:
                    self.mark(key, "archived", path=path)
            except (ArchiveError, OSError, ValueError, TypeError, KeyError):
                continue
        for index, row in enumerate(self.db.execute("SELECT * FROM episodes WHERE status='archived'").fetchall()):
            if index % 128 == 0:
                report('locations', index)
            path = self.portable_archive_path(row['archive_path'])
            if path is None or not path.is_file() or not sidecar_path(path).is_file():
                if path is not None and self.cloud_archive_matches(path, row):
                    continue
                self.mark(row["id"], "queued", "archive_missing")
        # Publication can be uploaded/evicted before a crash allows the job
        # to mark its row archived. Match only retained private provenance and
        # a verified, journaled cloud deletion to the exact source identity.
        records = 0
        for folder in self.root.iterdir():
            if not folder.is_dir() or folder.name.startswith('.') or folder.is_symlink():continue
            for sidecar in folder.glob('*.json'):
                if records % 128 == 0:
                    report('receipts', records)
                records += 1
                if sidecar.name == 'series.json':continue
                try:
                    metadata = self.archive_identity(sidecar)
                    from .archive import archive_from_sidecar
                    archive = archive_from_sidecar(sidecar, metadata)
                    if archive.exists():continue
                    key = metadata.get('source_episode_id')
                    row = self.db.execute('SELECT * FROM episodes WHERE id=?',(key,)).fetchone()
                    if row and row['status'] != 'archived' and self.cloud_archive_matches(archive, row):
                        self.mark(key, 'archived', path=archive)
                except (ArchiveError,OSError,ValueError,TypeError,KeyError):
                    continue
        elapsed = (time.monotonic_ns() - started) // 1_000_000
        log.info(
            'saved files: indexed=%d found=%d records=%d content_checks=%d elapsed_ms=%d',
            count, found, records, checked, elapsed)
        return checked

    def cloud_archive_matches(self, path, row):
        from .cloud import offloaded
        try:
            return bool(offloaded(self.root, path) and self.archive_matches_row(self.archive_identity(path), row))
        except (OSError, ValueError, TypeError, ArchiveError):
            return False

    def completed_scan(self):
        self.db.execute("INSERT INTO settings VALUES ('last_completed_scan',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (timestamp(),))
        self.db.commit()

    def begin_scan_cycle(self):
        cycle = self.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone()
        rules = self.db.execute("SELECT value FROM settings WHERE key='scan_cycle_rules'").fetchone()
        if cycle is None or rules is None or rules[0] != SCAN_RULES:
            started = timestamp()
            self.db.execute("INSERT INTO settings VALUES ('scan_cycle_started',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(started,))
            if rules is None or rules[0] != SCAN_RULES:
                self.db.execute("INSERT INTO settings VALUES ('scan_rules_since',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(started,))
            self.db.execute("INSERT INTO settings VALUES ('scan_cycle_rules',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(SCAN_RULES,))
            self.db.commit()
        else:
            started = cycle[0]
            observation_time(started)
        return started

    def scan_candidates(self,limit=None, *, all_series=False):
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ArchiveError('Series scan limit must be a positive integer.')
        retry = None if all_series else self._completion_retry_candidates()
        if retry is not None:
            return retry if limit is None else retry[:limit]
        started = self.begin_scan_cycle()
        since = self.db.execute("SELECT value FROM settings WHERE key='scan_rules_since'").fetchone()
        from . import comic_selection, series_scope
        selection = '1' if all_series else comic_selection.clause(self.db, 's')
        scope = series_scope.sql(self.db, 's.id')
        # Discover episodes in never-checked series before revisiting old
        # catalogue refusals. Keep recovery priority among previously scanned
        # series and retain the current round's completed/held checkpoints.
        query = f'''SELECT s.id,s.title FROM series s
            LEFT JOIN series_scans scans ON scans.series_id=s.id
            WHERE (scans.observed_at IS NULL OR scans.observed_at < ?)
            AND ({selection}) AND ({scope})
            AND NOT EXISTS(SELECT 1 FROM series_scan_gaps g WHERE g.series_id=s.id AND g.observed_at>=?)
            ORDER BY CASE WHEN EXISTS(SELECT 1 FROM series_scan_gaps g WHERE g.series_id=s.id AND g.code=?) THEN 3
                WHEN scans.observed_at IS NULL THEN 0
                WHEN scans.observed_at < ? AND EXISTS(SELECT 1 FROM episodes e
                WHERE e.series_id=s.id AND e.status='unavailable') THEN 1 ELSE 2 END,
                COALESCE(scans.observed_at,''),s.id LIMIT ?'''
        return [dict(row) for row in self.db.execute(query, (started, started, SET_ASIDE,
                since[0] if since else '', -1 if limit is None else limit))]

    def _completion_retry_candidates(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='completion_retry'").fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row[0])
            started = observation_time(value['started_at'])
            wanted = value['series_ids']
            if not isinstance(wanted, list) or any(not observed_id(key) for key in wanted):
                raise ValueError
            wanted = set(wanted)
        except (ValueError, TypeError, KeyError, RecursionError, MetadataError):
            raise MetadataError('The scoped completion retry could not be read; the previous scan is retained.') from None
        result = []
        for gap in self.scan_gaps():
            if gap['source_series_id'] in wanted and observation_time(gap['observed_at']) < started:
                series = self.db.execute('SELECT id,title FROM series WHERE id=?', (gap['source_series_id'],)).fetchone()
                if series is not None:
                    result.append(dict(series))
        return result

    def prepare_completion_retry(self):
        """An explicit Continue retries recorded gaps, not the entire account."""
        keys = [gap['source_series_id'] for gap in self.scan_gaps() if gap['code'] != 'unsupported_novel_series']
        from .download_selection import clause
        selected = clause(self.db, 'episodes')
        with self.db:
            if keys:
                self.db.execute("INSERT INTO settings VALUES ('completion_retry',?) "
                                'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                (json.dumps({'started_at': timestamp(), 'series_ids': keys}),))
            retried = self.db.execute("UPDATE episodes SET status='queued',error_code=NULL,attempts=0 "
                "WHERE status='unsupported' AND error_code IN ('reader_manifest_incomplete','novel_manifest_incomplete') "
                'AND access_state IN ' + sites.sql_list(sites.ACCESS) + ' AND ' + selected).rowcount
            # The check counts an episode set aside after repeated failures as missing, so Continue must be
            # able to clear it: each gets one new bounded cycle, or the same hold would come straight back.
            failed = self.db.execute("UPDATE episodes SET status='queued',error_code=NULL,attempts=0 "
                "WHERE status='failed' AND error_code='job_failed' AND attempts>=? "
                'AND access_state IN ' + sites.sql_list(sites.ACCESS) + ' AND ' + selected, (MAX_FAILED_ATTEMPTS,)).rowcount
        logging.getLogger('comic_archive.download').info(
            'completion retry requested: series_lists=%s incomplete_manifests=%s set_aside_failures=%s '
            'scope=recorded_gaps saved_files_retained=true', len(keys), retried, failed)
        return len(keys), retried + failed

    def scan_gaps(self, *, all_series=False):
        # Read-only dashboards can open a pre-upgrade inventory while its old
        # worker is active. Its next writer creates this additive table.
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_scan_gaps'").fetchone():
            return []
        from .comic_selection import includes, read
        chosen = None if all_series else read(self.db)
        from .series_scope import left_out
        out = left_out(self.db)
        result=[]
        for row in self.db.execute('SELECT * FROM series_scan_gaps ORDER BY series_id'):
            if row['series_id'] in out or chosen is not None and not includes(chosen, row['series_id']):
                continue
            if (observed_id(row['series_id']) and row['code']=='unsupported_novel_series'
                    and row['observed_count'] is None and row['reported_count'] is None):
                observation_time(row['observed_at'])
                result.append({'source_series_id':row['series_id'],'observed_at':row['observed_at'],
                               'code':row['code'],'unsupported_reason':'novel'})
                continue
            if (observed_id(row['series_id']) and row['code']==SET_ASIDE
                    and row['observed_count'] is None and row['reported_count'] is None):
                observation_time(row['observed_at'])
                result.append({'source_series_id':row['series_id'],'observed_at':row['observed_at'],'code':row['code']})
                continue
            if (observed_id(row['series_id']) and row['code'] in {'metadata_http_404','metadata_http_410'}
                    and row['observed_count'] is None and row['reported_count'] is None):
                observation_time(row['observed_at'])
                result.append({'source_series_id':row['series_id'],'observed_at':row['observed_at'],
                    'code':row['code'],'source_http_status':int(row['code'].rsplit('_',1)[1])})
                continue
            if (observed_id(row['series_id']) and row['code']=='pagination_count_mismatch'
                    and type(row['observed_count']) is int and row['observed_count']>=0
                    and type(row['reported_count']) is int and row['reported_count']>=0):
                observation_time(row['observed_at'])
                result.append({'source_series_id':row['series_id'],'observed_at':row['observed_at'],
                    'code':row['code'],'observed_episode_count':row['observed_count'],
                    'reported_episode_count':row['reported_count']})
        return result

    def record_series_unavailable(self,key,http_status):
        if (not observed_id(key) or type(http_status) is not int or http_status not in {404,410}
                or self.db.execute('SELECT 1 FROM series WHERE id=?',(key,)).fetchone() is None):
            raise MetadataError('Cannot hold a series without an observed identity and an exact unavailable status.')
        self.db.execute('INSERT INTO series_scan_gaps VALUES (?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET '
            'observed_at=excluded.observed_at,code=excluded.code,observed_count=excluded.observed_count,reported_count=excluded.reported_count',
            (key,timestamp(),f'metadata_http_{http_status}',None,None))
        self._commit_series()

    def record_novel_series_hold(self,key):
        if (not observed_id(key)
                or self.db.execute('SELECT 1 FROM series WHERE id=?',(key,)).fetchone() is None):
            raise MetadataError('Cannot hold novel content without an observed series identity.')
        self.db.execute('INSERT INTO series_scan_gaps VALUES (?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET '
            'observed_at=excluded.observed_at,code=excluded.code,observed_count=excluded.observed_count,reported_count=excluded.reported_count',
            (key,timestamp(),'unsupported_novel_series',None,None))
        self._commit_series()

    def record_series_set_aside(self,key):
        """One series' own data could not be read. It is held as incomplete for this round, and checked after the rest."""
        if (not observed_id(key)
                or self.db.execute('SELECT 1 FROM series WHERE id=?',(key,)).fetchone() is None):
            raise MetadataError('Cannot set aside a series without an observed identity.')
        self.db.execute('INSERT INTO series_scan_gaps VALUES (?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET '
            'observed_at=excluded.observed_at,code=excluded.code,observed_count=excluded.observed_count,reported_count=excluded.reported_count',
            (key,timestamp(),SET_ASIDE,None,None))
        self._commit_series()

    def forget_series_set_aside(self,keys):
        """Undo set-asides that turned out to be one wider fault, so the step stops on it as before."""
        with self.series_write():
            for key in keys:
                self.db.execute('DELETE FROM series_scan_gaps WHERE series_id=? AND code=?',(key,SET_ASIDE))

    def record_scan_gap(self,key,observed_count,reported_count):
        """Record a list that ended short of the count the site reports; whether that is now taken as the site's own.

        The first time, the series is held as incomplete. When a later check ends at the very same two numbers,
        the list is all the site serves and its count is only a number: everything listed can be saved, so the
        series counts as checked. The numbers stay recorded, and any other pair is a new gap.
        """
        if (not observed_id(key) or type(observed_count) is not int or observed_count<0
                or type(reported_count) is not int or reported_count<0
                or self.db.execute('SELECT 1 FROM series WHERE id=?',(key,)).fetchone() is None):
            raise MetadataError('Cannot record an unverified series scan gap.')
        before=self.db.execute('SELECT code,observed_count,reported_count FROM series_scan_gaps WHERE series_id=?',(key,)).fetchone()
        settled=(before is not None and before['code'] in ('pagination_count_mismatch',COUNT_DIFFERS)
                 and (before['observed_count'],before['reported_count'])==(observed_count,reported_count))
        now=timestamp()
        self.db.execute('INSERT INTO series_scan_gaps VALUES (?,?,?,?,?) ON CONFLICT(series_id) DO UPDATE SET '
            'observed_at=excluded.observed_at,code=excluded.code,observed_count=excluded.observed_count,reported_count=excluded.reported_count',
            (key,now,COUNT_DIFFERS if settled else 'pagination_count_mismatch',observed_count,reported_count))
        if settled:
            self.db.execute('INSERT INTO series_scans VALUES (?,?) ON CONFLICT(series_id) DO UPDATE SET observed_at=excluded.observed_at',(key,now))
        self._commit_series()
        log=logging.getLogger('comic_archive.download')
        if settled:
            log.info('series list accepted: series=%s listed_episodes=%s reported_episodes=%s reason=same_counts_on_a_later_check',
                     key, observed_count, reported_count)
        else:
            log.warning(
                'series list incomplete: series=%s observed_episodes=%s reported_episodes=%s reason=pagination_count_mismatch',
                key, observed_count, reported_count)
        return settled

    def record_series_scan(self,key):
        if not observed_id(key):
            raise MetadataError('Cannot record a scan with an invalid series identity.')
        if self.db.execute('SELECT 1 FROM series WHERE id=?',(key,)).fetchone() is None:
            raise MetadataError('Cannot record a scan of an unknown series.')
        self.db.execute('INSERT INTO series_scans VALUES (?,?) ON CONFLICT(series_id) DO UPDATE SET observed_at=excluded.observed_at',(key,timestamp()))
        self.db.execute('DELETE FROM series_scan_gaps WHERE series_id=?',(key,))
        self._commit_series()

    def finish_scan_cycle(self, *, all_series=False):
        retry = None if all_series else self._completion_retry_candidates()
        if retry is not None:
            if retry:
                return False
            self.db.execute("DELETE FROM settings WHERE key='completion_retry'")
            self.db.commit()
            return True
        cycle = self.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone()
        if cycle is None:
            return False
        remaining=self.scan_candidates(1, all_series=all_series)
        if remaining:
            return False
        if self.scan_gaps(all_series=all_series):
            self.db.execute("INSERT INTO settings VALUES ('last_attempted_scan',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(timestamp(),))
        else:
            self.completed_scan()
        self.db.execute("DELETE FROM settings WHERE key='scan_cycle_started'")
        self.db.commit()
        return True

    def restart_scan_cycle(self):
        """A round that starts anew checks every series again, whatever an earlier round or a choice left open:
        one left open with nothing more to check would otherwise pass for the new round's own."""
        with self.db:
            self.db.execute("INSERT INTO settings VALUES ('scan_cycle_started',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(timestamp(),))
            # Every series is read again, so a retry of only some of them has nothing left of its own.
            self.db.execute("DELETE FROM settings WHERE key='completion_retry'")

    def pending(self, free_only=False, *, history_retry=None):
        from .download_selection import clause
        scope = ''
        if history_retry is not None:
            row = self.db.execute("SELECT value FROM settings WHERE key='history_retry_id'").fetchone()
            if not row or row[0] != history_retry:
                return []
            scope = (" AND series_id IN (SELECT id FROM history_retry_series)"
                     " AND id NOT IN (SELECT id FROM history_retry_existing)")
        if free_only:
            # Access observations are appended only on discovery/change.
            # Refreshing an unchanged free episode cannot renew its priority.
            now=observation_time(timestamp()).timestamp()
            rows = [dict(row) for row in self.db.execute('''
                SELECT e.*, COALESCE(recent.last_free >= ? - 86400,0) AS recent_free_candidate
                FROM episodes e LEFT JOIN (
                    SELECT episode_id, MAX(observation_epoch(observed_at)) AS last_free
                    FROM observations WHERE access_state IN '''+sites.sql_list(sites.FREE)+''' AND observation_epoch(observed_at)<=?
                    GROUP BY episode_id
                ) recent ON recent.episode_id=e.id
                WHERE e.status IN ('queued','failed') AND e.access_state IN '''+sites.sql_list(sites.FREE & sites.DOWNLOAD_ACCESS)+''' AND '''+clause(self.db)+scope+'''
                ORDER BY CASE WHEN e.error_code='asset_read_unavailable' THEN 1 ELSE 0 END,
                         recent_free_candidate DESC,
                         CASE WHEN recent.last_free >= ? - 86400 THEN recent.last_free END DESC,
                         e.series_id,e.episode_order,e.id
            ''',(now,now,now))]
        else:
            query = "SELECT * FROM episodes WHERE status IN ('queued','failed') AND access_state NOT IN " + sites.sql_list(sites.ACCESS - sites.DOWNLOAD_ACCESS)
            query += ' AND ' + clause(self.db, 'episodes') + scope
        # Bulk preservation saves existing unlocks first. The independent
        # free-only daily policy above still prioritizes recent free changes.
            query += " ORDER BY CASE WHEN error_code='asset_read_unavailable' THEN 1 ELSE 0 END, CASE WHEN access_state IN "+sites.sql_list(sites.UNLOCKED)+" THEN 0 ELSE 1 END, series_id, episode_order, id"
            rows = [dict(row) for row in self.db.execute(query)]
        expirations={}
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='episode_expirations'").fetchone():
            expirations=dict(self.db.execute('SELECT episode_id,expires_at FROM episode_expirations'))
            if free_only:
                from .expiry import daily_candidate
                rows += [dict(row) for row in self.db.execute("SELECT * FROM episodes WHERE status IN ('queued','failed') AND access_state IN "+sites.sql_list(sites.UNLOCKED | sites.LIMITED)+' AND '+clause(self.db, 'episodes')+scope)
                         if daily_candidate(row['access_state'],expirations.get(row['id']))]
        from .expiry import now as expiry_now
        current=expiry_now();priority=self.queue_priority()
        def rank(row):
            expiry=row['access_expires_at']
            urgent=expiry is not None and observation_time(expiry)>current
            if priority=='owned_first' and row['access_state'] in sites.UNLOCKED and expiry is None:
                return (0,'')
            if urgent: return (0 if priority=='expiring_first' else 1,expiry)
            return (2,'')
        for row in rows: row['access_expires_at']=expirations.get(row['id'])
        # A read-only controller may see the old inventory before its first new
        # writer. Admit the same one-time recheck here so Continue schedules a
        # download; opening the writer above consumes it and resets the budget.
        image_recheck = self.db.execute("SELECT 1 FROM settings WHERE key='image_structure_recheck'").fetchone() is None
        rows=[row for row in rows if not failing(row) or row['attempts']<MAX_FAILED_ATTEMPTS
              or (image_recheck and row['access_state'] in sites.ACCESS)]
        # Stable: retain fair retries and recent-free order within each tier, with failing episodes last. The
        # rest of a series an episode failed in comes just before them, after every other series', so one
        # broken series is never between a step and the others; an episode about to expire keeps its place.
        troubled = self.failing_series()
        def back(row):
            return failing(row) or row['series_id'] in troubled and not rank(row)[1]
        from .extras_backfill import pending as pending_extras
        # A later extras choice must not wait for an entire unfinished comic backlog.
        extras = [] if history_retry is not None else pending_extras(self, free_only)
        return extras + sorted(
            rows, key=lambda row: (back(row), row['attempts'] if failing(row) else 0, rank(row)))

    def failing_series(self):
        """The series with an episode a job failed on, tried again or held."""
        return {row[0] for row in self.db.execute(
            "SELECT DISTINCT series_id FROM episodes WHERE status='failed' AND error_code='job_failed'")}

    def watched_series(self):
        return [dict(row) for row in self.db.execute("SELECT id,title FROM series ORDER BY id")]

    def selected_episode_ids(self):
        from .download_selection import clause
        selection = clause(self.db)
        return None if selection == '1' else {row[0] for row in self.db.execute(
            'SELECT e.id FROM episodes e WHERE ' + selection)}

    def has_selected_pending(self):
        """A cheap queue-admission check using only the fixed selection predicate."""
        from .download_selection import clause
        # An episode a job failed on is tried after everything else: it never calls a series check off early.
        return self.db.execute("SELECT 1 FROM episodes e WHERE status IN ('queued','failed') "
                               "AND NOT (status='failed' AND error_code IS 'job_failed') AND "
                               + clause(self.db) + ' LIMIT 1').fetchone() is not None

    def only_one_page_waiting(self):
        from .download_selection import clause
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(asset_deferrals)')}
        if 'last_page_left' not in columns:
            return False
        rows = self.db.execute("SELECT d.last_page_left FROM episodes e LEFT JOIN asset_deferrals d "
                               "ON e.id=d.episode_id WHERE e.status IN ('queued','failed') AND "
                               + clause(self.db) + ' LIMIT 2').fetchall()
        return len(rows) == 1 and rows[0][0] == 1

    def archive_selection(self, rows, limit=None):
        """Admit one cooled CDN retry before healthy work; keep cooling rows queued. With no healthy work left,
        every cooled retry is admitted together, so the end of a download is not one episode a step."""
        now = observation_time(timestamp())
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='asset_deferrals'").fetchone():
            waits = {key: observation_time(after) for key, after in self.db.execute('SELECT episode_id,retry_after FROM asset_deferrals')}
        else:
            # A read-only status client may open an inventory before its writer upgrades.
            waits = {row['id']: observation_time(row['observed_at']) + timedelta(seconds=ASSET_RETRY_COOLDOWN_SECONDS)
                     for row in rows if row['error_code'] == 'asset_read_unavailable'}
        healthy = [row for row in rows if row['id'] not in waits]
        eligible = sorted((row for row in rows if row['id'] in waits and waits[row['id']] <= now),
                          key=lambda row: (waits[row['id']], row['id']))
        cooled = eligible[:1] if healthy else eligible
        selected = cooled + healthy
        if self.queue_priority()=='expiring_first':
            from .expiry import now as expiry_now
            urgent=[row for row in healthy if row.get('access_expires_at') is not None and not failing(row)
                    and observation_time(row['access_expires_at'])>expiry_now()]
            urgent_ids={row['id'] for row in urgent}
            selected=urgent+cooled+[row for row in healthy if row['id'] not in urgent_ids]
        if limit is not None:
            selected = selected[:limit]
        wait = None
        if rows and not selected:
            wait = max(1, min(ASSET_RETRY_COOLDOWN_SECONDS,
                             math.ceil(min((waits[row['id']] - now).total_seconds() for row in rows))))
        return selected, wait

    def start_run(self):
        run_id = secrets.token_hex(12)
        self.db.execute("INSERT INTO runs VALUES (?,?,NULL,'running',NULL)", (run_id, timestamp()))
        self.db.commit()
        return run_id

    def finish_run(self, run_id, status, summary):
        self.db.execute("UPDATE runs SET finished_at=?,status=?,summary=? WHERE id=?",
                        (timestamp(), status, json.dumps(summary), run_id))
        self.db.commit()

    def recent_runs(self):
        """Finished runs, newest first, as (started, finished, episodes saved) with times in seconds."""
        for row in self.db.execute("SELECT started_at,finished_at,summary FROM runs WHERE finished_at IS NOT NULL ORDER BY started_at DESC LIMIT 500"):
            started, finished = observation_epoch(row[0]), observation_epoch(row[1])
            try:
                saved = json.loads(row[2])['archived_episode_ids']
            except (ValueError, TypeError, KeyError):
                saved = []
            if started is not None and finished is not None:
                yield started, finished, len(saved) if isinstance(saved, list) else 0

    def saved_bytes(self):
        """The room the saved episodes take, from the file sizes on record."""
        # A signature begins with the size of the episode's file: '[1234, ...'.
        return self.db.execute("""SELECT COALESCE(SUM(CAST(substr(file_signature,2) AS INTEGER)),0)
            FROM episodes WHERE status='archived' AND file_signature IS NOT NULL""").fetchone()[0]

    def episode_counts(self):
        """(episodes by status, unsupported episodes by reason)."""
        counts, unsupported, _ = self._episode_summary()
        return counts, unsupported

    def unsaved_codes(self):
        """Episodes not saved that met a problem, as {'failed:job_failed': 3}: why a download fell short, for support.
        Only the app's own codes are named; anything else counts as 'other'."""
        codes = {}
        for status, code, count in self.db.execute("""SELECT status,error_code,COUNT(*) FROM episodes
                WHERE status IN ('queued','failed','downloading') AND error_code IS NOT NULL GROUP BY status,error_code"""):
            key = f"{status}:{code if isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,47}', code) else 'other'}"
            codes[key] = codes.get(key, 0) + count
        return codes

    def unsaved(self, limit):
        """Episodes not saved that the account can read, for support: numbers, codes and tries, never titles."""
        details, join = '', ''
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='download_failures'").fetchone():
            details = ', f.recorded_at, f.exception_class, f.module, f.line, f.os_error'
            join = (" LEFT JOIN download_failures f ON f.episode_id=e.id "
                    "AND e.status='failed' AND e.error_code='job_failed'")
        return [dict(row) for row in self.db.execute(
            "SELECT series_id,id,status,error_code,attempts,access_state,observed_at" + details +
            " FROM episodes e" + join + " WHERE status IN ('queued','failed','downloading','unsupported')"
            " ORDER BY status,error_code,series_id,episode_order,id LIMIT ?", (limit,))]

    def novel_failures(self, limit):
        fields = 'NULL AS reason, NULL AS tag, NULL AS recorded_at, NULL AS context'
        order = 'e.observed_at DESC, e.id'
        join = ''
        tables = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                    "AND name IN ('novel_failures','novel_failure_context')")}
        if 'novel_failures' in tables:
            fields = 'f.reason, f.tag, f.recorded_at, NULL AS context'
            order = 'f.recorded_at DESC, ' + order
            join = 'LEFT JOIN novel_failures f ON f.episode_id=e.id'
            if 'novel_failure_context' in tables:
                fields = 'f.reason, f.tag, f.recorded_at, c.context'
                join += ' LEFT JOIN novel_failure_context c ON c.episode_id=e.id AND c.recorded_at=f.recorded_at'
        return [dict(row) for row in self.db.execute(f'''SELECT e.id, e.series_id, {fields}
            FROM episodes e {join} WHERE e.status='unsupported' AND e.error_code='novel_manifest_incomplete'
            ORDER BY {order} LIMIT ?''', (limit,))]

    def episode_type_counts(self):
        """Recorded episode types, using the index without opening saved files."""
        return self._episode_summary()[2]

    def _episode_summary(self):
        # One grouped index query supplies status, issues and types together.
        # This replaces the previous separate status and unsupported scans.
        counts, unsupported = {}, {}
        types = {kind: {'saved': 0, 'waiting': 0} for kind in ('free', 'bought', 'limited', 'unclassified')}
        has_expiry = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='episode_expirations'").fetchone()
        join = 'LEFT JOIN episode_expirations x ON x.episode_id=e.id' if has_expiry else ''
        expiry = 'x.expires_at IS NOT NULL' if has_expiry else 'NULL'
        from .download_selection import clause
        selected = clause(self.db)
        for mark, status, code, limited, count, included in self.db.execute(
                f"SELECT e.access_state,e.status,e.error_code,{expiry},COUNT(*),{selected} FROM episodes e {join} "
                f"GROUP BY e.access_state,e.status,e.error_code,{expiry},{selected}"):
            counts[status] = counts.get(status, 0) + count
            if status == 'unsupported' and included:
                reason = code if isinstance(code, str) and code in UNSUPPORTED_REASONS else 'content_unsupported'
                unsupported[reason] = unsupported.get(reason, 0) + count
            if status not in {'archived','queued','downloading','failed'}:
                continue
            if status != 'archived' and not included:
                continue
            from .download_selection import access_kind
            kind = access_kind(mark, True if limited else None)
            types[kind]['saved' if status == 'archived' else 'waiting'] += count
        return counts, unsupported, types

    def status(self, *, all_series=False):
        counts, unsupported, types = self._episode_summary()
        from .download_selection import clause, read
        selection = clause(self.db)
        selected_counts = dict(counts) if selection == '1' else dict(self.db.execute(
            'SELECT e.status,COUNT(*) FROM episodes e WHERE e.status=\'archived\' OR ' + selection + ' GROUP BY e.status'))
        last = self.db.execute("SELECT id,started_at,finished_at,status,summary FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        scan = self.db.execute("SELECT value FROM settings WHERE key='last_completed_scan'").fetchone()
        cycle = self.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone()
        rules = self.db.execute("SELECT value FROM settings WHERE key='scan_cycle_rules'").fetchone()
        # A round begun under other rules starts over at its next check, so every series is still to come;
        # counted from the old round, that check would look like no progress and hold the account's download.
        since = cycle and (cycle[0] if rules is not None and rules[0] == SCAN_RULES else timestamp())
        from .comic_selection import clause as comic_clause, includes, read as comic_choices
        comics = comic_choices(self.db)
        from . import series_scope
        out = series_scope.left_out(self.db)
        in_view = series_scope.sql(self.db, 's.id')
        series_selection = comic_clause(self.db, 's') if in_view == '1' else f"({comic_clause(self.db, 's')}) AND {in_view}"
        all_gaps = self.scan_gaps(all_series=True)
        gaps = all_gaps if all_series else [gap for gap in all_gaps if includes(comics, gap['source_series_id'])]
        held = {gap['source_series_id'] for gap in all_gaps if not cycle or gap['observed_at'] >= since}
        outstanding = [row[0] for row in self.db.execute("""SELECT s.id FROM series s
            LEFT JOIN series_scans scans ON scans.series_id=s.id
            WHERE scans.observed_at IS NULL OR scans.observed_at < ?""", (since or '',))
            if row[0] not in held and row[0] not in out]
        from .comic_selection import _episode_table
        has_episode_picks = _episode_table(self.db) and self.db.execute('SELECT 1 FROM comic_episode_choices LIMIT 1').fetchone()
        bulk = 'mixed' if comics['exceptions'] or has_episode_picks else 'on' if comics['default'] else 'off'
        selected_checks = sum(includes(comics, key) for key in outstanding)
        remaining = (len(outstanding) if all_series else selected_checks) if cycle else 0
        retry = None if all_series else self._completion_retry_candidates()
        if retry is not None:
            remaining = len(retry)
        now=observation_time(timestamp())
        # Missing checkpoints cannot establish when an earlier observation was
        # complete. "never_checked" describes recorded successful checks only.
        freshness={'observed_at':now.isoformat(),'window_hours':24,'checked_within_24h':0,
                   'older_than_24h':0,'never_checked':0,'invalid_timestamp_count':0,
                   'oldest_successful_check':None}
        oldest=None
        for row in self.db.execute('''SELECT scans.observed_at FROM series s
                LEFT JOIN series_scans scans ON scans.series_id=s.id WHERE ''' + series_selection):
            if row[0] is None:
                freshness['never_checked']+=1
                continue
            try:
                checked=observation_time(row[0])
                if checked>now:raise MetadataError('A series check cannot occur in the future.')
            except MetadataError:
                freshness['invalid_timestamp_count']+=1
                continue
            oldest=checked if oldest is None else min(oldest,checked)
            freshness['checked_within_24h' if checked>=now-timedelta(hours=24) else 'older_than_24h']+=1
        freshness['oldest_successful_check']=oldest.isoformat() if oldest else None
        return {"inventory_complete": False, "last_completed_scan": scan[0] if scan else None,
                'queue_priority':self.queue_priority(),
                'list_checks_left': len(outstanding), 'file_checks_left': remaining if cycle or retry is not None else selected_checks,
                'scan_freshness':freshness,
                'scan_cycle_started':cycle[0] if cycle else None,'scan_remaining_series_count':remaining,
                'series_scan_gap_count':len(gaps),'series_scan_gaps':gaps,
                'series_without_scan_checkpoint_count': self.db.execute('''SELECT COUNT(*) FROM series s
                    LEFT JOIN series_scans scans ON scans.series_id=s.id WHERE scans.series_id IS NULL AND ''' + series_selection).fetchone()[0],
                'series_without_episode_observations_count': self.db.execute('''SELECT COUNT(*) FROM series s
                    WHERE NOT EXISTS (SELECT 1 FROM episodes e WHERE e.series_id=s.id) AND ''' + series_selection).fetchone()[0],
                "series_count": self.db.execute("SELECT COUNT(*) FROM series").fetchone()[0],
                # The series a download looks at: all of them, less those left out while Free is switched off.
                'listed_series_count': self.db.execute('SELECT COUNT(*) FROM series s WHERE ' + in_view).fetchone()[0],
                'lists_left_out': sorted(series_scope.lists_left_out(self.db)),
                'selected_series_count': self.db.execute('SELECT COUNT(*) FROM series s WHERE ' + series_selection).fetchone()[0],
                'comic_selection': comics, 'series_bulk': bulk,
                "episode_count": sum(counts.values()), "episodes_by_status": counts,
                'episode_types': types, 'unsupported_by_reason':unsupported,
                'download_types': read(self.db), 'selected_episodes_by_status': selected_counts,
                'excluded_pending_episode_count': sum(counts.get(key, 0) - selected_counts.get(key, 0)
                                                      for key in ('queued', 'downloading', 'failed', 'unsupported')),
                'unsaved_by_code': self.unsaved_codes(),
                'recent_pace': pace(self.recent_runs()), 'saved_bytes': self.saved_bytes(),
                "last_run": dict(last) | {"summary": json.loads(last["summary"]) if last["summary"] else None} if last else None}
