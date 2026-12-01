import json
from pathlib import Path
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx

from support import PRIVATE_FILE, PRIVATE_FOLDER
from comic_archive import sites
from comic_archive.account_ui import DESKTOP_REQUEST_INTERVAL
from comic_archive.workspace import Workspace
from comic_archive.inventory import Inventory
from comic_archive.models import ArchiveError
from comic_archive.network import NetworkPolicyHold
from comic_archive.errors import LibraryBusy
from comic_archive.session import forget_session, load_session, store_session
from comic_archive.window_signin import WindowSignIn, storage_state

RUNNING = {'status': 'running'}
CANCELLED = {'status': 'cancelled', 'code': 'signin_incomplete'}
EXPIRED = {'status': 'error', 'code': 'signin_incomplete'}
FAILED = {'status': 'error', 'code': 'signin_failed'}


def cookie(name='session', value='PRIVATE_COOKIE', domain='.tapas.io', path='/', expires=None, **more):
    return {'name': name, 'value': value, 'domain': domain, 'path': path, 'expires': expires,
            'httpOnly': True, 'secure': True, 'sameSite': 'Lax'} | more


class StorageStateTests(unittest.TestCase):
    def test_session_expiring_and_http_only_cookies_take_the_shape_the_downloader_reads(self):
        state = storage_state([cookie(), cookie('remember', 'PRIVATE_TOKEN', 'tapas.io', '/account', 1790893649, httpOnly=False, secure=False)],
                              [['theme', 'dark'], ('reader', '{"zoom":1}')])
        self.assertEqual(state, {
            'cookies': [{'name': 'remember', 'value': 'PRIVATE_TOKEN', 'domain': 'tapas.io', 'path': '/account', 'expires': 1790893649,
                         'httpOnly': False, 'secure': False, 'sameSite': 'Lax'},
                        {'name': 'session', 'value': 'PRIVATE_COOKIE', 'domain': '.tapas.io', 'path': '/', 'expires': -1,
                         'httpOnly': True, 'secure': True, 'sameSite': 'Lax'}],
            'origins': [{'origin': 'https://tapas.io', 'localStorage': [{'name': 'reader', 'value': '{"zoom":1}'},
                                                                         {'name': 'theme', 'value': 'dark'}]}]})
        self.assertEqual(json.loads(json.dumps(state)), state)

    def test_same_site_follows_the_cookie_and_an_unset_or_unknown_value_is_lax(self):
        for given, saved in [('Strict', 'Strict'), ('Lax', 'Lax'), ('None_', 'None'), ('None', 'None'), ('Default', 'Lax'),
                             (None, 'Lax'), ('strict', 'Lax'), (2, 'Lax')]:
            self.assertEqual(storage_state([cookie(sameSite=given)])['cookies'][0]['sameSite'], saved)

    def test_only_tapas_own_cookies_are_kept_in_one_stable_order(self):
        mixed = [cookie('b'), cookie('a', path='/z'), cookie('a', path='/b'), cookie('oauth', domain='.google.com'),
                 cookie('cdn', domain='cdn.tapas.io'), cookie('m', domain='.m.tapas.io'), cookie('fake', domain='tapas.io.example.com'),
                 cookie('nottapas', domain='nottapas.io'), cookie('host', domain='tapas.io'), cookie('b', value='NEWER')]
        expected = [('a', '.tapas.io', '/b'), ('a', '.tapas.io', '/z'), ('b', '.tapas.io', '/'), ('host', 'tapas.io', '/')]
        for order in (mixed, mixed[::-1]):
            state = storage_state(order)
            self.assertEqual([(item['name'], item['domain'], item['path']) for item in state['cookies']], expected)
            self.assertEqual(state['origins'], [])
        self.assertEqual(storage_state(mixed)['cookies'][2]['value'], 'NEWER')  # The later record replaces the earlier one.
        self.assertEqual(storage_state([cookie(path='')])['cookies'][0]['path'], '/')

    def test_expiry_is_unix_seconds_or_a_session_cookie_and_never_a_guess(self):
        for given, saved in [(None, -1), (-1, -1), (0, -1), (1790893649, 1790893649), (1790893649.5, 1790893649.5),
                             (1790893649525, 1790893649.525)]:
            self.assertEqual(storage_state([cookie(expires=given)])['cookies'][0]['expires'], saved)
        for bad in ('PRIVATE', True, float('nan'), -20, 10 ** 18):
            with self.assertRaises(ArchiveError) as caught:
                storage_state([cookie(expires=bad)])
            self.assertNotIn('PRIVATE', str(caught.exception))

    def test_malformed_records_and_a_sign_in_without_tapas_cookies_are_refused_without_echoing_them(self):
        for bad in ([('session', 'PRIVATE_COOKIE', '.tapas.io', '/')], [{'name': 'session', 'value': 'PRIVATE_COOKIE'}],
                    [cookie(value=b'PRIVATE_COOKIE')], [cookie(domain=None)], [None], [], [cookie(domain='.google.com')]):
            with self.assertRaises(ArchiveError) as caught:
                storage_state(bad)
            self.assertNotIn('PRIVATE', str(caught.exception))
        state = storage_state([cookie()], [['only-a-name'], ['name', 7], None, 'ab', ['kept', 'value'], ['kept', 'latest']])
        self.assertEqual(state['origins'], [{'origin': 'https://tapas.io', 'localStorage': [{'name': 'kept', 'value': 'latest'}]}])


class WindowSignInTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.workspace = Workspace('a' * 32, Path(temporary.name).resolve())
        self.session, self.state = self.workspace.session, self.workspace.session / 'state.json'
        self.session.mkdir(); self.state.write_text('OLD_PRIVATE_SESSION')
        with Inventory(self.workspace.library): pass
        self.guard = Mock()
        self.stop, self.start = Mock(return_value={'running': False}), Mock(return_value={'running': True})
        self.clock = Mock(return_value=1000.0)
        for name, value in [('NetworkGuard', self.guard), ('background.stop', self.stop), ('background.start', self.start),
                            ('time', SimpleNamespace(monotonic=self.clock))]:
            wrapper = patch('comic_archive.window_signin.' + name, value); wrapper.start(); self.addCleanup(wrapper.stop)
        self.launch, self.closing = threading.Lock(), threading.Event()
        # The other library folders the app opened: none here, unless a test says so.
        wrapper = patch('comic_archive.uninstall.sign_out_elsewhere', return_value=[])
        self.elsewhere = wrapper.start(); self.addCleanup(wrapper.stop)
        self.signin = WindowSignIn(self.workspace, self.launch, self.closing)
        self.cookies = [cookie(), cookie('oauth', 'OTHER_PRIVATE', '.google.com')]

    def finish(self, key='11'):
        return self.signin.finish(key, self.cookies, [['theme', 'dark']])

    def untouched(self):
        self.assertEqual(self.state.read_text(), 'OLD_PRIVATE_SESSION')
        self.start.assert_not_called()

    def test_start_records_one_request_for_the_window_and_a_second_click_adds_none(self):
        self.assertEqual((self.signin.status(), self.signin.browser), ({'status': 'idle'}, 'qt'))
        self.assertFalse(self.signin.take())
        self.assertEqual(self.signin.start(), RUNNING)
        self.assertEqual(self.signin.start(), RUNNING)
        self.assertTrue(self.signin.take())
        self.assertFalse(self.signin.take())
        self.assertEqual(self.signin.start(), RUNNING)
        self.assertFalse(self.signin.take())
        self.assertEqual(self.signin.status(), RUNNING)
        self.guard.assert_not_called(); self.stop.assert_not_called(); self.untouched()
        default = WindowSignIn(self.workspace)
        self.assertIsNot(default._launch, self.launch); self.assertFalse(default._closing.is_set())

    def test_finish_checks_the_account_stops_the_old_downloader_saves_privately_then_starts_the_slow_one(self):
        order = []
        self.stop.side_effect = lambda *args, **kwargs: order.append(('stop', self.state.read_text(), self.launch.locked())) or {'running': False}
        self.start.side_effect = lambda *args, **kwargs: order.append(('start', load_session(self.session), self.launch.locked())) or {'running': True}
        self.signin.start(); self.signin.take()
        with self.assertLogs('comic_archive.desktop', 'INFO') as logs:
            self.assertEqual(self.finish(), {'status': 'connected'})
        self.assertEqual(self.signin.status(), {'status': 'connected'})
        saved = {'cookies': [{'name': 'session', 'value': 'PRIVATE_COOKIE', 'domain': '.tapas.io', 'path': '/', 'expires': -1,
                              'httpOnly': True, 'secure': True, 'sameSite': 'Lax'}],
                 'origins': [{'origin': 'https://tapas.io', 'localStorage': [{'name': 'theme', 'value': 'dark'}]}]}
        self.assertEqual(order, [('stop', 'OLD_PRIVATE_SESSION', True), ('start', saved, True)])
        self.assertFalse(self.launch.locked())
        self.guard.assert_called_once_with(self.workspace.library); self.guard.return_value.check.assert_called_once_with()
        self.stop.assert_called_once_with(self.session, wait_seconds=35)
        self.start.assert_called_once_with(self.session, 'qt', DESKTOP_REQUEST_INTERVAL)
        # What the downloader will load: Tapas only, private, and nothing left half-written.
        self.assertEqual(load_session(self.session), saved)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), PRIVATE_FILE)
        self.assertEqual(stat.S_IMODE(self.session.stat().st_mode), PRIVATE_FOLDER)
        self.assertEqual(sorted(path.name for path in self.session.iterdir()), ['site', 'state.json'])
        self.assertEqual((self.session / 'site').read_text(), 'tapas')
        self.assertNotIn('PRIVATE', ''.join(logs.output)); self.assertIn('sign-in ended: connected', logs.output[-1])
        # A finished sign-in can be followed by a new one.
        self.assertEqual(self.signin.start(), RUNNING); self.assertTrue(self.signin.take())

    def test_sign_out_stops_the_downloader_then_forgets_the_saved_sign_in_and_nothing_else(self):
        self.signin.start(); self.signin.take(); self.finish()
        (self.session / 'state.tmp').write_text('HALF_WRITTEN_PRIVATE')
        self.stop.reset_mock(); self.start.reset_mock()
        order = []
        self.stop.side_effect = lambda *args, **kwargs: order.append((self.state.exists(), self.launch.locked())) or {'running': False}
        with self.assertLogs('comic_archive.desktop', 'INFO') as logs:
            self.assertEqual(self.signin.sign_out(), {'status': 'signed_out', 'kept': []})
        # Stopped first, holding the launch lock, so no downloader starts with the sign-in that is going.
        self.assertEqual(order, [(True, True)])
        # Then every other library folder the app opened is signed out of this site too.
        self.elsewhere.assert_called_once_with(sites.DEFAULT, self.workspace.root)
        self.stop.assert_called_once_with(self.session, wait_seconds=35); self.start.assert_not_called()
        self.assertEqual(sorted(path.name for path in self.session.iterdir()), ['site'])
        self.assertEqual(self.signin.status(), {'status': 'idle'})
        self.assertFalse(self.launch.locked())
        self.assertNotIn('PRIVATE', ''.join(logs.output)); self.assertIn('signed out', logs.output[-1])
        # Nothing left to forget is no failure, and signing in again works as before.
        self.elsewhere.return_value = [Path('/media/PRIVATE_DRIVE/Comic Archiver')]
        with self.assertLogs('comic_archive.desktop', 'INFO') as logs:
            self.assertEqual(self.signin.sign_out(), {'status': 'signed_out', 'kept': [str(Path('/media/PRIVATE_DRIVE/Comic Archiver'))]})
        self.assertNotIn('PRIVATE', ''.join(logs.output)); self.assertIn('1 other library folder', logs.output[-1])
        # Signing out here stands when the others could not be looked at.
        self.elsewhere.side_effect = OSError('PRIVATE_PATH')
        with self.assertLogs('comic_archive.desktop', 'INFO') as logs:
            self.assertEqual(self.signin.sign_out(), {'status': 'signed_out', 'kept': []})
        self.assertNotIn('PRIVATE', ''.join(logs.output))
        self.assertEqual(self.signin.start(), RUNNING); self.assertTrue(self.signin.take())

    def test_sign_out_waits_for_an_open_or_saving_sign_in_and_for_the_downloader_to_stop(self):
        self.signin.start()
        with self.assertRaises(LibraryBusy): self.signin.sign_out()
        self.stop.assert_not_called(); self.untouched()

        def stopping(*args, **kwargs):
            # The sign-in is being saved and holds the launch lock: refused at once, never waiting for it.
            with self.assertRaises(LibraryBusy): self.signin.sign_out()
            return {'running': False}
        self.stop.side_effect = stopping
        self.assertEqual(self.finish(), {'status': 'connected'})
        self.stop.side_effect = None
        for answer in ({'running': True}, {'running': None}, {}):
            self.stop.return_value = answer
            with self.assertRaises(ArchiveError): self.signin.sign_out()
            self.assertTrue(self.state.is_file())
            self.assertEqual(self.signin.status(), {'status': 'connected'})
        self.assertFalse(self.launch.locked())

    def test_another_account_keeps_the_saved_session_and_the_running_downloader(self):
        with Inventory(self.workspace.library) as inventory: inventory.bind_account('22')
        self.signin.start()
        self.assertEqual(self.finish(), {'status': 'error', 'code': 'account_mismatch'})
        self.assertEqual(self.signin.status(), {'status': 'error', 'code': 'account_mismatch'})
        self.stop.assert_not_called(); self.untouched()
        self.signin.start()
        self.assertEqual(self.finish(key=None), {'status': 'error', 'code': 'account_mismatch'})
        self.stop.assert_not_called(); self.untouched()

    def test_network_hold_stops_a_sign_in_before_the_page_opens_and_before_anything_is_saved(self):
        self.guard.return_value.check.side_effect = NetworkPolicyHold('PRIVATE')
        self.signin.start(); self.signin.take()
        self.signin.admit()
        self.assertEqual(self.signin.status(), {'status': 'error', 'code': 'network_held'})
        self.signin.start()
        self.assertEqual(self.finish(), {'status': 'error', 'code': 'network_held'})
        self.stop.assert_not_called(); self.untouched()
        self.guard.return_value.check.side_effect = None
        self.signin.start()
        self.signin.admit()
        self.assertEqual(self.signin.status(), RUNNING)
        self.guard.return_value.check.side_effect = ArchiveError('PRIVATE_PATH settings are invalid')
        with self.assertLogs('comic_archive.desktop', 'WARNING') as logs:
            self.signin.admit()
        self.assertEqual(self.signin.status(), FAILED)
        self.assertNotIn('PRIVATE', ''.join(logs.output)); self.assertIn('ArchiveError', logs.output[0])

    def test_previous_downloader_still_stopping_fails_without_saving_or_starting(self):
        self.stop.return_value = {'running': True, 'stop_wait_expired': True}
        self.signin.start()
        with self.assertLogs('comic_archive.desktop', 'WARNING') as logs:
            self.assertEqual(self.finish(), FAILED)
        self.untouched()
        self.assertIn('ArchiveError', logs.output[0])
        self.stop.side_effect = OSError('/PRIVATE_PATH')
        self.signin.start()
        with self.assertLogs('comic_archive.desktop', 'WARNING') as logs:
            self.assertEqual(self.finish(), FAILED)
        self.untouched()
        self.assertNotIn('PRIVATE', ''.join(logs.output)); self.assertIn('OSError', logs.output[0])

    def test_a_sign_in_saved_before_its_downloader_did_not_start_is_kept_and_reported_as_saved_with_no_private_text(self):
        saved = {'status': 'connected', 'worker': 'offline'}  # Signed in; what is not there is the downloader.
        for result in ({'running': True, 'start_deferred': True, 'reason': 'worker_draining'}, {'running': False, 'start_failed': True},
                       {'running': None, 'startup_pending': True}, ArchiveError('PRIVATE_COOKIE'), RuntimeError('PRIVATE_COOKIE')):
            self.state.write_text('OLD_PRIVATE_SESSION')
            self.start.side_effect = [result]
            self.signin.start()
            with self.assertLogs('comic_archive.desktop', 'WARNING') as logs:
                self.assertEqual(self.finish(), saved)
            self.assertEqual(self.signin.status(), saved)
            self.assertEqual(load_session(self.session)['cookies'][0]['value'], 'PRIVATE_COOKIE')
            self.assertNotIn('PRIVATE', ''.join(logs.output))
            self.assertFalse(self.launch.locked())
        self.assertEqual(self.start.call_count, 5)
        # A new sign-in can follow, which starts the downloader again.
        self.assertEqual(self.signin.start(), RUNNING); self.assertTrue(self.signin.take())

    def test_a_downloader_still_starting_after_the_wait_keeps_the_saved_sign_in_and_reports_no_failure(self):
        # The first start after installing, while Windows checks the new files: the process lives but is not up yet.
        self.start.return_value = {'running': False, 'state': 'stopped', 'startup_pending': True}
        self.signin.start(); self.signin.take()
        self.assertEqual(self.finish(), {'status': 'connected'})
        self.assertEqual(self.signin.status(), {'status': 'connected'})
        self.assertEqual(load_session(self.session)['cookies'][0]['value'], 'PRIVATE_COOKIE')
        self.start.assert_called_once_with(self.session, 'qt', DESKTOP_REQUEST_INTERVAL)
        self.assertFalse(self.launch.locked())

    def test_unusable_cookies_fail_before_the_old_downloader_is_touched(self):
        for cookies in ([], [cookie(domain='.google.com')], [cookie(expires='PRIVATE')], [None]):
            self.cookies = cookies
            self.signin.start()
            with self.assertLogs('comic_archive.desktop', 'WARNING') as logs:
                self.assertEqual(self.finish(), FAILED)
            self.assertNotIn('PRIVATE', ''.join(logs.output))
        self.stop.assert_not_called(); self.untouched()

    def test_cancel_before_an_account_is_found_ends_at_once_and_a_late_finish_saves_nothing(self):
        self.signin.cancel()  # Nothing to cancel yet.
        self.assertEqual(self.signin.status(), {'status': 'idle'})
        self.signin.start()
        self.signin.cancel()
        self.assertEqual(self.signin.status(), CANCELLED)
        self.assertFalse(self.signin.take())
        self.assertEqual(self.finish(), CANCELLED)
        self.signin.admit()
        self.assertEqual(self.signin.status(), CANCELLED)
        self.guard.assert_called_once(); self.stop.assert_not_called(); self.untouched()
        self.signin.start(); self.signin.take()
        self.signin.close()
        self.assertEqual(self.signin.status(), CANCELLED)

    def test_cancel_after_an_account_is_found_stops_before_saving_but_never_undoes_a_saved_sign_in(self):
        def cancelled_while_stopping(*args, **kwargs):
            self.signin.close()
            # Still running to the dashboard, and no second sign-in can begin, until this one has decided.
            self.assertEqual((self.signin.status(), self.signin.start()), (RUNNING, RUNNING))
            return {'running': False}
        self.stop.side_effect = cancelled_while_stopping
        self.signin.start(); self.signin.take()
        self.assertEqual(self.finish(), CANCELLED)
        self.assertEqual(self.signin.status(), CANCELLED)
        self.assertFalse(self.signin.take())
        self.untouched()
        self.stop.side_effect = None
        self.start.side_effect = lambda *args, **kwargs: self.signin.cancel() or {'running': True}
        self.signin.start()
        self.assertEqual(self.finish(), {'status': 'connected'})
        self.assertEqual(load_session(self.session)['cookies'][0]['name'], 'session')

    def test_sign_in_left_open_for_fifteen_minutes_expires_but_never_while_it_is_being_saved(self):
        self.signin.start()
        self.clock.return_value = 1000.0 + 899
        self.assertEqual(self.signin.status(), RUNNING)
        self.clock.return_value = 1000.0 + 900
        self.assertFalse(self.signin.take())
        self.assertEqual(self.signin.status(), EXPIRED)
        self.assertEqual(self.finish(), EXPIRED)
        self.signin.fail('signin_failed'); self.signin.cancel()
        self.assertEqual(self.signin.status(), EXPIRED)
        self.stop.assert_not_called(); self.untouched()
        self.assertEqual(self.signin.start(), RUNNING)  # A new attempt gets a new fifteen minutes.
        self.clock.return_value += 899
        self.assertTrue(self.signin.take())

        def slow(*args, **kwargs):
            self.clock.return_value += 5000
            self.assertEqual(self.signin.status(), RUNNING)
            return {'running': False}
        self.stop.side_effect = slow
        self.assertEqual(self.finish(), {'status': 'connected'})

    def test_window_reports_a_failure_with_a_known_code_only_while_a_sign_in_is_open(self):
        self.signin.fail('signin_failed')
        self.assertEqual(self.signin.status(), {'status': 'idle'})
        self.signin.start()
        with self.assertRaises(ArchiveError):
            self.signin.fail('PRIVATE_DETAIL')
        self.assertEqual(self.signin.status(), RUNNING)
        self.signin.fail('signin_failed')
        self.assertEqual(self.signin.status(), FAILED)
        self.assertFalse(self.signin.take())
        self.assertEqual(self.finish(), FAILED)
        self.untouched()

    def test_app_that_is_closing_saves_nothing_and_never_leaves_a_new_downloader_running(self):
        self.closing.set()
        self.signin.start()
        self.assertEqual(self.finish(), CANCELLED)
        self.stop.assert_not_called(); self.untouched()
        self.closing.clear()
        self.stop.side_effect = lambda *args, **kwargs: self.closing.set() or {'running': False}
        self.signin.start()
        self.assertEqual(self.finish(), CANCELLED)
        self.untouched()
        # The window closed while the new downloader was starting: it is asked to stop at once.
        self.closing.clear(); self.stop.reset_mock(side_effect=True)
        self.stop.return_value = {'running': False}
        self.start.side_effect = lambda *args, **kwargs: self.closing.set() or {'running': True}
        self.signin.start()
        self.assertEqual(self.finish(), CANCELLED)
        self.assertEqual([call.kwargs for call in self.stop.call_args_list], [{'wait_seconds': 35}, {'wait_seconds': 0}])
        self.closing.clear()
        self.stop.side_effect = [{'running': False}, OSError('/PRIVATE_PATH')]
        self.signin.start()
        with self.assertLogs('comic_archive.desktop', 'WARNING') as logs:
            self.assertEqual(self.finish(), CANCELLED)
        self.assertNotIn('PRIVATE', ''.join(logs.output))
        self.assertFalse(self.launch.locked())

    def test_finish_waits_for_the_runtimes_own_downloader_launch(self):
        self.signin.start()
        results = []
        with self.launch:
            worker = threading.Thread(target=lambda: results.append(self.finish()), daemon=True)
            worker.start()
            worker.join(.2)
            self.assertTrue(worker.is_alive())
            self.assertEqual(self.signin.status(), RUNNING)
            self.stop.assert_not_called(); self.untouched()
        worker.join(10)
        self.assertEqual(results, [{'status': 'connected'}])


