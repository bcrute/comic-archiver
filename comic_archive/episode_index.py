"""Paged, read-only episode indicators from the acquisition inventory."""
from pathlib import Path
import unicodedata

from .discovery import observed_id
from .inventory import Inventory
from .models import ArchiveError
from .download_selection import access_kind

PAGE_SIZE = 200


def comic_choices(root):
    """Read the saved download policy without paging the episode inventory."""
    from .comic_selection import episode_choices, read

    if not (root / '.archive-state' / 'inventory.sqlite3').is_file():
        return {'default': True, 'exceptions': [], 'episode_choices': {}}
    with Inventory(root, read_only=True) as inventory:
        return read(inventory.db) | {'episode_choices': episode_choices(inventory.db)}


def unsupported_titles(inventory, offset=0):
    """One local page of selected episodes with a format the downloader cannot save."""
    from .download_selection import clause
    from .inventory import UNSUPPORTED_REASONS
    if type(offset) is not int or offset < 0 or offset > 2**63 - 1:
        raise ArchiveError('Choose a supported episode-list page.')
    excluded = sorted(UNSUPPORTED_REASONS - {'content_unsupported', 'novel'})
    page_size = 16
    query = ("SELECT s.title,e.title FROM episodes e JOIN series s ON s.id=e.series_id "  # noqa: S608 -- placeholders and fixed selection predicates
             "WHERE e.status='unsupported' AND COALESCE(e.error_code,'') NOT IN ("
             + ','.join('?' for _ in excluded) + ') AND ' + clause(inventory.db)
             + ' ORDER BY s.title,s.id,e.episode_order,e.id LIMIT ? OFFSET ?')
    rows = inventory.db.execute(query, (*excluded, page_size + 1, offset)).fetchall()
    return {'items': [f'{series} · {episode}' for series, episode in rows[:page_size]],
            'next_offset': offset + page_size if len(rows) > page_size else None}


def recorded_format(path):
    """Use an existing index path suffix; never open or inspect the file."""
    if not isinstance(path, str):
        return None
    for suffix, name in (('.cbz', 'CBZ'), ('.epub', 'EPUB'), ('.tar.zst', 'TAR.ZST')):
        if path.lower().endswith(suffix):
            return name
    return None


INITIALS = ('', *'ABCDEFGHIJKLMNOPQRSTUVWXYZ', '0-9', 'other')


def normalize_title(text):
    result = []
    latin = False
    for char in unicodedata.normalize('NFD', text.casefold()):
        if char in "'‘’":
            continue
        if unicodedata.category(char).startswith('M'):
            if latin:
                continue
        else:
            latin = unicodedata.name(char, '').startswith('LATIN ')
        result.append(char)
    return ' '.join(''.join(result).split())


def title_key(text):
    for index, char in enumerate(text):
        if not char.isspace() and not unicodedata.category(char).startswith('P'):
            return text[index:]
    return ''


def initial_of(key):
    char = key[:1]
    if 'a' <= char <= 'z':
        return char.upper()
    return '0-9' if '0' <= char <= '9' else 'other'


def validate_search(query, initial, order):
    if (not isinstance(query, str) or len(query) > 200 or initial not in INITIALS
            or order not in ('asc', 'desc')):
        raise ArchiveError('Choose a supported series search.')


