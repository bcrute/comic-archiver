"""Resumable series discovery from Tapas's published directories and sitemaps."""
import json
import re
from urllib.parse import urlencode
from xml.etree import ElementTree

from .discovery import observed_id
from .errors import MetadataError
from .models import ArchiveError

CATEGORY = 'public_catalog'
HOME = 'https://tapas.io/'
INDEX = HOME + 'sitemap.xml'
GENRE = 'https://story-api.tapas.io/cosmos/api/v1/landing/genre'
SECTIONS = {'MATURE_COMIC': 38, 'MATURE_NOVEL': 50, 'COMIC': 17, 'NOVEL': 24,
            'COMMUNITY_COMIC': 34, 'COMMUNITY_NOVEL': 35}
SIZE = 25
NS = '{http://www.sitemaps.org/schemas/sitemap/0.9}'
SERIES = re.compile(r'https://tapas\.io/series/([A-Za-z0-9_-]{1,100})')
MAP = re.compile(r'https://tapas\.io/sitemap-(comic|novel)(?:-[0-9]+)?\.xml')


def locations(raw, index=False):
    if b'<!DOCTYPE' in raw or b'\x00' in raw:
        raise MetadataError('Unsupported Tapas sitemap XML.')
    try:
        # The transport bounds the document size. The guard above rejects DTDs and wide encodings.
        root = ElementTree.fromstring(raw)  # noqa: S314
    except ElementTree.ParseError:
        raise MetadataError('Tapas returned an unreadable sitemap.') from None
    parent, child = ('sitemapindex', 'sitemap') if index else ('urlset', 'url')
    if root.tag != NS + parent or not 0 < len(root) <= 50_000:
        raise MetadataError('Unexpected Tapas sitemap structure.')
    links = []
    partial = False
    for entry in root:
        nodes = entry.findall(NS + 'loc')
        url = nodes[0].text if len(nodes) == 1 else None
        if entry.tag != NS + child or not isinstance(url, str):
            partial = True
        elif (MAP if index else SERIES).fullmatch(url):
            modified = entry.findtext(NS + 'lastmod', '')
            links.append((url, modified if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', modified) else None))
        elif not index or url not in {HOME + f'sitemap-{kind}.xml' for kind in ('default', 'creator', 'collection')}:
            partial = True
    if index and {MAP.fullmatch(link)[1] for link, _ in links} != {'comic', 'novel'}:
        partial = True
    return links, partial


def shelf(read, source, page):
    section, _, genre = source.partition('/')
    if section not in SECTIONS or (genre and not re.fullmatch(r'[A-Z_]{1,60}', genre)):
        raise MetadataError('Unexpected Tapas catalog filter.')
    params = {'category_type': section}
    if genre:
        params.update(genre_type=genre, sort_option='POPULAR')
    query = urlencode(dict(params, subtab_id=SECTIONS[section], page=page, size=SIZE))
    raw = read(GENRE + '?' + query, 2 * 1024 * 1024)
    try:
        doc = json.loads(raw)
        data, meta = doc['data'], doc['meta']['pagination']
        items, total, last = data['items'], meta['totalCount'], meta['last']
        if (type(meta['page']) is not int or meta['page'] != page or meta['size'] != SIZE
                or type(total) is not int or not 0 <= total <= 1_000_000 or type(last) is not bool
                or not isinstance(items, list) or len(items) != min(SIZE, max(0, total - page * SIZE))
                or last != ((page + 1) * SIZE >= total)
                or (data['selectedGenre'].get('key') != genre if genre else data['selectedGenre'] != {'value': 'All'})
                or data['selectedBm']['key'] != 'ALL'):
            raise ValueError
        cards = []
        for item in items:
            key, title = item['seriesId'], item['title']
            if (item['category']['key'] != section or type(key) is not int or not observed_id(str(key))
                    or not isinstance(title, str) or not 0 < len(title.strip()) <= 500):
                raise ValueError
            cards.append((str(key), title))
        partitions = []
        if total == 10_000 and page == 0 and not genre:
            choices = data.get('genreList', [])
            if not isinstance(choices, list) or len(choices) > 64:
                raise ValueError
            for choice in choices:
                key = choice.get('key')
                if isinstance(key, str) and re.fullmatch(r'[A-Z_]{1,60}', key):
                    partitions.append(section + '/' + key)
        return cards, total, last, partitions
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise MetadataError('Tapas returned an unverified public catalog page.') from None


def list_matches_table(db):
    db.execute('CREATE TABLE IF NOT EXISTS catalog_list_matches '
               '(url TEXT PRIMARY KEY, round_id TEXT NOT NULL, series_id TEXT)')
    db.execute('CREATE INDEX IF NOT EXISTS catalog_list_series ON catalog_list_matches(round_id,series_id)')


def has_list_identity(db, round_id, key, title):
    """Only a single current card can replace the series header. Card text is clipped at 200."""
    if not title.strip() or len(title) >= 200:
        return False
    return db.execute('SELECT count(*) FROM catalog_list_matches WHERE round_id=? AND series_id=?',
                      (round_id, key)).fetchone()[0] == 1


def remember_list_link(db, round_id, url, key):
    """Use the exact link and ID observed together in this account's signed-in list."""
    if not round_id or not isinstance(url, str) or not observed_id(key):
        return
    url = url.removesuffix('/info')
    match = SERIES.fullmatch(url)
    if not match or match[1].isdigit():
        return
    list_matches_table(db)
    with db:
        db.execute('INSERT INTO catalog_list_matches VALUES (?,?,?) ON CONFLICT(url) DO UPDATE SET '
                   'series_id=CASE WHEN round_id<>excluded.round_id OR series_id=excluded.series_id '
                   'THEN excluded.series_id END, round_id=excluded.round_id', (url, round_id, key))


def current_list_identity(db, round_id, url):
    """Reuse only an unambiguous link from this round's signed-in lists."""
    url = url.removesuffix('/info')
    match = SERIES.fullmatch(url)
    if not match or match[1].isdigit():
        return None
    row = db.execute('SELECT s.id, s.title FROM catalog_list_matches m JOIN series s ON s.id=m.series_id '
                     'WHERE m.url=? AND m.round_id=?', (url, round_id)).fetchone()
    if row and observed_id(row[0]) and row[1].strip():
        return {'source_series_id': row[0], 'title': row[1]}
    return None


def account_candidates(inventory, round_id, all_series):
    """Finish the account's known series before following unassociated catalog URLs."""
    row = inventory.db.execute("SELECT value FROM settings WHERE key='catalog_account_checked'").fetchone()
    if row and row[0] == round_id:
        return None
    origins = ('subscribed', 'updated', 'recent', 'free_episodes', 'wait_until_free',
               'transaction_history', 'selected_series')
    conditions = ' OR '.join('instr(s.provenance,?)>0' for _ in origins)
    # A list task can already have checked some series and closed its scan cycle.
    ids = {r[0] for r in inventory.db.execute(
        'SELECT s.id FROM series s LEFT JOIN series_scans sc ON sc.series_id=s.id WHERE (' + conditions + ') '  # noqa: S608 -- origins are bound parameters
        'AND (sc.observed_at IS NULL OR julianday(?) IS NULL OR julianday(sc.observed_at)<julianday(?))',
        (*map(json.dumps, origins), round_id, round_id))}
    return [s for s in inventory.scan_candidates(all_series=all_series) if s['id'] in ids]


def prepare(db, round_id):
    list_matches_table(db)
    db.execute('CREATE TABLE IF NOT EXISTS catalog_sources (source TEXT PRIMARY KEY, page INTEGER DEFAULT 0, '
               'total INTEGER, done INTEGER DEFAULT 0, partial INTEGER DEFAULT 0)')
    db.execute('CREATE TABLE IF NOT EXISTS catalog_links (url TEXT PRIMARY KEY, modified TEXT, done INTEGER DEFAULT 0)')
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_issues'").fetchone():
        with db:
            db.execute('CREATE TABLE catalog_issues (source TEXT, reason TEXT, PRIMARY KEY(source,reason))')
            db.execute("INSERT INTO catalog_issues SELECT source,'unknown' FROM catalog_sources WHERE partial=1")
            db.execute("INSERT INTO catalog_issues SELECT 'sitemap','series_unresolved' WHERE EXISTS "
                       "(SELECT 1 FROM catalog_links WHERE done=2)")
    db.execute('CREATE INDEX IF NOT EXISTS catalog_pending ON catalog_links(done)')
    db.execute('CREATE TABLE IF NOT EXISTS catalog_seen (source TEXT, id TEXT, PRIMARY KEY(source,id))')
    db.execute('CREATE INDEX IF NOT EXISTS catalog_seen_id ON catalog_seen(id)')
    db.execute('CREATE TABLE IF NOT EXISTS catalog_identities (url TEXT PRIMARY KEY, modified TEXT, series_id TEXT)')
    row = db.execute("SELECT value FROM settings WHERE key='public_catalog_round'").fetchone()
    if row is None or row[0] != round_id:
        with db:
            db.execute('DELETE FROM catalog_sources')
            db.execute('DELETE FROM catalog_links')
            db.execute('DELETE FROM catalog_seen')
            db.execute('DELETE FROM catalog_issues')
            db.executemany('INSERT INTO catalog_sources(source) VALUES (?)', [(s,) for s in (INDEX, *SECTIONS)])
            db.execute("INSERT OR REPLACE INTO settings VALUES ('public_catalog_round',?)", (round_id,))


def coverage(db, round_id):
    """Read the current round's source evidence. An older receipt has no known cause."""
    row = db.execute("SELECT value FROM settings WHERE key='public_catalog_round'").fetchone()
    if not row or row[0] != round_id or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_issues'").fetchone():
        return []
    return [dict(source=row[0], reason=row[1]) for row in
            db.execute('SELECT source,reason FROM catalog_issues ORDER BY source,reason')]



def reconcile(adapter, inventory, round_id, check, *, steps=8):
    """Advance a bounded batch. Commit each source cursor after its discoveries are durable."""
    from .jobs import stops_the_step
    db = inventory.db
    prepare(db, round_id)
    for step in range(steps):
        check()
        source_row = db.execute("SELECT source,page,total FROM catalog_sources WHERE done=0 "
                                "ORDER BY source LIKE 'https://%' DESC, rowid LIMIT 1").fetchone()
        link = None
        if source_row is None or step % 2:
            link = db.execute('SELECT url,modified FROM catalog_links WHERE done=0 LIMIT 1').fetchone()
            if link is None and source_row is None:
                break
        try:
            if link is not None:
                url, modified = link
                identity = adapter.sitemap_identity(SERIES.fullmatch(url)[1])
                key, title = identity['source_series_id'], identity['title']
                inventory.observe(key, title, [], CATEGORY)
                with db:
                    db.execute('INSERT OR REPLACE INTO catalog_identities VALUES (?,?,?)', (url, modified, key))
                    db.execute('INSERT OR IGNORE INTO catalog_seen VALUES (?,?)', ('sitemap', key))
                    db.execute('UPDATE catalog_links SET done=1 WHERE url=?', (url,))
                continue
            source, page, previous = source_row
            if source.partition('/')[0] in SECTIONS:
                cards, total, last, partitions = shelf(adapter.catalog_document, source, page)
                for key, title in cards:
                    inventory.observe(key, title, [], CATEGORY)
                with db:
                    db.executemany('INSERT OR IGNORE INTO catalog_sources(source) VALUES (?)', [(s,) for s in partitions])
                    added = db.executemany('INSERT OR IGNORE INTO catalog_seen VALUES (?,?)',
                                           [(source, key) for key, _ in cards]).rowcount
                    changed = added != len(cards) or previous not in (None, total)
                    if changed:
                        db.execute("INSERT OR IGNORE INTO catalog_issues VALUES (?,'list_changed')", (source,))
                    if total == 10_000:
                        db.execute("INSERT OR IGNORE INTO catalog_issues VALUES (?,'directory_cap')", (source,))
                    partial = changed or total == 10_000
                    db.execute('UPDATE catalog_sources SET page=?,total=?,done=?,partial=MAX(partial,?) WHERE source=?',
                               (page + 1, total, last, partial, source))
            else:
                index = source == INDEX
                if not index and not MAP.fullmatch(source):
                    raise MetadataError('Unexpected public sitemap location.')
                links, partial = locations(adapter.catalog_document(source, 16 * 1024 * 1024), index)
                with db:
                    if index:
                        db.executemany('INSERT OR IGNORE INTO catalog_sources(source) VALUES (?)', [(u,) for u, _ in links])
                    else:
                        db.executemany('INSERT OR IGNORE INTO catalog_links(url,modified) VALUES (?,?)', links)
                        # A card can identify the exact published URL even when its display title differs.
                        db.execute('DELETE FROM catalog_identities WHERE url IN (SELECT url FROM catalog_list_matches '
                                   'WHERE round_id=? AND series_id IS NULL)', (round_id,))
                        db.execute('INSERT OR REPLACE INTO catalog_identities SELECT l.url,l.modified,m.series_id '
                                   'FROM catalog_links l JOIN catalog_list_matches m ON m.url=l.url '
                                   'JOIN series s ON s.id=m.series_id WHERE l.done=0 AND m.round_id=?', (round_id,))
                        matched = (' FROM catalog_links l JOIN catalog_list_matches m ON m.url=l.url '
                                   'JOIN series s ON s.id=m.series_id WHERE l.done=0 AND m.round_id=?')
                        db.execute("INSERT OR IGNORE INTO catalog_seen SELECT 'sitemap',s.id" + matched, (round_id,))
                        db.execute('UPDATE catalog_links SET done=1 WHERE url IN (SELECT l.url' + matched + ')', (round_id,))  # noqa: S608 -- fixed join, bound round
                        # An unchanged sitemap can contain tens of thousands of known slugs.
                        # Reuse their verified IDs in this transaction. Episode access is checked separately.
                        known = (' FROM catalog_links l JOIN catalog_identities c ON c.url=l.url AND c.modified=l.modified '
                                 'JOIN series s ON s.id=c.series_id WHERE l.done=0')
                        db.execute("INSERT OR IGNORE INTO catalog_seen SELECT 'sitemap',s.id" + known)
                        db.execute('UPDATE catalog_links SET done=1 WHERE url IN (SELECT l.url' + known + ')')  # noqa: S608 -- fixed join
                    if partial:
                        db.execute("INSERT OR IGNORE INTO catalog_issues VALUES (?,'sitemap_incomplete')", (source,))
                    db.execute('UPDATE catalog_sources SET done=1,partial=? WHERE source=?', (partial, source))
        except ArchiveError as error:
            if stops_the_step(error):
                raise
            with db:
                if link is None:
                    db.execute("INSERT OR IGNORE INTO catalog_issues VALUES (?,'unreadable')", (source_row[0],))
                    db.execute('UPDATE catalog_sources SET done=1,partial=1 WHERE source=?', (source_row[0],))
                else:
                    db.execute("INSERT OR IGNORE INTO catalog_issues VALUES ('sitemap','series_unresolved')")
                    db.execute('UPDATE catalog_links SET done=2 WHERE url=?', (link[0],))
    pending = bool(db.execute('SELECT 1 FROM catalog_sources WHERE done=0 LIMIT 1').fetchone()
                   or db.execute('SELECT 1 FROM catalog_links WHERE done=0 LIMIT 1').fetchone())
    partial = bool(db.execute('SELECT 1 FROM catalog_sources WHERE partial=1 LIMIT 1').fetchone()
                   or db.execute('SELECT 1 FROM catalog_links WHERE done=2 LIMIT 1').fetchone())
    count = db.execute('SELECT COUNT(DISTINCT id) FROM catalog_seen').fetchone()[0]
    return {'category': CATEGORY, 'catalog_pending': pending, 'boundary_observed': not pending,
            'complete': not pending and not partial, 'observed_series_count': count}
