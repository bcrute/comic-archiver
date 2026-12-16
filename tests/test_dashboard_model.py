"""What the dashboard and the Downloads settings say and allow, decided without a window."""
import unittest

from comic_archive import dashboard_model as model
from comic_archive.dashboard_model import Message, State

NOW = 1_000_000.0
TAPAS = {'key': 'tapas', 'name': 'Tapas', 'available': True, 'current': True}
TAPPYTOON = {'key': 'tappytoon', 'name': 'Tappytoon', 'available': True, 'current': False}


def state(**changes):
    """A library read a moment ago: signed in, the downloader ready, the download paused."""
    values = dict(sites=[TAPAS], library_folder='/library', loaded=True, refreshed_at=NOW,
                  status={'session_configured': True, 'worker': {'reported_state': 'ready'}, 'episodes_by_status': {'archived': 3}},
                  account={'status': 'stopped', 'configured': True}, site_auth={'status': 'idle'},
                  network={'wifi_only': True, 'allowed': True})
    values.update(changes)
    return State(**values)


def account(**changes):
    return {'status': 'running', 'configured': True, 'phase': 'archive'} | changes


def view(**changes):
    return model.view(state(**changes), NOW)


def action(v):
    """The card's one button: what it does, what it says, and whether it can be pressed."""
    return v['action'], v['action_text'], v['action_enabled']


def fields(v):
    """A card's rows as {field: (value, warning)}."""
    return {row['name']: (row['value'], row['warning']) for row in v['rows']}


class WordingTests(unittest.TestCase):
    def test_history_restoration_is_live_and_bounded(self):
        from comic_archive.monitoring import _progress
        for current, expected in [(152, 'Restoring purchase history · 152 of 347 pages'),
                                  (348, 'Purchase history · 347 pages read'), (True, 'Purchase history · 347 pages read')]:
            s = state(account=account(phase='series', purchase_history={'status': 'pending', 'pages': 347}))
            s.status['progress'] = _progress(dict(status='running', phase='purchase_history',
                                                  history_replayed=current, history_target=347))
            self.assertEqual(fields(model.card_summary(s, model.view(s, NOW)))['Status'][0], expected)
        finished = view(account=account(status='finished', purchase_history={'status': 'partial', 'code': 'history_overlap'}))
        self.assertIn('Tapas repeated purchases', finished['status_details'])

    def test_image_countdown_uses_elapsed_time_and_only_claims_a_known_last_page(self):
        for detail, expected in (({}, 'Retrying images in 28s'), ({'pages_left': 1}, '1 page left · retrying in 28s')):
            s = state(account=account(retry={'reason': 'images', 'seconds': 30} | detail), account_at=NOW)
            self.assertEqual(fields(model.card_summary(s, model.view(s, NOW + 2)))['Status'][0], expected)
            self.assertEqual(fields(model.card_summary(s, model.view(s, NOW + 31)))['Status'][0], 'Image retry due')

    def test_incomplete_listing_is_attention_without_a_damage_claim_or_estimate(self):
        for audit in ({'series_scan_gap_count': 1}, {}):
            with self.subTest(audit=audit):
                s = state(account={'status': 'held', 'configured': True, 'code': 'archive_incomplete', 'audit': audit},
                          status={'session_configured': True, 'worker': {'reported_state': 'ready'},
                                  'series_scan_gap_count': 1,
                                  # A figure that would be shown, so only the hold can be what hides it.
                                  'estimate': {'waiting_episodes': 0, 'seconds': 3600, 'unchecked_series': 1,
                                               'left_bytes': 480_000_000}})
                summary = model.card_summary(s, model.view(s, NOW))
                rows = {row['name']: row for row in summary['rows']}
                self.assertEqual((summary['state'], summary['appearance']), ('Needs attention', 'attention'))
                self.assertEqual(rows['Status']['value'], '1 series list is incomplete')
                self.assertEqual((rows['Time left']['value'], rows['Space']['value']), ('—', '—'))
                self.assertTrue(rows['Status']['warning'])

    def test_episode_types_keep_stable_rows_and_distinguish_unknown_counts(self):
        rows = model.episode_types({})
        self.assertEqual([row['label'] for row in rows], ['Free', 'Bought / unlocked', 'Limited', 'Unknown type'])
        self.assertTrue(all(row['saved'] == '—' and row['waiting'] == '—' for row in rows))
        rows = model.episode_types({'episode_types': {'free': {'saved': 1200, 'waiting': 0},
                                                     'limited': {'saved': -1, 'waiting': True}}})
        self.assertEqual((rows[0]['saved'], rows[0]['waiting']), ('1,200', '0'))
        self.assertEqual((rows[2]['saved'], rows[2]['waiting']), ('—', '—'))

    def test_a_refusal_is_worded_for_its_code_and_names_the_open_site(self):
        self.assertEqual(model.error_text('login_required', 'Webtoon'), 'Your Webtoon session needs a fresh login.')
        self.assertIn('Tapas declined the request', model.error_text('source_refused'))
        self.assertEqual(model.error_text('library_busy'), 'An import is active. Try again after this batch finishes.')
        self.assertEqual(model.error_text('cloud_cap'), model.CLOUD_HINTS['cloud_cap'] + ' Local episodes are retained.')
        self.assertEqual(model.error_text('anything else'), 'The action could not be completed.')

    def test_counts_times_and_sizes_are_said_the_way_a_person_would(self):
        for value, shown in ((5, 5), (-1, 0), (True, 0), (2.0, 0), ('3', 0), (None, 0)):
            self.assertEqual(model.number(value), shown)
        self.assertEqual(model.display(1234567), '1,234,567')
        for seconds, said in ((59, '0m 59s'), (61, '1m 1s'), (3600, '1h 0m'), (7322.5, '2h 2m'),
                              (-1, None), (float('inf'), None), ('5', None)):
            self.assertEqual(model.duration(seconds), said)
        for seconds, said in ((60, '5 minutes'), (1500, '25 minutes'), (4000, 'an hour'), (7200, '2 hours'),
                              (3 * 86400, '3 days'), (21 * 86400, '3 weeks'), (90 * 86400, '3 months')):
            self.assertEqual(model.span(seconds), said)
        for size, said in ((2e12, '2.0 TB'), (25e9, '25 GB'), (2.5e9, '2.5 GB'), (300e6, '300 MB'), (1, '1 MB')):
            self.assertEqual(model.room(size), said)
        for seconds, said in ((10, 'a few seconds'), (60, 'about a minute'), (600, 'about 10 minutes')):
            self.assertEqual(model.wait_text(seconds), said)

    def test_series_out_of_view_are_counted_in_words_and_nothing_is_said_when_none_is(self):
        self.assertEqual(model.series_left_out({'series_count': 5, 'listed_series_count': 3}),
                         "Not shown while Free is off: 2 series known only from the site's free listings or public catalog.")
        # With the Wait Until Free list left out as well, both choices and both lists are named.
        self.assertEqual(model.series_left_out({'series_count': 5, 'listed_series_count': 3,
                                                'lists_left_out': ['free_episodes', 'wait_until_free']}),
                         'Not shown while Free and Limited unlocks are off: '
                         "2 series known only from the site's free listings, public catalog or Wait Until Free.")
        self.assertEqual(model.series_left_out({'series_count': 5, 'listed_series_count': 3, 'lists_left_out': ['free_episodes']}),
                         "Not shown while Free is off: 2 series known only from the site's free listings or public catalog.")
        # None out of view, a status from before the count, and no status at all say nothing.
        for status in ({'series_count': 5, 'listed_series_count': 5}, {'series_count': 5}, {}, None):
            self.assertEqual(model.series_left_out(status), '')

    def test_paid_scope_explains_what_the_count_means_in_each_mode(self):
        status = {'listed_series_count': 801, 'selected_series_count': 8}
        types = dict(bought=True, free=False, limited=False, unclassified=False)
        def wording(bulk, list_only=False, **changes):
            return model.paid_series_choice(status, {'download_types': types | changes}, bulk, list_only)

        heading = 'Search all 801 series for unlocks'
        self.assertEqual(wording('on'), (heading, 'Automatically save permanent unlocks and free episodes in the same series. No picks needed.'))
        self.assertEqual(wording('on', True), (heading, 'List permanent unlocks and free episodes in the same series. Choose Episode files to save them automatically.'))
        for bulk in ('mixed', 'off'):
            self.assertEqual(wording(bulk, True), (heading, 'List permanent unlocks and free episodes in the same series. Your picks apply when saving files.'))
        self.assertIn('8 of 801', wording('mixed')[0])
        self.assertNotIn('No picks needed', wording('mixed')[1])
        self.assertEqual(wording('off'), ('Chosen to download: nothing', ''))
        for key in ('free', 'limited', 'unclassified'):
            self.assertEqual(wording('on', **{key: True}), ('', ''))
        self.assertEqual(model.paid_series_choice(None, {'download_types': None}, 'on', False), ('', ''))
        self.assertEqual(model.paid_series_choice(None, {'download_types': types}, 'on', False)[0], 'Search your series for unlocks')

    def test_a_card_says_which_series_are_chosen_by_count_and_never_claims_more_than_it_knows(self):
        def line(bulk, listed=None, chosen=None):
            return model.series_choice({'series_count': listed, 'selected_series_count': chosen}, bulk)
        # Nothing listed yet: every policy says the same, since there is nothing to count or to have chosen from.
        for bulk in ('on', 'off', 'mixed'):
            self.assertEqual(line(bulk, 0, 0), 'Chosen to download: everything in your lists')
        self.assertEqual(model.series_choice(None, 'on'), 'Chosen to download: everything in your lists')
        self.assertEqual(line('on', 1460, 1460), 'Chosen to download: all 1,460 series in your lists')
        self.assertEqual(line('off', 1460, 0), 'Chosen to download: nothing')
        self.assertEqual(line('mixed', 1460, 12), 'Chosen to download: 12 of 1,460 series in your lists')
        self.assertEqual(line('mixed', 1460, 1459), 'Chosen to download: 1,459 of 1,460 series in your lists')
        # Every series or none, with single episodes chosen inside them: a count of series would mislead.
        for chosen in (1460, 0):
            self.assertEqual(line('mixed', 1460, chosen), 'Chosen to download: your choice of episodes from 1,460 series')
        # A count that is not one is no count.
        self.assertEqual(line('mixed', 1460, 'x'), 'Chosen to download: your choice of episodes from 1,460 series')
        self.assertEqual(line('on', True, 3), 'Chosen to download: everything in your lists')

    def test_time_left_waits_for_an_estimate_and_says_what_is_still_to_check(self):
        self.assertEqual(model.time_left(None), '')
        self.assertEqual(model.time_left({'waiting_episodes': 0, 'unchecked_series': 0, 'seconds': 60}), '')
        self.assertTrue(model.time_left({'waiting_episodes': 4}).startswith('Working out how long'))
        self.assertEqual(model.time_left({'waiting_episodes': 1, 'seconds': 7200}),
                         'About 2 hours of downloading left at the pace of the last five minutes. 1 episode is waiting. '
                         'It only continues while this app is open.')
        rough = model.time_left({'waiting_episodes': 2, 'unchecked_series': 1, 'seconds': 7200})
        self.assertIn('2 episodes are waiting and 1 series has not been checked yet, so this is a rough guess.', rough)
        self.assertIn('3 series have not', model.time_left({'unchecked_series': 3, 'seconds': 60}))

    def test_android_estimate_keeps_desktop_numbers_without_the_window_lifetime_rule(self):
        estimate = {'waiting_episodes': 2, 'unchecked_series': 1, 'seconds': 7200}
        desktop = model.time_left(estimate)
        android = model.time_left(estimate, background=True)
        self.assertEqual(desktop.split(' It only continues')[0], android.split(' Android may limit')[0])
        self.assertIn('Reopen the app and press Go if saving stops.', android)
        self.assertNotIn('only continues while this app is open', android)
        self.assertEqual(model.time_left(None, background=True), '')
        self.assertEqual(model.time_left({'waiting_episodes': 0}, background=True), '')
        self.assertEqual(model.time_left({'waiting_episodes': 2}, background=True),
                         model.time_left({'waiting_episodes': 2}))

    def test_space_needed_says_the_whole_library_and_whether_the_disk_holds_it(self):
        self.assertEqual(model.space_needed(None), '')
        self.assertEqual(model.space_needed({'waiting_episodes': 0}), '')
        self.assertEqual(model.space_needed({'waiting_episodes': 1}), '')
        self.assertEqual(model.space_needed({'waiting_episodes': 1, 'left_bytes': 2_000_000_000}),
                         'Your whole library should take about 2.0 GB of space.')
        said = model.space_needed({'waiting_episodes': 1, 'unchecked_series': 2, 'saved_bytes': 1_000_000_000,
                                   'left_bytes': 2_000_000_000, 'free_bytes': 500_000_000})
        self.assertEqual(said, 'Your whole library should take about 3.0 GB of space: 1.0 GB is saved and about 2.0 GB is '
                               'still to come. This is a rough guess until every series has been checked. This disk has only '
                               '500 MB free, which is not enough for the rest.')
        self.assertTrue(model.space_needed({'waiting_episodes': 1, 'left_bytes': 10, 'free_bytes': 50_000_000_000})
                        .endswith('This disk has 50 GB free.'))

    def test_a_held_download_says_why_it_stopped_in_a_few_words_and_leaves_what_to_do_to_the_buttons(self):
        cases = {('archive_incomplete', 1): '1 episode could not be saved',
                 ('archive_incomplete', 3): '3 episodes could not be saved',
                 ('archive_incomplete', 0): 'Completion needs another check',
                 ('source_refused', 0): 'Tapas declined the request',
                 ('source_recovery_limit', 0): 'Tapas declined the request',
                 ('source_access_changed', 0): 'Tapas still would not send an episode after waiting',
                 ('network_policy', 0): 'The connection was not Wi-Fi or wired',
                 ('network_unavailable', 0): 'Tapas could not be reached several times in a row',
                 ('network_recovery_limit', 0): 'Tapas could not be reached several times in a row',
                 ('no_progress', 0): 'The last few tries saved nothing new',
                 ('scan_no_progress', 0): 'The last few tries saved nothing new',
                 ('cancelled', 0): '',
                 ('login_required', 0): 'The sign-in had expired',
                 ('cloud_space', 0): 'An upload to cloud storage stopped. ' + model.CLOUD_HINTS['cloud_space'],
                 ('mystery', 0): 'It stopped unexpectedly; if it stops again, send the log from Support'}
        for (code, missing), said in cases.items():
            with self.subTest(code=code, missing=missing):
                self.assertEqual(model.held_reason(code, 'Tapas', missing), said)
                self.assertNotIn('Go', said)

    def test_the_step_in_progress_is_counted_only_while_it_runs(self):
        self.assertEqual(model.step_progress(None), '')
        self.assertEqual(model.step_progress({'status': 'running', 'phase': 'archive', 'cancellation_requested': True}), '')
        self.assertEqual(model.step_progress({'status': 'done', 'phase': 'archive'}), '')
        self.assertEqual(model.step_progress({'status': 'running', 'phase': 'lists'}), '')
        self.assertEqual(model.step_progress({'status': 'running', 'phase': 'scan', 'series_checks_completed': 2,
                                              'series_check_target_count': 9}), 'Checked 2 of 9 series in this step.')
        self.assertEqual(model.step_progress({'status': 'running', 'phase': 'scan'}), '')
        self.assertEqual(model.step_progress({'status': 'running', 'phase': 'archive', 'completed': 4, 'downloaded_pages': 1}),
                         '4 saved in this step | 1 image.')
        self.assertEqual(model.step_progress({'status': 'running', 'phase': 'archive', 'completed': 1, 'downloaded_pages': 12,
                                              'downloaded_chapters': 1}), '1 saved in this step | 11 images | 1 novel chapter.')
        self.assertIn('2 novel chapters', model.step_progress({'status': 'running', 'phase': 'archive', 'downloaded_chapters': 2}))


