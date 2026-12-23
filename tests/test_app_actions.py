import dataclasses
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from comic_archive import app_actions, sites
from comic_archive.app_actions import Actions, Refused, due, received
from comic_archive.dashboard_model import LIBRARY_SECONDS, NETWORK_SECONDS, Message, State, error_text
from comic_archive.errors import DeviceFileOpenUnavailable, DownloadSelectionChangeError, LibraryBusy
from comic_archive.library_model import NO_OPENER, UNAVAILABLE
from comic_archive.local_library import LOCAL_OWNER, LocalWorkspaceRegistry
from comic_archive.models import ArchiveError

LIBRARY = 'a' * 32
TASK = 'job-' + '0' * 24
LATER = 'job-' + '1' * 24


class ActionsTests(unittest.TestCase):

    def setUp(self):
        self.registry = Mock(workspace_id=LIBRARY)
        self.runtime = SimpleNamespace(registry=self.registry, site=sites.DEFAULT, folder='/library folder', root='/chosen folder')
        self.actions = Actions(lambda: self.runtime)

    def refused(self, work, *args, **options):
        with self.assertRaises(Refused) as refused:
            work(*args, **options)
        return refused.exception.code, str(refused.exception)

    def test_episode_inventory_is_a_read_only_paged_registry_call(self):
        expected = self.registry.episode_inventory.return_value = {'initialized': True, 'items': []}
        self.assertEqual(self.actions.episode_inventory('42', offset=200), expected)
        self.registry.episode_inventory.assert_called_once_with(LOCAL_OWNER, LIBRARY, series_id='42', offset=200)
        for series, offset in (('../file', 0), ('42', True), ('42', -1)):
            with self.assertRaises(Refused):
                self.actions.episode_inventory(series, offset)
        self.registry.episode_inventory.assert_called_once()

    def test_inventory_search_is_validated_before_dispatch(self):
        for args in ({'query': 'x' * 201}, {'initial': 'AA'}, {'order': 'random'}, {'series_id': '42', 'query': 'x'}):
            with self.assertRaises(Refused):
                self.actions.episode_inventory(**args)
        self.registry.episode_inventory.assert_not_called()
        self.actions.episode_inventory(query='moon', initial='M', order='desc')
        self.registry.episode_inventory.assert_called_once_with(LOCAL_OWNER, LIBRARY, series_id=None,
                                                               offset=0, query='moon', initial='M', order='desc')

    def test_unopened_provider_index_uses_the_selected_root_without_opening_a_runtime(self):
        with patch('comic_archive.episode_index.page', return_value={'initialized': False, 'items': []}) as read:
            self.assertFalse(self.actions.episode_inventory(provider='tappytoon')['initialized'])
        from pathlib import Path
        read.assert_called_once_with(Path('/chosen folder/Tappytoon/Library'), series_id=None, offset=0, saved_only=False)
        self.registry.resolve.assert_called_once_with(LOCAL_OWNER, LIBRARY)
        with self.assertRaises(Refused):
            self.actions.episode_inventory(provider='../other-library')

    def test_slow_reads_log_operation_site_and_duration_without_arguments_or_results(self):
        self.registry.saved_files.return_value = {'PRIVATE': 'secret result'}
        with patch('comic_archive.app_actions.time.monotonic', side_effect=[10, 12.75]), \
                self.assertLogs('comic_archive.desktop', 'INFO') as logged:
            self.actions._call('saved_files', 'PRIVATE token', locked=False, query='PRIVATE query')
        line = ' '.join(logged.output)
        self.assertIn('site=Tapas operation=saved_files seconds=2.750', line)
        self.assertNotIn('PRIVATE', line)
        self.assertNotIn('secret', line)

    def test_each_call_goes_to_the_open_library_as_its_local_owner(self):
        for name, method, args in (('go', 'start_account', ()), ('pause', 'pause_account', ()), ('signin', 'start_site_signin', ()),
                                   ('sign_out', 'sign_out_site', ()), ('speed', 'choose_speed', ('slow',)),
                                   ('cloud_enable', 'configure_cloud', ('b2', True)),
                                   ('cloud_confirm', 'confirm_cloud', ('b2', False)),
                                   ('cloud_cancel', 'cancel_cloud_signin', ()), ('cloud_upload', 'upload_cloud', ()),
                                   ('wifi_only', 'configure_network', (False,)), ('cloud_storage', 'choose_cloud_storage', ('separate',)),
                                   ('cloud_test', 'test_cloud', ('b2',)), ('task', 'task', (TASK,))):
            self.assertTrue(callable(getattr(LocalWorkspaceRegistry, method, None)), method)  # The real library has it.
            answer = getattr(self.registry, method).return_value = {'answer': name}
            self.assertEqual(getattr(self.actions, name)(*args), answer, name)
            getattr(self.registry, method).assert_called_once_with(LOCAL_OWNER, LIBRARY, *args)

    def test_save_choices_reaches_the_open_library_and_a_download_that_cannot_stop_says_to_wait(self):
        from unittest.mock import create_autospec
        library = create_autospec(LocalWorkspaceRegistry, instance=True)
        library.workspace_id = LIBRARY
        self.runtime.registry = library
        value = dict(bought=True, free=False, limited=True, unclassified=False, notes=True)
        library.choose_download_types.return_value = {'answer': 'saved'}
        self.assertEqual(self.actions.download_types(value), {'answer': 'saved'})
        library.choose_download_types.assert_called_once_with(LOCAL_OWNER, LIBRARY, value)
        library.choose_download_types.side_effect = DownloadSelectionChangeError('stop_timeout')
        with self.assertLogs('comic_archive', 'WARNING'):
            self.assertEqual(self.refused(self.actions.download_types, value), (
                'download_selection_change_failed',
                'Download choices could not be changed. The download was not restarted. Wait for it to stop, then try again.'))
        library.choose_download_types.reset_mock()
        self.assertEqual(self.refused(self.actions.download_types, value | {'bought': False, 'limited': False})[0],
                         'request_unavailable')
        library.choose_download_types.assert_not_called()


    def test_a_site_or_folder_change_is_followed_and_no_library_is_said_plainly(self):
        self.actions.go()
        self.runtime = SimpleNamespace(registry=Mock(workspace_id='b' * 32), site=sites.DEFAULT)
        self.actions.go()
        self.runtime.registry.start_account.assert_called_once_with(LOCAL_OWNER, 'b' * 32)
        self.registry.start_account.assert_called_once_with(LOCAL_OWNER, LIBRARY)
        self.runtime.registry = None
        self.assertEqual(self.refused(self.actions.go), ('service_unavailable', error_text('service_unavailable')))
        self.runtime = None
        self.assertEqual(self.refused(self.actions.poll), ('service_unavailable', error_text('service_unavailable')))

    def test_a_refusal_is_told_in_fixed_words_and_an_unexpected_failure_is_logged_by_kind_only(self):
        self.runtime.site = sites.DEFAULT
        cases = ((LibraryBusy('PRIVATE busy'), ('library_busy', error_text('library_busy', 'Tapas'))),
                 (DeviceFileOpenUnavailable('PRIVATE opener'), ('device_file_open_unavailable', NO_OPENER)),
                 (ArchiveError('PRIVATE refused'), ('request_unavailable', error_text('request_unavailable', 'Tapas'))))
        for error, expected in cases:
            self.registry.start_account.side_effect = error
            self.assertEqual(self.refused(self.actions.go), expected)
        self.registry.start_account.side_effect = RuntimeError('PRIVATE /home/someone/cookies')
        with self.assertLogs('comic_archive.desktop', 'ERROR') as logged:
            self.assertEqual(self.refused(self.actions.go), ('service_unavailable', error_text('service_unavailable', 'Tapas')))
        self.assertIn('start_account: RuntimeError', logged.output[0])
        self.assertNotIn('PRIVATE', '\n'.join(logged.output))
        # A call with its own words for a failure says those instead.
        self.registry.saved_files.side_effect = ArchiveError('PRIVATE')
        self.assertEqual(self.refused(self.actions.saved_files), ('request_unavailable', UNAVAILABLE))
        self.registry.saved_files.side_effect = OSError('PRIVATE')
        with self.assertLogs('comic_archive.desktop', 'ERROR'):
            self.assertEqual(self.refused(self.actions.saved_files), ('service_unavailable', UNAVAILABLE))

    def test_the_context_names_the_sites_and_the_folder(self):
        with patch('comic_archive.cloud_tools.offered', return_value=False):
            context = self.actions.context()
        self.assertEqual(context, {'sites': sites.choices(sites.DEFAULT), 'library_folder': '/library folder',
                                   'library_root': '/chosen folder',
                                   'cloud_offered': False, 'workspace_id': LIBRARY})
        self.assertEqual([(site['key'], site['available'], site['current']) for site in context['sites']],
                         [('tapas', True, True)])
        # Only a site that works can be chosen.
        later = dataclasses.replace(sites.named('webtoon'), key='later', available=False)
        with patch.object(sites, 'SITES', sites.SITES + (later,)):
            self.assertIsNone(sites.find('later')); self.assertIsNone(sites.find('nowhere'))
            self.assertIs(sites.find('tapas'), sites.DEFAULT); self.assertIsNone(sites.find('webtoon'))

    def test_a_refresh_reads_what_it_is_asked_for_and_a_failed_count_leaves_the_rest_standing(self):
        reading = self.actions.poll(network=False, cloud=False)
        self.assertEqual(set(reading), {'status', 'account', 'site_auth'})
        self.registry.cloud_status.assert_not_called(); self.registry.network_status.assert_not_called()
        self.registry.saved_files.return_value = {'file_count': 3}
        reading = self.actions.poll(task=TASK, library=True, refresh=True)
        self.assertEqual(set(reading), {'status', 'account', 'site_auth', 'cloud', 'cloud_auth', 'task', 'network', 'summary'})
        self.assertEqual(reading['summary'], {'file_count': 3})
        self.registry.task.assert_called_once_with(LOCAL_OWNER, LIBRARY, TASK)
        self.registry.saved_files.assert_called_once_with(LOCAL_OWNER, LIBRARY, location='all', query='', kind='all',
                                                          sort='saved_desc', offset=0, limit=50, summary=True, refresh=True)
        self.registry.saved_files.side_effect = ArchiveError('PRIVATE')
        self.assertIs(self.actions.poll(library=True)['summary'], False)
        # Any other read failing fails the whole refresh.
        self.registry.status.side_effect = ArchiveError('PRIVATE')
        self.assertEqual(self.refused(self.actions.poll)[0], 'request_unavailable')

    def test_storage_is_one_place_at_a_time_and_the_old_one_is_turned_off_first(self):
        self.registry.cloud_status.return_value = {'targets': []}
        targets = [{'provider': 'other', 'enabled': True}, {'provider': 'b2', 'enabled': False}]
        self.assertEqual(self.actions.choose_storage('b2', targets), {'targets': []})
        self.assertEqual([c for c in self.registry.mock_calls if c[0] == 'configure_cloud'],
                         [call.configure_cloud(LOCAL_OWNER, LIBRARY, 'other', False), call.configure_cloud(LOCAL_OWNER, LIBRARY, 'b2', True)])
        self.registry.reset_mock()
        self.actions.choose_storage('device', [{'provider': 'b2', 'enabled': True}])
        self.registry.configure_cloud.assert_called_once_with(LOCAL_OWNER, LIBRARY, 'b2', False)
        self.registry.reset_mock()
        # Choosing the place already chosen turns nothing off.
        self.actions.choose_storage('b2', [{'provider': 'b2', 'enabled': True}])
        self.registry.configure_cloud.assert_called_once_with(LOCAL_OWNER, LIBRARY, 'b2', True)

    def test_a_value_the_window_could_not_have_offered_is_refused_before_the_library_is_asked(self):
        refusals = ((self.actions.cloud_storage, 'both'), (self.actions.cloud_storage, None), (self.actions.cloud_test, 'google'),
                    (self.actions.cloud_cleanup, '../outside'), (self.actions.task, 'job-xyz'), (self.actions.task, None),
                    (self.actions.task, TASK + '0'), (self.actions.wifi_only, 'false'), (self.actions.wifi_only, 0),
                    (self.actions.cloud_signin, 'b2', {'password': 'PRIVATE'}), (self.actions.cloud_signin, 'google', {}))
        for work, *args in refusals:
            self.assertEqual(self.refused(work, *args), ('request_unavailable', error_text('request_unavailable')), args)
        for options in ({'kind': 'everything'}, {'limit': 0}, {'path': '/PRIVATE'}, {'query': 'x' * 201}):
            self.assertEqual(self.refused(self.actions.saved_files, **options)[0], 'request_unavailable', options)
        self.assertEqual(self.registry.mock_calls, [])
        test_id = 'f257c685-2a39-4e16-8dc0-353338e2f7d7'
        self.actions.cloud_cleanup(test_id)
        self.registry.cleanup_cloud_test.assert_called_once_with(LOCAL_OWNER, LIBRARY, test_id)
        credentials = {'key_id': 'K' * 12, 'application_key': 'A' * 31}
        self.actions.cloud_signin('b2', credentials)
        self.registry.start_cloud_signin.assert_called_once_with(LOCAL_OWNER, LIBRARY, 'b2', credentials)

    def test_saved_files_options_are_checked_as_the_catalog_takes_them(self):
        self.actions.saved_files(summary=True, refresh=False, query='long series', kind='episodes', sort='series',
                                 offset=50, limit=25, location='device')
        self.registry.saved_files.assert_called_once_with(LOCAL_OWNER, LIBRARY, location='device', query='long series',
                                                          kind='episodes', sort='series', offset=50, limit=25,
                                                          summary=True, refresh=False)

    def test_calls_that_change_the_library_take_turns_and_reading_saved_files_does_not_wait_for_them(self):
        held, release = threading.Event(), threading.Event()

        def hold():
            with self.actions._turn:
                held.set(); release.wait(10)
        holder = threading.Thread(target=hold); holder.start()
        self.assertTrue(held.wait(5))
        try:
            done = threading.Event()
            waiting = threading.Thread(target=lambda: (self.actions.pause(), done.set())); waiting.start()
            self.registry.saved_files.return_value = {'files': []}
            self.assertEqual(self.actions.saved_files(), {'files': []})
            self.assertFalse(done.wait(.3))
            self.registry.pause_account.assert_not_called()
        finally:
            release.set()
        holder.join(5); waiting.join(5)
        self.assertTrue(done.is_set())
        self.registry.pause_account.assert_called_once_with(LOCAL_OWNER, LIBRARY)


