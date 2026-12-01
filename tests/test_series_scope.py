"""Which recorded series a download looks at while the Free episode type, or Free and Limited unlocks, are switched off."""
from dataclasses import replace
from itertools import product
from pathlib import Path
import tempfile
import unittest

from comic_archive import (comic_selection, dashboard_model, download_selection, episode_index, purchase_history,
                           series_scope, sites)
from comic_archive.inventory import Inventory

WITHOUT_FREE = {'bought': True, 'free': False, 'limited': True, 'unclassified': True}
WITHOUT_BOTH = WITHOUT_FREE | {'limited': False}
ONLY_PAID = WITHOUT_BOTH | {'unclassified': False}
EVERY_LIST = {'subscribed', 'updated', 'recent', 'free_episodes', 'wait_until_free'}
TAPAS = sites.named('tapas')


def episode(key, mark):
    return {'id': key, 'title': 'Episode ' + key, 'order': int(key) % 10, 'access_state': mark}


class SeriesScopeTests(unittest.TestCase):
    """Ten series: two the reader follows, five the site only offers free episodes of, one of those five
    that the purchase history named as well, and two from the Wait Until Free list (one also offered free)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'Library'
        with Inventory(self.root) as inventory:
            inventory.observe('10', 'Followed', [], 'subscribed')
            for origin in ('subscribed', 'free_episodes'):
                inventory.observe('11', 'Followed and offered free', [], origin)
            inventory.observe('20', 'Offered free', [], 'free_episodes')
            for origin in ('free_episodes', 'episode_check', 'sync'):
                inventory.observe('21', 'Offered free and checked', [episode('211', TAPAS.free)], origin)
            inventory.observe('22', 'Offered free, one episode bought',
                              [episode('221', TAPAS.free), episode('222', TAPAS.unlocked)], 'free_episodes')
            inventory.observe('23', 'Offered free, one episode saved', [episode('231', TAPAS.free)], 'free_episodes')
            inventory.mark('231', 'archived')
            for origin in ('free_episodes', 'transaction_history'):
                inventory.observe('24', 'Offered free and in the purchase history', [], origin)
            inventory.observe('25', 'Offered free, another', [episode('251', TAPAS.free)], 'free_episodes')
            inventory.observe('30', 'Waiting until free', [], 'wait_until_free')
            for origin in ('free_episodes', 'wait_until_free'):
                inventory.observe('31', 'Waiting until free and offered free', [], origin)

    def types(self, value):
        with Inventory(self.root) as inventory:
            download_selection.save(inventory.db, value)

    def left_out(self):
        with Inventory(self.root, read_only=True) as inventory:
            return set(series_scope.left_out(inventory.db))

    def listed(self):
        ids, offset = [], 0
        while offset is not None:
            page = episode_index.page(self.root, offset=offset, limit=3)
            ids += [item['id'] for item in page['items']]
            offset = page['next_offset']
        return ids

    def test_with_free_chosen_every_series_is_in_view_and_the_free_list_is_read(self):
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(series_scope.left_out(inventory.db), frozenset())
            self.assertTrue(all(series_scope.reads(inventory.db, name) for name in TAPAS.lists))
            self.assertEqual(series_scope.sql(inventory.db, 's.id'), '1')
        self.assertEqual(sorted(self.listed()), ['10', '11', '20', '21', '22', '23', '24', '25', '30', '31'])
        # Limited unlocks alone decides nothing: a series waiting until free can still give free episodes.
        self.types(WITHOUT_FREE | {'free': True, 'limited': False})
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(series_scope.left_out(inventory.db), frozenset())
            self.assertEqual(series_scope.lists_left_out(inventory.db), frozenset())
            self.assertEqual(inventory.status()['lists_left_out'], [])

    def test_each_valid_type_combination_reads_the_expected_sources_after_reopening(self):
        for site in (TAPAS, sites.named('webtoon'), sites.named('tappytoon')):
            with Inventory(self.root) as inventory:
                series_scope.remember_site(inventory.db, site)
            for flags in product((False, True), repeat=4):
                if not any(flags):
                    continue
                bought, free, limited, unknown = flags
                with self.subTest(site=site.key, flags=flags):
                    self.types(dict(zip(('bought', 'free', 'limited', 'unclassified'), flags, strict=True)))
                    only_paid = bought and not (free or limited or unknown)
                    if only_paid:
                        expected = ['subscribed', 'updated', 'recent'] if site == TAPAS else ['unlocked']
                    else:
                        expected = [category for category in site.lists
                                    if (category != 'free_episodes' or free)
                                    and (category != 'wait_until_free' or free or limited)]
                    with Inventory(self.root, read_only=True) as inventory:
                        actual = [category for category in site.lists if series_scope.reads(inventory.db, category)]
                        self.assertEqual(actual, expected)
                        self.assertFalse(series_scope.purchases_only(inventory.db))

    def test_without_free_only_a_series_known_from_the_free_list_alone_is_left_out(self):
        self.types(WITHOUT_FREE)
        # Followed, bought from, saved from and named by the purchase history all stay; a check adds no origin.
        # With Limited unlocks chosen the Wait Until Free list is read, and whatever is on it stays.
        self.assertEqual(self.left_out(), {'20', '21', '25'})
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual([name for name in TAPAS.lists if not series_scope.reads(inventory.db, name)], ['free_episodes'])
            self.assertEqual(series_scope.sql(inventory.db, 's.id'), "s.id NOT IN ('20','21','25')")
            self.assertEqual(inventory.status()['lists_left_out'], ['free_episodes'])
        # Only the Free type decides it.
        self.types(WITHOUT_FREE | {'free': True, 'bought': False, 'limited': False, 'unclassified': False})
        self.assertEqual(self.left_out(), set())

    def test_without_free_and_limited_unlocks_the_wait_until_free_list_is_left_out_as_well(self):
        self.types(WITHOUT_BOTH)
        # Known only from the two lists, singly or together; a series followed as well stays.
        self.assertEqual(self.left_out(), {'20', '21', '25', '30', '31'})
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual([name for name in TAPAS.lists if not series_scope.reads(inventory.db, name)],
                             ['free_episodes', 'wait_until_free'])
            status = inventory.status()
        self.assertEqual((status['lists_left_out'], status['listed_series_count']), (['free_episodes', 'wait_until_free'], 5))
        self.assertEqual(dashboard_model.series_left_out(status), 'Not shown while Free and Limited unlocks are off: '
                         "5 series known only from the site's free listings, public catalog or Wait Until Free.")
        self.assertEqual(sorted(self.listed()), ['10', '11', '22', '23', '24'])
        # Limited unlocks chosen again: the series waiting until free come back, the free-only ones do not.
        self.types(WITHOUT_FREE)
        self.assertEqual(self.left_out(), {'20', '21', '25'})
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(dashboard_model.series_left_out(inventory.status()),
                             "Not shown while Free is off: 3 series known only from the site's free listings or public catalog.")

    def history(self, status, **more):
        with Inventory(self.root) as inventory:
            purchase_history.save(inventory, {'version': 1, 'binding': 'a' * 64, 'round': 'round', 'status': status,
                                              'pages': 1, 'discovered': 1, 'unresolved': 0, 'cursor': None, **more})

    def skipped(self, site=None):
        with Inventory(self.root, read_only=True) as inventory:
            return set(series_scope.lists_left_out(inventory.db, site))

    def test_with_only_paid_chosen_the_purchase_history_stands_in_for_every_list(self):
        self.types(ONLY_PAID | {'thorough_ownership': False})
        # A record no step has run on does not say which site it is; the round, which knows, does.
        self.assertEqual(self.skipped(), {'free_episodes', 'wait_until_free'})
        self.assertEqual(self.skipped(site=TAPAS), EVERY_LIST)
        self.assertEqual(self.left_out(), {'20', '21', '25', '30', '31'})
        for status in ('pending', 'checked'):
            self.history(status)
            self.assertEqual(self.skipped(), EVERY_LIST, status)
            # Bought from, saved from and named by the history stay; a followed series with no purchase does not.
            self.assertEqual(self.left_out(), {'10', '11', '20', '21', '25', '30', '31'}, status)
        with Inventory(self.root) as inventory:
            self.assertFalse(any(series_scope.reads(inventory.db, name) for name in TAPAS.lists))
            self.assertTrue(series_scope.purchases_only(inventory.db))
            status = inventory.status()
            self.assertEqual(sorted(row['id'] for row in inventory.scan_candidates(all_series=True)), ['22', '23', '24'])
        self.assertEqual((status['lists_left_out'], status['listed_series_count']), (sorted(EVERY_LIST), 3))
        self.assertEqual(dashboard_model.series_left_out(status), 'Not shown while only Paid / unlocked is on: '
                         '7 series from your lists that are not among your purchases.')
        self.assertEqual(sorted(self.listed()), ['22', '23', '24'])
        # Any other type chosen, and the reader's own lists are read again.
        for more in ('unclassified', 'limited', 'free'):
            self.types(ONLY_PAID | {more: True})
            self.assertFalse(self.skipped() & {'subscribed', 'updated', 'recent'}, more)
            self.assertFalse(self.left_out() & {'10', '11'}, more)

    def test_broader_scan_recovers_a_permanent_unlock_missing_from_tapas_history(self):
        self.history('checked')
        self.types(ONLY_PAID | {'thorough_ownership': False})
        self.assertNotIn('10', self.listed())  # Only known from Subscribed so far.
        self.types(ONLY_PAID | {'thorough_ownership': True})
        self.assertEqual(self.skipped(site=TAPAS), {'free_episodes', 'wait_until_free'})
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(download_selection.read(inventory.db), ONLY_PAID)
            self.assertEqual(series_scope.stand_in(inventory.db, sites.named('webtoon')), 'list')
        self.assertIn('10', self.listed())
        with Inventory(self.root) as inventory:
            inventory.observe('10', 'Followed', [episode('101', TAPAS.unlocked), episode('102', TAPAS.free)], 'sync')
        self.types(ONLY_PAID | {'thorough_ownership': False})
        self.assertNotIn('11', self.listed())
        self.assertIn('10', self.listed())
        with Inventory(self.root, read_only=True) as inventory:
            self.assertTrue(download_selection.selected(inventory.db, '101'))
            self.assertTrue(download_selection.selected(inventory.db, '102'))
            self.assertFalse(download_selection.selected(inventory.db, '211'))  # Unrelated free series.

    def test_a_purchase_history_that_was_not_read_through_does_not_stand_in_for_the_readers_own_lists(self):
        self.types(ONLY_PAID | {'thorough_ownership': False})
        for code in ('history_continuation_unverified', 'history_association_unresolved', 'history_reader_unavailable'):
            self.history('partial', code=code)
            self.assertEqual(self.skipped(), {'free_episodes', 'wait_until_free'}, code)
            self.assertEqual(self.skipped(site=TAPAS), {'free_episodes', 'wait_until_free'}, code)
            self.assertEqual(self.left_out(), {'20', '21', '25', '30', '31'}, code)
        # A page that is to be asked for once more has not ended the history.
        self.history('partial', code='history_rows_unverified')
        self.assertEqual(self.skipped(), EVERY_LIST)
        self.history('partial', code='history_rows_unverified', page_retry_exhausted=True)
        self.assertEqual(self.skipped(), {'free_episodes', 'wait_until_free'})
        # Progress that cannot be read is no purchase history to rely on.
        with Inventory(self.root) as inventory:
            inventory.db.execute('UPDATE settings SET value=? WHERE key=?', ('broken', purchase_history.KEY))
            inventory.db.commit()
        self.assertEqual(self.skipped(site=TAPAS), {'free_episodes', 'wait_until_free'})

    def test_with_only_paid_chosen_a_site_with_an_unlocked_list_is_read_from_that_list_alone(self):
        with Inventory(self.root) as inventory:
            inventory.observe('40', 'Unlocked', [], 'unlocked')
            for origin in ('subscribed', 'unlocked'):
                inventory.observe('41', 'Followed and unlocked', [], origin)
        self.types(ONLY_PAID)
        for name in ('webtoon', 'tappytoon'):
            site = sites.named(name)
            self.assertEqual(self.skipped(site=site), EVERY_LIST, name)
            with Inventory(self.root, read_only=True) as inventory:
                self.assertEqual([c for c in site.lists if series_scope.reads(inventory.db, c, site)], ['unlocked'], name)
                self.assertEqual(series_scope.stand_in(inventory.db, site), 'list', name)
                self.assertFalse(series_scope.purchases_only(inventory.db, site), name)
        # A site with neither an Unlocked list nor a purchase history has nothing to stand in for its lists.
        without_purchase_source = replace(sites.named('webtoon'), lists=('subscribed',))
        for thorough in (False, True):
            with self.subTest(thorough=thorough):
                self.types(ONLY_PAID | {'thorough_ownership': thorough})
                self.assertEqual(self.skipped(site=without_purchase_source), {'free_episodes', 'wait_until_free'})
        # Until a step has run on it the record does not say which site it is; afterwards it answers for itself.
        self.assertEqual(self.skipped(), {'free_episodes', 'wait_until_free'})
        with Inventory(self.root) as inventory:
            series_scope.remember_site(inventory.db, sites.named('webtoon'))
        self.assertEqual(self.skipped(), EVERY_LIST)
        # On the Unlocked list, bought from, saved from or named by a purchase history: these stay.
        self.assertEqual(self.left_out(), {'10', '11', '20', '21', '25', '30', '31'})
        with Inventory(self.root, read_only=True) as inventory:
            status = inventory.status()
        self.assertEqual(status['listed_series_count'], 5)
        self.assertEqual(dashboard_model.series_left_out(status), 'Not shown while only Paid / unlocked is on: '
                         '7 series from your lists that are not among your purchases.')
        self.assertEqual(sorted(self.listed()), ['22', '23', '24', '40', '41'])
        # A purchase history is nothing to a site that keeps none.
        self.history('partial', code='history_continuation_unverified')
        self.assertEqual(self.skipped(), EVERY_LIST)
        # The site remembered last is the record's: on Tapas that unread history sends the round to the lists.
        with Inventory(self.root) as inventory:
            series_scope.remember_site(inventory.db, TAPAS)
        self.assertEqual(self.skipped(), {'free_episodes', 'wait_until_free'})
        with Inventory(self.root) as inventory:
            series_scope.remember_site(inventory.db, sites.named('tappytoon'))
        self.assertEqual(self.skipped(), EVERY_LIST)
        self.types(ONLY_PAID | {'unclassified': True})
        self.assertEqual(self.skipped(), {'free_episodes', 'wait_until_free'})

    def test_a_series_or_an_episode_the_reader_picked_is_never_left_out(self):
        self.types(WITHOUT_FREE)
        with Inventory(self.root) as inventory:
            # Unchecked while every series is chosen by default is not a pick.
            comic_selection.change(inventory.db, False, '20')
            self.assertEqual(set(series_scope.left_out(inventory.db)), {'20', '21', '25'})
            comic_selection.change(inventory.db, False)
            comic_selection.change(inventory.db, True, '20')
            self.assertEqual(set(series_scope.left_out(inventory.db)), {'21', '25'})
            comic_selection.change_episode(inventory.db, True, '21', '211')
            self.assertEqual(set(series_scope.left_out(inventory.db)), {'25'})
            # An episode unchecked one by one is not a pick either.
            comic_selection.change_episode(inventory.db, False, '25', '251')
            self.assertEqual(set(series_scope.left_out(inventory.db)), {'25'})

    def test_a_left_out_series_is_not_checked_counted_or_listed_and_comes_back_with_free(self):
        def seen():
            with Inventory(self.root) as inventory:
                candidates = [row['id'] for row in inventory.scan_candidates(all_series=True)]
                chosen = [row['id'] for row in inventory.scan_candidates()]
                status, everything = inventory.status(), inventory.status(all_series=True)
            self.assertEqual(sorted(candidates), sorted(chosen))
            self.assertEqual(status['scan_remaining_series_count'], len(chosen))
            self.assertEqual(everything['scan_remaining_series_count'], len(candidates))
            self.assertEqual(status['series_without_scan_checkpoint_count'], len(chosen))
            self.assertEqual(status['scan_freshness']['never_checked'], len(chosen))
            return (sorted(candidates), status['series_count'], status['listed_series_count'],
                    status['selected_series_count'], dashboard_model.series_choice(status, 'on'))

        everything = ['10', '11', '20', '21', '22', '23', '24', '25', '30', '31']
        self.assertEqual(seen(), (everything, 10, 10, 10, 'Chosen to download: all 10 series in your lists'))
        self.types(WITHOUT_FREE)
        in_view = ['10', '11', '22', '23', '24', '30', '31']
        self.assertEqual(seen(), (in_view, 10, 7, 7, 'Chosen to download: all 7 series in your lists'))
        self.assertEqual(sorted(self.listed()), in_view)
        self.assertEqual(len(self.listed()), 7)
        # One of those in view unchecked: counted among the listed, not among the chosen.
        with Inventory(self.root) as inventory:
            comic_selection.change(inventory.db, False, '10')
            status = inventory.status()
        self.assertEqual((status['listed_series_count'], status['selected_series_count']), (7, 6))
        self.assertEqual(dashboard_model.series_choice(status, 'mixed'), 'Chosen to download: 6 of 7 series in your lists')
        with Inventory(self.root) as inventory:
            comic_selection.change(inventory.db, True, '10')
        self.types(dict.fromkeys(download_selection.TYPES, True))
        self.assertEqual(seen(), (everything, 10, 10, 10, 'Chosen to download: all 10 series in your lists'))
        self.assertEqual(sorted(self.listed()), everything)

    def test_a_check_that_failed_on_a_left_out_series_does_not_hold_the_round(self):
        with Inventory(self.root) as inventory:
            inventory.record_series_unavailable('20', 404)
            inventory.record_series_unavailable('10', 410)
            self.assertEqual([gap['source_series_id'] for gap in inventory.scan_gaps(all_series=True)], ['10', '20'])
        self.types(WITHOUT_FREE)
        with Inventory(self.root, read_only=True) as inventory:
            for everything in (True, False):
                self.assertEqual([gap['source_series_id'] for gap in inventory.scan_gaps(all_series=everything)], ['10'])
            self.assertEqual(inventory.status()['series_scan_gap_count'], 1)

    def test_partial_series_checks_on_skipped_lists_do_not_expand_paid_only_scope(self):
        site = sites.named('tappytoon')
        with Inventory(self.root) as inventory:
            series_scope.remember_site(inventory.db, site)
            for key in ('51', '52', '53'):
                inventory.observe(key, 'A series', [], 'recent')
                inventory.observe(key, 'A series', [], 'partial_series_list')
            inventory.observe('52', 'A series', [], 'unlocked')
            inventory.observe('53', 'A series', [episode('531', site.unlocked)], 'partial_series_list')
        self.types(ONLY_PAID)
        self.assertIn('51', self.left_out())
        self.assertNotIn('51', self.listed())
        for key in ('52', '53'):
            self.assertIn(key, self.listed())
        self.types(ONLY_PAID | {'unclassified': True})
        self.assertIn('51', self.listed())

    def test_origins_that_cannot_be_read_do_not_leave_a_series_out(self):
        self.types(WITHOUT_FREE)
        with Inventory(self.root) as inventory:
            inventory.db.execute("UPDATE series SET provenance='free_episodes, not a list' WHERE id='20'")
            inventory.db.commit()
            self.assertEqual(set(series_scope.left_out(inventory.db)), {'21', '25'})

    def test_a_status_without_the_count_of_listed_series_counts_them_all(self):
        self.assertEqual(dashboard_model.series_choice({'series_count': 8, 'selected_series_count': 8}, 'on'),
                         'Chosen to download: all 8 series in your lists')
        self.assertEqual(dashboard_model.series_choice({'series_count': 8, 'listed_series_count': 5,
                                                        'selected_series_count': 5}, 'on'),
                         'Chosen to download: all 5 series in your lists')


if __name__ == '__main__':
    unittest.main()