class StateTests(unittest.TestCase):
    def test_the_open_site_is_named_and_tapas_until_the_sites_are_known(self):
        self.assertEqual(State().site(), 'Tapas')
        self.assertEqual(State(sites=[dict(TAPAS, current=False), dict(TAPPYTOON, current=True)]).site(), 'Tappytoon')

    def test_a_sign_in_is_timed_from_when_it_first_connected(self):
        s = State()
        s.received_site_auth({'status': 'connected'}, NOW)
        s.received_site_auth({'status': 'connected'}, NOW + 50)
        self.assertEqual(s.connected_at, NOW)
        s.received_site_auth(None, NOW + 60)
        self.assertIsNone(s.site_auth)
        self.assertEqual(s.since_account(NOW), 0)
        s.received_account({'status': 'running'}, NOW)
        self.assertEqual((s.since_account(NOW + 7.9), s.refreshed_at), (7, NOW))

    def test_a_good_refresh_clears_a_refresh_failure_and_an_old_failure_but_not_a_new_one(self):
        s = State()
        s.refresh_failed()
        self.assertTrue(s.offline and s.message.error and s.message.polling)
        s.refreshed(NOW)
        self.assertIsNone(s.message)
        self.assertFalse(s.offline)
        s.failed('Refused.', NOW)
        s.refreshed(NOW + model.MESSAGE_SECONDS)
        self.assertEqual(s.message, Message('Refused.', True, NOW + model.MESSAGE_SECONDS))
        s.refreshed(NOW + model.MESSAGE_SECONDS + 1)
        self.assertIsNone(s.message)
        s.message = Message('Doing something.')
        s.refreshed(NOW)
        self.assertIsNotNone(s.message)

    def test_cloud_targets_are_read_safely_before_the_cloud_is_known(self):
        self.assertEqual(State().cloud_targets(), [])
        self.assertIsNone(State().target())
        s = State(cloud={'targets': [{'provider': 'other'}, {'provider': 'b2', 'bucket': 'x'}]})
        self.assertEqual(s.target()['bucket'], 'x')

    def test_a_downloader_that_has_not_reported_is_starting_for_two_minutes_after_a_sign_in(self):
        s = state(status={'worker': {'reported_state': 'offline'}}, site_auth={'status': 'connected'}, connected_at=NOW)
        self.assertEqual(model.worker_state(s, NOW + model.STARTING_SECONDS - 1), 'starting')
        self.assertEqual(model.worker_state(s, NOW + model.STARTING_SECONDS), 'offline')
        # Once its time is up it is looked at once more, and only once for that sign-in.
        self.assertFalse(model.start_overdue(s, NOW + model.STARTING_SECONDS - 1))
        self.assertTrue(model.start_overdue(s, NOW + model.STARTING_SECONDS))
        s.start_read = s.connected_at
        self.assertFalse(model.start_overdue(s, NOW + model.STARTING_SECONDS))
        s.start_read = 0
        s.status = {'worker': {'reported_state': 'ready'}}
        self.assertFalse(model.start_overdue(s, NOW + model.STARTING_SECONDS))
        s.status = {'worker': {'reported_state': 'offline'}}
        s.site_auth = {'status': 'idle'}
        self.assertFalse(model.start_overdue(s, NOW + model.STARTING_SECONDS))
        self.assertEqual(model.worker_state(s, NOW), 'offline')
        never = state(status={'worker': {'reported_state': 'offline'}}, site_auth={'status': 'connected'})
        self.assertFalse(model.start_overdue(never, NOW))  # No sign-in was kept in this window.

    def test_a_saved_sign_in_whose_downloader_did_not_start_stays_signed_in_and_says_at_once_that_the_downloader_is_offline(self):
        offline = {'session_configured': True, 'worker': {'reported_state': 'offline'}}
        s = state(status=offline, site_auth={'status': 'connected', 'worker': 'offline'}, connected_at=NOW)
        v = model.view(s, NOW + 1)
        self.assertEqual((v['session_word'], v['worker_word']), ('Connected', 'Offline'))
        self.assertEqual(v['signin_status'], 'You are signed in to Tapas, but the downloader did not start. Close Comic Archiver and open it again.')
        self.assertTrue(v['signin_status_error'])
        self.assertEqual(action(v), ('signin', 'Sign in', True))
        # A downloader that is heard from after all leaves nothing to say.
        s.status = {'session_configured': True, 'worker': {'reported_state': 'ready'}}
        v = model.view(s, NOW + 1)
        self.assertEqual((v['worker_word'], v['signin_status'], v['signin_status_error']), ('Ready', '', False))
        # A sign-in whose downloader was started is given its time to say so, with nothing called wrong.
        started = model.view(state(status=offline, site_auth={'status': 'connected'}, connected_at=NOW), NOW + 1)
        self.assertEqual((started['worker_word'], started['signin_status'], started['signin_status_error']), ('Starting', '', False))

    def test_new_episodes_are_said_to_go_to_the_chosen_cloud_or_the_folder(self):
        b2 = {'targets': [{'provider': 'b2', 'connected': True, 'enabled': True}]}
        other = {'targets': [{'provider': 'other', 'connected': True, 'enabled': True}]}
        self.assertEqual(model.save_place(state(cloud=b2)), 'Backblaze B2')
        self.assertEqual(model.save_place(state(cloud=other)), 'Cloud storage')
        self.assertEqual(model.save_place(state(cloud=b2, cloud_offered=False)), '/library')
        self.assertEqual(model.save_place(state(cloud={'targets': [{'provider': 'b2', 'connected': True}]})), '/library')
        self.assertEqual(model.save_place(State()), '')
        # Every site's folder is in the one chosen in Settings: that is where saving goes.
        self.assertEqual(model.save_place(state(library_root='/chosen')), '/chosen')


