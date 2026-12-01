import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from catalog_fixture import document
from comic_archive import download_selection, series_scope, tapas_catalog as catalog
from comic_archive.errors import MetadataError, NetworkUnavailable
from comic_archive.inventory import Inventory


class PublicCatalog(unittest.TestCase):
    def test_restart_keeps_verified_ids_and_retries_interrupted_slug_without_reloading_maps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Library'
            adapter = Mock()
            adapter.catalog_document.side_effect = lambda url, limit: document(url, limit, mature_id=99)
            adapter.sitemap_identity.side_effect = NetworkUnavailable('offline')
            with Inventory(root) as inv:
                with self.assertRaises(NetworkUnavailable):
                    catalog.reconcile(adapter, inv, 'round', lambda: None)
            adapter.sitemap_identity.side_effect = lambda slug: {
                'source_series_id': '42' if slug == 'comic' else '43', 'title': slug}
            with Inventory(root) as inv:
                for _ in range(15):
                    result = catalog.reconcile(adapter, inv, 'round', lambda: None, steps=2)
                    if not result['catalog_pending']:
                        break
                self.assertTrue(result['complete'])
                self.assertEqual(result['observed_series_count'], 3)
                self.assertEqual([c.args[0] for c in adapter.catalog_document.call_args_list].count(catalog.INDEX), 1)
                self.assertEqual({r[0] for r in inv.db.execute('SELECT id FROM series')}, {'99', '42', '43'})
                download_selection.save(inv.db, dict(bought=False, free=False, limited=True, unclassified=False))
                self.assertEqual(series_scope.left_out(inv.db), {'99', '42', '43'})
                inv.observe('42', 'Followed comic', [], 'subscribed')
                self.assertEqual(series_scope.left_out(inv.db), {'99', '43'})
                adapter.sitemap_identity.reset_mock()
                self.assertTrue(catalog.reconcile(adapter, inv, 'new', lambda: None, steps=20)['complete'])
                adapter.sitemap_identity.assert_not_called()
                # A changed publication date invalidates the cached slug-to-ID association.
                adapter.catalog_document.side_effect = lambda u, n: document(u, n).replace(b'2026-01-01', b'2026-01-02')
                self.assertTrue(catalog.reconcile(adapter, inv, 'later', lambda: None, steps=20)['complete'])
                self.assertEqual(adapter.sitemap_identity.call_count, 2)

    def test_account_links_match_without_a_series_request_and_conflicting_editions_are_resolved(self):
        with tempfile.TemporaryDirectory() as folder, Inventory(Path(folder)/'Library') as inv:
            adapter = Mock()
            adapter.catalog_document.side_effect = document
            for key in ('42', '43'):
                inv.observe(key, 'Same cover title', [], 'subscribed')
            inv.observe('99', 'Elsewhere', [], 'public_catalog')
            self.assertEqual({r['id'] for r in catalog.account_candidates(inv, 'round', True)}, {'42', '43'})
            catalog.remember_list_link(inv.db, 'round', catalog.HOME + 'series/comic/info', '42')
            catalog.remember_list_link(inv.db, 'round', catalog.HOME + 'series/novel', '43')
            self.assertTrue(catalog.reconcile(adapter, inv, 'round', lambda: None, steps=20)['complete'])
            adapter.sitemap_identity.assert_not_called()
            catalog.remember_list_link(inv.db, 'later', catalog.HOME + 'series/novel', '42')
            catalog.remember_list_link(inv.db, 'later', catalog.HOME + 'series/novel', '43')
            adapter.sitemap_identity.return_value = {'source_series_id':'43', 'title':'Correct edition'}
            self.assertTrue(catalog.reconcile(adapter, inv, 'later', lambda: None, steps=20)['complete'])
            adapter.sitemap_identity.assert_called_once_with('novel')

    def test_repeated_series_and_unrecognized_sitemap_urls_keep_coverage_partial(self):
        with tempfile.TemporaryDirectory() as tmp, Inventory(Path(tmp)/'Library') as inv:
            adapter = Mock()
            def read(url, limit):
                raw = document(url, limit)
                if url.endswith('sitemap-comic.xml'):
                    return raw.replace(b'https://tapas.io/series/comic', b'https://invalid.example/series/a')
                if 'category_type=MATURE_COMIC' in url:
                    d = json.loads(raw)
                    page = int(parse_qs(urlsplit(url).query)['page'][0])
                    ids = range(1, 26) if page == 0 else [1]
                    d['data']['items'] = [dict(seriesId=i, title=str(i), category={'key':'MATURE_COMIC'}) for i in ids]
                    d['meta']['pagination'].update(page=page, totalCount=26, last=page == 1)
                    return json.dumps(d).encode()
                return raw
            adapter.catalog_document.side_effect = read
            adapter.sitemap_identity.return_value = {'source_series_id':'80','title':'Novel'}
            result = catalog.reconcile(adapter, inv, 'first', lambda: None, steps=20)
            self.assertFalse(result['catalog_pending'])
            self.assertFalse(result['complete'])
            self.assertEqual(result['observed_series_count'], 26)
            adapter.sitemap_identity.assert_called_once_with('novel')
            reasons = catalog.coverage(inv.db, 'first')
            self.assertIn(dict(source='MATURE_COMIC', reason='list_changed'), reasons)
            self.assertIn(dict(source=catalog.HOME + 'sitemap-comic.xml', reason='sitemap_incomplete'), reasons)
            self.assertEqual(catalog.coverage(inv.db, 'other'), [])

    def test_capped_section_reads_the_genre_filters_tapas_supplies(self):
        def read(url, limit):
            d = json.loads(document(url, limit))
            data = d['data']
            filtered = 'genre_type=ROMANCE' in url
            data['selectedGenre'] = {'key': 'ROMANCE', 'value': 'Romance'} if filtered else {'value': 'All'}
            data['genreList'] = [{'value':'All'}, {'key':'ROMANCE','value':'Romance'}]
            data['items'] = [dict(seriesId=i, title=str(i), category={'key':'COMMUNITY_COMIC'})
                             for i in range(1, 2 if filtered else 26)]
            d['meta']['pagination'].update(totalCount=1 if filtered else 10000, last=filtered)
            return json.dumps(d).encode()
        _, total, last, partitions = catalog.shelf(read, 'COMMUNITY_COMIC', 0)
        self.assertEqual((total, last, partitions), (10000, False, ['COMMUNITY_COMIC/ROMANCE']))
        cards, total, last, partitions = catalog.shelf(read, partitions[0], 0)
        self.assertEqual((cards, total, last, partitions), ([('1','1')], 1, True, []))

        with tempfile.TemporaryDirectory() as folder, Inventory(Path(folder) / 'Library') as inv:
            def interrupted(url, limit):
                if parse_qs(urlsplit(url).query).get('page') == ['1']:
                    raise MetadataError('Unreadable page')
                return read(url, limit)
            adapter = Mock()
            adapter.catalog_document.side_effect = interrupted
            catalog.prepare(inv.db, 'capped')
            with inv.db:
                inv.db.execute("UPDATE catalog_sources SET done=1 WHERE source!='COMMUNITY_COMIC'")
            result = catalog.reconcile(adapter, inv, 'capped', lambda: None, steps=3)
            self.assertFalse(result['catalog_pending'])
            self.assertFalse(result['complete'])
            self.assertEqual(catalog.coverage(inv.db, 'capped'), [
                {'source': 'COMMUNITY_COMIC', 'reason': 'directory_cap'},
                {'source': 'COMMUNITY_COMIC', 'reason': 'unreadable'},
            ])

    def test_wrong_page_and_non_sitemap_documents_are_rejected(self):
        with self.assertRaises(MetadataError):
            catalog.shelf(document, 'NOVEL', 1)
        for raw in (b'<html/>', b'<!DOCTYPE xml><urlset/>', b'<broken'):
            with self.assertRaises(MetadataError):
                catalog.locations(raw)
