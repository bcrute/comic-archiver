"""Download sources and retained Android archive URI identities."""
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock

from comic_archive import sites, worker_host
from comic_archive.android_adapter import site_addresses
from comic_archive.android_readers import reader, signed_in_probe
from comic_archive.models import ArchiveError


class NativeReaderTests(unittest.TestCase):
    def test_declared_archive_uri_roots_keep_the_old_identity_and_match_core_workspace_folders(self):
        path = Path(__file__).resolve().parents[1] / 'android/app/src/main/res/xml/archive_paths.xml'
        nodes = list(ET.parse(path).getroot())
        roots = {node.attrib['name']: node.attrib['path'] for node in nodes if node.tag == 'files-path'}
        self.assertEqual(roots['library'], 'workspace/Library/')
        base = Path('workspace')
        for site in sites.ARCHIVE_SITES:
            name = 'library' if site == sites.DEFAULT else site.key + '-library'
            self.assertEqual(roots[name], (sites.folder(base, site) / 'Library').as_posix() + '/')
        self.assertEqual(roots['managed-libraries'], 'working-libraries/')
        self.assertEqual(len(roots), len(sites.ARCHIVE_SITES) + 1)
        cache = {node.attrib['name']: node.attrib['path'] for node in nodes if node.tag == 'cache-path'}
        self.assertEqual(cache, {'opened-cache': 'opened-archives/'})
        self.assertEqual(len(nodes), len(roots) + len(cache))  # No extra or duplicate authority roots.

    def test_only_tapas_can_open_a_native_reader(self):
        self.assertEqual([address['key'] for address in site_addresses()], ['tapas'])
        for key in ('webtoon', 'tappytoon', 'unknown', None, 7):
            store = Mock()
            with self.subTest(key=key), self.assertRaises(ArchiveError):
                reader(key, store)
            self.assertFalse(signed_in_probe(key, store)['verified'])
            store.headerFor.assert_not_called()
        with self.assertRaises(ArchiveError):
            worker_host.android_adapter_factory(lambda url: '', site_key='unknown')