class ButtonTests(unittest.TestCase):
    def test_go_is_offered_only_when_the_downloader_is_ready_and_nothing_else_runs(self):
        self.assertTrue(view()['go_enabled'])
        self.assertEqual(action(view()), ('go', 'Continue', True))
        self.assertEqual(action(view(account={'status': 'finished', 'configured': True})), ('go', 'Start', True))
        for name, changes in {'busy': {'busy': True}, 'task': {'task': 'job-1'}, 'cloud sign-in': {'cloud_auth': {'status': 'running'}},
                              'no account': {'account': None}, 'signed out': {'status': {'worker': {'reported_state': 'ready'}}},
                              'signing in': {'site_auth': {'status': 'running'}}, 'running': {'account': account()},
                              'worker busy': {'status': {'session_configured': True, 'worker': {'reported_state': 'busy'}}},
                              'wait': {'account': {'status': 'stopped', 'go_after_seconds': 30}, 'account_at': NOW}}.items():
            with self.subTest(name):
                self.assertFalse(view(**changes)['go_enabled'])
        self.assertTrue(view(account={'status': 'stopped', 'go_after_seconds': 30}, account_at=NOW - 31)['go_enabled'])
        # While it saves, the one button pauses it.
        self.assertEqual(action(view(account=account())), ('pause', 'Pause', True))
        self.assertEqual(action(view(account=account(), busy=True)), ('pause', 'Pause', False))
        # Before anything is read, the button waits.
        self.assertEqual(action(view(status=None)), ('go', 'Continue', False))

    def test_the_one_button_signs_in_when_that_would_help_and_waits_while_saving(self):
        self.assertEqual(action(view(status={'worker': {'reported_state': 'ready'}})), ('signin', 'Sign in', True))
        offline = view(status={'session_configured': True, 'worker': {'reported_state': 'offline'}})
        self.assertEqual(action(offline), ('signin', 'Sign in', True))
        self.assertEqual(action(view(site_auth={'status': 'running'})), ('signin', 'Signing in…', False))
        signed_out = {'status': {'worker': {'reported_state': 'busy'}}}
        self.assertEqual(action(view(**signed_out)), ('signin', 'Sign in', False))  # Not while a step finishes.
        self.assertEqual(action(view(busy=True, status={'worker': {}})), ('signin', 'Sign in', False))
        # Saving goes on while the site's sign-in lapses: the button still pauses it.
        self.assertEqual(action(view(account=account(), status={'worker': {'reported_state': 'busy'}}))[0], 'pause')
        relogin = view(account={'status': 'held', 'code': 'login_required'})
        self.assertEqual(action(relogin), ('signin', 'Sign in', True))
        self.assertEqual(fields(relogin)['Status'], ('Sign in to continue', True))

    def test_a_saved_sign_in_the_site_no_longer_knows_asks_for_a_sign_in_before_go(self):
        expired = view(site_auth={'status': 'expired'})
        self.assertFalse(expired['go_enabled']); self.assertEqual(action(expired), ('signin', 'Sign in', True))
        self.assertEqual((expired['title'], expired['state'], expired['session']), ('Sign in again', 'Sign-in needed', 'Tapas · Sign-in needed'))
        self.assertEqual(fields(expired)['Account'], ('Sign-in needed', True))
        # One the site still names is connected, whatever the last run found; an unanswered check changes nothing.
        verified = view(site_auth={'status': 'verified'}, account={'status': 'held', 'code': 'login_required'})
        self.assertTrue(verified['go_enabled']); self.assertEqual(verified['session'], 'Tapas · Connected')
        self.assertTrue(view()['go_enabled']); self.assertEqual(view()['session'], 'Tapas · Session saved')

    def test_a_later_login_failure_outweighs_the_check_before_go_even_after_refreshes(self):
        for auth in ('verified', 'connected'):
            with self.subTest(auth=auth):
                s = state(site_auth={'status': auth})
                s.received_account(account(), NOW + 1)
                s.received_account({'status': 'held', 'code': 'login_required'}, NOW + 2)
                s.received_site_auth({'status': auth}, NOW + 2)
                failed = model.view(s, NOW + 2)
                self.assertFalse(failed['go_enabled'])
                self.assertEqual(action(failed), ('signin', 'Sign in', True))
                self.assertEqual(failed['session'], 'Tapas · Sign-in needed')
                self.assertEqual(fields(failed)['Status'], ('Sign in to continue', True))
                # Signing in again clears the old failure; repeating its result does not.
                s.received_site_auth({'status': 'running'}, NOW + 3)
                s.received_site_auth({'status': 'connected'}, NOW + 4)
                self.assertTrue(model.view(s, NOW + 4)['go_enabled'])
                self.assertEqual(fields(model.view(s, NOW + 4))['Status'], ('The sign-in had expired', True))

    def test_a_late_startup_check_cannot_hide_a_failure_after_go_and_pause_keeps_a_valid_signin(self):
        s = state()
        s.download_started()
        s.received_account({'status': 'held', 'code': 'login_required'}, NOW + 1)
        s.received_site_auth({'status': 'verified'}, NOW + 2)
        self.assertFalse(model.view(s, NOW + 2)['go_enabled'])
        self.assertEqual(model.view(s, NOW + 2)['action'], 'signin')
        s.received_account({'status': 'stopped'}, NOW + 3)
        self.assertTrue(model.view(s, NOW + 3)['go_enabled'])
        self.assertEqual(model.view(s, NOW + 3)['session'], 'Tapas · Connected')

    def test_pause_allow_and_the_folder_follow_a_running_download_and_another_site_can_be_chosen_meanwhile(self):
        running = view(account=account())
        self.assertTrue(running['pause_visible'] and running['pause_enabled'])
        self.assertFalse(view(account=account(), busy=True)['pause_enabled'])
        # Choosing another site in Settings stops nothing; a new folder takes every site with it.
        self.assertTrue(running['site_enabled'])
        self.assertFalse(running['folder_enabled'])
        self.assertNotIn('site_tooltip', running)
        self.assertIn('Press Pause on the dashboard first.', running['folder_lock'])
        self.assertFalse(view(site_auth={'status': 'running'})['site_enabled'])
        self.assertFalse(view(busy=True)['site_enabled'])
        idle = view()
        self.assertTrue(idle['site_enabled'] and idle['folder_enabled'] and not idle['pause_visible'])
        self.assertEqual((idle['folder_tooltip'], idle['folder_lock']), ('', ''))
        held = view(network={'wifi_only': True, 'allowed': False})
        self.assertTrue(held['allow_visible'] and held['allow_enabled'])
        self.assertFalse(view(network={'wifi_only': False, 'allowed': False})['allow_visible'])

    def test_only_the_open_sites_speed_is_offered(self):
        alone = view()
        self.assertEqual((alone['speed_label'], alone['speed']), ('Speed on Tapas', 'fast'))
        self.assertNotIn('other_speeds', alone)
        self.assertTrue(alone['speed_visible'] and alone['speed_enabled'] and not alone['signin_note_visible'])
        self.assertIn('If Tapas keeps pausing', alone['speed_help'])
        both = view(sites=[TAPAS, TAPPYTOON], account={'status': 'stopped', 'speed': 'medium'})
        self.assertEqual((both['speed_label'], both['speed'], both['speed_help']), ('Speed on Tapas', 'medium', 'About half the Fast speed.'))
        self.assertIn('briefly pauses and resumes', view(account=account(speed='bogus'))['speed_help'])
        self.assertTrue(view(account=account())['speed_enabled'])
        signed_out = view(status={'worker': {'reported_state': 'ready'}})
        self.assertTrue(signed_out['signin_note_visible'] and not signed_out['speed_visible'])
        self.assertEqual(signed_out['signin_note'], 'Sign in to Tapas to choose how fast it saves.')

    def test_sign_out_is_offered_once_signed_in_and_waits_for_a_download_or_sign_in(self):
        idle = view()
        self.assertTrue(idle['signout_visible'] and idle['signout_enabled'])
        self.assertEqual(idle['signout_text'], 'Sign out of Tapas')
        self.assertEqual(idle['signout_help'], 'Comic Archiver keeps your Tapas sign-in on this computer so it can download. '
                                               'Signing out removes it from Comic Archiver only. Your Tapas account, '
                                               'and anywhere else you use it, aren\'t affected. Your saved episodes '
                                               'stay.')
        for waiting in (view(account=account()),
                        view(status={'session_configured': True, 'worker': {'reported_state': 'busy'}})):
            self.assertFalse(waiting['signout_enabled'])
            self.assertEqual(waiting['signout_help'], 'Pause the download to sign out.')
        signing_in = view(site_auth={'status': 'running'})
        self.assertFalse(signing_in['signout_enabled'])
        self.assertIn('Signing out removes it from Comic Archiver only.', signing_in['signout_help'])
        self.assertFalse(view(busy=True)['signout_enabled'])
        self.assertFalse(view(status={'worker': {'reported_state': 'ready'}})['signout_visible'])

    def test_the_connection_choice_says_what_saving_does_on_each_kind_of_connection(self):
        self.assertFalse(view(network=None)['network_visible'] or view(network=None)['network_enabled'])
        anything = view(network={'wifi_only': False, 'allowed': True})
        self.assertTrue(anything['network_checked'])
        self.assertTrue(anything['network_help'].startswith('Saving uses any connection'))
        self.assertIn('waits on a metered or mobile connection', view()['network_help'])
        self.assertIn('saved on this device', view()['network_help'])
        self.assertTrue(view(network={'wifi_only': True, 'reason': 'metered_connection'})['network_help'].startswith('This connection is metered'))
        self.assertTrue(view(network={'wifi_only': True})['network_help'].startswith('This computer cannot tell'))
        self.assertFalse(view(busy=True)['network_enabled'])