class ReceivedTests(unittest.TestCase):

    def test_all_provider_cards_measure_batches_completed_between_minute_refreshes(self):
        for provider in ('tapas', 'webtoon', 'tappytoon'):
            with self.subTest(provider=provider):
                state = State(sites=[{'key': provider, 'name': provider, 'current': True}],
                              network_at=1000, library_at=1000)
                # Both polls see a zero-byte series check. Two intervening download batches transferred 12 MB.
                for at, count in ((1000, 3_000_000), (1060, 15_000_000)):
                    received(state, self.reading(status={'last_run': {'id': f'check-{at}'},
                                                        'progress': {'downloaded_bytes': 0}},
                                                account={'status': 'running', 'transfer': {
                                                    'scope': 900.0, 'downloaded_bytes': count}}), at)
                self.assertEqual(state.speed(), 200_000)
                self.assertEqual(app_actions.due(state, 1060), (True, False, False))
                # The common rendering path uses the measured rate for every provider.
                from comic_archive.dashboard_model import view
                rendered = view(state, 1060)
                self.assertIn('200 KB/s', str(rendered))

    def reading(self, **values):
        return {'status': {'workspace_id': LIBRARY}, 'account': {'status': 'stopped'}, 'site_auth': {'status': 'idle'}} | values

    def test_what_a_refresh_reads_besides_the_dashboard_is_due_by_its_own_clock(self):
        state = State(network_at=1000, library_at=1000)
        self.assertEqual(due(state, 1000 + NETWORK_SECONDS), (False, False, False))
        self.assertEqual(due(state, 1001 + NETWORK_SECONDS), (True, False, False))
        self.assertEqual(due(state, 1001 + LIBRARY_SECONDS), (True, True, False))
        state.library_refresh = True
        self.assertEqual(due(state, 1000), (False, True, True))

    def test_a_refresh_is_put_on_the_state_and_what_it_did_not_read_is_kept(self):
        state = State(cloud={'targets': ['kept']}, message=Message('Could not refresh', error=True, polling=True), offline=True)
        self.assertFalse(received(state, self.reading(network={'allowed': True}), 500))
        self.assertEqual((state.status, state.account, state.site_auth, state.network), ({'workspace_id': LIBRARY},
                         {'status': 'stopped'}, {'status': 'idle'}, {'allowed': True}))
        self.assertEqual((state.cloud, state.network_at, state.account_at, state.refreshed_at), ({'targets': ['kept']}, 500, 500, 500))
        self.assertTrue(state.loaded); self.assertFalse(state.offline); self.assertIsNone(state.message)
        received(state, self.reading(), 600)
        self.assertEqual(state.network_at, 500)
        # What the download step had saved at each refresh, from which its card works out the speed.
        for at, count in ((700, 1_000_000), (705, 3_000_000)):
            received(state, self.reading(status={'last_run': {'id': 'run-1'}, 'progress': {'phase': 'archive', 'downloaded_bytes': count}}), at)
        self.assertEqual(state.speed(), 400_000)

    def test_the_saved_files_counts_come_with_their_places_and_a_failed_count_keeps_the_places(self):
        state = State(library_refresh=True)
        received(state, self.reading(summary={'file_count': 2, 'locations': [{'id': 'device'}]}), 700)
        self.assertEqual((state.summary, state.locations, state.library_at, state.library_refresh),
                         ({'file_count': 2, 'locations': [{'id': 'device'}]}, [{'id': 'device'}], 700, False))
        received(state, self.reading(summary=False), 800)
        self.assertEqual((state.summary, state.locations, state.library_at), (False, [{'id': 'device'}], 800))

    def test_a_finished_cloud_task_is_said_beside_the_cloud_buttons_and_the_files_are_counted_again(self):
        state = State(task=TASK, task_kind='cloud')
        received(state, self.reading(task={'status': 'running'}), 10, task=TASK)
        self.assertEqual((state.task, state.cloud_message, state.library_refresh), (TASK, None, False))
        received(state, self.reading(task={'status': 'ok', 'result': {'uploaded_episodes': 2, 'local_archives_deleted': 1}}), 20, task=TASK)
        self.assertEqual(state.cloud_message, Message('2 uploads verified; 1 local archives removed.', False))
        self.assertEqual((state.task, state.task_kind, state.library_refresh, state.message), (None, None, True, None))
        state = State(task=TASK, task_kind='cloud-test')
        received(state, self.reading(task={'status': 'error', 'code': 'task_failed'}), 30, task=TASK)
        self.assertEqual(state.cloud_message, Message(error_text('task_failed'), True))
        self.assertEqual((state.message.text, state.message.error, state.task), (error_text('task_failed'), True, None))

    def test_a_task_started_since_the_refresh_was_asked_for_is_left_alone(self):
        state = State(task=LATER, task_kind='cloud')
        received(state, self.reading(task={'status': 'ok', 'result': {}}), 10, task=TASK)
        self.assertEqual((state.task, state.cloud_message, state.library_refresh), (LATER, None, False))

    def test_a_download_that_has_just_finished_has_its_files_counted_again(self):
        state = State(account={'status': 'running'})
        received(state, self.reading(account={'status': 'finished'}), 10)
        self.assertTrue(state.library_refresh)
        state.library_refresh = False
        received(state, self.reading(account={'status': 'finished'}), 20)
        self.assertFalse(state.library_refresh)

    def test_a_download_that_was_paused_or_held_has_its_files_counted_again_once_the_downloader_has_stopped_saving(self):
        busy, ready = {'worker': {'reported_state': 'busy'}}, {'worker': {'reported_state': 'ready'}}
        for ended in ('stopped', 'held'):
            with self.subTest(ended=ended):
                state = State()
                received(state, self.reading(status=busy, account={'status': 'running'}), 10)
                self.assertFalse(state.library_refresh)
                # Paused, with the image it was saving still on its way to the disk.
                received(state, self.reading(status=busy, account={'status': ended}), 20)
                self.assertFalse(state.library_refresh)
                received(state, self.reading(status=ready, account={'status': ended}), 30)
                self.assertTrue(state.library_refresh)
                # Once only: nothing more is saved until the next Go.
                state.library_refresh = False
                received(state, self.reading(status=ready, account={'status': ended}), 40)
                self.assertFalse(state.library_refresh)
        # A library opened with its download paused, and a run that only got the episode list, saved nothing.
        state = State()
        received(state, self.reading(status=ready), 10)
        received(state, self.reading(status=busy, account={'status': 'running', 'list_only': True}), 20)
        received(state, self.reading(status=ready), 30)
        self.assertFalse(state.library_refresh)

    def test_a_cloud_key_that_has_just_connected_empties_the_key_fields_once(self):
        state = State(cloud_auth={'status': 'running'}, bucket_draft='my-bucket')
        self.assertTrue(received(state, self.reading(cloud_auth={'status': 'connected'}), 10))
        self.assertEqual((state.bucket_draft, state.library_refresh, state.cloud_auth), (None, True, {'status': 'connected'}))
        state.bucket_draft = 'typed-again'
        self.assertFalse(received(state, self.reading(cloud_auth={'status': 'connected'}), 20))
        self.assertEqual(state.bucket_draft, 'typed-again')

    def test_the_log_names_no_path_or_text_from_an_exception(self):
        try:
            raise OSError('PRIVATE /home/someone')
        except OSError as error:
            text = app_actions.described(error)
        self.assertTrue(text.startswith('OSError at test_app_actions.py:'))
        self.assertNotIn('PRIVATE', text); self.assertNotIn('/home', text)


if __name__ == '__main__':
    unittest.main()
