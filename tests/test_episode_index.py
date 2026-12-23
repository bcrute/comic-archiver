"""The episode indicator reads recorded state without touching acquisitions or archives."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from comic_archive.episode_index import page
from comic_archive.inventory import Inventory
from comic_archive.models import ArchiveError


class EpisodeIndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'Library'

    def seed(self):
        with Inventory(self.root) as inventory:
            inventory.observe('42', 'Series', [
                {'id': str(80 + number), 'title': f'Episode {number}', 'order': 5 if number == 3 else number,
                 'access_state': 'tapas_free' if number == 1 else 'unavailable_or_unverified'}
                for number in range(1, 4)], 'fixture')
            inventory.mark('81', 'archived')
            inventory.mark('82', 'downloading')
            inventory.observe('43', 'Unenumerated series', [], 'fixture')

    def test_uninitialized_library_stays_uninitialized(self):
        self.assertEqual(page(self.root), {'eligible': 0, 'matched': 0, 'initialized': False, 'items': [], 'next_offset': None,
                                          'comic_selection': {'default': True, 'exceptions': []}})
        self.assertFalse(self.root.exists())

    def test_records_include_saved_pending_unavailable_and_unenumerated_series(self):
        self.seed()
        with patch('comic_archive.archive.episode_archives', side_effect=AssertionError('No archive scan')), \
                patch('comic_archive.transport.Transport.get', side_effect=AssertionError('No provider request')):
            listing = page(self.root)
            self.assertEqual(listing['items'], [
                {'id': '42', 'title': 'Series', 'episodes': 3, 'saved': 1, 'formats': [],
                 'access_kinds': ['free', 'unclassified'], 'selected': True, 'mixed': False},
                {'id': '43', 'title': 'Unenumerated series', 'episodes': 0, 'saved': 0, 'formats': [],
                 'access_kinds': [], 'selected': True, 'mixed': False}])
            episodes = page(self.root, '42')['items']
        self.assertEqual([row['status'] for row in episodes], ['archived', 'downloading', 'unavailable'])
        self.assertEqual([row['episode_number'] for row in episodes], [1, 2, 5])
        self.assertTrue(all(row['selected'] for row in episodes))
        self.assertTrue(all('archive_path' not in row and 'source_url' not in row for row in episodes))
        # Opening an Inventory writer would reset this downloading row. This view must not.
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.db.execute("SELECT status FROM episodes WHERE id='82'").fetchone()[0], 'downloading')
            self.assertEqual(inventory.db.execute('SELECT COUNT(*) FROM observations').fetchone()[0], 3)

    def test_same_title_distinct_ids_keep_recorded_formats_and_access_separate(self):
        self.seed()
        with Inventory(self.root) as inventory:
            inventory.observe('44', 'Series', [
                {'id': '90', 'title': 'Chapter', 'order': 1, 'access_state': 'tapas_unlocked',
                 'access_expires_at': '2000-01-01T00:00:00+00:00'}], 'fixture')
            inventory.db.execute("UPDATE episodes SET archive_path='private/comic.CBZ' WHERE id='81'")
            inventory.db.execute("UPDATE episodes SET archive_path='private/novel.epub' WHERE id='90'")
            inventory.db.commit()
        # These paths intentionally do not exist; the view must use recorded metadata only.
        rows = [row for row in page(self.root)['items'] if row['title'] == 'Series']
        self.assertEqual([row['id'] for row in rows], ['42', '44'])
        self.assertEqual([row['formats'] for row in rows], [['CBZ'], ['EPUB']])
        self.assertEqual(rows[1]['access_kinds'], ['limited'])
        chapter = page(self.root, '44')['items'][0]
        self.assertEqual((chapter['format'], chapter['access_kind']), ('EPUB', 'limited'))
        self.assertNotIn('archive_path', chapter)

    def test_saved_only_view_keeps_archives_and_leaves_episode_inventory_intact(self):
        self.seed()
        series = page(self.root, limit=1, saved_only=True)
        self.assertIsNone(series['next_offset'])
        self.assertEqual([(row['id'], row['saved']) for row in series['items']], [('42', 1)])
        self.assertEqual([row['id'] for row in page(self.root, '42', saved_only=True)['items']], ['81'])
        self.assertEqual(len(page(self.root, '42')['items']), 3)

    def test_pagination_is_bounded_and_does_not_invent_or_duplicate_episodes(self):
        self.seed()
        first = page(self.root, '42', limit=2)
        second = page(self.root, '42', offset=first['next_offset'], limit=2)
        self.assertEqual([row['id'] for row in first['items'] + second['items']], ['81', '82', '83'])
        self.assertIsNone(second['next_offset'])
        first_series = page(self.root, limit=1)
        self.assertEqual(first_series['next_offset'], 1)
        self.assertEqual(page(self.root, offset=1, limit=1)['items'][0]['id'], '43')

    def test_unknown_series_and_invalid_page_arguments_cannot_query_arbitrary_content(self):
        self.seed()
        for options in ({'series_id': '../secret'}, {'series_id': '99'}, {'offset': True},
                        {'offset': -1}, {'limit': 201}, {'limit': 0}, {'series_id': 42}):
            with self.subTest(options=options), self.assertRaises(ArchiveError):
                page(self.root, **options)

    def test_symlinked_inventory_is_refused(self):
        self.seed()
        database = self.root / '.archive-state' / 'inventory.sqlite3'
        target = database.with_name('retained.sqlite3')
        database.rename(target)
        database.symlink_to(target)
        with self.assertRaises(ArchiveError):
            page(self.root)

    def test_literal_search_initial_and_scope(self):
        self.seed()
        with Inventory(self.root) as inventory:
            for index, title in enumerate(["Villain’s Return", "Cafe\u0301 %_[]", "“Moon” River", "The Moon", "7 Days", "月", "★ Star", "River Moon"]):
                inventory.observe(str(100 + index), title, [], 'fixture')
        for query, initial, ids in [
                ("villains", "", ["100"]), ("  CAFE   %_[]", "", ["101"]), ("%", "", ["101"]),
                ("river", "M", ["102"]), ("moon", "T", ["103"]), ("", "0-9", ["104"]),
                ("", "other", ["106", "105"]), ("Moon", "R", ["107"])]:
            with self.subTest(query=query, initial=initial):
                result = page(self.root, query=query, initial=initial)
                self.assertEqual([row['id'] for row in result['items']], ids)
                self.assertEqual((result['matched'], result['eligible']), (len(ids), 10))
        result = page(self.root, query='moon', saved_only=True)
        self.assertEqual((result['matched'], result['eligible']), (0, 1))
        for bad in [dict(query='a' * 201), dict(query=None), dict(order=[]), dict(initial='AA'), dict(series_id='42', query='x')]:
            with self.assertRaises(ArchiveError):
                page(self.root, **bad)

    def test_large_inventory_orders_before_paging_and_summarizes_only_matches(self):
        from time import perf_counter

        with Inventory(self.root) as inventory:
            inventory.db.executemany("INSERT INTO series VALUES(?,?,'fixture','','')", (
                (str(n), 'Zebra' if n >= 1799 else f'Book {n}') for n in range(1000, 2000)))
            inventory.db.executemany("""INSERT INTO episodes(id,series_id,title,access_state,observed_at,status)
                VALUES(?,?,'Episode','tapas_free','','queued')""",
                ((str(n), str(1000 + n // 80)) for n in range(80000)))
            inventory.db.commit()
        with patch('comic_archive.transport.Transport.get', side_effect=AssertionError('No provider request')):
            for order in ('asc', 'desc'):
                start = perf_counter()
                first = page(self.root, order=order, query='zebra')
                print('Series page seconds', order, perf_counter() - start)
                self.assertEqual((first['matched'], first['eligible'], first['next_offset']), (201, 1000, 200))
                last = page(self.root, order=order, query='zebra', offset=200)
                self.assertEqual([item['id'] for item in first['items'] + last['items']], list(map(str, range(1799, 2000))))
                self.assertIsNone(last['next_offset'])
        self.assertEqual(page(self.root, order='desc')['items'][0]['id'], '1799')