class CardSummaryTests(unittest.TestCase):
    def test_card_colours_follow_status_for_every_provider(self):
        for provider in ('Tapas', 'Webtoon', 'Tappytoon'):
            for account_state, extras, expected in (
                ('running', {}, 'active'), ('stopped', {}, 'paused'),
                ('finished', {'purchase_history': {'status': 'checked'}}, 'complete'),
                ('running', {'retry': {'reason': 'source', 'seconds': 60}}, 'waiting'),
                ('held', {'code': 'source_refused'}, 'attention')):
                with self.subTest(provider=provider, state=account_state, expected=expected):
                    s = state(sites=[{'name': provider, 'current': True}],
                              account=account(status=account_state, progress_age_seconds=10, **extras))
                    self.assertEqual(model.card_summary(s, model.view(s, NOW))['appearance'], expected)

    def test_estimates_are_compact_honest_and_preserve_capacity_warnings(self):
        s = state(account=account(progress_age_seconds=10))
        s.status['estimate'] = {'waiting_episodes': 20, 'seconds': 3600,
                                'left_bytes': 4_800_000_000, 'free_bytes': 1_000_000_000}
        summary = model.card_summary(s, model.view(s, NOW))
        self.assertEqual(fields(summary)['Time left'][0], '~an hour')
        self.assertEqual(fields(summary)['Space'], ('~4.8 GB', True))
        space = next(row for row in summary['rows'] if row['name'] == 'Space')
        self.assertIn('1.0 GB free', space['tip'])
        # Series only being checked again give nothing to guess from: no size or time until episodes are found.
        s.status['estimate'].update(waiting_episodes=0, checking_series=688, left_bytes=0)
        unknown = model.card_summary(s, model.view(s, NOW))
        self.assertEqual(fields(unknown)['Time left'][0], 'Estimating…')
        self.assertEqual(fields(unknown)['Space'][0], 'Estimating…')
        self.assertNotIn('688', str(unknown))
        s.account['status'] = 'finished'
        done = fields(model.card_summary(s, model.view(s, NOW)))
        self.assertEqual((done['Time left'][0], done['Space'][0]), ('—', '—'))

    def test_all_provider_cards_keep_only_basic_fields_across_internal_steps(self):
        for provider in ('Tapas', 'Webtoon', 'Tappytoon'):
            for phase in ('lists', 'series', 'archive', 'verify'):
                with self.subTest(provider=provider, phase=phase):
                    s = state(sites=[{'name': provider, 'current': True}],
                              account=account(phase=phase, elapsed_seconds=600, progress_age_seconds=10))
                    s.status.update(scan_remaining_series_count=688,
                                    estimate={'unchecked_series': 688, 'left_bytes': 4_800_000_000,
                                              'seconds': 36000, 'waiting_episodes': 100},
                                    progress={'status': 'running', 'phase': 'scan',
                                              'series_checks_completed': 1, 'series_check_target_count': 10})
                    s.received_status(s.status, NOW - 60, {'scope': NOW - 100, 'downloaded_bytes': 0})
                    s.received_status(s.status, NOW, {'scope': NOW - 100, 'downloaded_bytes': 6_000_000})
                    summary = model.card_summary(s, model.view(s, NOW))
                    shown = fields(summary)
                    self.assertEqual(tuple(shown), ('Status', 'Saved', 'Time left', 'Space', 'Speed', 'Download speed'))
                    self.assertEqual(shown['Status'][0], 'Finishing' if phase == 'verify' else 'Checking and saving your episodes')
                    self.assertEqual(shown['Saved'][0], '3 episodes')
                    self.assertEqual(shown['Download speed'][0], '100 KB/s')
                    self.assertNotIn('688', str(summary))
                    self.assertNotIn('estimated', str(summary))

    def test_episode_list_card_distinguishes_cataloguing_from_downloading(self):
        s = state(account=account(phase='series', list_only=True), saved_at=[(NOW - 60, 0), (NOW, 300_000)])
        s.status['estimate'] = {'waiting_episodes': 10, 'seconds': 3600, 'left_bytes': 480_000_000}
        for phase in ('lists', 'series'):
            with self.subTest(phase=phase):
                s.account['phase'] = phase
                v = model.view(s, NOW)
                shown = fields(model.card_summary(s, v))
                self.assertEqual(shown['Status'][0], 'Getting episode list')
                self.assertEqual([shown[name][0] for name in ('Time left', 'Space', 'Download speed')], ['—'] * 3)
                self.assertEqual(action(v), ('pause', 'Pause', True))
        s.account.update(status='stopped', episode_list_ready=True, episode_list_partial=True, purchase_history={'status': 'checked'})
        v = model.view(s, NOW)
        self.assertEqual(fields(model.card_summary(s, v))['Status'][0], 'Partial episode list ready')
        self.assertEqual(action(v), ('go', 'Start', True))

    def test_finished_download_names_partial_lists_even_with_checked_history(self):
        s = state(account=account(status='finished', purchase_history={'status': 'checked'},
                                  lists={'partial': ['recent', 'free_episodes']}))
        summary = model.card_summary(s, model.view(s, NOW))
        self.assertEqual(summary['state'], 'Needs attention')
        message, warning = fields(summary)['Status'][:2]
        self.assertEqual(message, 'Some lists incomplete')
        self.assertIn('Recent, Free episodes', model.view(s, NOW)['status_details'])
        self.assertTrue(warning)

    def test_simple_cards_keep_real_errors_and_incomplete_completion_visible(self):
        cases = [
            (state(account=account(status='stopped')), 'Paused'),
            (state(account=account(status='held', code='source_refused')), 'Tapas declined the request'),
            (state(account=account(status='held', code='source_refused', source_rate_limited=True)), 'Tapas limited requests'),
            (state(account=account(retry={'reason': 'source', 'seconds': 300})), 'Trying again in about 5 minutes'),
            (state(account=account(status='finished', purchase_history={'status': 'partial',
                         'code': 'history_rows_unverified'})), 'Purchase history incomplete'),
            (state(account=account(status='finished', purchase_history={'status': 'checked'})), 'This run is complete'),
        ]
        for s, expected in cases:
            with self.subTest(expected=expected):
                summary = model.card_summary(s, model.view(s, NOW))
                self.assertEqual(fields(summary)['Status'][0], expected)
                self.assertEqual(tuple(fields(summary)), model.DASHBOARD_FIELDS)
                if 'could not' in expected:
                    self.assertEqual(summary['state'], 'Needs attention')
                    self.assertTrue(fields(summary)['Status'][1])
        self.assertEqual(tuple(fields(model.card_summary())), model.DASHBOARD_FIELDS)
        loading = state(loaded=False, account=account())
        opening = fields(model.card_summary(loading, model.view(loading, NOW)))
        self.assertEqual(tuple(opening), model.DASHBOARD_FIELDS)
        self.assertEqual(opening['Status'][0], 'Opening…')