def series_page(db, saved_only, query, initial, order, offset, limit):
    from . import series_scope

    # Only title/identity pairs participate in sorting. Stable sort retains ID order
    # in both directions. Summarize episodes for at most one page.
    excluded = series_scope.left_out(db)
    needle = normalize_title(query)
    eligible = 0
    matches = []
    for identity, title in db.execute("""SELECT id,title FROM series s WHERE ?=0 OR EXISTS
            (SELECT 1 FROM episodes WHERE series_id=s.id AND status='archived') ORDER BY id""", (saved_only,)):
        if identity in excluded:
            continue
        eligible += 1
        text = normalize_title(title)
        if needle not in text:
            continue
        key = title_key(text)
        if not initial or initial_of(key) == initial:
            matches.append((key, identity))
    matches.sort(key=lambda pair: pair[0], reverse=order == 'desc')
    totals = {'eligible': eligible, 'matched': len(matches)}
    ids = [identity for _, identity in matches[offset:offset + limit]]
    if not ids:
        return [], totals
    placeholders = ','.join('?' for _ in ids)
    rows = db.execute(f"""SELECT s.id,s.title,COUNT(e.id) AS episodes,
            COALESCE(SUM(e.status='archived'),0) AS saved,
            GROUP_CONCAT(DISTINCT recorded_format(e.archive_path)) AS formats,
            GROUP_CONCAT(DISTINCT recorded_access(e.access_state,e.id)) AS access_kinds FROM series s
            LEFT JOIN episodes e ON e.series_id=s.id AND (?=0 OR e.status='archived')
            WHERE s.id IN ({placeholders}) GROUP BY s.id""", (saved_only, *ids))  # noqa: S608
    by_id = {row['id']: row for row in rows}
    return [by_id[identity] for identity in ids], totals


def page(root, series_id=None, offset=0, limit=PAGE_SIZE, *, saved_only=False, query='', initial='', order='asc'):
    """No provider calls, directory enumeration, reconciliation or archive reads."""
    if (type(offset) is not int or not 0 <= offset <= 1_000_000
            or type(limit) is not int or not 1 <= limit <= PAGE_SIZE
            or series_id is not None and not observed_id(series_id)):
        raise ArchiveError('Choose a recorded series and a supported episode-list page.')
    validate_search(query, initial, order)
    if series_id is not None and (query or initial or order != 'asc'):
        raise ArchiveError('Search applies only to series.')
    totals = {'matched': 0, 'eligible': 0} if series_id is None else {}
    root = Path(root)
    database = root / '.archive-state' / 'inventory.sqlite3'
    if not database.is_file():
        return {**totals, 'initialized': False, 'items': [], 'next_offset': None,
                'comic_selection': {'default': True, 'exceptions': []}}
    with Inventory(root, read_only=True) as inventory:
        # Keep page membership, counts, summaries and choices on one read snapshot.
        inventory.db.execute('BEGIN')
        expirations = {}
        if inventory.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='episode_expirations'").fetchone():
            expirations = dict(inventory.db.execute('SELECT episode_id,expires_at FROM episode_expirations'))
        inventory.db.create_function('recorded_format', 1, recorded_format, deterministic=True)
        inventory.db.create_function('recorded_access', 2,
            lambda mark, key: access_kind(mark, expirations.get(key)) if key is not None else None,
            deterministic=True)
        if series_id is None:
            rows, totals = series_page(inventory.db, saved_only, query, initial, order, offset, limit)
        else:
            if inventory.db.execute('SELECT 1 FROM series WHERE id=?', (series_id,)).fetchone() is None:
                raise ArchiveError('This series is no longer recorded in the library.')
            rows = inventory.db.execute('''SELECT id,title,episode_order AS episode_number,status,access_state,
                recorded_format(archive_path) AS format,recorded_access(access_state,id) AS access_kind
                FROM episodes WHERE series_id=? AND (?=0 OR status='archived')
                ORDER BY episode_order IS NULL,episode_order,id LIMIT ? OFFSET ?''',
                (series_id, saved_only, limit + 1, offset)).fetchall()
        items = [dict(row) for row in rows[:limit]]
        from .comic_selection import episode_choices, includes, includes_episode, read
        chosen = read(inventory.db)
        selected_episodes = episode_choices(inventory.db)
        if series_id is None:
            mixed_series = {series for series, _ in selected_episodes.values()}
            for item in items:
                item['selected'] = includes(chosen, item['id'])
                item['mixed'] = item['id'] in mixed_series
                for field in ('formats', 'access_kinds'):
                    item[field] = sorted(item[field].split(',')) if item[field] else []
        else:
            for item in items:
                item['selected'] = includes_episode(chosen, selected_episodes, series_id, item['id'])
        more = offset + limit < totals['matched'] if series_id is None else len(rows) > limit
        return {**totals, 'initialized': True, 'items': items,
                'next_offset': offset + limit if more else None,
                'comic_selection': chosen}
