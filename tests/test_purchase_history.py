"""Durable discovery uses synthetic account records, never account traffic.

Indexed response contract observed on the normal pager and its public handler:
https://us-a.tapas.io/resources/js/tapas.min.47e0a69d33.js (9 November 2026).
Fixtures reproduce data.body and pagination.index/has_next without account data.
These tests exercise that contract; they do not prove all purchases are listed.
"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from comic_archive import download_control, purchase_history, tapas_catalog
from comic_archive.errors import AuthenticationError, MetadataError, RunLimit
from comic_archive.inventory import Inventory
from comic_archive.adapters.tapas import TapasAdapter
from comic_archive.models import ArchiveError


class PurchaseHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'Library'
        self.first = 'https://tapas.io/series/first'
        self.older = 'https://tapas.io/series/older'
        self.cursor = {'contract': 'tapas-transactions-index-v1', 'index': 1}
        self.identities = {self.first: {'source_series_id': '1', 'title': 'First'},
                           self.older: {'source_series_id': '2', 'title': 'Older'}}
        self.adapter = SimpleNamespace(purchase_history_page=Mock(),
                                       purchase_series_identity=Mock(side_effect=lambda url: self.identities.get(url)))

    def page(self, links, records, *, cursor=None, boundary=False, index=0):
        return {'authenticated': True, 'scope_verified': True, 'links': links, 'record_ids': records,
                'next_cursor': cursor, 'boundary_verified': boundary, 'page_identity': f'index:{index}'}

    def store(self):
        inventory = Inventory(self.root)
        inventory.bind_account('synthetic-account')
        return inventory

    started = '2025-05-01T12:00:00+00:00'

    def checked_series(self, inventory, key='1', link=None, access='tapas_unlocked'):
        inventory.begin_scan_cycle()
        inventory.observe(key, 'Fixture', [dict(id=key+'0', title='Episode', order=1, access_state=access)], 'sync')
        inventory.record_series_scan(key)
        tapas_catalog.remember_list_link(inventory.db, self.started, link or self.first, key)

    def old_page(self, *links):
        return self.page(list(links or [self.first]), ['old'], boundary=True) | {'predates_round': True}

    def test_dated_purchase_retains_verified_scan_and_provenance_across_restart(self):
        self.adapter.purchase_history_page.return_value = self.old_page(self.first, self.older)
        with self.store() as inventory:
            self.checked_series(inventory)
            self.checked_series(inventory, '2', self.older + '/info')
            with self.assertLogs('comic_archive.download', 'INFO') as logs:
                result = purchase_history.reconcile(self.adapter, inventory, self.started, lambda: None, links=1)
            self.assertEqual(result['status'], 'pending')
            self.assertIn('list_matches=1 series_checks_reused=1', ' '.join(logs.output))
            self.assertNotIn(self.first, ' '.join(logs.output))
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, self.started, lambda: None, links=1)
            self.assertEqual((result['status'], result['discovered'], result['series_added']), ('checked', 2, 0))
            self.assertEqual(inventory.scan_candidates(all_series=True), [])
            self.assertEqual(inventory.db.execute(
                "SELECT COUNT(*) FROM series WHERE provenance LIKE '%transaction_history%'").fetchone()[0], 2)
            self.assertEqual(len(inventory.pending()), 2)
        self.adapter.purchase_history_page.assert_called_once()
        self.adapter.purchase_series_identity.assert_not_called()

    def test_recent_or_uncertain_history_reopens_a_previously_retained_series_once(self):
        self.adapter.purchase_history_page.side_effect = [
            self.page([self.first], ['old'], cursor=self.cursor) | {'predates_round': True},
            self.page([self.first], ['recent'], index=1, cursor=self.cursor | {'index': 2}),
            self.page([self.first], ['other'], index=2, boundary=True)]
        with self.store() as inventory:
            self.checked_series(inventory)
            def step():
                return purchase_history.reconcile(self.adapter, inventory, self.started, lambda: None, pages=1)
            step()
            self.assertEqual(inventory.scan_candidates(), [])
            self.assertEqual(step()['discovered'], 1)
            self.assertEqual([s['id'] for s in inventory.scan_candidates()], ['1'])
            inventory.record_series_scan('1')
            self.assertEqual(step()['links_processed'], 0)
            self.assertEqual(inventory.scan_candidates(), [])
            self.adapter.purchase_series_identity.assert_not_called()

    def test_old_history_cannot_hide_missing_access_an_earlier_scan_or_a_gap(self):
        for condition in ('free', 'expired', 'old_scan', 'old_access', 'gap', 'denied', 'retry', 'new_cycle'):
            with self.subTest(condition=condition), tempfile.TemporaryDirectory() as folder, Inventory(folder) as inventory:
                inventory.bind_account('synthetic-account')
                self.checked_series(inventory, access='tapas_free' if condition == 'free' else 'tapas_unlocked')
                if condition == 'expired':
                    inventory.db.execute("INSERT INTO episode_expirations VALUES ('10','2025-01-01T00:00:00Z')")
                if condition == 'old_scan':
                    inventory.db.execute("UPDATE series_scans SET observed_at='2024-01-01T00:00:00Z'")
                if condition == 'old_access':
                    inventory.db.execute("UPDATE episodes SET observed_at='2024-01-01T00:00:00Z'")
                if condition == 'gap':
                    inventory.record_scan_gap('1', 1, 2)
                if condition == 'denied':
                    inventory.db.execute("UPDATE episodes SET status='unavailable', error_code='access_denied'")
                if condition == 'new_cycle':
                    inventory.db.execute("UPDATE settings SET value='2099-01-01T00:00:00Z' WHERE key='scan_cycle_started'")
                self.adapter.purchase_history_page.return_value = self.old_page()
                self.adapter.purchase_series_identity.reset_mock()
                purchase_history.reconcile(self.adapter, inventory, self.started, lambda: None,
                                           retry='a' * 24 if condition == 'retry' else None)
                self.assertIsNone(inventory.db.execute('SELECT 1 FROM series_scans').fetchone())
                if condition == 'retry':
                    self.adapter.purchase_series_identity.assert_called_once_with(self.first)
                    self.assertEqual(len(purchase_history.retry_series(inventory, list_only=True)), 1)
                else:
                    self.adapter.purchase_series_identity.assert_not_called()

    def test_stale_or_conflicting_list_ids_use_the_normal_resolver(self):
        for conflict in (True, False):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as folder, Inventory(folder) as inventory:
                inventory.bind_account('synthetic-account')
                self.checked_series(inventory)
                # Both series exist. A join on the ID alone cannot rule out the stale mapping.
                self.checked_series(inventory, '2', self.older)
                tapas_catalog.remember_list_link(inventory.db, self.started if conflict else 'other', self.first, '2')
                self.adapter.purchase_history_page.return_value = self.old_page()
                self.adapter.purchase_series_identity.reset_mock()
                purchase_history.reconcile(self.adapter, inventory, self.started, lambda: None)
                self.adapter.purchase_series_identity.assert_called_once_with(self.first)
                self.assertEqual([r['id'] for r in inventory.scan_candidates()], ['1'])

    def test_upgraded_inbox_has_no_timing_evidence_for_pending_links(self):
        with self.store() as inventory:
            self.checked_series(inventory)
            inventory.db.execute('CREATE TABLE purchase_history_links (binding TEXT NOT NULL, url TEXT NOT NULL, '
                                 'resolved INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(binding,url))')
            inventory.db.execute("INSERT INTO purchase_history_links SELECT value,?,0 FROM settings WHERE key='account_binding'",
                                 (self.first,))
            self.adapter.purchase_history_page.return_value = self.old_page()
            purchase_history.reconcile(self.adapter, inventory, self.started, lambda: None)
            self.assertEqual([r['id'] for r in inventory.scan_candidates()], ['1'])

    def test_old_series_absent_from_lists_is_retained_across_workers(self):
        self.adapter.purchase_history_page.return_value = self.page([self.first], ['a'], cursor=self.cursor)
        with self.store() as inventory:
            first = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.assertEqual(first['status'], 'pending')
            self.assertEqual(first['series_added'], 1)
        self.adapter.purchase_history_page.return_value = self.page([self.older], ['b'], boundary=True, index=1)
        with self.store() as inventory:
            second = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.adapter.purchase_history_page.assert_called_with(self.cursor)
            self.assertEqual(second['status'], 'checked')
            self.assertEqual([row[0] for row in inventory.db.execute('SELECT id FROM series ORDER BY id')], ['1', '2'])
            self.assertIn('transaction_history', inventory.db.execute('SELECT provenance FROM series WHERE id=?', ('2',)).fetchone()[0])
            self.assertTrue(download_control.progressed({'refresh': {'purchase_history': second}}))

    def test_explicit_retry_resumes_verified_cursor_and_reopens_only_unresolved_work(self):
        self.adapter.purchase_history_page.side_effect = [
            self.page([self.first], ['a'], cursor=self.cursor), None, None,
            self.page([self.older], ['b'], index=1, boundary=True)]
        with self.store() as inventory:
            for _ in range(3):
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.assertFalse(purchase_history.pending(inventory))
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None,
                                                retry='a' * 24)
            self.assertEqual(result['status'], 'checked')
            self.assertEqual(purchase_history.retry_series(inventory, list_only=False), [{'id':'2','title':'Older'}])
            self.assertEqual(self.adapter.purchase_history_page.call_args.args, (self.cursor,))
            from comic_archive import comic_selection
            inventory.observe('2', 'Older', [dict(id='2001', title='Chosen', order=1, access_state='tapas_free')], 'recent')
            comic_selection.change(inventory.db, False, '2')
            self.assertEqual(purchase_history.retry_series(inventory, list_only=False), [])
            comic_selection.change_episode(inventory.db, True, '2', '2001')
            self.assertEqual([row['id'] for row in purchase_history.retry_series(inventory, list_only=False)], ['2'])
        with self.store() as inventory:
            purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, retry='a' * 24)
            self.assertEqual(self.adapter.purchase_history_page.call_count, 4)

    def test_crash_after_page_commit_resumes_inbox_without_refetch(self):
        self.adapter.purchase_history_page.return_value = self.page([self.older], ['a'], boundary=True)
        self.adapter.purchase_series_identity.side_effect = RunLimit('synthetic interruption')
        with self.store() as inventory:
            with self.assertRaises(RunLimit):
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertTrue(purchase_history.pending(inventory))
        self.adapter.purchase_history_page.reset_mock()
        self.adapter.purchase_series_identity.side_effect = lambda url: self.identities[url]
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual(result['status'], 'checked')
            self.adapter.purchase_history_page.assert_not_called()
            self.assertEqual(result['links_processed'], 1)

    def test_same_series_on_distinct_pages_does_not_end_discovery(self):
        self.adapter.purchase_history_page.side_effect = [self.page([self.first], ['a'], cursor=self.cursor),
                                                         self.page([self.first], ['b'], boundary=True, index=1)]
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=2)
            self.assertEqual((result['status'], result['pages']), ('checked', 2))
            self.assertEqual(self.adapter.purchase_series_identity.call_count, 1)

    def test_repeated_page_is_partial_and_preserves_candidates(self):
        self.adapter.purchase_history_page.return_value = self.page([self.first], ['a'], cursor=self.cursor)
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=2)
            self.assertEqual((result['status'], result['code']), ('partial', 'history_page_repeated'))
            self.assertEqual(inventory.db.execute('SELECT COUNT(*) FROM series').fetchone()[0], 1)

    def test_rows_repeated_under_a_new_index_are_retried_at_the_same_cursor(self):
        ids = {'transaction_fingerprint': 'a' * 64}
        self.adapter.purchase_history_page.side_effect = [
            self.page([self.first], ['a'], cursor=self.cursor) | ids,
            self.page([self.first], ['a'], boundary=True, index=1) | ids,
            self.page([self.older], ['b'], boundary=True, index=1) | {'transaction_fingerprint': 'b' * 64},
        ]
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=2)
            self.assertEqual((result['status'], result['pages']), ('partial', 1))
            self.assertTrue(purchase_history.pending(inventory))
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual((result['status'], result['pages'], result['series_added']), ('checked', 2, 1))
        self.assertEqual([call.args[0] for call in self.adapter.purchase_history_page.call_args_list],
                         [None, self.cursor, self.cursor])

    def test_persistent_repeated_rows_leave_coverage_partial_but_older_pages_are_read(self):
        page_two = self.cursor | {'index': 2}
        ids = {'transaction_fingerprint': 'a' * 64}
        repeated = self.page([self.first], ['a'], cursor=page_two, index=1) | ids
        self.adapter.purchase_history_page.side_effect = [
            self.page([self.first], ['a'], cursor=self.cursor) | ids,
            repeated, repeated,
            self.page([self.older], ['b'], boundary=True, index=2),
        ]
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual(result['pages'], 1)
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.assertEqual((result['status'], result['pages']), ('pending', 2))
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual((result['status'], result['code'], result['pages'], result['series_added']),
                             ('partial', 'history_page_repeated', 3, 1))
            self.assertEqual(purchase_history.support_diagnostic(inventory)['reason'], 'page_rows_repeated')
            self.assertFalse(purchase_history.pending(inventory))
        self.assertEqual([call.args[0] for call in self.adapter.purchase_history_page.call_args_list],
                         [None, self.cursor, self.cursor, page_two])

    def test_missing_cursor_is_partial_and_does_not_retry_in_the_same_round(self):
        self.adapter.purchase_history_page.return_value = self.page([self.first], ['a'])
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual(result['code'], 'history_continuation_unverified')
            purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.adapter.purchase_history_page.assert_called_once()

    def test_inbox_is_drained_before_a_terminal_page_becomes_checked(self):
        self.adapter.purchase_history_page.return_value = self.page([self.first, self.older], ['a', 'b'], boundary=True)
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, links=1)
            self.assertEqual(result['status'], 'pending')
            self.assertTrue(purchase_history.pending(inventory))
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, links=1)
            self.assertEqual(result['status'], 'checked')
            self.adapter.purchase_history_page.assert_called_once()

    def test_unmatched_episode_keeps_coverage_partial(self):
        self.adapter.purchase_history_page.return_value = self.page(['https://tapas.io/episode/99'], ['a'], boundary=True)
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual((result['status'], result['unresolved']), ('partial', 1))
            self.assertEqual(result['code'], 'history_association_unresolved')

    def test_unavailable_reader_does_not_loop_or_claim_history_was_checked(self):
        with self.store() as inventory:
            result = purchase_history.reconcile(SimpleNamespace(), inventory, 'round', lambda: None)
            self.assertEqual(result['code'], 'history_reader_unavailable')
            self.assertFalse(purchase_history.pending(inventory))

    def test_mismatched_account_checkpoint_is_refused(self):
        self.adapter.purchase_history_page.return_value = self.page([], [], boundary=False)
        with self.store() as inventory:
            purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            checkpoint = purchase_history.state(inventory)
            checkpoint['binding'] = '0' * 64
            purchase_history.save(inventory, checkpoint)
            with self.assertRaises(AuthenticationError):
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)

    def test_durable_cursor_cannot_change_account_or_issue_an_action_request(self):
        invalid = ({'url': 'https://tapas.io/account/delete', 'scope': 'series'},
                   self.cursor | {'index': True}, self.cursor | {'index': -1}, self.cursor | {'index': 10000},
                   self.cursor | {'contract': 'other'}, self.cursor | {'action': 'buy'})
        for cursor in invalid:
            with self.subTest(cursor=cursor), self.assertRaises(MetadataError):
                purchase_history.continuation_url(cursor)
        self.assertEqual(purchase_history.continuation_url(copy.deepcopy(self.cursor)),
                         'https://tapas.io/profile/transactions?to_prev=true&index=1')

    def test_identical_rows_on_distinct_verified_indices_do_not_end_discovery(self):
        self.adapter.purchase_history_page.side_effect = [self.page([self.first], ['same'], cursor=self.cursor),
                                                         self.page([self.first], ['same'], boundary=True, index=1)]
        with self.store() as inventory:
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=2)
            self.assertEqual((result['status'], result['pages']), ('checked', 2))
            self.assertEqual(self.adapter.purchase_series_identity.call_count, 1)

    def test_rate_limit_keeps_the_committed_inbox_for_the_controller_cooldown(self):
        error = ArchiveError('Synthetic source refusal')
        error.source_http_status = 429
        error.retry_after_seconds = 300
        self.adapter.purchase_history_page.return_value = self.page([self.older], ['a'], boundary=True)
        self.adapter.purchase_series_identity.side_effect = error
        with self.store() as inventory:
            with self.assertRaises(ArchiveError) as refused:
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertIs(refused.exception, error)
            self.assertTrue(purchase_history.pending(inventory))

    def test_a_purchase_link_that_is_gone_is_set_aside_and_any_other_refusal_still_stops(self):
        for status in (404, 410):
            error = ArchiveError('Synthetic source refusal')
            error.source_http_status = status
            self.root = self.root.parent / f'Library {status}'
            self.adapter.purchase_history_page.return_value = self.page([self.older], ['a'], boundary=True)
            self.adapter.purchase_series_identity.side_effect = error
            with self.subTest(status=status), self.store() as inventory:
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
                self.assertEqual([row[0] for row in inventory.db.execute('SELECT resolved FROM purchase_history_links')], [-1])
        error = ArchiveError('Synthetic source refusal')
        error.source_http_status = 400
        self.root = self.root.parent / 'Library 400'
        self.adapter.purchase_series_identity.side_effect = error
        with self.store() as inventory, self.assertRaises(ArchiveError):
            purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)

    def test_changed_response_markup_is_partial_without_blocking_normal_discovery(self):
        self.adapter.purchase_history_page.side_effect = MetadataError('PRIVATE response shape')
        with self.store() as inventory:
            with self.assertLogs('comic_archive.download', level='INFO') as captured:
                result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual((result['status'], result['code']), ('partial', 'history_rows_unverified'))
            self.assertNotIn('PRIVATE', repr(result))
            self.assertNotIn('PRIVATE', '\n'.join(captured.output))
            self.assertIn('reason=metadata_unverified', '\n'.join(captured.output))

    def test_a_history_page_tapas_refused_sets_history_aside_and_says_why(self):
        from comic_archive.adapters.tapas_history import invalid
        refused = invalid('page_refused', 'Tapas refused a purchase-history page (HTTP 400).')
        refused.source_http_status = 400
        refused.history_request_page = 0
        refused.history_replayed = True
        self.adapter.purchase_history_page.side_effect = refused
        with self.store() as inventory:
            with self.assertLogs('comic_archive.download', level='INFO') as captured:
                result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual((result['status'], result['code']), ('partial', 'history_rows_unverified'))
            self.assertIn('reason=page_refused', '\n'.join(captured.output))
            diagnostic = purchase_history.support_diagnostic(inventory)
            self.assertEqual(diagnostic['reason'], 'page_refused')
            self.assertEqual(diagnostic['http_status'], 400)
            self.assertEqual(diagnostic['request_page_index'], 0)
            self.assertTrue(diagnostic['pager_replayed'])
        self.adapter.purchase_history_page.side_effect = None
        self.adapter.purchase_history_page.return_value = self.page([self.first], ['a'], boundary=True)
        with self.store() as inventory:
            purchase_history.reconcile(self.adapter, inventory, 'next-round', lambda: None)
            self.assertEqual(purchase_history.support_diagnostic(inventory), diagnostic)

    def test_unverified_page_is_retried_from_the_saved_cursor_by_the_next_worker(self):
        self.adapter.purchase_history_page.side_effect = [
            self.page([self.first], ['a'], cursor=self.cursor),
            MetadataError('Temporary response change'),
            self.page([self.older], ['b'], boundary=True, index=1),
        ]
        with self.store() as inventory:
            purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.assertEqual((result['status'], result['pages']), ('partial', 1))
            # A checkpoint written before the retry field existed is also eligible.
            previous = purchase_history.state(inventory)
            previous.pop('page_retry_exhausted')
            purchase_history.save(inventory, previous)
        with self.store() as inventory:
            self.assertTrue(purchase_history.pending(inventory))
            self.assertEqual(download_control._inventory(self.root)['remaining'],
                             inventory.status()['scan_remaining_series_count'] + 1)
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.assertEqual((result['status'], result['pages'], result['series_added']), ('checked', 2, 1))
            self.assertIsNone(result['code'])
            self.assertFalse(purchase_history.pending(inventory))
            self.assertEqual([row[0] for row in inventory.db.execute('SELECT id FROM series ORDER BY id')], ['1', '2'])
        self.assertEqual([call.args[0] for call in self.adapter.purchase_history_page.call_args_list],
                         [None, self.cursor, self.cursor])

    def test_unreadable_rows_with_verified_next_still_find_older_purchases(self):
        missing = dict(self.page([], [], cursor=self.cursor), empty_verified=False)
        self.adapter.purchase_history_page.side_effect = [
            missing, missing, self.page([self.older], ['b'], boundary=True, index=1)]
        for expected in ('partial', 'pending', 'partial'):
            with self.store() as inventory:
                result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
                self.assertEqual(result['status'], expected)
                if result['pages'] == 0:
                    diagnostic = purchase_history.support_diagnostic(inventory)
                    self.assertEqual([diagnostic[key] for key in ('record_count', 'link_count', 'next_page_offered',
                                                                  'boundary_verified', 'empty_verified')],
                                     [0, 0, True, False, False])
        with self.store() as inventory:
            self.assertFalse(purchase_history.pending(inventory))
            self.assertEqual(result['code'], 'history_rows_unverified')
            self.assertIsNotNone(inventory.db.execute("SELECT 1 FROM series WHERE id='2'").fetchone())
        self.assertEqual([call.args[0] for call in self.adapter.purchase_history_page.call_args_list],
                         [None, None, self.cursor])

    def test_a_page_that_remains_unverified_is_set_aside_after_one_retry(self):
        self.adapter.purchase_history_page.side_effect = MetadataError('Unverified rows')
        with self.store() as inventory:
            for _ in range(2):
                result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
                self.assertEqual((result['status'], result['code']), ('partial', 'history_rows_unverified'))
            self.assertFalse(purchase_history.pending(inventory))
        with self.store() as inventory:
            purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
        self.assertEqual(self.adapter.purchase_history_page.call_count, 2)

    def test_browser_pager_is_used_only_after_the_indexed_read_returns_the_wrong_page_twice(self):
        from comic_archive.adapters.tapas_history import invalid
        mismatch = invalid('pagination_index_mismatch', 'Wrong page')
        self.adapter.purchase_history_page.side_effect = [self.page([self.first], ['a'], cursor=self.cursor),
                                                          mismatch, mismatch]
        self.adapter.purchase_history_browser_page = Mock(
            return_value=self.page([self.older], ['b'], boundary=True, index=1))
        with self.store() as inventory:
            for _ in range(2):
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.adapter.purchase_history_browser_page.assert_not_called()
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.assertEqual((result['status'], result['pages'], result['series_added']), ('checked', 2, 1))
            self.adapter.purchase_history_browser_page.assert_called_once_with(self.cursor)

    def wrong_page_twice(self, **browser_pager):
        from comic_archive.adapters.tapas_history import invalid
        mismatch = invalid('pagination_index_mismatch', 'Wrong page')
        self.adapter.purchase_history_page.side_effect = [self.page([self.first], ['a'], cursor=self.cursor),
                                                          mismatch, mismatch]
        self.adapter.purchase_history_browser_page = Mock(**browser_pager)

    def test_a_browser_pager_that_fails_unexpectedly_sets_the_page_aside_as_when_it_finds_nothing(self):
        for number, browser_pager in enumerate(({'return_value': None},
                                                {'side_effect': AttributeError('PRIVATE page detail')})):
            self.root = self.root.parent / f'Library {number}'
            self.wrong_page_twice(**browser_pager)
            with self.subTest(browser_pager=number), self.store() as inventory:
                for _ in range(2):
                    purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
                with self.assertLogs('comic_archive.download', level='INFO') as captured:
                    result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
                self.assertEqual((result['status'], result['code'], result['pages']),
                                 ('partial', 'history_rows_unverified', 1))
                self.assertFalse(purchase_history.pending(inventory))
                diagnostic = purchase_history.support_diagnostic(inventory)
                self.assertEqual((diagnostic['reason'], diagnostic['browser_pager_attempted']),
                                 ('pagination_index_mismatch', True))
                # Only the kind of failure is written down, and only when there was one.
                self.assertNotIn('PRIVATE', '\n'.join(captured.output))
                self.assertEqual('browser_pager=failed error=AttributeError' in '\n'.join(captured.output), bool(number))

    def test_a_stop_requested_while_the_browser_pager_works_still_stops_the_step(self):
        from comic_archive.cancellation import RunCancelled
        self.wrong_page_twice(side_effect=RunCancelled('Synthetic stop'))
        with self.store() as inventory:
            for _ in range(2):
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            with self.assertRaises(RunCancelled):
                purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            # The stop does not use up the page's one retry.
            self.assertTrue(purchase_history.pending(inventory))

    def test_a_browser_that_hands_over_no_response_contents_is_never_asked_for_the_history_page(self):
        self.wrong_page_twice(return_value=None)
        self.adapter.supports_history_browser_pager = False
        with self.store() as inventory:
            for _ in range(3):
                result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None, pages=1)
            self.assertEqual((result['status'], result['code'], result['pages']),
                             ('partial', 'history_rows_unverified', 1))
            self.assertFalse(purchase_history.pending(inventory))
            self.assertIs(purchase_history.support_diagnostic(inventory)['browser_pager_attempted'], False)
        self.adapter.purchase_history_browser_page.assert_not_called()

    def test_skipped_or_invalid_continuation_retains_candidates_without_following(self):
        for cursor in (self.cursor | {'index': 2}, self.cursor | {'index': 10000}, {'action': 'buy'}):
            with self.subTest(cursor=cursor), self.store() as inventory:
                self.adapter.purchase_history_page.return_value = self.page([self.first], ['a'], cursor=cursor)
                result = purchase_history.reconcile(self.adapter, inventory, str(cursor), lambda: None)
                self.assertEqual(result['code'], 'history_continuation_unverified')
                self.assertEqual(inventory.db.execute('SELECT COUNT(*) FROM series').fetchone()[0], 1)


class PurchasePageTests(unittest.TestCase):
    def setUp(self):
        self.adapter = TapasAdapter(Path('unused-session'))
        self.http = Mock()
        self.adapter.automatic_adapter = Mock(return_value=self.http)
        self.adapter.expected_account_id = 'synthetic-account'
        self.body = '<div class="tr"><div>PRIVATE unlock episode</div><a href="/series/older?tracking=1">Title</a><a href="/episode/99">Episode</a></div>'
        self.answer = {'code': 200, 'data': {'body': self.body, 'pagination': {'index': 0, 'has_next': True}}}
        self.http.transport.get.side_effect = lambda *args, **kwargs: json.dumps(self.answer).encode()

    def test_replaying_a_shifted_page_retains_new_links_without_claiming_coverage(self):
        self.adapter.purchase_series_identity = Mock(side_effect=lambda url: {
            'title': 'Series', 'source_series_id': '1' if url.endswith('older') else '2'})
        first = json.dumps(self.answer).encode()
        shifted = json.dumps(self.answer | {'data': self.answer['data'] | {
            'body': self.body.replace('/series/older', '/series/new') + self.body}}).encode()
        last = json.dumps({'code': 200, 'data': {'body': self.body,
                          'pagination': {'index': 1, 'has_next': False}}}).encode()
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as root, Inventory(Path(root)) as inv:
                inv.bind_account('synthetic-account')
                self.http.transport.get.side_effect = [first, shifted if changed else first, last]
                purchase_history.reconcile(self.adapter, inv, 'round', lambda: None, pages=1)
                self.adapter._history_walked = None
                result = purchase_history.reconcile(self.adapter, inv, 'round', lambda: None, pages=1)
                self.assertEqual(result['pages'], 2)
                self.assertEqual(result['discovered'], 2 if changed else 1)
                self.assertEqual(result['status'], 'partial' if changed else 'checked')
                self.assertEqual(inv.db.execute('SELECT COUNT(*) FROM series').fetchone()[0], 2 if changed else 1)

    def history_answer(self, index, ids, *, last=False, recent=False, new_link=False):
        stamp = '2025-05-01T12:01:00Z' if recent else '2025-04-30T10:00:00Z'
        body = self.body * len(ids)
        if new_link:
            body = body.replace('/series/older', '/series/new', 1)
        return json.dumps({'code': 200, 'data': {
            'body': body, 'transactions': [{'id': key, 'created_date': stamp} for key in ids],
            'pagination': {'index': index, 'has_next': not last}}}).encode()

    def test_transaction_reconciliation_keeps_displaced_rows_until_the_end(self):
        for last, expected in [([2, 3], 'checked'), ([3, 4], 'partial')]:
            with self.subTest(last=last), tempfile.TemporaryDirectory() as root:
                self.adapter._history_walked = None
                self.adapter.purchase_series_identity = Mock(side_effect=lambda url: {
                    'title': 'Series', 'source_series_id': '1' if url.endswith('older') else '2'})
                self.http.transport.get.side_effect = [self.history_answer(0, [1, 2]),
                    self.history_answer(0, [5, 1], new_link=True), self.history_answer(1, last, last=True)]
                with Inventory(Path(root)) as inv:
                    inv.bind_account('synthetic-account')
                    purchase_history.reconcile(self.adapter, inv, 'round', lambda: None, pages=1)
                self.adapter._history_walked = None
                progress = []
                with Inventory(Path(root)) as inv:
                    result = purchase_history.reconcile(self.adapter, inv, 'round', lambda: None,
                                                        progress=lambda a, b: progress.append((a, b)))
                    self.assertEqual((result['status'], result['discovered']), (expected, 2))
                    self.assertEqual(progress, [(1, 1), (0, 0)])
                    self.assertEqual(inv.db.execute('SELECT COUNT(*) FROM purchase_history_transactions '
                                                    'WHERE length(fingerprint) != 32').fetchone()[0], 0)

    def test_partial_overlap_and_full_repeat_keep_new_links_without_restarting(self):
        self.adapter.purchase_series_identity = Mock(return_value={'source_series_id': '1', 'title': 'Fixture'})
        self.http.transport.get.side_effect = [self.history_answer(0, [1, 2]), self.history_answer(1, [2, 3]),
            self.history_answer(2, [2, 3]), self.history_answer(3, [4, 5], last=True, new_link=True),
            self.history_answer(0, [2, 3], last=True)]
        with tempfile.TemporaryDirectory() as root, Inventory(Path(root)) as inv:
            inv.bind_account('synthetic-account')
            result = purchase_history.reconcile(self.adapter, inv, 'round', lambda: None, pages=10)
            self.assertEqual((result['code'], result['pages'], result['discovered']), ('history_overlap', 4, 2))
            self.assertEqual(purchase_history.state(inv)['overlaps'], 3)
            self.assertFalse(purchase_history.pending(inv))
            result = purchase_history.reconcile(self.adapter, inv, 'next', lambda: None)
            self.assertEqual(result['status'], 'checked')
            self.assertEqual(inv.db.execute('SELECT COUNT(*) FROM purchase_history_transactions').fetchone()[0], 2)

    def test_replay_uses_the_same_age_evidence_as_forward_history(self):
        start = '2025-05-01T12:00:00Z'
        for recent in (True, False):
            with self.subTest(recent=recent), tempfile.TemporaryDirectory() as root, Inventory(Path(root)) as inv:
                inv.bind_account('synthetic-account')
                inv.begin_scan_cycle()
                inv.observe('1', 'Series', [dict(id='10', title='Episode', order=1, access_state='tapas_unlocked')], 'sync')
                inv.record_series_scan('1')
                tapas_catalog.remember_list_link(inv.db, start, 'https://tapas.io/series/older', '1')
                self.adapter._history_walked = None
                self.http.transport.get.side_effect = [self.history_answer(0, [1]),
                    self.history_answer(0, [1, 2], recent=recent), self.history_answer(1, [3], last=True)]
                purchase_history.reconcile(self.adapter, inv, start, lambda: None, pages=1)
                self.assertFalse(inv.scan_candidates())
                self.adapter._history_walked = None
                result = purchase_history.reconcile(self.adapter, inv, start, lambda: None)
                self.assertEqual(result['status'], 'checked')
                self.assertEqual(bool(inv.scan_candidates()), recent)

    def test_history_timing_requires_every_transaction_to_be_safely_before_start(self):
        data = self.answer['data']
        data['body'] = self.body * 2
        start = '2025-05-01T12:00:00+00:00'
        old = '2025-05-01T11:54:59Z'
        for stamp, expected in [(old, True), ('2025-05-01T13:50:00+02:00', True),
                                ('2025-05-01T11:55:00Z', False), ('2025-05-01T13:00:00+01:00', False),
                                ('2025-05-02T00:00:00Z', False), ('2023-03-01T12:22:01', False),
                                ('2024-02-31T00:00:00Z', False), ('bad', False), (None, False)]:
            with self.subTest(stamp=stamp):
                data['transactions'] = [dict(id=1, created_date=stamp), dict(id=2, created_date=old)]
                page = self.adapter.purchase_history_page(round_started_at=start)
                self.assertEqual(page.get('predates_round', False), expected)
                self.assertNotIn(old, repr(page))
        self.assertNotIn('predates_round', self.adapter.purchase_history_page(round_started_at='round'))
        for rows in [[dict(id=1, created_date=old)], [dict(id=1, created_date=old)] * 2,
                     [dict(id=1), dict(id=2, created_date=old)]]:
            data['transactions'] = rows
            self.assertNotIn('predates_round', self.adapter.purchase_history_page(round_started_at=start))

    def test_indexed_history_reuses_current_list_and_confirmed_unlock_without_network_lookup(self):
        self.answer['data'].update(transactions=[dict(id=1, created_date='2023-03-01T12:22:01Z')],
                                   pagination={'index': 0, 'has_next': False})
        start = '2025-05-01T12:00:00Z'
        with tempfile.TemporaryDirectory() as folder, Inventory(folder) as inventory:
            inventory.bind_account('synthetic-account')
            inventory.begin_scan_cycle()
            inventory.observe('2', 'Older', [dict(id='12', title='One', order=1, access_state='tapas_unlocked')], 'sync')
            inventory.record_series_scan('2')
            tapas_catalog.remember_list_link(inventory.db, start, 'https://tapas.io/series/older/info', '2')
            result = purchase_history.reconcile(self.adapter, inventory, start, lambda: None)
            self.assertEqual(result['status'], 'checked')
            self.assertEqual(inventory.scan_candidates(), [])
            self.http.transport.get.assert_called_once()
            self.http.series_identity.assert_not_called()

    def test_indexed_api_uses_normal_read_transport_and_retains_no_financial_details(self):
        page = self.adapter.purchase_history_page()
        self.http.check_session.assert_not_called()
        self.http.transport.get.assert_called_with('https://tapas.io/profile/transactions?to_prev=false&index=0', max_bytes=4194304)
        self.assertEqual(page['links'], ['https://tapas.io/series/older'])
        self.assertNotIn('PRIVATE', repr(page))
        self.assertFalse(page['boundary_verified'])
        self.assertEqual(page['next_cursor'], {'contract': 'tapas-transactions-index-v1', 'index': 1})
        self.answer['data']['pagination'] = {'index': 1, 'has_next': False}
        second = self.adapter.purchase_history_page(page['next_cursor'])
        self.http.check_session.assert_not_called()
        self.assertTrue(second['boundary_verified'])
        self.assertIsNone(second['next_cursor'])

    def test_only_explicit_empty_body_and_oldest_boundary_is_verified_empty(self):
        for body, more, empty in (('', False, True), (' ', False, True), ('', True, False),
                                  ('<div>New markup</div>', False, False)):
            with self.subTest(body=body, more=more):
                self.answer['data'].update(body=body, pagination={'index': 0, 'has_next': more})
                page = self.adapter.purchase_history_page()
                self.assertEqual(page['empty_verified'], empty)
                self.assertEqual(page['record_ids'], [])

    def test_blank_final_page_with_reported_transactions_stays_partial_until_readable(self):
        data = self.answer['data']
        data.update(body=' ', transactions=[{'id': 51}], pagination={'index': 0, 'has_next': False})
        self.adapter.purchase_series_identity = Mock(return_value={'source_series_id': '2', 'title': 'Older'})
        with tempfile.TemporaryDirectory() as folder, Inventory(Path(folder) / 'Library') as inventory:
            inventory.bind_account('synthetic-account')
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual((result['status'], result['pages']), ('partial', 0))
            data['body'] = self.body
            result = purchase_history.reconcile(self.adapter, inventory, 'round', lambda: None)
            self.assertEqual((result['status'], result['series_added']), ('checked', 1))
        data.update(body='', transactions=[])
        self.assertTrue(self.adapter.purchase_history_page()['empty_verified'])

    def test_ink_purchases_are_not_unresolved_content_and_episode_only_rows_are_candidates(self):
        self.answer['data']['body'] = ('<div class="tr"><span>Purchased Ink</span></div>'
                                     '<div class="tr"><a href="/episode/99#reader">Unlocked episode</a></div>'
                                     '<div class="tr">Unlocked episode unavailable</div>')
        page = self.adapter.purchase_history_page()
        self.assertEqual(page['links'], ['https://tapas.io/episode/99'])
        self.assertEqual(page['unresolved_rows'], 1)
        self.assertEqual(len(page['record_ids']), 3)

    def test_wrong_index_unknown_shape_and_malformed_rows_are_refused(self):
        cases = [None, {}, {'index': True, 'has_next': False}, {'index': 0, 'has_next': 0}]
        for pagination in cases:
            with self.subTest(pagination=pagination), self.assertRaises(MetadataError) as caught:
                self.answer['data']['pagination'] = pagination
                self.adapter.purchase_history_page()
            self.assertEqual(caught.exception.history_reason, 'pagination_shape')
        self.answer['data']['pagination'] = {'index': 1, 'has_next': False}
        with self.assertRaises(MetadataError) as caught:
            self.adapter.purchase_history_page()
        self.assertEqual(caught.exception.history_reason, 'pagination_index_mismatch')
        self.answer['data']['pagination'] = {'index': 0, 'has_next': False}
        for body in ('<div class="tr">incomplete', '<div class="tr"><span>mismatch</div>',
                     '<div class="tr"><div class="tr">nested</div></div>', '<div class="tr">'+('x'*16385)+'</div>'):
            with self.subTest(body=body[:60]), self.assertRaises(MetadataError):
                self.answer['data']['body'] = body
                self.adapter.purchase_history_page()

    def test_optional_table_end_tags_preserve_separate_history_rows(self):
        self.answer['data']['body'] = (
            '<table><tbody><tr><td>Unlocked<td><a href="/series/first">First</a>'
            '<tr><td>Unlocked<td><a href="/series/older">Older</a></table>')
        page = self.adapter.purchase_history_page()
        self.assertEqual(page['links'], ['https://tapas.io/series/first', 'https://tapas.io/series/older'])
        self.assertEqual(len(page['record_ids']), 2)

    def test_only_a_complete_set_of_distinct_server_transaction_ids_identifies_a_page(self):
        data = self.answer['data']
        for rows in ([], [{'id': True}], [{'id': 0}], [{'id': 51}, {'id': 52}], [None]):
            with self.subTest(rows=rows):
                data['transactions'] = rows
                self.assertNotIn('transaction_fingerprint', self.adapter.purchase_history_page())
        data['transactions'] = [{'id': 51}]
        first = self.adapter.purchase_history_page()['transaction_fingerprint']
        data['transactions'] = [{'id': 52}]
        self.assertNotEqual(first, self.adapter.purchase_history_page()['transaction_fingerprint'])

    def test_foreign_and_action_links_are_never_content_associations(self):
        self.answer['data']['body'] = ('<div class="tr">Unlocked episode'
                                     '<a href="https://other.test/series/bad">Bad</a>'
                                     '<a href="/account/buy">Buy</a></div>')
        page = self.adapter.purchase_history_page()
        self.assertEqual(page['links'], [])
        self.assertEqual(page['unresolved_rows'], 1)

    def test_api_authentication_and_throttle_refusals_keep_existing_controller_semantics(self):
        self.answer['code'] = 401
        with self.assertRaises(AuthenticationError):
            self.adapter.purchase_history_page()
        self.answer['code'] = 429
        with self.assertRaises(ArchiveError) as caught:
            self.adapter.purchase_history_page()
        self.assertEqual(caught.exception.source_http_status, 429)

    def test_a_place_saved_by_another_session_is_reached_again_from_the_first_page(self):
        asked, refuse = [], set()

        def answer(url, max_bytes=None):
            index = int(url.rsplit('=', 1)[1])
            asked.append(index)
            if index in refuse:
                refuse.discard(index)
                raise MetadataError('Tapas refused a purchase-history page (HTTP 400).')
            return json.dumps({'code': 200, 'data': {'body': self.body,
                                                     'pagination': {'index': index, 'has_next': True}}}).encode()

        def walk(index):
            asked.clear()
            page = self.adapter.purchase_history_page({'contract': 'tapas-transactions-index-v1', 'index': index})
            self.assertEqual(page['page_identity'], f'index:{index}')
            return list(asked)

        self.http.transport.get.side_effect = answer
        # The app restarted: Tapas no longer knows the place, so the pages before it are read again in turn.
        self.assertEqual(walk(3), [0, 1, 2, 3])
        self.assertEqual(walk(4), [4])
        # A page asked twice is out of turn too.
        self.assertEqual(walk(4), [0, 1, 2, 3, 4])
        # A refusal partway: the next read carries on after the last page read.
        refuse.add(7)
        with self.assertRaises(MetadataError):
            walk(8)
        self.assertEqual(walk(8), [7, 8])
        # The very page asked in turn was refused: Tapas lost the place, so the next read starts over.
        refuse.add(9)
        with self.assertRaises(MetadataError):
            walk(9)
        self.assertEqual(walk(9), list(range(10)))
        # The first page needs nothing before it.
        asked.clear()
        self.adapter.purchase_history_page()
        self.assertEqual(asked, [0])
        self.assertEqual(walk(1), [1])

    def test_expired_pager_position_replays_once_after_committing_sixteen_pages(self):
        from comic_archive.adapters.tapas_history import invalid

        asked = []
        position = None
        refused = {17}

        def answer(url, max_bytes=None):
            nonlocal position
            index = int(url.rsplit('=', 1)[1])
            asked.append(index)
            if index in refused or (index and position != index - 1):
                error = invalid('page_refused', 'Tapas refused this purchase-history page.')
                error.source_http_status = 400
                raise error
            position = index
            return json.dumps({'code': 200, 'data': {'body': self.body,
                              'pagination': {'index': index, 'has_next': index < 17}}}).encode()

        self.http.transport.get.side_effect = answer
        cursor = None
        for index in range(16):
            page = self.adapter.purchase_history_page(cursor)
            self.assertEqual(page['page_identity'], f'index:{index}')
            cursor = page['next_cursor']

        self.assertEqual(asked, list(range(16)))
        position = None
        asked.clear()
        page = self.adapter.purchase_history_page(cursor)
        self.assertEqual(asked, [16, *range(17)])
        self.assertEqual(page['page_identity'], 'index:16')

        asked.clear()
        with self.assertRaises(MetadataError) as caught:
            self.adapter.purchase_history_page(page['next_cursor'])
        self.assertEqual(asked, [17, *range(18)])
        self.assertEqual(caught.exception.history_request_page, 17)
        self.assertTrue(caught.exception.history_replayed)

    def test_replay_also_recovers_when_pager_refusal_is_inside_json(self):
        cursor = self.adapter.purchase_history_page()['next_cursor']
        older = self.answer | {'data': {'body': self.body, 'pagination': {'index': 1, 'has_next': False}}}
        self.http.transport.get.reset_mock()
        self.http.transport.get.side_effect = [
            b'{"code":400}', json.dumps(self.answer).encode(), json.dumps(older).encode(),
        ]
        result = self.adapter.purchase_history_page(cursor)
        self.assertEqual(result['page_identity'], 'index:1')
        self.assertTrue(result['boundary_verified'])
        asked = [call.args[0].rsplit('=', 1)[1] for call in self.http.transport.get.call_args_list]
        self.assertEqual(asked, ['1', '0', '1'])

    def test_non_pager_refusal_does_not_replay_from_the_first_page(self):
        cursor = self.adapter.purchase_history_page()['next_cursor']
        for status in (403, 429):
            failure = ArchiveError('Tapas refused this purchase-history page.')
            failure.source_http_status = status
            self.http.transport.get.reset_mock(side_effect=True)
            self.http.transport.get.side_effect = failure
            self.adapter._history_walked = 0
            with self.assertRaises(ArchiveError):
                self.adapter.purchase_history_page(cursor)
            self.http.transport.get.assert_called_once()

    def test_unbound_direct_reader_establishes_identity_once(self):
        self.adapter.expected_account_id = None
        self.adapter.account_identity = Mock(return_value='synthetic-account')
        self.adapter.purchase_history_page()
        self.adapter.purchase_history_page()
        self.adapter.account_identity.assert_called_once()

    def test_unreadable_or_oversized_responses_are_metadata_failures(self):
        for raw in (b'not json', b'null', b'{"data": {}}', b'\xff', b'x' * (4194304 + 1)):
            with self.subTest(size=len(raw)), self.assertRaises(MetadataError):
                self.http.transport.get.side_effect = None
                self.http.transport.get.return_value = raw
                self.adapter.purchase_history_page()
