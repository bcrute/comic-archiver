"""What each site's profile decides outside its reader: whose cookies are kept and sent where, which access marks queue."""
import tempfile
import unittest
from pathlib import Path

from test_transport_session import Client, Response
from comic_archive import sites, worker
from comic_archive.adapters.tapas import TapasAdapter
from comic_archive.errors import MetadataError
from comic_archive.inventory import Inventory
from comic_archive.models import ArchiveError, Episode, Page
from comic_archive.session import load_session, store_session
from comic_archive.transport import Transport
from comic_archive.window_signin import storage_state


def cookie(name, domain):
    return {'name': name, 'value': 'PRIVATE_' + name, 'domain': domain, 'path': '/', 'expires': -1,
            'httpOnly': True, 'secure': True, 'sameSite': 'Lax'}


class SiteProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.session = Path(temporary.name) / '.comic-session'

    def test_upgrade_selects_tapas_without_consuming_a_retired_session(self):
        from unittest.mock import patch
        from comic_archive import app_runtime
        self.session.mkdir()
        for key in ('webtoon', 'tappytoon'):
            with self.subTest(key=key), patch.object(app_runtime, 'state_dir', return_value=self.session):
                marker = self.session / 'site'
                marker.write_text(key)
                self.assertIs(app_runtime.saved_site(), sites.DEFAULT)
                self.assertIsNone(sites.find(key))
                self.assertFalse(sites.named(key).available)
                with self.assertRaises(ArchiveError):
                    sites.of_session(self.session)
                with self.assertRaises(ArchiveError):
                    worker.reader(sites.named(key))
                with self.assertRaises(ArchiveError):
                    store_session({'cookies': [], 'origins': []}, self.session, sites.named(key))
                self.assertEqual(marker.read_text(), key)
        self.assertEqual([row['key'] for row in sites.choices()], ['tapas'])
        self.assertIs(worker.reader(sites.DEFAULT), TapasAdapter)

    def test_tapas_session_keeps_only_its_own_cookies_and_sends_none_to_a_cdn(self):
        state = storage_state([cookie('session', '.tapas.io'), cookie('old', '.webtoons.com')])
        self.assertEqual([item['name'] for item in state['cookies']], ['session'])
        state['cookies'].append(cookie('old', '.webtoons.com'))
        store_session(state, self.session)
        self.assertEqual((self.session / 'site').read_text(), 'tapas')
        self.assertIs(sites.of_session(self.session), sites.DEFAULT)
        self.assertEqual([item['name'] for item in load_session(self.session)['cookies']], ['session'])
        client = Client([Response(), Response()])
        transport = Transport([*state['cookies'], cookie('unrelated', 'other.tapas.io')], client=client)
        transport.get('https://tapas.io/x')
        transport.get('https://us-a.tapas.io/a.png')
        self.assertEqual([headers.get('Cookie') for _, headers in client.calls], ['session=PRIVATE_session', None])
        for key in ('webtoon', 'tappytoon'):
            with self.assertRaises(ArchiveError):
                Transport(client=client, site=sites.named(key))
        for url in ('https://eviltapas.io/file', 'http://tapas.io/file'):
            with self.assertRaises(ArchiveError):
                transport.get(url)
        self.assertEqual(len(client.calls), 2)


    def test_tapas_cookie_updates_and_keys_stay_on_the_account_host(self):
        import httpx
        headers = httpx.Headers([
            ('Set-Cookie', 'old=; Domain=tapas.io; Max-Age=0'),
            ('Set-Cookie', 'fresh=ok; Domain=tapas.io; Max-Age=60; Expires=Thu, 01 Jan 1970 00:00:00 GMT'),
            ('Set-Cookie', 'other=unsafe; Domain=com'),
        ])
        client = Client([Response(headers=headers)])
        transport = Transport([cookie('old', 'tapas.io')], client=client)
        transport.get('https://tapas.io/fixture', take_cookies=True)
        self.assertEqual(transport.cookies, (('tapas.io', 'fresh=ok'),))
        with self.assertRaises(ArchiveError):
            transport.get('https://cdn.tapas.io/file', authorization='test-key')
        self.assertEqual(len(client.calls), 1)


class SiteAccessTests(unittest.TestCase):
    def test_retired_access_marks_remain_readable_and_are_never_download_candidates(self):
        with tempfile.TemporaryDirectory() as directory, Inventory(Path(directory) / 'Library') as inventory:
            inventory.observe('7', 'Series', [
                {'id': '71', 'title': 'Free', 'order': 1, 'access_state': 'webtoon_free'},
                {'id': '72', 'title': 'Bought', 'order': 2, 'access_state': 'webtoon_unlocked'},
                {'id': '73', 'title': 'Locked', 'order': 3, 'access_state': 'unavailable_or_unverified'}], 'fixture')
            self.assertEqual(inventory.pending(), [])
            self.assertEqual(inventory.pending(free_only=True), [])
            with self.assertRaises(MetadataError):
                inventory.observe('7', 'Series', [{'id': '74', 'title': 'Rented', 'order': 4, 'access_state': 'webtoon_rented'}], 'fixture')

    def test_an_episode_is_saved_only_with_a_known_sites_access_mark(self):
        page = (Page(1, 'https://www.tappytoon.com/a.jpg'),)
        self.assertEqual(Episode('1', '2', 'Chapter', 1, page, 'tappytoon_unlocked').access, 'tappytoon_unlocked')
        for access in ('tappytoon_rented', 'unlocked', 'unavailable_or_unverified'):
            with self.subTest(access=access), self.assertRaises(ArchiveError):
                Episode('1', '2', 'Chapter', 1, page, access)


if __name__ == '__main__':
    unittest.main()