class StatusTests(unittest.TestCase):
    def test_cumulative_speed_survives_step_changes_and_resets_after_resume_or_counter_loss(self):
        s = state(account=account())
        def read(at, count, scope=NOW - 10):
            s.received_status({'progress': {'downloaded_bytes': 0}}, at,
                              transfer={'scope': scope, 'downloaded_bytes': count})
            return s.speed()
        self.assertIsNone(read(NOW, 5_000_000))
        self.assertEqual(read(NOW + 60, 11_000_000), 100_000)
        self.assertEqual(read(NOW + 120, 11_000_000), 0)
        # A resumed download starts a fresh measurement; paused time and old samples do not dilute it.
        self.assertIsNone(read(NOW + 1000, 11_000_000, NOW + 999))
        self.assertEqual(read(NOW + 1060, 14_000_000, NOW + 999), 50_000)
        # Missing/malformed status never switches back to the unreliable per-step counter.
        previous = list(s.saved_at)
        for transfer in (None, {}, {'scope': NOW + 999, 'downloaded_bytes': True},
                         {'scope': NOW + 999, 'downloaded_bytes': -1}):
            s.received_status({'progress': {'downloaded_bytes': 900_000_000}}, NOW + 1061, transfer)
            self.assertEqual(s.saved_at, previous)
        # A controller reset or trimmed history cannot produce a negative rate or a false spike.
        self.assertIsNone(read(NOW + 1120, 100, NOW + 999))
        self.assertEqual(read(NOW + 1180, 600_100, NOW + 999), 10_000)

    def test_a_minute_between_reads_is_current_and_late_reads_still_measure_speed(self):
        self.assertEqual((model.POLL_SECONDS, model.LIBRARY_SECONDS), (60, 3600))
        self.assertGreater(model.DELAYED_SECONDS, 2 * model.POLL_SECONDS)
        self.assertNotIn('Delayed', fields(view(refreshed_at=NOW - 119))['Status'][0])
        s = state(account=account())
        s.received_status({'last_run': {'id': 'run'}, 'progress': {'downloaded_bytes': 0}}, NOW)
        s.received_status({'last_run': {'id': 'run'}, 'progress': {'downloaded_bytes': 6_200_000}}, NOW + 62)
        self.assertEqual(s.speed(), 100_000)
        self.assertEqual(len(s.saved_at), 2)

    def test_regular_minute_refreshes_do_not_look_like_a_stalled_download(self):
        self.assertGreater(model.NO_PROGRESS_SECONDS, 2 * model.POLL_SECONDS)
        s = state()
        for cycle in range(4):
            at = NOW + cycle * model.POLL_SECONDS
            s.received_account(account(progress_age_seconds=10), at)
            shown = model.view(s, at + model.POLL_SECONDS - 1)
            self.assertFalse(shown['live_waiting'])
            self.assertNotIn('No new progress', fields(shown)['Status'][0])
        # An old timestamp on a paused account is not an active-download stall.
        self.assertFalse(view(account={'status': 'stopped', 'progress_age_seconds': 600})['live_waiting'])

    def test_a_download_shows_how_fast_it_saved_over_the_last_minute(self):
        s = state(account=account())
        def read(at, saved, step='run-1', phase='archive'):
            s.received_status({'session_configured': True, 'worker': {'reported_state': 'busy'}, 'last_run': {'id': step},
                               'progress': {'phase': phase, 'downloaded_bytes': saved}}, at)
            return fields(model.view(s, at))['Download speed']
        # Apart from Speed, the setting that paces the requests. One reading says nothing yet; two a refresh apart do.
        self.assertEqual(fields(model.view(s, NOW))['Speed'], ('Fast', False))
        self.assertEqual(read(NOW, 10_000_000), ('—', False))
        self.assertEqual(read(NOW + 5, 22_000_000), ('2.4 MB/s', False))
        # Every reading of the last minute counts; one older than that no longer does.
        self.assertEqual(read(NOW + 60, 70_000_000), ('1.0 MB/s', False))
        self.assertEqual([at for at, _ in s.saved_at], [NOW, NOW + 5, NOW + 60])
        self.assertEqual(read(NOW + 65, 71_000_000), ('817 KB/s', False))
        # A refresh that came late still counts.
        self.assertEqual(read(NOW + 66, 71_100_000), ('805 KB/s', False))
        # A new step counts on from the one before: the minute does not start again.
        self.assertEqual(read(NOW + 70, 2_000_000, step='run-2'), ('310 KB/s', False))
        # Nor does looking up a series, which counts what it saved.
        self.assertEqual(read(NOW + 75, 2_500_000, step='run-2', phase='metadata'), ('240 KB/s', False))
        # A refresh without a count is time in which nothing more was seen saved.
        s.received_status({'session_configured': True}, NOW + 80)
        self.assertEqual(fields(model.view(s, NOW + 80))['Download speed'], ('180 KB/s', False))
        self.assertEqual(read(NOW + 85, 3_500_000, step='run-2'), ('184 KB/s', False))
        # Two refreshes a moment apart say nothing.
        s.saved_at, s.counted = [(NOW, 0)], ('run-2', 0)
        self.assertEqual(read(NOW + 3, 9_000_000, step='run-2'), ('—', False))
        # A count that went down counts from nothing, as does a new step's, whatever the step before had saved.
        s.saved_at, s.counted = [(NOW, 0)], ('run-2', 9_000_000)
        self.assertEqual(read(NOW + 5, 1_000_000, step='run-2'), ('200 KB/s', False))
        s.saved_at, s.counted = [(NOW, 0)], ('run-2', 1_000_000)
        self.assertEqual(read(NOW + 5, 3_000_000, step='run-3'), ('600 KB/s', False))
        # A download that is not running has no speed, whatever was read last.
        s.account = account(status='stopped')
        self.assertEqual(fields(model.view(s, NOW + 5))['Download speed'], ('—', False))
        self.assertEqual(fields(model.view(state(account=account()), NOW))['Download speed'], ('—', False))
        self.assertEqual((model.rate(999_499), model.rate(999_500), model.rate(0)), ('999 KB/s', '1.0 MB/s', '0 KB/s'))

    def test_every_state_has_the_same_ordered_single_line_fields(self):
        cases = [dict(loaded=False), dict(status=None), dict(site_auth={'status': 'running'}),
                 dict(account=account(phase='lists')), dict(account=account(phase='series')),
                 dict(account=account(phase='archive')), dict(account=account(phase='verify')),
                 dict(account=account(), offline=True), dict(account={'status': 'finished'}),
                 dict(account={'status': 'held', 'code': 'archive_incomplete'}),
                 dict(message=Message('First line\nsecond line'))]
        for options in cases:
            with self.subTest(options=options):
                rows = view(**options)['rows']
                self.assertEqual(tuple(item['name'] for item in rows), model.CARD_FIELDS)
                self.assertTrue(all('\n' not in item['value'] for item in rows))

    def test_a_card_says_what_is_so_a_field_and_its_value_each_and_no_instructions(self):
        self.assertEqual(view(loaded=False)['rows'], model.card_rows({'Account': 'Checking…', 'Downloader': 'Checking…', 'Status': 'Opening…'}))
        expected = model.card_rows({'Account': 'Session saved', 'Downloader': 'Ready',
                                    'Status': 'Your download is paused', 'Saved': '3 episodes', 'Speed': 'Fast'})
        self.assertEqual(view()['rows'], expected)
        cases = [({'account': {'status': 'held', 'code': 'cancelled'}}, {}),
                 ({'account': {'status': 'held', 'code': 'cancelled'}, 'network': {'wifi_only': True, 'reason': 'metered_connection'}},
                  {'Status': ('This connection is metered; saving waits for Wi-Fi or a wired connection', True)}),
                 ({'network': {'wifi_only': True}},
                  {'Status': ('This computer cannot tell whether its connection is metered (a VPN can cause this); '
                                  'saving waits for Wi-Fi or a wired connection', True)}),
                 ({'account': {'status': 'held', 'code': 'source_refused'}},
                  {'Status': ('Tapas declined the request', True), 'Speed': ('Fast', False)}),
                 ({'account': {'status': 'stopped', 'go_after_seconds': 600}, 'account_at': NOW},
                  {'Status': ('Continue in about 10 minutes', False)}),
                 ({'account': {'status': 'finished'}},
                  {'Status': ('Done', False),
                   'Note': ('No purchase-history result was recorded.', False)}),
                 ({'account': {'status': 'finished'}, 'status': {'session_configured': True, 'worker': {'reported_state': 'ready'}}},
                  {'Status': ('Done', False), 'Saved': ('0 episodes', False)}),
                 ({'account': {'status': 'held', 'code': 'archive_incomplete',
                               'audit': {'missing_recorded_accessible_episode_count': 2}}},
                  {'Status': ('2 episodes could not be saved', True)}),
                 # Those in a form the app can't save yet are told apart: checking again never saves them.
                 ({'account': {'status': 'held', 'code': 'archive_incomplete',
                               'audit': {'missing_recorded_accessible_episode_count': 52,
                                         'unsupported_recorded_accessible_episode_count': 50}}},
                  {'Status': ('2 episodes could not be saved', True)}),
                 ({'account': {'status': 'finished', 'audit': {'missing_recorded_accessible_episode_count': 1234,
                                                               'unsupported_recorded_accessible_episode_count': 1234}}},
                  {'Status': ('Done', False),
                   'Note': ('1,234 episodes use a format the app can’t save yet | No purchase-history result was recorded.', False)}),
                 ({'status': {'session_configured': True, 'worker': {'reported_state': 'busy'}}},
                  {'Step': ('Finishing the current step', False)}),
                 ({'status': {'session_configured': True, 'worker': {'reported_state': 'ready'},
                              'progress': {'status': 'running', 'cancellation_requested': True}}},
                  {'Step': ('Pausing after the image being saved', False)}),
                 ({'account': account(phase='verify')}, {'Step': ('Finishing download', False)}),
                 ({'account': account(phase='new')}, {'Step': ('Downloading', False)}),
                 ({'account': account(), 'status': {'session_configured': True, 'worker': {'reported_state': 'busy'},
                                                    'progress': {'status': 'running', 'phase': 'archive', 'completed': 2,
                                                                 'downloaded_pages': 5}}},
                  {'Step': ('Downloading episodes', False), 'Progress': ('2 saved in this step | 5 images', False)})]
        for changes, expected in cases:
            with self.subTest(changes):
                said = fields(view(**changes))
                for name, value in expected.items():
                    self.assertEqual(said.get(name), value, said)
                for value, _ in said.values():
                    self.assertNotIn('Go', value)
                    self.assertNotIn('Hit ', value)
        self.assertEqual(fields(view(account={'status': 'held', 'code': 'cancelled'}))['Status'][0], 'Your download is paused')

    def test_finding_series_names_the_list_and_how_far_through_it_is(self):
        lists = {'current': 'subscribed', 'checked': 1, 'total': 4}
        reading = {'status': 'running', 'phase': 'account_list', 'category': 'subscribed', 'reading_list_page_count': 3,
                   'observed_library_series_count': 40}
        v = fields(view(account=account(phase='lists', lists=lists),
                        status={'session_configured': True, 'worker': {'reported_state': 'busy'}, 'progress': reading,
                                'episodes_by_status': {'archived': 3}}))
        self.assertEqual(v['Step'], ('Finding your series', False))
        self.assertEqual(v['Progress'], ('1 of 4 read | 3 pages of Subscribed | 40 series', False))
        self.assertEqual(v['Saved'], ('3 episodes', False))
        scan = fields(view(account=account(phase='lists', lists=lists), status={'progress': {'status': 'running', 'phase': 'scan'}}))
        self.assertEqual(scan['Progress'][0], '1 of 4 read | now Subscribed')
        self.assertEqual(fields(view(account=account(phase='lists', lists={'checked': 0})))['Progress'][0], '0 of 4 read')
        series = fields(view(account=account(phase='series'), status={'scan_remaining_series_count': 12}))
        self.assertEqual(series['Step'][0], 'Checking series and downloading')
        self.assertEqual(series['Progress'][0], '12 series to check')
        self.assertNotIn('Lists', series)

    def test_download_settings_tables_why_checked_episodes_were_not_downloaded(self):
        status = {'session_configured': True, 'episodes_by_status': {'archived': 100, 'unavailable': 44}}
        reported = view(status=status)
        self.assertEqual(fields(reported)['Saved'][0], '100 episodes')
        self.assertFalse(reported['not_downloaded_visible'])
        self.assertEqual(reported['not_downloaded'], [])
        # Availability stays available to diagnostics and Android's raw count API.
        self.assertEqual(model.not_downloaded_counts(status)['locked'], 44)
        every = view(status={
            'episodes_by_status': {'archived': 5, 'queued': 7, 'unavailable': 1200, 'unsupported': 9, 'failed': 2},
            'unsupported_by_reason': {'scheduled': 3, 'temporary_access': 2, 'novel': 1, 'reader_manifest_incomplete': 3}})
        self.assertTrue(every['not_downloaded_visible'])
        self.assertEqual([(row['reason'], row['count']) for row in every['not_downloaded']],
                         [('Download errors', '2'), ('Incomplete content', '3'),
                          ('Access not confirmed', '2'), ('Unsupported format', '1')])

    def test_finished_history_gap_and_selected_issues_are_independent(self):
        s = state(account=account(status='finished', purchase_history={'status': 'partial',
                                  'code': 'history_page_repeated'}))
        s.status['episodes_by_status'] = {'archived': 1409, 'unsupported': 16}
        for selected in (16, 0, 16):
            s.status['selected_episodes_by_status'] = {'archived': 1409, 'unsupported': selected}
            s.status['unsupported_by_reason'] = {'content_unsupported': selected}
            v = model.view(s, NOW)
            self.assertEqual(fields(model.card_summary(s, v))['Status'][:2], ('Purchase history incomplete', True))
            self.assertIn('Some unlocked episodes may be missing.', v['status_details'])
            self.assertEqual(v['not_downloaded'], [{'reason': 'Unsupported format', 'count': '16'}] if selected else [])

    def test_set_aside_series_are_listed_in_series_with_why(self):
        gap = {'source_series_id': '42', 'observed_at': '2026-11-16T00:00:00+00:00'}
        rows = view(status={'session_configured': True, 'episodes_by_status': {'failed': 1}, 'series_scan_gaps': [
            gap | {'code': 'series_set_aside'}, gap | {'code': 'series_set_aside'},
            gap | {'code': 'pagination_count_mismatch'}, 'odd']})['not_downloaded']
        self.assertEqual(rows, [{'reason': 'Download errors', 'count': '1'},
                                {'reason': 'Episode list could not be read; checked again after the rest', 'count': '2 series'}])
        alone = view(status={'session_configured': True, 'series_scan_gaps': [gap | {'code': 'series_set_aside'}]})
        self.assertTrue(alone['not_downloaded_visible'])
        self.assertEqual([row['count'] for row in alone['not_downloaded']], ['1 series'])
        for gaps in (None, {}, [gap | {'code': 'unsupported_novel_series'}]):
            self.assertEqual(model.not_downloaded({'series_scan_gaps': gaps}, 'Tapas'), [])

    def test_the_not_downloaded_table_waits_for_the_library_and_never_invents_or_loses_episodes(self):
        unread = view(status=None)
        self.assertEqual((unread['not_downloaded_visible'], unread['not_downloaded']), (False, []))
        self.assertEqual(view()['not_downloaded'], [])
        self.assertFalse(view(status={'episodes_by_status': {'archived': 3}})['not_downloaded_visible'])
        self.assertTrue(view(status={'episodes_by_status': {'failed': 1}})['not_downloaded_visible'])
        odd = view(status={'session_configured': True,
                           'episodes_by_status': {'unavailable': -1, 'failed': '2', 'unsupported': True}})
        self.assertEqual(odd['not_downloaded'], [])
        for reasons in (None, ['scheduled'], {'scheduled': 0}):
            with self.subTest(reasons=reasons):
                rows = view(status={'episodes_by_status': {'unsupported': 2}, 'unsupported_by_reason': reasons})['not_downloaded']
                self.assertEqual(rows, [{'reason': 'Unsupported format', 'count': '2'}])
        order = view(status={'episodes_by_status': {'unsupported': 5},
                             'unsupported_by_reason': {'order_unverified': 2, 'ordering_unverified': 1,
                                                       'novel_manifest_incomplete': 2}})
        self.assertEqual(order['not_downloaded'], [{'reason': 'Incomplete content', 'count': '2'},
                                                  {'reason': 'Page order unknown', 'count': '3'}])

    def test_purchase_history_note_reports_actual_partial_checks(self):
        complete = view(account={'status': 'finished', 'purchase_history': {'status': 'checked', 'pages': 3}})
        self.assertEqual(fields(complete)['Note'], ('—', False))
        partial = view(account={'status': 'finished', 'purchase_history': {
            'status': 'partial', 'code': 'history_continuation_unverified'}})
        self.assertEqual(fields(partial)['Note'][0], 'Tapas did not confirm the next purchase page.')
        pending = view(account={'status': 'running', 'purchase_history': {'status': 'pending'}})
        self.assertEqual(fields(pending)['Note'][0], 'Checking purchase history')

    def test_the_saved_count_time_left_and_space_follow_what_was_read(self):
        # Every card has the same fields, signed in or not, so cards side by side read alike.
        unread = fields(view(status=None))
        self.assertEqual(list(unread), list(model.CARD_FIELDS))
        self.assertEqual([unread[name] for name in ('Saved', 'Time left', 'Space', 'Speed', 'Download speed')], [('—', False)] * 5)
        self.assertEqual(fields(view(status={'episodes_by_status': {'archived': 1}}))['Saved'][0], '1 episode')
        self.assertEqual(fields(view(account={'status': 'finished'}, sites=[dict(TAPAS, name='Webtoon')]))['Note'][0], '—')
        planned = fields(view(status={'estimate': {'waiting_episodes': 3, 'seconds': 600, 'left_bytes': 1_000_000_000}}))
        self.assertEqual(planned['Time left'], ('10 minutes', False))
        self.assertEqual(planned['Space'], ('1.0 GB to go', False))
        rough = fields(view(status={'estimate': {'waiting_episodes': 1, 'unchecked_series': 1, 'seconds': 54_000,
                                           'saved_bytes': 2_000_000_000, 'left_bytes': 409_000_000_000,
                                           'free_bytes': 473_000_000_000}}))
        self.assertEqual(rough['Time left'][0], '15 hours')
        self.assertEqual(rough['Space'], ('~409 GB estimated | 473 GB free', False))
        short = fields(view(status={'estimate': {'waiting_episodes': 1, 'left_bytes': 1_000_000_000, 'free_bytes': 10}}))
        self.assertEqual(short['Space'], ('1.0 GB to go | 1 MB free, not enough', True))
        early = fields(view(status={'estimate': {'waiting_episodes': 4}}))
        self.assertEqual(early['Time left'][0], 'Estimating; known after about five minutes of downloading')
        self.assertEqual(early['Space'], ('—', False))
        estimate = {'waiting_episodes': 3, 'seconds': 600, 'left_bytes': 1_000_000_000}
        finished = fields(view(status={'estimate': estimate}, account={'status': 'finished', 'configured': True}))
        self.assertEqual((finished['Time left'], finished['Space']), (('—', False), ('—', False)))
        self.assertEqual(fields(view(status={'estimate': estimate}, account={'status': 'stopped'}))['Space'], ('—', False))
        self.assertEqual((model.time_row(None), model.space_row(None)), ('', ('', False)))
        self.assertEqual(model.time_row({'waiting_episodes': 0, 'unchecked_series': 0, 'seconds': 60}), '')

    def test_a_disk_smaller_than_what_is_left_is_not_called_too_small_when_new_episodes_go_to_cloud_storage(self):
        estimate = {'waiting_episodes': 1, 'left_bytes': 1_000_000_000, 'free_bytes': 10}
        b2 = {'targets': [{'provider': 'b2', 'connected': True, 'enabled': True}]}
        self.assertEqual(fields(view(status={'estimate': estimate}))['Space'], ('1.0 GB to go | 1 MB free, not enough', True))
        self.assertEqual(fields(view(status={'estimate': estimate}, cloud=b2))['Space'], ('1.0 GB to go | 1 MB free', False))
        rough = dict(estimate, unchecked_series=2)
        self.assertEqual(fields(view(status={'estimate': rough}, cloud=b2))['Space'], ('~1.0 GB estimated | 1 MB free', False))
        # Only storage that takes new episodes counts: one turned off, not connected or not offered leaves the warning.
        for cloud, offered in (({'targets': [{'provider': 'b2', 'connected': True, 'enabled': False}]}, True),
                               ({'targets': [{'provider': 'b2', 'connected': False, 'enabled': True}]}, True),
                               (b2, False)):
            with self.subTest(cloud=cloud, offered=offered):
                shown = fields(view(status={'estimate': estimate}, cloud=cloud, cloud_offered=offered))
                self.assertEqual(shown['Space'], ('1.0 GB to go | 1 MB free, not enough', True))
        self.assertTrue(model.space_needed(estimate).endswith('This disk has only 1 MB free, which is not enough for the rest.'))
        self.assertTrue(model.space_needed(estimate, True).endswith('This disk has 1 MB free.'))

    def test_series_waiting_for_a_download_batch_are_named_as_waiting(self):
        shown = view(account=account(phase='archive'), status={
            'session_configured': True, 'worker': {'reported_state': 'busy'}, 'scan_remaining_series_count': 23,
            'progress': {'status': 'running', 'phase': 'archive', 'completed': 2, 'downloaded_pages': 180}})
        self.assertEqual(fields(shown)['Step'], ('Downloading episodes', False))
        self.assertIn('23 series waiting', fields(shown)['Progress'][0])

    def test_emptying_the_queue_keeps_rechecks_and_free_space_visible(self):
        estimate = {'waiting_episodes': 1, 'unchecked_series': 0, 'checking_series': 43,
                    'seconds': 60, 'left_bytes': 20_000_000, 'free_bytes': 1_400_000_000_000}
        current = state(account=account(phase='series'), status={'session_configured': True, 'estimate': estimate})
        initial = model.view(current, NOW)
        self.assertEqual(fields(initial)['Time left'], ('5 minutes', False))
        estimate.update(waiting_episodes=0, seconds=0, left_bytes=0)
        checking = model.view(current, NOW)
        self.assertEqual(fields(checking)['Time left'], ('Unknown until checked', False))
        self.assertEqual(fields(checking)['Space'], ('No downloads queued | 1.4 TB free', False))
        self.assertEqual(list(fields(checking)), list(fields(initial)))
        self.assertNotIn('checking_lists', estimate)
        current.account = account(status='finished', phase='finished')
        finished = model.view(current, NOW)
        self.assertEqual(fields(finished)['Time left'], ('—', False))
        self.assertEqual(fields(finished)['Space'], ('1.4 TB free', False))
        self.assertEqual(next(row['tip'] for row in finished['rows'] if row['name'] == 'Space'), '')
        estimate['checking_series'] = 0
        current.account = account(phase='lists')
        self.assertEqual(fields(model.view(current, NOW))['Time left'], ('Unknown until checked', False))

    def test_a_guess_from_series_never_checked_stays_put_while_each_series_is_read(self):
        from comic_archive.estimate import remaining
        # A first download reads a series, saves its episodes, then reads the next: the queue empties at every series.
        s = state(account=account(progress_age_seconds=10))
        s.status['estimate'] = dict(remaining({'archived': 595, 'queued': 4}, 916, 900, {'episodes': 30, 'seconds': 300}),
                                    free_bytes=1_400_000_000_000)
        queued = fields(model.card_summary(s, model.view(s, NOW)))
        s.status['estimate'].update(remaining({'archived': 599}, 916, 900, {'episodes': 30, 'seconds': 300}))
        between = fields(model.card_summary(s, model.view(s, NOW)))
        self.assertEqual(queued['Space'], ('~432 GB', False))
        self.assertEqual(between['Space'], queued['Space'])
        self.assertNotEqual(between['Time left'][0], 'Estimating…')
        self.assertEqual(model.space_row(s.status['estimate']), ('~432 GB estimated | 1.4 TB free', False))

    def test_series_only_being_checked_again_do_not_claim_that_downloads_are_waiting(self):
        from comic_archive.estimate import remaining
        estimate = remaining({'archived': 13519}, 916, 0, {'episodes': 30, 'seconds': 300})
        estimate.update(checking_series=10, free_bytes=1_400_000_000_000)
        shown = view(status={'estimate': estimate})
        rows = fields(shown)
        self.assertEqual(rows['Time left'], ('Unknown until checked', False))
        self.assertEqual(rows['Space'], ('No downloads queued | 1.4 TB free', False))
        for row in shown['rows']:
            if row['name'] in ('Space', 'Time left'):
                self.assertIn('10 series have no completed check', row['tip'])
                self.assertIn('nothing new to download', row['tip'])
        self.assertIn('download time is unknown', model.time_left(estimate))
        self.assertIn('Download size is unknown', model.space_needed(estimate))
        # Checks with nothing found must not produce a disk-full warning, even on a small drive.
        estimate['free_bytes'] = 100_000_000
        self.assertEqual(model.space_row(estimate), ('No downloads queued | 100 MB free', False))
        # Once a real episode is queued, the ordinary estimate is offered again.
        estimate['waiting_episodes'] = 1
        self.assertIn('estimated', model.space_row(estimate)[0])
        self.assertNotEqual(model.time_row(estimate), 'Unknown until checked')

    def test_an_estimated_time_or_space_says_it_is_a_rough_guess(self):
        def tips(**kwargs):
            return {row['name']: row['tip'] for row in view(**kwargs)['rows'] if row['name'] in ('Time left', 'Space')}
        sure = tips(status={'estimate': {'waiting_episodes': 3, 'seconds': 600, 'left_bytes': 1_000_000_000}})
        self.assertEqual(sure, {'Time left': 'A rough guess, based on the download so far.',
                                'Space': 'A rough guess, based on the download so far.'})
        # Nothing estimated yet, nothing to explain.
        self.assertEqual(tips(status={'estimate': {'waiting_episodes': 4}}), {'Time left': '', 'Space': ''})
        self.assertEqual(tips(status=None), {'Time left': '', 'Space': ''})

    def test_sign_in_messages_say_what_went_wrong_or_what_to_do_next(self):
        self.assertEqual(view(site_auth={'status': 'running'})['signin_status'],
                         'Finish signing in to Tapas. We’ll detect it automatically; then return here to start saving.')
        for code, part in (('network_held', 'press Allow this connection'), ('account_mismatch', 'does not match this saved library'),
                           ('signin_incomplete', 'Sign-in was not completed'), ('other', 'Sign-in did not finish')):
            v = view(site_auth={'status': 'error', 'code': code})
            self.assertIn(part, v['signin_status'])
            self.assertTrue(v['signin_status_error'])
        # A second account is not turned away with nowhere to go: it can have a library folder of its own.
        self.assertEqual(view(site_auth={'status': 'error', 'code': 'account_mismatch'})['signin_status'],
                         'That Tapas account does not match this saved library. Sign in to the original account, '
                         'or choose a different library folder to save this account separately.')
        failure = view(message=Message('Refused.', True))
        self.assertEqual((failure['signin_status'], failure['settings_status']), ('Refused.', 'Refused.'))
        self.assertTrue(failure['signin_status_error'] and failure['settings_status_error'])
        plain = view(message=Message('Doing it.'))
        self.assertFalse(plain['signin_status_error'] or plain['settings_status_error'])
        self.assertEqual(view()['signin_status'], '')


