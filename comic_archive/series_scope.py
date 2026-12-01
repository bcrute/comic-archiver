"""Which recorded series a download looks at.

A site's Free Episodes list is not the reader's own library: it names series that offer free
episodes, whether or not the reader follows them. While the Free episode type is switched
off nothing could be downloaded from a series known only from that list, so the list is not
read and such a series is left out: not checked, not listed and not counted. Nothing is
deleted, and switching Free on brings every one of them back.

The Wait Until Free list is the same kind of list. A series known only from it can give free
episodes and limited unlocks, so it is left out while Free and Limited unlocks are both off.

With Paid / unlocked the only type chosen, a round reads only what names the reader's purchases: the
purchase history on a site that keeps one, the Unlocked list on a site that has one. The reader's own
lists are not read, and a series known only from them is left out. When a purchase history cannot be
read through, the reader's own lists are read as before.

A series is never left out once the reader has something of it or asked for it: a recorded
purchase, a saved episode, or a pick of the series or one of its episodes.
"""
import json

FREE_LIST = 'free_episodes'
WAIT_LIST = 'wait_until_free'
# The reader's own lists. They are left out only while something else names their purchases.
OWN_LISTS = ('subscribed', 'updated', 'recent')
# A site's own list of what the reader unlocked, where it has one; the others keep a purchase history.
PURCHASED_LIST = 'unlocked'
HISTORY_SITES = ('tapas',)
SITE_KEY = 'source_site'
# What checking a series adds to its origins. It says the series was looked at, not where it came from.
CHECK_ORIGINS = frozenset({'sync', 'episode_check', 'partial_series_list'})


def remember_site(db, site):
    """Write down which site this record belongs to, so that it answers for itself wherever it is read."""
    row = db.execute('SELECT value FROM settings WHERE key=?', (SITE_KEY,)).fetchone()
    if row is None or row[0] != site.key:
        with db:
            db.execute('INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (SITE_KEY, site.key))


def _site(db, site):
    """The site given, or the one the record remembers; None for a record no step has run on yet."""
    if site is not None:
        return site
    from . import sites
    row = db.execute('SELECT value FROM settings WHERE key=?', (SITE_KEY,)).fetchone()
    return sites.named(row[0]) if row is not None else None


def keeps_history(site):
    """Whether this site names the reader's purchases in a purchase history a round reads."""
    return site is not None and site.key in HISTORY_SITES


def stand_in(db, site=None):
    """What names the reader's purchases and so stands in for their own lists, while Paid / unlocked is the only
    type chosen: 'list' for a site with an Unlocked list, 'history' for one with a purchase history that can
    still be read through, None otherwise.

    site is the record's site where the caller knows it; a record a step has run on answers for itself. A
    history that ended unread or with entries it could not match does not stand in: the reader's own lists
    are read then."""
    from types import SimpleNamespace
    from .download_selection import TYPES, read, thorough_ownership
    from .models import ArchiveError
    from .purchase_history import pending, state
    chosen = read(db)
    if any(chosen[key] for key in TYPES if key != 'bought'):
        return None
    site = _site(db, site)
    if site is not None and PURCHASED_LIST in site.lists:
        return 'list'
    if site is not None and not keeps_history(site):
        return None
    if thorough_ownership(db):
        return None  # Check the reader's own lists alongside purchase history.
    record = SimpleNamespace(db=db)
    try:
        value = state(record)
    except ArchiveError:
        return None
    if not value:
        return 'history' if site is not None else None
    return 'history' if value['status'] == 'checked' or pending(record) else None


def purchases_only(db, site=None):
    """Whether the purchase history alone says which series a round looks at."""
    return stand_in(db, site) == 'history'


def lists_left_out(db, site=None):
    """The account lists a round does not read under the present episode-type choices; none while Free is on.

    Each list is left out only when no chosen type could come from a series known from it alone: Free Episodes
    gives free episodes, Wait Until Free gives free episodes and limited unlocks. The reader's own lists are
    left out as well while something else names their purchases (stand_in); the Unlocked list never is."""
    from .download_selection import read
    chosen = read(db)
    if chosen['free']:
        return frozenset()
    if chosen['limited']:
        return frozenset({FREE_LIST})
    if stand_in(db, site):
        return frozenset({FREE_LIST, WAIT_LIST, *OWN_LISTS})
    return frozenset({FREE_LIST, WAIT_LIST})


def reads(db, category, site=None):
    """Whether a round reads this account list under the present choices."""
    return (FREE_LIST if category == 'public_catalog' else category) not in lists_left_out(db, site)


def left_out(db):
    """The ids of the recorded series that are out of view now; none while Free is switched on."""
    skipped = lists_left_out(db)
    if not skipped:
        return frozenset()
    if FREE_LIST in skipped:
        skipped = skipped | {'public_catalog'}
    found = set()
    for key, origins in db.execute('SELECT id,provenance FROM series'):
        if not any(name in origins for name in skipped):
            continue
        try:
            names = set(json.loads(origins)) - CHECK_ORIGINS
        except (ValueError, TypeError):
            continue  # Origins that cannot be read do not show the series came from these lists alone.
        if names <= skipped:
            found.add(key)
    if not found:
        return frozenset()
    from .comic_selection import episode_choices, read
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='download_paid_series'").fetchone():
        found.difference_update(row[0] for row in db.execute('SELECT series_id FROM download_paid_series'))
    found.difference_update(row[0] for row in db.execute("SELECT DISTINCT series_id FROM episodes WHERE status='archived'"))
    chosen = read(db)
    if not chosen['default']:
        found.difference_update(chosen['exceptions'])
    found.difference_update(series for series, picked in episode_choices(db).values() if picked)
    return frozenset(found)


def sql(db, column):
    """A condition that keeps the series in view, for a column holding a series id; '1' when none is left out.

    The ids come from the record, where only bounded decimal identifiers are stored; any other is not written out."""
    from .discovery import observed_id
    out = sorted(key for key in left_out(db) if observed_id(key))
    return f"{column} NOT IN ({','.join(repr(key) for key in out)})" if out else '1'
