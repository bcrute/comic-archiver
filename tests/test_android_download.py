from pathlib import Path
import tempfile
import unittest

from comic_archive import account_ui, android_download, download_control
from comic_archive.archive import atomic_json
from comic_archive.models import ArchiveError
from comic_archive.workspace import Workspace


class AndroidGoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Workspace('default', Path(tmp.name))
        self.root = self.workspace.session / 'worker'
        (self.root / 'requests').mkdir(parents=True)
        (self.root / 'responses').mkdir()
        self.workspace.library.mkdir()

    def record(self):
        return download_control._connect(self.root)

    def lists(self):
        db = self.record()
        try:
            return {row['category']: (row['read_at'] is not None, row['complete'], row['observed_series_count'])
                    for row in db.execute('SELECT * FROM lists')}
        finally:
            db.close()

    def old_plan(self, *, queued=False, read=('subscribed', 'updated')):
        """A paused download whose list reads the prototype's reader recorded as empty, its last task out."""
        download_control.start(self.workspace.session, self.workspace.library)
        task = 'job-' + 'a' * 24
        db = self.record()
        try:
            # This fixture predates public catalog enrollment. A resumed round keeps its old scope.
            db.execute("DELETE FROM lists WHERE category='public_catalog'")
            db.execute("UPDATE state SET status='stopped'")
            db.executemany('UPDATE lists SET read_at=?, complete=0, observed_series_count=0 WHERE category=?',
                           [('2026-10-01T00:00:00+00:00', c) for c in read])
            db.execute("INSERT INTO tasks (task_id, kind, operation, options, reserved_at, published_at) "
                       "VALUES (?, 'list', 'sync', '{}', '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00')", (task,))
        finally:
            db.close()
        if queued:
            atomic_json(self.root / 'requests' / (task + '.json'), {'operation': 'sync', 'args': {}})
        else:
            atomic_json(self.root / 'responses' / (task + '.json'),
                        {'task_id': task, 'status': 'error', 'error_code': 'job_failed', 'result': {'status': 'paused'}})
        return task

    def test_go_uses_embedded_reader_pacing_instead_of_second_desktop_browser(self):
        android_download.start(self.workspace)
        self.assertEqual(account_ui.speed(self.workspace), 'medium')
        self.assertEqual(download_control._pace(self.workspace.session)[1], 'medium')
        self.assertEqual(account_ui.status(self.workspace)['status'], 'running')

    def test_explicit_fast_is_preserved_and_refused_when_the_native_engine_is_unavailable(self):
        account_ui.choose_speed(self.workspace, 'fast')
        before = (self.workspace.session / account_ui.SPEED_FILE).read_bytes()
        with self.assertRaisesRegex(ArchiveError, 'Medium or Slow'):
            android_download.start(self.workspace)
        self.assertEqual((self.workspace.session / account_ui.SPEED_FILE).read_bytes(), before)
        self.assertFalse((self.root / download_control.STATE_FILE).exists())

    def test_a_browser_too_old_for_the_desktops_reader_is_told_to_update_instead_of_saving_less(self):
        from test_android_browser import Factory
        factory = Factory()
        factory.enabled = False
        for speed in ('medium', 'fast'):
            account_ui.choose_speed(self.workspace, speed)
            with self.assertRaisesRegex(ArchiveError, '^Update Android System WebView to save from Tapas\\.$'):
                android_download.start(self.workspace, browser_factory=factory)
        self.assertFalse((self.root / download_control.STATE_FILE).exists())
        self.assertEqual(factory.opens, [])
        (self.workspace.session / 'site').write_text('webtoon')
        with self.assertRaisesRegex(ArchiveError, 'saved sign-in'):
            android_download.start(self.workspace, browser_factory=factory)
        self.assertFalse(factory.opens)

    def test_fast_admission_uses_the_real_fixed_policy_without_opening_a_browser_while_held(self):
        from test_android_browser import Factory
        factory = Factory()
        account_ui.choose_speed(self.workspace, 'fast')
        android_download.start(self.workspace, browser_factory=factory)
        self.assertEqual(download_control._pace(self.workspace.session)[1], 'fast')
        self.assertEqual(account_ui.speed(self.workspace), 'fast')
        self.assertEqual(factory.opens, [])

    def test_old_empty_mobile_scans_are_read_again_without_deleting_failed_receipt(self):
        task = self.old_plan()
        path = self.root / 'responses' / (task + '.json')
        receipt = path.read_bytes()
        android_download.start(self.workspace)
        self.assertEqual(self.lists(), {c: (False, None, None) for c in download_control.lists(self.workspace.session)})
        self.assertEqual(path.read_bytes(), receipt)
        self.assertEqual(account_ui.status(self.workspace)['status'], 'running')

    def test_upgrade_does_not_discard_a_live_pending_task(self):
        self.old_plan(queued=True)
        before = self.lists()
        with self.assertRaises(ArchiveError):
            android_download.start(self.workspace)
        self.assertEqual(self.lists(), before)
        self.assertEqual(account_ui.status(self.workspace)['status'], 'stopped')
        self.assertFalse((self.workspace.session / 'android-reader-version.json').exists())

    def test_later_go_resumes_checkpoint_without_rewinding_again(self):
        self.old_plan()
        android_download.start(self.workspace)
        account_ui.pause(self.workspace)
        db = self.record()
        try:
            db.execute("UPDATE lists SET read_at='2026-10-02T00:00:00+00:00', complete=0, observed_series_count=0 "
                       "WHERE category='subscribed'")
        finally:
            db.close()
        android_download.start(self.workspace)
        self.assertEqual(self.lists()['subscribed'], (True, 0, 0))

    def hidden(self):
        """Whether the recorded list is hidden after a reading of the download's own record."""
        return android_download.list_hidden(self.workspace, account_ui.status(self.workspace))

    def test_a_cleared_list_stays_hidden_until_its_fetch_has_stopped_with_one_of_the_lists_read(self):
        android_download.change_list(self.workspace, 'list')
        android_download.change_list(self.workspace, 'clear')
        self.assertTrue(self.hidden())
        android_download.start(self.workspace)
        self.assertTrue(self.hidden())
        account_ui.pause(self.workspace)
        # Paused before any list was read: there is nothing new to show.
        self.assertTrue(self.hidden())
        android_download.start(self.workspace)
        db = self.record()
        try:
            db.execute("UPDATE lists SET read_at='2026-10-02T00:00:00+00:00', complete=1, observed_series_count=2 "
                       "WHERE category='subscribed'")
            db.execute('UPDATE state SET steps_since_start=1')  # As the record counts a list read that ended.
        finally:
            db.close()
        self.assertTrue(self.hidden())
        account_ui.pause(self.workspace)
        self.assertFalse(self.hidden())
        self.assertFalse(android_download.list_hidden(self.workspace))

    def test_an_ordinary_start_after_clearing_the_list_shows_it_again(self):
        android_download.change_list(self.workspace, 'clear')
        self.assertTrue(android_download.list_hidden(self.workspace))
        android_download.start(self.workspace)
        self.assertFalse(android_download.list_hidden(self.workspace))


class AndroidStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Workspace('default', Path(tmp.name))
        root = self.workspace.session / 'worker'
        (root / 'requests').mkdir(parents=True)
        (root / 'responses').mkdir()
        self.workspace.library.mkdir()
        download_control.start(self.workspace.session, self.workspace.library)
        self.progress_path = self.workspace.library / '.archive-state/progress.json'

    def seed(self):
        from comic_archive.inventory import Inventory
        with Inventory(self.workspace.library) as inventory:
            inventory.observe('1001', 'Fixture Series', [
                {'id': '9001', 'title': 'First', 'order': 1, 'access_state': 'tapas_free'},
                {'id': '9002', 'title': 'Second', 'order': 2, 'access_state': 'tapas_free'}], 'subscribed')
            inventory.mark('9001', 'archived')
            self.run = inventory.start_run()
        self.write_progress()

    def write_progress(self, **values):
        atomic_json(self.progress_path, {'run_id': self.run, 'episode_id': '9002',
                    'status': 'running', 'completed': 1, 'downloaded_pages': 10,
                    'downloaded_bytes': 1048576, 'message': 'PRIVATE', 'url': 'PRIVATE', **values})

    def snapshot(self, *, busy=True):
        from unittest.mock import patch
        with patch('comic_archive.worker_host.status', return_value={
                'running': True, 'state': 'busy' if busy else 'ready'}):
            return android_download.status(self.workspace)

    def test_fresh_status_is_read_only_and_reports_missing_observations_as_missing(self):
        result = self.snapshot()
        self.assertEqual(result['counts'], {})
        self.assertEqual(result['progress'], {})
        self.assertFalse((self.workspace.library / '.archive-state/inventory.sqlite3').exists())

    def test_real_inventory_and_current_progress_are_projected_without_private_fields(self):
        self.seed()
        result = self.snapshot()
        nothing_held = {'locked': 0, 'scheduled': 0, 'temporary_access': 0, 'novel': 0, 'unsupported': 0, 'failed': 0}
        self.assertEqual(result['counts'], {'saved_episodes': 1, 'observed_series': 1, 'not_downloaded': nothing_held})
        self.assertEqual(result['progress']['phase'], 'archive')
        self.assertEqual(result['progress']['downloaded_pages'], 10)
        self.assertEqual(result['progress']['downloaded_bytes'], 1048576)
        self.assertGreaterEqual(result['progress']['age_seconds'], 0)
        for private in ['run_id', 'episode_id', 'source_slug', 'message', 'url']:
            self.assertNotIn(private, result['progress'])
        self.assertNotIn('PRIVATE', str(result))

    def test_checked_episodes_that_were_not_downloaded_are_counted_by_reason(self):
        from comic_archive.inventory import Inventory
        with Inventory(self.workspace.library) as inventory:
            inventory.observe('1001', 'Fixture Series', [
                {'id': str(9001 + index), 'title': f'Part {index}', 'order': index + 1, 'access_state': 'tapas_free'}
                for index in range(6)], 'subscribed')
            inventory.mark('9001', 'archived')
            inventory.mark('9002', 'unavailable')
            inventory.mark('9003', 'unsupported', 'scheduled')
            inventory.mark('9004', 'unsupported', 'reader_manifest_incomplete')
            inventory.mark('9005', 'failed', 'job_failed')
        self.assertEqual(self.snapshot(busy=False)['counts']['not_downloaded'], {
            'locked': 1, 'scheduled': 1, 'temporary_access': 0, 'novel': 0, 'unsupported': 1, 'failed': 1})

    def test_history_and_file_check_reach_notification_without_private_values(self):
        self.seed()
        for phase in ('purchase_history', 'verify'):
            self.write_progress(phase=phase)
            progress = self.snapshot()['progress']
            self.assertEqual(progress['phase'], phase)
            self.assertNotIn('PRIVATE', str(progress))

    def test_new_progress_reaches_the_next_snapshot(self):
        self.seed()
        self.assertEqual(self.snapshot()['progress']['downloaded_pages'], 10)
        self.write_progress(downloaded_pages=14, downloaded_bytes=2097152)
        self.assertEqual(self.snapshot()['progress']['downloaded_pages'], 14)
        self.assertEqual(self.snapshot()['progress']['downloaded_bytes'], 2097152)

    def test_old_run_idle_worker_and_cancelled_progress_do_not_claim_live_activity(self):
        self.seed()
        self.assertEqual(self.snapshot(busy=False)['progress'], {})
        self.write_progress(run_id='previous-run')
        self.assertEqual(self.snapshot()['progress'], {})
        self.write_progress(status='cancelled')
        self.assertEqual(self.snapshot()['progress'], {})
        self.assertEqual(self.snapshot()['counts']['saved_episodes'], 1)

    def test_only_a_wait_for_a_connection_the_phone_may_not_use_is_marked_as_one_the_phone_can_sleep_through(self):
        from unittest.mock import patch

        def retry(*, allowed=False, busy=False, reason='connection', failure=None):
            account = {'configured': True, 'status': 'running', 'phase': 'archive',
                       'retry': {'reason': reason, 'seconds': 200}}
            with patch.object(account_ui, 'status', return_value=account), \
                    patch('comic_archive.network.status', return_value={'allowed': allowed}, side_effect=failure):
                return self.snapshot(busy=busy)['account']['retry']

        self.assertEqual(retry(), {'reason': 'connection', 'seconds': 200, 'connection_unusable': True})
        # The site could not be reached over a connection that may be used: that wait ends by the clock.
        self.assertNotIn('connection_unusable', retry(allowed=True))
        # A step still running, another kind of wait and a rule that cannot be read keep the phone awake.
        self.assertNotIn('connection_unusable', retry(busy=True))
        self.assertNotIn('connection_unusable', retry(reason='source'))
        self.assertNotIn('connection_unusable', retry(failure=ArchiveError('unreadable')))

    def test_paused_plan_does_not_reuse_a_running_progress_file(self):
        self.seed()
        account_ui.pause(self.workspace)
        result = self.snapshot()
        self.assertEqual(result['account']['status'], 'stopped')
        self.assertEqual(result['progress'], {})

    def test_discovery_counts_are_live_and_invalid_counters_are_dropped(self):
        self.seed()
        self.write_progress(phase='account_list', reading_list_page_count=7,
                            observed_library_series_count=35, downloaded_pages=-1,
                            downloaded_bytes='PRIVATE', completed=True)
        result = self.snapshot()['progress']
        self.assertEqual(result['phase'], 'account_list')
        self.assertEqual(result['reading_list_page_count'], 7)
        self.assertEqual(result['observed_library_series_count'], 35)
        for invalid in ['downloaded_pages', 'downloaded_bytes', 'completed']:
            self.assertNotIn(invalid, result)