class LiveTests(unittest.TestCase):
    def test_local_verification_shows_counts_without_blaming_the_provider(self):
        progress={'phase':'verify','status':'running','audit_stage':'archives','archives_checked':120,
                  'archives_total':6000,'archive_bytes_checked':3_000_000_000,'audit_elapsed_seconds':120}
        shown=view(account=account(phase='verify',elapsed_seconds=600,progress_age_seconds=model.NO_PROGRESS_SECONDS + model.POLL_SECONDS),
                   status={'session_configured':True,'worker':{'reported_state':'busy'},'progress':progress})
        rows=fields(shown)
        self.assertIn('120 / 6,000 archives',rows['Progress'][0])
        self.assertIn('3.0 GB',rows['Progress'][0])
        self.assertEqual(rows['Note'][0], '—')
        self.assertIn('Finishing download', rows['Step'][0])
        self.assertIn('last check update',rows['Running for'][0])
        self.assertFalse(shown['live_waiting'])
        self.assertNotIn('slow',rows['Status'][0])
        self.assertEqual(tuple(row['name'] for row in shown['rows']),model.CARD_FIELDS)

    def test_running_for_counts_on_from_what_the_app_last_said(self):
        v = model.view(state(account=account(elapsed_seconds=100, progress_age_seconds=5), account_at=NOW - 10, refreshed_at=NOW - 3), NOW)
        self.assertEqual(fields(v)['Running for'], ('1m 50s | last saved 0m 15s ago', False))
        self.assertEqual(fields(view(account=account()))['Running for'][0], '—')
        self.assertEqual(fields(view(account={'status': 'stopped', 'elapsed_seconds': 100}))['Running for'][0], '—')

    def test_the_card_says_whether_updates_arrive_and_what_the_download_waits_for(self):
        self.assertEqual(fields(view(account=account(), offline=True))['Status'], ('Delayed: reaching the downloader again', True))
        self.assertIn('Delayed', fields(view(account=account(), refreshed_at=NOW - model.DELAYED_SECONDS))['Status'][0])
        self.assertEqual(fields(view(account=account(), offline=True))['Step'][0], '—')
        for reason, said in (('source', 'Tapas declined the request; carries on in about a minute'),
                             ('images', 'Some images did not arrive; carries on in about a minute'),
                             ('idle', 'The last step saved nothing new; carries on in about a minute'),
                             ('network', 'The connection to Tapas was interrupted; carries on in about a minute')):
            with self.subTest(reason):
                self.assertEqual(fields(view(account=account(retry={'reason': reason, 'seconds': 60})))['Status'], (said, True))
        self.assertEqual(fields(view(account=account(retry={'reason': 'network', 'seconds': 60}),
                                     network={'wifi_only': True, 'allowed': False}))['Status'],
                         ('For Wi-Fi or a wired connection', True))
        for name in ('progress_age_seconds', 'between_steps_seconds', 'elapsed_seconds'):
            with self.subTest(name):
                before = view(account=account(**{name: model.NO_PROGRESS_SECONDS - 1}))
                self.assertFalse(before['live_waiting'])
                v = view(account=account(**{name: model.NO_PROGRESS_SECONDS}))
                self.assertEqual(fields(v)['Status'], ('No new progress reported for 3m 0s', True))
                self.assertTrue(v['live_waiting'])
                self.assertEqual((v['title'], v['state'], v['tone']), ('Waiting for a progress update', 'Waiting', 'warning'))
        self.assertFalse(view(account=account(progress_age_seconds=10, elapsed_seconds=600))['live_waiting'])
        self.assertNotIn('No new progress', fields(view(account=account(progress_age_seconds=10, elapsed_seconds=600)))['Status'][0])

    def test_the_heading_names_the_state_of_the_download_in_a_word(self):
        cases = [({'loaded': False}, ('Loading your status…', 'Loading', 'neutral')),
                 ({'offline': True}, ('Status unavailable', 'Status unavailable', 'warning')),
                 ({'site_auth': {'status': 'running'}}, ('Finish signing in', 'Signing in', 'working')),
                 ({'status': {'worker': {'reported_state': 'ready'}}}, ('Sign in to get started', 'Sign-in needed', 'warning')),
                 ({'account': account(phase='lists')}, ('Finding your series', 'Finding series', 'working')),
                 ({'account': account(phase='other')}, ('Saving your library', 'Working', 'working')),
                 ({'account': {'status': 'held', 'code': 'archive_incomplete'}}, ('Completion needs attention', 'Needs attention', 'warning')),
                 ({'account': {'status': 'held'}}, ('Your download is paused', 'Paused', 'warning')),
                 ({'account': {'status': 'new'}, 'status': {'session_configured': True, 'worker': {'reported_state': 'busy'}}},
                  ('Finishing the current step', 'Working', 'working')),
                 ({'account': {'status': 'new'}, 'status': {'session_configured': True}, 'site_auth': {'status': 'connected'},
                   'connected_at': NOW}, ('Starting the downloader', 'Starting', 'working')),
                 ({'account': {'status': 'new'}, 'status': {'session_configured': True}}, ('The downloader is offline', 'Offline', 'warning')),
                 ({'account': {'status': 'finished'}}, ('This run is finished', 'Finished', 'success')),
                 ({'account': {'status': 'new'}}, ('Ready to save', 'Ready', 'success'))]
        for changes, expected in cases:
            with self.subTest(expected[0]):
                v = view(**changes)
                self.assertEqual((v['title'], v['state'], v['tone']), expected)

    def test_the_badges_say_how_the_account_and_downloader_are(self):
        def badges(**changes):
            v = view(**changes)
            self.assertEqual((fields(v)['Account'][0], fields(v)['Downloader'][0]), (v['session_word'], v['worker_word']))
            return v['session'], v['session_tone'], v['worker'], v['worker_tone']
        self.assertEqual(badges(status=None), ('Tapas · Checking…', 'neutral', 'Downloader · Checking…', 'neutral'))
        self.assertEqual(badges(), ('Tapas · Session saved', 'neutral', 'Downloader · Ready', 'neutral'))
        self.assertEqual(badges(site_auth={'status': 'connected'})[0], 'Tapas · Connected')
        self.assertEqual(badges(site_auth={'status': 'running'})[0], 'Tapas · Signing in')
        self.assertEqual(badges(status={'worker': {}}), ('Tapas · Sign-in needed', 'warning', 'Downloader · Starts after sign-in', 'neutral'))
        self.assertEqual(badges(status={'session_configured': True, 'worker': {}})[2:], ('Downloader · Offline', 'warning'))
        self.assertEqual(badges(status={'session_configured': True, 'worker': {'reported_state': 'busy'}})[2], 'Downloader · Working')
        self.assertEqual(badges(offline=True)[2:], ('Downloader · Status unknown', 'warning'))
        self.assertEqual(badges(status={'session_configured': True, 'worker': {}}, site_auth={'status': 'connected'},
                                connected_at=NOW)[2], 'Downloader · Starting')

    def test_the_last_update_is_said_until_updates_are_delayed(self):
        self.assertEqual(view(refreshed_at=0)['updated'], 'Checking current status…')
        self.assertEqual(view(refreshed_at=NOW - 1)['updated'], 'Updated just now')
        self.assertEqual(view(refreshed_at=NOW - 9)['updated'], 'Updated 9s ago')
        self.assertEqual(view(offline=True)['updated'], 'Status unavailable · start to refresh')


if __name__ == '__main__':
    unittest.main()
