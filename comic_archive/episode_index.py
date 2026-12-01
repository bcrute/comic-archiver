"""Paged, read-only episode indicators from the acquisition inventory."""
from pathlib import Path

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


def page(root, series_id=None, offset=0, limit=PAGE_SIZE, *, saved_only=False):
    """No provider calls, directory enumeration, reconciliation or archive reads."""
    if (type(offset) is not int or not 0 <= offset <= 1_000_000
            or type(limit) is not int or not 1 <= limit <= PAGE_SIZE
            or series_id is not None and not observed_id(series_id)):
        raise ArchiveError('Choose a recorded series and a supported episode-list page.')
    root = Path(root)
    database = root / '.archive-state' / 'inventory.sqlite3'
    if not database.is_file():
        return {'initialized': False, 'items': [], 'next_offset': None,
                'comic_selection': {'default': True, 'exceptions': []}}
    with Inventory(root, read_only=True) as inventory:
        expirations = {}
        if inventory.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='episode_expirations'").fetchone():
            expirations = dict(inventory.db.execute('SELECT episode_id,expires_at FROM episode_expirations'))
        inventory.db.create_function('recorded_format', 1, recorded_format, deterministic=True)
        inventory.db.create_function('recorded_access', 2,
            lambda mark, key: access_kind(mark, expirations.get(key)) if key is not None else None,
            deterministic=True)
        if series_id is None:
            from . import series_scope
            # A series left out while Free is switched off is not listed: nothing of it can be chosen or saved.
            out = series_scope.left_out(inventory.db)
            inventory.db.create_function('left_out', 1, lambda key: key in out, deterministic=True)
            rows = inventory.db.execute('''SELECT s.id,s.title,COUNT(e.id) AS episodes,
                COALESCE(SUM(e.status='archived'),0) AS saved,
                GROUP_CONCAT(DISTINCT recorded_format(e.archive_path)) AS formats,
                GROUP_CONCAT(DISTINCT recorded_access(e.access_state,e.id)) AS access_kinds FROM series s
                LEFT JOIN episodes e ON e.series_id=s.id AND (?=0 OR e.status='archived')
                WHERE (?=0 OR e.id IS NOT NULL) AND NOT left_out(s.id) GROUP BY s.id
                ORDER BY s.title COLLATE NOCASE,s.id LIMIT ? OFFSET ?''',
                (saved_only, saved_only, limit + 1, offset)).fetchall()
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
        return {'initialized': True, 'items': items,
                'next_offset': offset + limit if len(rows) > limit else None,
                'comic_selection': chosen}