AGENT = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36'
WHO_AM_I = 'https://tapas.io/who-am-i'


def tapas_user(user_id):
    return json.dumps({'code': 200, 'data': {'user': {'id': user_id, 'uname': 'PRIVATE_NAME'}}, 'error_details': None}).encode()


class SavedSignInCheckTests(unittest.TestCase):
    """When the window opens, the site is asked whether the saved sign-in still works."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.workspace = Workspace('a' * 32, Path(temporary.name).resolve())
        with Inventory(self.workspace.library): pass
        self.guard = Mock()
        wrapper = patch('comic_archive.window_signin.NetworkGuard', self.guard); wrapper.start(); self.addCleanup(wrapper.stop)
        self.signin = WindowSignIn(self.workspace)
        self.save()
        self.asked = []

    def save(self, site=sites.DEFAULT, domain='.tapas.io'):
        store_session({'cookies': [cookie(domain=domain, expires=-1)], 'origins': []}, self.workspace.session, site)

    def check(self, *answers, signin=None, asks=True):
        answers = list(answers)

        def request(value):
            self.asked.append((str(value.url), value.headers.get('User-Agent'), value.headers.get('Cookie')))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, httpx.Response) else httpx.Response(200, content=answer)
        with httpx.Client(transport=httpx.MockTransport(request)) as client:
            if not asks:
                return (signin or self.signin).check(AGENT, client=client)
            with self.assertLogs('comic_archive.desktop', 'INFO') as logs:
                result = (signin or self.signin).check(AGENT, client=client)
        self.assertNotIn('PRIVATE', ''.join(logs.output))
        return result

    def test_the_site_naming_the_account_confirms_it_and_one_that_no_longer_does_asks_for_a_sign_in(self):
        self.assertEqual(self.check(tapas_user(11)), {'status': 'verified'})
        self.assertEqual(self.signin.status(), {'status': 'verified'})
        # Asked as the app's browser, with the saved sign-in, and only who is signed in.
        self.assertEqual(self.asked, [(WHO_AM_I, AGENT, 'session=PRIVATE_COOKIE')])
        self.guard.assert_called_with(self.workspace.library)
        self.assertEqual(self.check(tapas_user(-1), signin=WindowSignIn(self.workspace)), {'status': 'expired'})

    def test_restored_private_sign_in_must_match_the_library_account(self):
        with Inventory(self.workspace.library) as inventory:
            inventory.bind_account('22')
        before = load_session(self.workspace.session)
        self.assertEqual(self.check(tapas_user(11)), {'status': 'error', 'code': 'account_mismatch'})
        self.assertEqual(load_session(self.workspace.session), before)
        self.assertEqual(self.check(tapas_user(22), signin=WindowSignIn(self.workspace)), {'status': 'verified'})

    def test_no_answer_from_the_site_leaves_the_saved_sign_in_as_it_was(self):
        for answer in (httpx.Response(403, content=b'PRIVATE_PAGE'), httpx.Response(200, content=b'<html>PRIVATE_PAGE')):
            with self.subTest(status=answer.status_code):
                self.assertEqual(self.check(answer), {'status': 'idle'})
        self.guard.return_value.check.side_effect = NetworkPolicyHold('metered')
        self.asked.clear()
        self.assertEqual(self.check(), {'status': 'idle'})
        self.assertEqual(self.asked, [])  # The network policy holds the question itself.

    def test_reopening_with_a_rejected_session_preserves_it_and_the_library(self):
        state = self.workspace.session / 'state.json'
        saved = self.workspace.library / 'kept.epub'
        saved.write_bytes(b'SAVED_EPISODE')
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in (state, self.workspace.session / 'site', saved)}
        # Each object represents reopening the app. A provider can revoke a
        # session even when its cookie has no local expiry date.
        with patch('comic_archive.window_signin.background.start') as start, \
                patch('comic_archive.window_signin.background.stop') as stop:
            for answer, expected in ((tapas_user(11), 'verified'), (tapas_user(-1), 'expired'),
                                     (tapas_user(11), 'verified')):
                with self.subTest(expected=expected):
                    reopened = WindowSignIn(self.workspace)
                    self.assertEqual(self.check(answer, signin=reopened), {'status': expected})
                    self.assertFalse(reopened.take())  # No automatic interactive login.
                    for path in before:
                        self.assertTrue(path.is_file(), path.name)
                    self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                                      for path in before}, before)
            start.assert_not_called()
            stop.assert_not_called()
        self.assertEqual([url for url, _, _ in self.asked], [WHO_AM_I] * 3)

    def test_cookie_dates_do_not_decide_whether_the_provider_accepts_a_session(self):
        store_session({'cookies': [cookie('auxiliary', expires=1),
                                   cookie('session', expires=4_000_000_000)], 'origins': []},
                      self.workspace.session)
        state = self.workspace.session / 'state.json'
        before = state.read_bytes(), state.stat().st_mtime_ns
        # An expired auxiliary cookie does not invalidate an accepted identity;
        # a future cookie date does not make a rejected identity authenticated.
        for answer, expected in ((tapas_user(11), 'verified'), (tapas_user(-1), 'expired')):
            with self.subTest(expected=expected):
                self.assertEqual(self.check(answer, signin=WindowSignIn(self.workspace)), {'status': expected})
                self.assertEqual((state.read_bytes(), state.stat().st_mtime_ns), before)

    def test_connection_failure_during_reopen_does_not_expire_or_erase_the_session(self):
        state = self.workspace.session / 'state.json'
        before = state.read_bytes(), state.stat().st_mtime_ns
        for failure in (httpx.ConnectError, httpx.ReadTimeout):
            with self.subTest(failure=failure.__name__), patch('comic_archive.transport.Transport._wait'):
                self.asked.clear()
                errors = [failure('PRIVATE_CONNECTION') for _ in range(3)]
                self.assertEqual(self.check(*errors), {'status': 'idle'})
                self.assertEqual(len(self.asked), 3)
                self.assertEqual((state.read_bytes(), state.stat().st_mtime_ns), before)
        # A later reopen can verify the very same saved session.
        self.assertEqual(self.check(tapas_user(11), signin=WindowSignIn(self.workspace)), {'status': 'verified'})

    def test_nothing_is_asked_without_a_saved_sign_in_or_while_a_sign_in_is_open(self):
        forget_session(self.workspace.session)
        self.assertEqual(self.check(asks=False), {'status': 'idle'})
        self.save()
        self.signin.start()
        self.assertEqual(self.check(asks=False), RUNNING)
        self.assertEqual(self.asked, [])

    def test_a_sign_in_begun_or_ended_while_the_site_answers_stands_over_the_answer(self):
        def meanwhile(change, expected):
            signin = WindowSignIn(self.workspace)

            def answer(value):
                change(signin)
                return httpx.Response(200, content=tapas_user(-1))
            with self.subTest(expected=expected), httpx.Client(transport=httpx.MockTransport(answer)) as client:
                self.assertEqual(signin.check(AGENT, client=client), expected)
                self.assertEqual(signin.status(), expected)
        meanwhile(lambda signin: signin.start(), RUNNING)
        with patch('comic_archive.window_signin.background.stop', Mock(return_value={'running': False})), \
                patch('comic_archive.uninstall.sign_out_elsewhere', return_value=[]):
            meanwhile(lambda signin: signin.sign_out(), {'status': 'idle'})
        self.assertFalse((self.workspace.session / 'state.json').exists())

    def test_webtoon_and_tappytoon_are_asked_their_own_way(self):
        from comic_archive.adapters.tappytoon import KEY_PAGE
        from test_tappytoon import page_data
        from test_webtoon import USER_INFO, who
        webtoon, tappytoon = sites.named('webtoon'), sites.named('tappytoon')
        self.save(webtoon, '.webtoons.com')
        for answer, expected in ((who('PRIVATE_NAME'), 'verified'), (who(), 'expired')):
            with self.subTest(site='webtoon', expected=expected):
                self.assertEqual(self.check(answer, signin=WindowSignIn(self.workspace, site=webtoon)), {'status': expected})
        self.save(tappytoon, '.tappytoon.com')
        self.assertEqual(self.check(page_data(account=321), signin=WindowSignIn(self.workspace, site=tappytoon)),
                         {'status': 'verified'})
        self.assertEqual([url for url, _, _ in self.asked], [USER_INFO, USER_INFO, KEY_PAGE])


class StoreSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_converted_window_cookies_round_trip_through_the_private_session_file(self):
        folder = self.root / 'new' / '.comic-session'
        state = storage_state([cookie(expires=1790893649), cookie('visit', 'PRIVATE_VISIT')], [['theme', 'dark']])
        store_session(json.loads(json.dumps(state)), folder)
        self.assertEqual(load_session(folder), state)
        self.assertEqual(stat.S_IMODE((folder / 'state.json').stat().st_mode), PRIVATE_FILE)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), PRIVATE_FOLDER)
        self.assertFalse((folder / 'state.tmp').exists())
        # Saving again replaces the file whole, and foreign entries never reach it.
        (folder / 'state.json').chmod(0o644)
        store_session({'cookies': state['cookies'][:1] + [cookie('oauth', domain='.google.com', expires=-1)],
                       'origins': [{'origin': 'https://accounts.google.com', 'localStorage': []}]}, folder)
        self.assertEqual(load_session(folder), {'cookies': state['cookies'][:1], 'origins': []})
        self.assertEqual(stat.S_IMODE((folder / 'state.json').stat().st_mode), PRIVATE_FILE)

    def test_symlinked_session_folder_or_files_are_refused_and_nothing_is_written_through_them(self):
        state = storage_state([cookie()])
        real = self.root / 'real'; real.mkdir()
        (self.root / 'link').symlink_to(real, target_is_directory=True)
        elsewhere = self.root / 'elsewhere.json'; elsewhere.write_text('UNTOUCHED')
        with self.assertRaises(ArchiveError):
            store_session(dict(state), self.root / 'link')
        with self.assertRaises(ArchiveError):
            store_session(dict(state), self.root / 'link' / '.comic-session')
        for name in ('state.json', 'state.tmp'):
            folder = self.root / name.replace('.', '-'); folder.mkdir()
            (folder / name).symlink_to(elsewhere)
            with self.assertRaises(ArchiveError):
                store_session(dict(state), folder)
        self.assertEqual(elsewhere.read_text(), 'UNTOUCHED')
        self.assertEqual(list(real.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
