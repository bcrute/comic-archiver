import json
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from support import PRIVATE_FILE
from comic_archive.publication import PublicationStore as Store
from comic_archive.archive import verify, sidecar_path
from comic_archive import archive_paths
from comic_archive.errors import AccessDenied, AuthenticationError, LibraryMoved, MetadataError, NetworkUnavailable, RunLimit
from comic_archive.inventory import Inventory
from comic_archive.jobs import DownloadBudget, archive_discovered, sync
from comic_archive.locking import LibraryLock, wait_for_library
from comic_archive.models import ArchiveError, Episode, Manifest, Page, Series
from test_archive import png


class AccountAdapter:
    def episode_url(self,key):
        return f'https://tapas.io/episode/{key}'
    def __init__(self):
        self.identity = "11"
        self.calls = []
        self.downloads = []
        self.denied = set()
        self.access = {"81": "tapas_free", "82": "tapas_unlocked", "83": "unavailable_or_unverified"}
        self.reasons = {}
        self.visible = ["42"]
        self.series = Series("s", "Series", platform_id="42")

    def account_identity(self):
        self.calls.append("identity")
        return self.identity

    def capture_automatic(self, url):
        key = url.rsplit("/", 1)[1]
        self.calls.append(("capture", key))
        if key in self.denied:
            raise AccessDenied("No current access")
        return Manifest(self.series, (Episode(key, "s", "E" + key, int(key)-80,
            (Page(1, "https://us-a.tapas.io/pc/1.jpg", False), Page(2, "https://us-a.tapas.io/pc/2.jpg", False)), self.access[key], url),))

    def episode_access(self, url):
        key = url.rsplit("/", 1)[1]
        self.calls.append(("access", key))
        if key in self.denied:
            raise AccessDenied("No current access")
        return {"source_episode_id": key, "access_state": self.access[key]}

    def retrieve(self, page, max_bytes=None):
        data = png(page.order)
        if max_bytes is not None and len(data) > max_bytes:
            raise RunLimit("Limit")
        self.downloads.append(page.order)
        return data

    def inspect_library(self, category):
        self.calls.append(("library", category))
        return {"authenticated": True, "membership_verified": True, "scope": category,
                "series": [{"source_series_id": k, "title": "S"} for k in self.visible]}

    def inspect_series(self, key, strict_order=False):
        self.calls.append(("series", key))
        return {"complete": True, "authenticated": True, "source_series_id": key, "title": "S",
                "episodes": [{"id": id, "title": "E" + id, "order": int(id)-80, "access_state": access}
                             | ({"authorization_reason": self.reasons[id]} if id in self.reasons else {})
                             for id, access in self.access.items()]}


class JobTests(unittest.TestCase):
    def test_shifted_list_keeps_both_passes_and_stops_after_one_retry(self):
        self.adapter.inspect_series = lambda key, **kwargs: dict(complete=True, authenticated=True,
            source_series_id=key, title='Observed', episodes=[])
        for repeated in (False, True):
            with self.subTest(repeated=repeated):
                def receipt(key, duplicate):
                    return dict(authenticated=True, membership_verified=True, scope='recent',
                                boundary_observed=True, complete=not duplicate,
                                duplicate_series_on_later_pages=int(duplicate),
                                series=[dict(source_series_id=key, title='Observed')])
                self.adapter.inspect_library = Mock(side_effect=[receipt('42', True), receipt('43', repeated)])
                result = sync(self.adapter, self.root, categories=['recent'], scan_only=True, scan_limit=1)
                check, = result['refresh']['reading_lists']
                self.assertEqual((check['complete'], check['observed_series_count']), (not repeated, 2))
                with Inventory(self.root) as inventory:
                    self.assertEqual({r[0] for r in inventory.db.execute('SELECT id FROM series')}, {'42', '43'})
                self.assertEqual(self.adapter.inspect_library.call_count, 2)

    @patch('builtins.print')
    def test_excluded_free_backlog_does_not_break_metadata_batches_into_single_series(self, output):
        from comic_archive.download_selection import save
        with Inventory(self.root) as inventory:
            for key in ('42', '43', '44'):
                inventory.observe(key, 'Series', [], 'fixture')
            inventory.observe('42', 'Series', [{'id': '81', 'title': 'Free', 'order': 1,
                                              'access_state': 'tapas_free'}], 'fixture')
            save(inventory.db, dict(bought=True, free=False, limited=False, unclassified=False))

        def inspected(key, strict_order=False):
            self.adapter.calls.append(('series', key))
            return dict(complete=True, authenticated=True, source_series_id=key, title='Series', episodes=[])

        self.adapter.inspect_series = inspected
        result = sync(self.adapter, self.root, refresh_lists=False, scan_only=True, scan_limit=10)
        self.assertEqual(result['refresh']['series_checks_completed'], 3)
        self.assertEqual(result['refresh']['remaining_series_count'], 0)
        self.assertEqual(self.adapter.downloads, [])

    @patch('builtins.print')
    def test_completion_retry_sync_checks_only_the_partial_series_without_restarting_the_account_crawl(self, output):
        with Inventory(self.root) as inventory:
            for key in ('42', '43'):
                inventory.observe(key, 'Series', [], 'fixture')
                inventory.record_series_scan(key)
            checkpoint = inventory.db.execute("SELECT observed_at FROM series_scans WHERE series_id='43'").fetchone()[0]
            inventory.record_scan_gap('42', 2, 3)
            inventory.prepare_completion_retry()
        result = sync(self.adapter, self.root, refresh_lists=False, scan_only=True, scan_limit=10)
        self.assertEqual([call for call in self.adapter.calls if isinstance(call, tuple) and call[0] == 'series'], [('series', '42')])
        self.assertEqual(self.adapter.downloads, [])
        self.assertEqual(result['refresh']['remaining_series_count'], 0)
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.db.execute("SELECT observed_at FROM series_scans WHERE series_id='43'").fetchone()[0], checkpoint)
            self.assertIsNone(inventory.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone())
            self.assertEqual(inventory.scan_gaps(), [])

    @patch('builtins.print')
    def test_controller_scan_yields_new_candidates_then_resumes_without_rechecking_saved_series(self, output):
        for key in ('42', '43'):
            with Inventory(self.root) as inventory:
                inventory.observe(key, 'Series', [], 'fixture')
        inspect = self.adapter.inspect_series
        def inspected(key, **options):
            if key == '42':
                return inspect(key, **options)
            self.adapter.calls.append(('series', key))
            return {'authenticated': True, 'complete': True, 'source_series_id': key, 'title': 'Other', 'episodes': []}
        self.adapter.inspect_series = inspected
        first = sync(self.adapter, self.root, refresh_lists=False, scan_only=True, scan_limit=10)
        self.assertEqual(first['refresh']['series_checks_completed'], 1)
        self.assertEqual(first['refresh']['remaining_series_count'], 1)
        self.assertEqual(first['refresh']['state'], 'partial')
        self.assertEqual(first['archived_episode_ids'], [])
        self.assertNotIn(('series', '43'), self.adapter.calls)
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual({row['id'] for row in inventory.pending()}, {'81', '82'})
            cycle = inventory.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone()[0]
        saved = archive_discovered(self.adapter, self.root)
        self.assertEqual(saved['archived_episode_ids'], ['82', '81'])
        original_files = {path: path.read_bytes() for path in self.root.rglob('*.cbz')}
        self.assertTrue(original_files)
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone()[0], cycle)
        self.adapter.calls.clear()
        resumed = sync(self.adapter, self.root, refresh_lists=False, scan_only=True, scan_limit=10)
        self.assertEqual(resumed['refresh']['series_checks_completed'], 1)
        self.assertEqual(resumed['refresh']['remaining_series_count'], 0)
        self.assertEqual(resumed['archived_episode_ids'], [])
        self.assertNotIn(('series', '42'), self.adapter.calls)
        self.assertIn(('series', '43'), self.adapter.calls)
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob('*.cbz')}, original_files)
        self.assertEqual(verify(self.root), [])
        with Inventory(self.root, read_only=True) as inventory:
            self.assertIsNone(inventory.db.execute("SELECT value FROM settings WHERE key='scan_cycle_started'").fetchone())

    @patch('builtins.print')
    def test_controller_scan_keeps_its_batch_when_series_have_no_download_candidates(self, output):
        self.adapter.access = {}
        with Inventory(self.root) as inventory:
            for key in ('42', '43'):
                inventory.observe(key, 'Series', [], 'fixture')
        result = sync(self.adapter, self.root, refresh_lists=False, scan_only=True, scan_limit=10)
        self.assertEqual(result['refresh']['series_checks_completed'], 2)
        self.assertEqual(result['refresh']['remaining_series_count'], 0)
        self.assertEqual(result['archived_episode_ids'], [])
        self.assertEqual(self.adapter.downloads, [])
        self.assertEqual([call for call in self.adapter.calls if isinstance(call, tuple) and call[0] == 'series'],
                         [('series', '42'), ('series', '43')])

    @patch('builtins.print')
    def test_controller_scan_yields_partial_candidates_without_claiming_the_series_is_complete(self, output):
        from comic_archive.adapters.pagination import EpisodeCountMismatch
        with Inventory(self.root) as inventory:
            for key in ('42', '43'):
                inventory.observe(key, 'Series', [], 'fixture')
        def inspected(key, **options):
            self.adapter.calls.append(('series', key))
            error = EpisodeCountMismatch(key, 1, 2)
            error.partial_inspection = {'authenticated': True, 'complete': False, 'source_series_id': key,
                'title': 'Series', 'episode_count': 1, 'episodes': [
                    {'id': '81', 'title': 'First', 'order': 1, 'access_state': 'tapas_free'}]}
            raise error
        self.adapter.inspect_series = inspected
        result = sync(self.adapter, self.root, refresh_lists=False, scan_only=True, scan_limit=10)
        self.assertEqual(result['refresh']['series_checks_completed'], 1)
        self.assertEqual(result['refresh']['held_series_checks'], 1)
        self.assertEqual(result['refresh']['state'], 'partial')
        self.assertNotIn(('series', '43'), self.adapter.calls)
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual([row['id'] for row in inventory.pending()], ['81'])
            self.assertEqual([row['source_series_id'] for row in inventory.scan_gaps()], ['42'])
            self.assertIsNone(inventory.db.execute("SELECT 1 FROM series_scans WHERE series_id='42'").fetchone())

    @patch('builtins.print')
    def test_scan_duration_excludes_download_time_and_is_zero_for_archive_only(self,output):
        clock=[0.0];inspect=self.adapter.inspect_series;retrieve=self.adapter.retrieve
        def timed_inspect(*args,**kwargs):clock[0]+=5;return inspect(*args,**kwargs)
        def timed_retrieve(*args,**kwargs):clock[0]+=1;return retrieve(*args,**kwargs)
        self.adapter.inspect_series=timed_inspect;self.adapter.retrieve=timed_retrieve
        with Inventory(self.root) as inventory:inventory.observe('42','S',[],'fixture')
        with patch('comic_archive.jobs.time.monotonic',side_effect=lambda:clock[0]):
            first=sync(self.adapter,self.root,refresh_lists=False,scan_limit=1,limit=1,max_seconds=60)
            self.assertEqual(first['scan_elapsed_seconds'],5.0);self.assertEqual(first['elapsed_seconds'],7.0)
            second=archive_discovered(self.adapter,self.root,limit=1,max_seconds=60)
        self.assertEqual(second['scan_elapsed_seconds'],0.0)
        from comic_archive.estimate import library_paces
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(library_paces(inventory.db), (5.0, 2.0))
    @patch('builtins.print')
    @patch('comic_archive.metadata.enrich_with_store')
    def test_gateway_failure_during_enrichment_pauses_without_requeuing_committed_archive(self,enrich,output):
        from comic_archive.errors import NetworkUnavailable
        failure=NetworkUnavailable('PRIVATE_SOURCE_RESPONSE');failure.source_http_status=503
        enrich.side_effect=failure;self.adapter.supports_series_metadata=True
        self.adapter.access={'81':'tapas_free','82':'tapas_free'}
        with Inventory(self.root) as inventory:inventory.observe('42','S',[],'fixture')
        result=sync(self.adapter,self.root,refresh_lists=False)
        self.assertEqual(result['status'],'paused');self.assertEqual(result['source_http_status'],503)
        self.assertEqual(result['archived_episode_ids'],['81']);self.assertEqual(result['downloaded_pages'],2)
        self.assertEqual(self.adapter.downloads,[1,2]);self.assertEqual(verify(self.root),[])
        self.assertNotIn(('capture','82'),self.adapter.calls);self.assertNotIn('PRIVATE',json.dumps(result))
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual([row['id'] for row in inventory.pending()],['82'])
            self.assertEqual(inventory.status()['episodes_by_status']['archived'],1)

    @patch('builtins.print')
    def test_daily_free_jobs_prioritize_changes_and_new_episodes_without_renewing_unchanged_access(self,output):
        with patch('comic_archive.inventory.timestamp',return_value='2026-10-01T04:00:00Z'):
            with Inventory(self.root) as inventory:
                inventory.observe('42','S',[{'id':'81','title':'Old free','order':1,'access_state':'tapas_free'},
                    {'id':'82','title':'Old locked','order':2,'access_state':'unavailable_or_unverified'}],'fixture')
        self.adapter.access={'81':'tapas_free','82':'tapas_free','83':'tapas_free'}
        with patch('comic_archive.inventory.timestamp',return_value='2026-10-03T04:00:00Z'):
            first=sync(self.adapter,self.root,refresh_lists=False,scan_limit=1,free_only=True,limit=1)
        self.assertEqual(first['archived_episode_ids'],['82'])
        self.assertEqual(first['priority_policy'],'recent_free');self.assertEqual(first['recent_free_candidate_count'],2)
        self.assertEqual(first['recent_free_selected_count'],1)
        self.assertEqual(verify(self.root),[])
        # A daily refresh of unchanged access does not renew the old promotion
        # or discovery time; the older backlog can continue after the window.
        with patch('comic_archive.inventory.timestamp',return_value='2026-10-04T05:00:00Z'):
            second=sync(self.adapter,self.root,refresh_lists=False,scan_limit=1,free_only=True,limit=1)
        self.assertEqual(second['archived_episode_ids'],['81'])
        self.assertEqual(second['recent_free_candidate_count'],0)
        self.assertEqual(second['recent_free_selected_count'],0)
        self.assertEqual(verify(self.root),[])

    @patch('builtins.print')
    def test_recent_free_priority_cannot_override_fresh_access_denial(self,output):
        with patch('comic_archive.inventory.timestamp',return_value='2026-10-01T04:00:00Z'):
            with Inventory(self.root) as inventory:
                inventory.observe('42','S',[{'id':'81','title':'Old','order':1,'access_state':'tapas_free'},
                    {'id':'82','title':'Locked','order':2,'access_state':'unavailable_or_unverified'}],'fixture')
        self.adapter.access['82']='tapas_free';self.adapter.denied={'82'}
        with patch('comic_archive.inventory.timestamp',return_value='2026-10-03T04:00:00Z'):
            result=sync(self.adapter,self.root,refresh_lists=False,scan_limit=1,free_only=True,limit=1)
            with Inventory(self.root,read_only=True) as inventory:
                self.assertEqual([row['id'] for row in inventory.pending(True)],['81'])
        self.assertEqual(result['unavailable_episode_ids'],['82'])
        self.assertEqual(result['archived_episode_ids'],[]);self.assertEqual(self.adapter.downloads,[])

    @patch('comic_archive.inventory.timestamp',return_value='2026-10-03T04:00:00Z')
    def test_free_priority_uses_timezone_aware_dates_and_ignores_invalid_or_future_observations(self,clock):
        with Inventory(self.root) as inventory:
            inventory.observe('42','S',[{'id':str(key),'title':'E','order':key-80,'access_state':'tapas_free'}
                for key in range(81,86)],'fixture',observed_at='2026-10-01T04:00:00Z')
            inventory.db.executemany('INSERT INTO observations VALUES (?, ?, ?)',[
                ('82','2026-10-03T05:00:00+03:00','tapas_free'),
                ('83','2026-10-03T04:01:00Z','tapas_free'),
                ('84','PRIVATE_INVALID_DATE','tapas_free'),
                ('85','2026-10-03T03:00:00','tapas_free')])
            inventory.db.commit();before=inventory.db.total_changes
            rows=inventory.pending(True)
            self.assertEqual([row['id'] for row in rows],['82','81','83','84','85'])
            self.assertEqual([row['recent_free_candidate'] for row in rows],[1,0,0,0,0])
            self.assertEqual(inventory.db.total_changes,before)
            self.assertNotIn('PRIVATE',json.dumps(rows))
            self.assertEqual([row['id'] for row in inventory.pending(False)],['81','82','83','84','85'])

    @patch('comic_archive.inventory.timestamp',return_value='2026-10-03T04:00:00+00:00')
    def test_scan_freshness_counts_expired_missing_and_invalid_checks_without_granting_access(self,clock):
        with Inventory(self.root) as inventory:
            for key in range(42,49):inventory.observe(str(key),'Series',[],'fixture')
            checks={'42':'2026-10-02T03:59:59Z','43':'2026-10-02T04:00:00Z',
                    '44':'2026-10-03T06:00:00+03:00','46':'PRIVATE_BAD_TIMESTAMP',
                    '47':'2026-10-03T04:01:00Z','48':'2026-10-03T03:00:00'}
            inventory.db.executemany('INSERT INTO series_scans VALUES (?,?)',checks.items())
            inventory.db.commit();before=inventory.db.total_changes
            result=inventory.status()
            self.assertEqual(result['scan_freshness'],{
                'observed_at':'2026-10-03T04:00:00+00:00','window_hours':24,
                'checked_within_24h':2,'older_than_24h':1,'never_checked':1,
                'invalid_timestamp_count':3,'oldest_successful_check':'2026-10-02T03:59:59+00:00'})
            self.assertFalse(result['inventory_complete']);self.assertEqual(inventory.pending(),[])
            self.assertEqual(inventory.db.total_changes,before)
            self.assertNotIn('PRIVATE',json.dumps(result));self.assertEqual(self.adapter.calls,[])

    def test_metadata_hold_reasons_remain_explicit_and_never_grant_access(self):
        reasons=('novel','scheduled','temporary_access','access_denied','PRIVATE_CODE')
        episodes=[{'id':str(81+i),'title':'E','order':i+1,'access_state':'unavailable_or_unverified',
                   'authorization_reason':reason} for i,reason in enumerate(reasons)]
        with Inventory(self.root) as inventory:
            inventory.observe('42','S',episodes,'fixture')
            self.assertEqual(inventory.status()['episodes_by_status'],{'unsupported':1,'unavailable':4})
            self.assertEqual(inventory.status()['unsupported_by_reason'],{'novel':1})
            self.assertEqual(inventory.pending(),[])
            # Why episodes not saved fell short, by the app's own codes only, for the details copied for support.
            self.assertEqual(inventory.status()['unsaved_by_code'],{})
            for key,(status,code) in zip(('81','82','83'),(('failed','job_failed'),('failed','A Title'),('queued','interrupted')),strict=True):
                inventory.mark(key,status,code)
            self.assertEqual(inventory.status()['unsaved_by_code'],{'failed:job_failed':1,'failed:other':1,'queued:interrupted':1})
            self.assertNotIn('PRIVATE',json.dumps([dict(row) for row in inventory.db.execute('SELECT * FROM episodes')]))
            self.assertEqual(self.adapter.calls,[])

    def test_fresh_supported_observation_requeues_hold_and_archived_content_survives_access_loss(self):
        with Inventory(self.root) as inventory:
            episode={'id':'81','title':'E','order':1,'access_state':'unavailable_or_unverified','authorization_reason':'temporary_access'}
            inventory.observe('42','S',[episode],'fixture')
            inventory.observe('42','S',[episode|{'access_state':'tapas_free','authorization_reason':None}],'fresh')
            self.assertEqual([row['id'] for row in inventory.pending()],['81'])
            inventory.mark('81','archived')
            inventory.observe('42','S',[episode],'later')
            self.assertEqual(inventory.status()['episodes_by_status'],{'archived':1})

    @patch('builtins.print')
    def test_optional_free_view_records_provenance_and_rechecks_before_free_only_capture(self,output):
        original=self.adapter.inspect_library
        def library(category):
            value=original(category);value['account_membership_verified']=False
            return value
        self.adapter.inspect_library=library
        result=sync(self.adapter,self.root,categories=['free_episodes'],free_only=True,scan_limit=1)
        self.assertEqual(result['archived_episode_ids'],['81']);self.assertIn(('library','free_episodes'),self.adapter.calls)
        self.assertIn(('access','81'),self.adapter.calls);self.assertNotIn(('capture','82'),self.adapter.calls)
        self.assertNotIn(('capture','83'),self.adapter.calls)
        with Inventory(self.root,read_only=True) as inventory:
            value=inventory.db.execute('SELECT provenance FROM series WHERE id=?',('42',)).fetchone()[0]
            self.assertIn('free_episodes',value)
        self.assertFalse(result['inventory_complete'])

    @patch('builtins.print')
    def test_watched_only_sync_rechecks_observed_access_without_account_list_navigation(self,output):
        with Inventory(self.root) as inventory:inventory.observe('42','Known',[],'fixture')
        result=sync(self.adapter,self.root,refresh_lists=False,free_only=True)
        self.assertEqual(result['archived_episode_ids'],['81'])
        self.assertFalse(result['refresh']['lists_refreshed'])
        self.assertIn(('series','42'),self.adapter.calls)
        self.assertFalse(any(isinstance(v,tuple) and v[0]=='library' for v in self.adapter.calls))
        self.assertNotIn(('capture','82'),self.adapter.calls)
        self.assertEqual(verify(self.root),[])

    @patch('builtins.print')
    def test_scan_only_checks_inventory_without_readers_or_assets_and_uses_full_time_window(self,output):
        with Inventory(self.root) as inventory:inventory.observe('42','Known',[],'fixture')
        result=sync(self.adapter,self.root,refresh_lists=False,scan_only=True,max_seconds=120)
        self.assertTrue(result['scan_only'])
        self.assertEqual(result['refresh']['time_budget_seconds'],120)
        self.assertEqual(result['refresh']['remaining_series_count'],0)
        self.assertEqual(result['archived_episode_ids'],[])
        self.assertEqual(result['downloaded_pages'],0)
        self.assertEqual(result['downloaded_bytes'],0)
        self.assertEqual(self.adapter.downloads,[])
        self.assertFalse(any(isinstance(v,tuple) and v[0] in {'capture','access','library'} for v in self.adapter.calls))
        self.assertFalse(list(self.root.rglob('*.cbz')))
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(len(inventory.pending()),2)

    def test_scan_only_rejects_nonboolean_before_contacting_source(self):
        with self.assertRaises(ArchiveError):sync(self.adapter,self.root,scan_only='yes')
        self.assertEqual(self.adapter.calls,[])

    @patch('builtins.print')
    def test_watched_only_sync_retains_scan_cycle_across_runs_and_denies_account_change(self,output):
        clock=[0.0]
        with Inventory(self.root) as inventory:
            inventory.observe('42','First',[],'fixture')
            inventory.observe('43','Second',[],'fixture')
        def inspect(key,strict_order=False):
            self.adapter.calls.append(('series',key));clock[0]+=61
            return {'source_series_id':key,'authenticated':True,'complete':True,'title':'S','episodes':[]}
        self.adapter.inspect_series=inspect
        with patch('comic_archive.jobs.time.monotonic',side_effect=lambda:clock[0]):
            first=sync(self.adapter,self.root,refresh_lists=False,max_seconds=120)
            self.assertEqual(first['refresh']['remaining_series_count'],1)
            second=sync(self.adapter,self.root,refresh_lists=False,max_seconds=120)
        self.assertEqual(second['refresh']['remaining_series_count'],0)
        self.assertEqual([v for v in self.adapter.calls if isinstance(v,tuple)],[('series','42'),('series','43')])
        self.adapter.calls.clear();self.adapter.identity='12'
        with self.assertRaises(AuthenticationError):sync(self.adapter,self.root,refresh_lists=False)
        self.assertEqual(self.adapter.calls,['identity']);self.assertEqual(self.adapter.downloads,[])

    def test_watched_only_sync_rejects_conflicting_or_nonboolean_scope_before_network(self):
        for options in ({'refresh_lists':'yes'},{'refresh_lists':False,'categories':['subscribed']},
                        {'refresh_lists':False,'include_history':True}):
            with self.assertRaises(ArchiveError):sync(self.adapter,self.root,**options)
        self.assertEqual(self.adapter.calls,[])

    @patch('builtins.print')
    def test_unexpected_reader_manifest_pauses_before_trying_other_readers(self,output):
        from comic_archive.errors import UnsupportedContent
        def incomplete(url):
            self.adapter.calls.append(('attempt',url.rsplit('/',1)[1]))
            error=UnsupportedContent('Missing manifest');error.code='reader_manifest_incomplete'
            raise error
        self.adapter.capture_automatic=incomplete
        with self.assertRaises(MetadataError):archive_discovered(self.adapter,self.root,self.report)
        self.assertIn(('attempt','82'),self.adapter.calls)
        self.assertNotIn(('attempt','81'),self.adapter.calls)
        self.assertEqual(self.adapter.downloads,[])
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(inventory.status()['unsupported_by_reason'],{'reader_manifest_incomplete':1})
            self.assertEqual(inventory.status()['last_run']['status'],'paused')
            self.assertEqual(inventory.status()['episodes_by_status'],{'unsupported':1,'queued':1})

    @patch('builtins.print')
    def test_unsupported_reason_is_preserved_without_raw_exception_or_unknown_codes(self,output):
        from comic_archive.errors import UnsupportedContent
        def unsupported(url):
            error=UnsupportedContent('SESSION_PRIVATE')
            error.code='novel' if url.endswith('/81') else 'PRIVATE_CODE'
            raise error
        self.adapter.capture_automatic=unsupported
        result=archive_discovered(self.adapter,self.root,self.report)
        self.assertEqual(result['unsupported_episode_ids'],['82','81'])
        self.assertEqual(self.adapter.downloads,[])
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual([r[0] for r in inventory.db.execute('SELECT error_code FROM episodes ORDER BY id')],
                             ['novel','content_unsupported'])
        self.assertNotIn('PRIVATE',(self.root/'.archive-state/last-run.json').read_text())
        # The log says each one by number and code, and where the reader gave up on it.
        printed='\n'.join(' '.join(map(str,call.args)) for call in output.call_args_list)
        self.assertRegex(printed,r'Episode 81 of series 42: not saved, novel \(UnsupportedContent at test_jobs\.py:[0-9]+')
        self.assertIn('Episode 82 of series 42: not saved, content_unsupported (',printed)
        self.assertNotIn('PRIVATE',printed)

    @patch('builtins.print')
    def test_slow_account_list_retains_discovery_and_leaves_time_to_archive(self, output):
        clock = [0.0]
        class SlowList(AccountAdapter):
            supports_library_checkpoint = True
            def inspect_library(self, category, on_page=None):
                clock[0] = 61.0
                on_page({'authenticated':True,'membership_verified':True,'scope':category,
                         'series':[{'source_series_id':'99','title':'Discovered'}]})
                raise AssertionError('The checkpoint should end the metadata window')
            def capture_automatic(self, url):
                self_deadline = self.deadline
                if self_deadline != 120.0:
                    raise AssertionError('The archive must regain the overall deadline')
                return super().capture_automatic(url)
        adapter = SlowList()
        with patch('comic_archive.jobs.time.monotonic', side_effect=lambda: clock[0]):
            result = sync(adapter, self.root, self.report, max_seconds=120, free_only=True)
        self.assertEqual(result['archived_episode_ids'], ['81'])
        self.assertEqual(result['refresh']['state'], 'limited')
        self.assertEqual(result['refresh']['remaining_series_count'], 2)
        self.assertEqual(adapter.downloads, [1, 2])
        self.assertEqual(verify(self.root), [])
        with Inventory(self.root, read_only=True) as inventory:
            self.assertIn('99', [s['id'] for s in inventory.watched_series()])
            self.assertIsNone(inventory.status()['last_completed_scan'])

    @patch('builtins.print')
    def test_series_scan_window_preserves_completed_checkpoint_and_archives(self, output):
        clock = [0.0]
        with Inventory(self.root) as inventory:
            inventory.ingest_report(self.report)
            inventory.observe('43', 'Next', [], 'recent')
        inspect = self.adapter.inspect_series
        def slow(key, strict_order=False):
            value = inspect(key, strict_order)
            clock[0] = 61.0
            return value
        self.adapter.inspect_series = slow
        with patch('comic_archive.jobs.time.monotonic', side_effect=lambda: clock[0]):
            result = sync(self.adapter, self.root, max_seconds=120, limit=1)
        self.assertEqual(result['archived_episode_ids'], ['82'])
        self.assertEqual(result['refresh']['state'], 'limited')
        self.assertEqual(result['refresh']['remaining_series_count'], 1)
        self.assertEqual(result['refresh']['series_check_target_count'],2)
        self.assertEqual(result['refresh']['series_checks_completed'],1)
        self.assertEqual(result['refresh']['successful_series_checks'],1)
        self.assertEqual(result['refresh']['held_series_checks'],0)
        self.assertNotIn(('series', '43'), self.adapter.calls)
        with Inventory(self.root) as inventory:
            self.assertEqual([s['id'] for s in inventory.scan_candidates()], ['43'])

    @patch('builtins.print')
    def test_session_failure_at_metadata_window_end_stops_before_reader(self, output):
        clock = [0.0]
        def expired(category):
            clock[0] = 61.0
            raise AuthenticationError('Login required')
        self.adapter.inspect_library = expired
        with patch('comic_archive.jobs.time.monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(AuthenticationError):
                sync(self.adapter, self.root, self.report, max_seconds=120)
        self.assertEqual(self.adapter.downloads, [])
        self.assertNotIn(('capture', '81'), self.adapter.calls)

    @patch('builtins.print')
    def test_full_scan_resumes_across_time_windows_and_repeated_archives_use_cache(self, output):
        clock = [0.0]
        with Inventory(self.root) as inventory:
            inventory.ingest_report(self.report)
            inventory.observe('43', 'Another', [], 'recent')
        inspect = self.adapter.inspect_series
        def slow(key, strict_order=False):
            self.adapter.calls.append(('slow_series', key))
            clock[0] += 61.0
            if key == '42':
                return inspect(key, strict_order)
            return {'authenticated':True,'complete':True,'source_series_id':key,'title':'Another','episodes':[]}
        self.adapter.inspect_series = slow
        with patch('comic_archive.jobs.time.monotonic', side_effect=lambda: clock[0]):
            first = sync(self.adapter, self.root, max_seconds=120, free_only=True)
        self.assertIsNone(first['inventory']['last_completed_scan'])
        self.assertEqual(first['archived_episode_ids'], ['81'])
        self.adapter.calls.clear()
        clock[0] = 0.0
        downloads = len(self.adapter.downloads)
        with patch('comic_archive.jobs.time.monotonic', side_effect=lambda: clock[0]):
            second = sync(self.adapter, self.root, max_seconds=120, free_only=True)
        self.assertIn(('slow_series','43'), self.adapter.calls)
        self.assertNotIn(('slow_series','42'), self.adapter.calls)
        self.assertIsNotNone(second['inventory']['last_completed_scan'])
        self.assertEqual(second['refresh']['remaining_series_count'], 0)
        self.assertEqual(len(self.adapter.downloads), downloads)
        self.assertEqual(second['archived_episode_ids'], [])
        self.assertEqual(verify(self.root), [])

    @patch('builtins.print')
    def test_library_pages_checkpoint_series_before_a_scan_deadline(self,output):
        class CheckpointAdapter(AccountAdapter):
            supports_library_checkpoint=True
            def inspect_library(self,category,on_page=None):
                on_page({'authenticated':True,'membership_verified':True,'scope':category,
                         'series':[{'source_series_id':'99','title':'Discovered'}]})
                raise RunLimit('metadata deadline')
        result=sync(CheckpointAdapter(),self.root,max_seconds=120,free_only=True)
        self.assertEqual(result['status'],'limited');self.assertEqual(result['downloaded_pages'],0)
        with Inventory(self.root,read_only=True) as inventory:
            self.assertIn('99',[s['id'] for s in inventory.watched_series()])
            self.assertIsNone(inventory.status()['last_completed_scan'])

    def test_scheduled_writer_waits_for_an_existing_process_without_overlap(self):
        # The other process keeps the library until this test closes its input, however slowly either runs.
        code = "import sys; from comic_archive.locking import LibraryLock; from pathlib import Path;\nwith LibraryLock(Path(sys.argv[1])):\n print('locked',flush=True);sys.stdin.read()"
        process = subprocess.Popen([sys.executable,'-c',code,str(self.root)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
        release = threading.Timer(.25,process.stdin.close)
        try:
            self.assertEqual(process.stdout.readline().strip(),'locked')
            self.assertIsNone(process.poll())
            release.start()
            with wait_for_library(self.root,10):
                self.assertEqual(process.wait(timeout=2),0)
        finally:
            release.cancel()
            if release.is_alive():release.join()
            process.stdin.close()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
            process.stdout.close()
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name) / "Library"
        self.root.mkdir()
        self.adapter = AccountAdapter()
        self.report = self.root / "discovery.json"
        self.report.write_text(json.dumps({"schema_version": 1, "source": "tapas",
            "document_type": "comic_access_discovery", "access_snapshot_only": True,
            "series": [{"source_series_id": "42", "title": "S", "checked_at": "2026-10-02T00:00:00Z",
                "accessible_episodes": [{"id": "81", "title": "E81", "order": 1, "access_state": "tapas_free"},
                                        {"id": "82", "title": "E82", "order": 2, "access_state": "tapas_unlocked"}]}]}))

    @patch('builtins.print')
    def test_a_time_limit_that_ends_the_refresh_itself_still_reports_the_scan_count(self,output):
        clock=[0.0];identity=self.adapter.account_identity
        def slow_sign_in():
            clock[0]=11.0  # Signing in outlasted this short last batch.
            return identity()
        self.adapter.account_identity=slow_sign_in
        with Inventory(self.root) as inventory:inventory.observe('42','S',[],'fixture')
        with patch('comic_archive.jobs.time.monotonic',side_effect=lambda:clock[0]):
            result=sync(self.adapter,self.root,refresh_lists=False,max_seconds=10)
        self.assertEqual(result['status'],'limited')
        self.assertEqual(result['refresh'],{'state':'limited','remaining_series_count':1})
        self.assertEqual(self.adapter.calls,['identity'])

    @patch('builtins.print')
    def test_an_episode_that_keeps_failing_is_tried_after_the_others_and_then_held(self,output):
        # A failure nothing expected, not one of the episode's own data: it stops the step each time.
        capture=self.adapter.capture_automatic
        def broken(url):
            if url.endswith('/82'):raise RuntimeError('The reader page is broken.')
            return capture(url)
        self.adapter.capture_automatic=broken
        with self.assertRaises(RuntimeError):archive_discovered(self.adapter,self.root,self.report,limit=1)
        # The log says which episode, and where it failed, never the words of the failure.
        printed='\n'.join(' '.join(map(str,call.args)) for call in output.call_args_list)
        self.assertIn('Episode 82 of series 42: job_failed.',printed)
        self.assertRegex(printed,r'This step stopped: RuntimeError at test_jobs\.py:[0-9]+')
        self.assertNotIn('broken',printed)
        # The next run goes past it instead of failing on it again first.
        self.assertEqual(archive_discovered(self.adapter,self.root,self.report,limit=1)['archived_episode_ids'],['81'])
        for _ in range(2):
            with self.assertRaises(RuntimeError):archive_discovered(self.adapter,self.root,self.report)
        self.adapter.calls.clear()
        held=archive_discovered(self.adapter,self.root,self.report)
        self.assertEqual((held['status'],held['pending_episode_count']),('finished',0))
        self.assertNotIn(('capture','82'),self.adapter.calls)
        with Inventory(self.root,read_only=True) as inventory:
            row=inventory.db.execute("SELECT status,error_code,attempts FROM episodes WHERE id='82'").fetchone()
            self.assertEqual(tuple(row),('failed','job_failed',3))
            self.assertEqual(inventory.status()['episodes_by_status'],{'archived':1,'failed':1})

    @patch('builtins.print')
    def test_a_stop_while_extras_are_saved_leaves_the_saved_episode_saved(self, output):
        # Extras are saved after the episode itself. A Pause or limit then stops the job, but the episode is kept
        # as saved instead of going back in the queue to be downloaded again.
        from comic_archive.cancellation import RunCancelled
        stops = [(RunCancelled('stopped'), 'cancelled'), (RunLimit('limit'), 'limited')]
        stopped = []

        def extras(output, db, budget, series, episode):
            stopped.append(episode.id)
            raise stops[len(stopped) - 1][0]
        with patch('comic_archive.extras.save_episode', side_effect=extras):
            for _, status in stops:
                with self.subTest(status=status):
                    result = archive_discovered(self.adapter, self.root, self.report)
                    self.assertEqual(result['status'], status)
                    self.assertEqual(result['archived_episode_ids'], stopped[-1:])
                    with Inventory(self.root, read_only=True) as inventory:
                        self.assertEqual(inventory.db.execute("SELECT status FROM episodes WHERE id=?",
                                                              (stopped[-1],)).fetchone()[0], 'archived')
        self.assertEqual(sorted(stopped), ['81', '82'])
        self.assertEqual(self.adapter.downloads, [1, 2, 1, 2])

    @patch('builtins.print')
    def test_starts_cut_short_do_not_count_towards_setting_an_episode_aside(self,output):
        from comic_archive.cancellation import RunCancelled
        from comic_archive.errors import NetworkUnavailable
        capture=self.adapter.capture_automatic
        ends=[RunCancelled('stopped'),RunLimit('limit'),NetworkUnavailable('offline'),RunCancelled('stopped')]
        def cut_short(url):
            if url.endswith('/82') and ends:raise ends.pop(0)
            return capture(url)
        def row():
            with Inventory(self.root,read_only=True) as inventory:
                return tuple(inventory.db.execute("SELECT status,error_code,attempts FROM episodes WHERE id='82'").fetchone())
        self.adapter.capture_automatic=cut_short
        for code in ('cancelled','run_limit','network_unavailable','cancelled'):
            archive_discovered(self.adapter,self.root,self.report)
            self.assertEqual(row(),('queued',code,0))
        # Its first real failure is its first: it is tried again, not set aside.
        def broken(url):
            if url.endswith('/82'):raise MetadataError('The reader page is broken.')
            return capture(url)
        self.adapter.capture_automatic=broken
        archive_discovered(self.adapter,self.root,self.report)
        self.assertEqual(row(),('failed','job_failed',1))
        with Inventory(self.root,read_only=True) as inventory:
            self.assertIn('82',[item['id'] for item in inventory.pending()])
        self.adapter.capture_automatic=capture
        self.assertIn('82',archive_discovered(self.adapter,self.root,self.report)['archived_episode_ids'])

    def moving_clock(self):
        """The library's clock, moved by hand, so that a wait passes without any sleeping: [the time now]."""
        from datetime import datetime, timezone
        now = [datetime(2026, 11, 2, tzinfo=timezone.utc)]
        clock = patch('comic_archive.inventory.timestamp', side_effect=lambda: now[0].isoformat())
        clock.start()
        self.addCleanup(clock.stop)
        return now

    def observed(self, key):
        with Inventory(self.root) as inventory:
            inventory.observe('42', 'S', [{'id': key, 'title': 'E' + key, 'order': int(key) - 80,
                                           'access_state': self.adapter.access[key]}], 'fixture')

    def episode_row(self, key):
        with Inventory(self.root, read_only=True) as inventory:
            return tuple(inventory.db.execute('SELECT status,error_code,attempts FROM episodes WHERE id=?', (key,)).fetchone())

    def several_series(self, episodes, unreadable=()):
        """Queue free episodes of several series, {series: episode keys}, and have the reader answer for each;
        an episode in unreadable, {key: words}, fails with those words as data the reader could not use."""
        owner = {key: series for series, keys in episodes.items() for key in keys}
        with Inventory(self.root) as inventory:
            for series, keys in episodes.items():
                inventory.observe(series, 'S' + series, [{'id': key, 'title': 'E' + key, 'order': order,
                                                          'access_state': 'tapas_free'}
                                                         for order, key in enumerate(keys, 1)], 'fixture')

        def capture(url):
            key = url.rsplit('/', 1)[1]
            self.adapter.calls.append(('capture', key))
            if key in unreadable:
                raise MetadataError(unreadable[key])
            series = Series('s' + owner[key], 'S' + owner[key], platform_id=owner[key])
            return Manifest(series, (Episode(key, series.id, 'E' + key, episodes[owner[key]].index(key) + 1,
                                             (Page(1, 'https://us-a.tapas.io/pc/1.jpg', False),), 'tapas_free', url),))
        self.adapter.capture_automatic = capture

    def captured(self):
        return [call[1] for call in self.adapter.calls if isinstance(call, tuple) and call[0] == 'capture']

    @patch('builtins.print')
    def test_a_series_whose_episodes_all_fail_is_passed_over_and_every_other_series_is_saved_in_the_same_step(self, output):
        from comic_archive.inventory import MAX_FAILED_ATTEMPTS
        broken = {key: 'The episode has no readable pages.' for key in ('81', '82', '83')}
        self.several_series({'42': ['81', '82', '83'], '43': ['91', '92'], '44': ['95']}, broken)
        first = archive_discovered(self.adapter, self.root)
        # One try shows the series is in trouble; its other episodes wait until every other series is saved.
        self.assertEqual(self.captured(), ['81', '91', '92', '95', '82', '83'])
        self.assertEqual((first['status'], first['archived_episode_ids'], first['set_aside_episode_ids']),
                         ('limited', ['91', '92', '95'], []))
        self.assertEqual(len(list(self.root.rglob('*.cbz'))), 3)
        for key in broken:
            self.assertEqual(self.episode_row(key), ('failed', 'job_failed', 1))
        # They are tried again without stopping anything, and after their last try they are held, not saved.
        again = archive_discovered(self.adapter, self.root)
        self.assertEqual((again['status'], again['set_aside_episode_ids']), ('limited', []))
        last = archive_discovered(self.adapter, self.root)
        self.assertEqual((last['status'], last['pending_episode_count'], last['set_aside_episode_ids']),
                         ('finished', 0, ['81', '82', '83']))
        for key in broken:
            self.assertEqual(self.episode_row(key), ('failed', 'job_failed', MAX_FAILED_ATTEMPTS))
        self.adapter.calls.clear()
        self.assertEqual(archive_discovered(self.adapter, self.root)['status'], 'finished')
        self.assertEqual(self.captured(), [])
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.status()['episodes_by_status'], {'archived': 3, 'failed': 3})

    @patch('builtins.print')
    def test_an_episode_whose_own_data_cannot_be_read_is_held_as_failed_while_the_step_goes_on(self, output):
        capture = self.adapter.capture_automatic
        def broken(url):
            if url.endswith('/82'):raise MetadataError('The reader page is broken.')
            return capture(url)
        self.adapter.capture_automatic = broken
        first = archive_discovered(self.adapter, self.root, self.report, limit=1)
        self.assertEqual((first['status'], first['archived_episode_ids'], first['set_aside_episode_ids']), ('limited', [], []))
        # The log says which episode, and where it failed, never the words of the failure; the step did not stop.
        printed = '\n'.join(' '.join(map(str, call.args)) for call in output.call_args_list)
        self.assertRegex(printed, r'Episode 82 of series 42: not saved, job_failed \(MetadataError at test_jobs\.py:[0-9]+( < [a-z_]+\.py:[0-9]+)*\)\.')
        self.assertNotIn('This step stopped', printed)
        self.assertNotIn('broken', printed)
        self.assertEqual(self.episode_row('82'), ('failed', 'job_failed', 1))
        self.assertEqual(archive_discovered(self.adapter, self.root, self.report, limit=1)['archived_episode_ids'], ['81'])
        # Its third try is its last: the step says it was set aside, and nothing waits any more.
        self.assertEqual(archive_discovered(self.adapter, self.root, self.report)['set_aside_episode_ids'], [])
        last = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual((last['status'], last['pending_episode_count'], last['set_aside_episode_ids']), ('finished', 0, ['82']))
        self.assertEqual(self.episode_row('82'), ('failed', 'job_failed', 3))
        # A later Go, after the check counted it missing, tries it again; repaired, it is saved.
        with Inventory(self.root) as inventory:
            self.assertEqual(inventory.prepare_completion_retry(), (0, 1))
        self.adapter.capture_automatic = capture
        self.assertEqual(archive_discovered(self.adapter, self.root, self.report)['archived_episode_ids'], ['82'])

    @patch('builtins.print')
    def test_a_step_told_to_leave_failed_episodes_for_later_saves_the_rest_and_does_not_try_them(self, output):
        capture = self.adapter.capture_automatic
        asked = []
        def broken(url):
            asked.append(url)
            if url.endswith('/82'):raise MetadataError('The reader page is broken.')
            return capture(url)
        self.adapter.capture_automatic = broken
        archive_discovered(self.adapter, self.root, self.report, limit=1)
        self.assertEqual(self.episode_row('82'), ('failed', 'job_failed', 1))
        self.assertTrue(asked[-1].endswith('/82'))
        asked.clear()
        # Lists or series are still to be read: the step saves what is left and leaves the failed episode alone.
        step = archive_discovered(self.adapter, self.root, self.report, failed_wait=True)
        self.assertEqual((step['status'], step['archived_episode_ids'], step['failed_episode_ids'],
                          step['pending_episode_count']), ('limited', ['81'], [], 1))
        self.assertFalse([url for url in asked if url.endswith('/82')])
        self.assertEqual(self.episode_row('82'), ('failed', 'job_failed', 1))
        # With nothing else left to do, a step without that word tries it again.
        self.assertEqual(archive_discovered(self.adapter, self.root, self.report)['failed_episode_ids'], ['82'])
        self.assertEqual(self.episode_row('82'), ('failed', 'job_failed', 2))

    @patch('builtins.print')
    def test_the_same_failure_in_three_series_in_a_row_stops_the_step_as_a_wider_fault(self, output):
        episodes = {'42': ['81', '82'], '43': ['91'], '44': ['95'], '45': ['97']}
        self.several_series(episodes, {key: 'The reader gave no pages.' for keys in episodes.values() for key in keys})
        with self.assertLogs('comic_archive.download', 'INFO') as logged, self.assertRaises(MetadataError):
            archive_discovered(self.adapter, self.root)
        # One episode of each of three series, and then no more: the fourth series is not even asked.
        self.assertEqual(self.captured(), ['81', '91', '95'])
        self.assertIn('reason=same_failure_in_a_row count=3', '\n'.join(logged.output))
        self.assertEqual([self.episode_row(key) for key in ('81', '91', '95')], [('failed', 'job_failed', 1)] * 3)
        self.assertEqual([self.episode_row(key) for key in ('82', '97')], [('queued', None, 0)] * 2)
        self.assertEqual(json.loads((self.root / '.archive-state/last-run.json').read_text())['status'], 'paused')
        printed = '\n'.join(' '.join(map(str, call.args)) for call in output.call_args_list)
        self.assertRegex(printed, r'This step stopped: MetadataError at test_jobs\.py:[0-9]+')

    @patch('builtins.print')
    def test_failures_with_a_saved_episode_between_them_never_add_up_to_a_wider_fault(self, output):
        words = 'The reader gave no pages.'
        self.several_series({'42': ['81'], '43': ['91'], '44': ['95'], '45': ['97'], '46': ['99']},
                            {'81': words, '91': words, '97': words, '99': words})
        result = archive_discovered(self.adapter, self.root)
        self.assertEqual((result['status'], result['archived_episode_ids']), ('limited', ['95']))
        self.assertEqual(self.captured(), ['81', '91', '95', '97', '99'])
        self.assertEqual([self.episode_row(key) for key in ('81', '91', '97', '99')], [('failed', 'job_failed', 1)] * 4)

    @patch('builtins.print')
    def test_failures_of_different_kinds_in_a_row_never_add_up_to_a_wider_fault(self, output):
        one, other = 'The reader gave no pages.', 'The episode belongs to another series.'
        self.several_series({'42': ['81'], '43': ['91'], '44': ['95'], '45': ['97'], '46': ['99']},
                            {'81': one, '91': one, '95': other, '97': one, '99': one})
        result = archive_discovered(self.adapter, self.root)
        self.assertEqual((result['status'], result['archived_episode_ids']), ('limited', []))
        self.assertEqual(self.captured(), ['81', '91', '95', '97', '99'])

    @patch('builtins.print')
    def test_the_one_episode_of_a_reader_check_that_fails_still_stops_its_step(self, output):
        capture = self.adapter.capture_automatic
        def broken(url):
            if url.endswith('/82'):raise MetadataError('The reader page is broken.')
            return capture(url)
        self.adapter.capture_automatic = broken
        with self.assertRaises(MetadataError):
            archive_discovered(self.adapter, self.root, self.report, limit=1, retry_episode_id='82')
        self.assertEqual(self.episode_row('82'), ('failed', 'job_failed', 1))
        saved = json.loads((self.root / '.archive-state/last-run.json').read_text())
        self.assertEqual((saved['status'], saved['reader_probe_succeeded']), ('paused', False))

    @patch('builtins.print')
    def test_an_episode_failure_that_is_the_site_refusing_or_failing_still_stops_the_step(self, output):
        from comic_archive.jobs import stops_the_step
        def answered(status):
            error = ArchiveError('The site answered.')
            error.source_http_status = status
            return error
        self.assertEqual([status for status in (400, 401, 403, 404, 407, 408, 410, 429, 500, 503)
                          if stops_the_step(answered(status))], [401, 403, 407, 408, 429, 500, 503])
        capture = self.adapter.capture_automatic
        def failing(url):
            if url.endswith('/82'):raise answered(500)
            return capture(url)
        self.adapter.capture_automatic = failing
        with self.assertRaises(ArchiveError):
            archive_discovered(self.adapter, self.root, self.report)
        # Nothing after it was asked for: the next episode would only meet the same site.
        self.assertNotIn(('capture', '81'), self.adapter.calls)
        self.assertEqual(json.loads((self.root / '.archive-state/last-run.json').read_text())['status'], 'paused')

    def reader_with_lookahead(self, unreadable):
        """The account's reader as the one-episode lookahead owns it, whose episode 81 fails with the error given
        while it is prepared: (the reader, the lookahead to enter)."""
        from types import SimpleNamespace
        from comic_archive.pipeline import MetadataPipeline

        class Reader(AccountAdapter):
            def __enter__(self):
                return self

            def __exit__(self, *arguments):
                pass

            def image(self, location, max_bytes=None):
                return self.retrieve(Page(int(location.rsplit('/', 1)[1].split('.')[0]), location, False), max_bytes)

        reader = Reader()
        reader.transport = SimpleNamespace(assets=SimpleNamespace(get=reader.image))
        capture = reader.capture_automatic

        def captured(url):
            if url.endswith('/81') and unreadable:
                raise unreadable[0]
            return capture(url)
        reader.capture_automatic = captured
        pipeline = MetadataPipeline(lambda: reader, None)
        pipeline.supports_novels = pipeline.supports_series_metadata = False
        prefetch = pipeline.prefetch_episode

        def prepared(url):
            prefetch(url)
            pipeline.account_identity()  # The one reader thread works in order: the prepared episode has answered.
        pipeline.prefetch_episode = prepared
        return reader, pipeline

    @patch('builtins.print')
    def test_with_the_lookahead_a_broken_next_episode_is_held_as_failed_itself_and_the_episode_being_saved_is_saved(self, output):
        # Episode 82, bought, is saved first; 81 is prepared meanwhile and its data cannot be used.
        reader, lookahead = self.reader_with_lookahead([MetadataError('The reader page is broken.')])
        with lookahead as pipeline:
            result = archive_discovered(pipeline, self.root, self.report, _pipeline=True)
        self.assertEqual((result['status'], result['archived_episode_ids']), ('limited', ['82']))
        self.assertEqual(self.episode_row('82')[0], 'archived')
        self.assertEqual(self.episode_row('81'), ('failed', 'job_failed', 1))
        self.assertEqual(reader.downloads, [1, 2])
        self.assertEqual(verify(self.root), [])

    @patch('builtins.print')
    def test_with_the_lookahead_a_next_episode_that_breaks_the_reader_stops_the_step_without_blaming_the_episode_being_saved(self, output):
        unreadable = [RuntimeError('The reader stopped answering.')]
        reader, lookahead = self.reader_with_lookahead(unreadable)
        with lookahead as pipeline, self.assertRaises(RuntimeError):
            archive_discovered(pipeline, self.root, self.report, _pipeline=True)
        # The episode being saved meanwhile only waits: it is not counted as failed, and neither is the next.
        self.assertEqual(self.episode_row('82'), ('queued', 'interrupted', 0))
        self.assertEqual(self.episode_row('81'), ('queued', None, 0))
        unreadable.clear()
        self.assertEqual(sorted(archive_discovered(reader, self.root, self.report)['archived_episode_ids']), ['81', '82'])

    @patch('builtins.print')
    def test_an_image_that_never_arrives_is_tried_five_times_then_its_episode_is_held_as_failed_and_the_rest_saved(self, output):
        from datetime import timedelta
        from comic_archive.errors import AssetReadUnavailable
        from comic_archive.inventory import MAX_ASSET_READ_TRIES, MAX_FAILED_ATTEMPTS
        now = self.moving_clock()
        capture, retrieve, reading, tries = self.adapter.capture_automatic, self.adapter.retrieve, [], []

        def captured(url):
            reading.append(url.rsplit('/', 1)[1])
            return capture(url)

        def unread(page, max_bytes=None):
            if reading[-1] == '82' and page.order == 2:
                tries.append(page.order)
                error = AssetReadUnavailable('The image was not read.')
                error.network_failure_code = 'read_timeout'
                raise error
            return retrieve(page, max_bytes)
        self.adapter.capture_automatic, self.adapter.retrieve = captured, unread
        self.observed('82')
        waits = []
        for _ in range(MAX_ASSET_READ_TRIES - 1):
            result = archive_discovered(self.adapter, self.root)  # Each try is a step of its own: the count is kept.
            self.assertEqual((result['status'], result['deferred_asset_episode_ids'], result['set_aside_episode_ids']),
                             ('limited', ['82'], []))
            waits.append(result['asset_retry_after_seconds'])
            now[0] += timedelta(seconds=waits[-1])
        self.assertEqual(waits, [30, 120, 300, 300])
        self.observed('81')
        last = archive_discovered(self.adapter, self.root)
        self.assertEqual(len(tries), MAX_ASSET_READ_TRIES)
        # The episode is held as one a job failed on, the other is saved in the same step, and nothing waits.
        self.assertEqual((last['status'], last['pending_episode_count']), ('finished', 0))
        self.assertEqual((last['set_aside_episode_ids'], last['archived_episode_ids']), (['82'], ['81']))
        self.assertNotIn('asset_retry_after_seconds', last)
        self.assertEqual(self.episode_row('82'), ('failed', 'job_failed', MAX_FAILED_ATTEMPTS))
        printed = '\n'.join(' '.join(map(str, call.args)) for call in output.call_args_list)
        self.assertIn('Episode 82 of series 42: job_failed.', printed)
        self.adapter.calls.clear()
        again = archive_discovered(self.adapter, self.root)
        self.assertEqual((again['status'], again['pending_episode_count']), ('finished', 0))
        self.assertNotIn(('capture', '82'), self.adapter.calls)
        # A later Go, after the check counted it missing, tries it again, and its tries start from none.
        with Inventory(self.root) as inventory:
            self.assertEqual(inventory.prepare_completion_retry(), (0, 1))
        fresh = archive_discovered(self.adapter, self.root)
        self.assertEqual((fresh['deferred_asset_episode_ids'], fresh['set_aside_episode_ids'],
                          fresh['asset_retry_after_seconds']), (['82'], [], 30))
        self.adapter.retrieve = retrieve
        now[0] += timedelta(seconds=30)
        self.assertEqual(archive_discovered(self.adapter, self.root)['archived_episode_ids'], ['82'])

    @patch('comic_archive.transport.time.sleep')
    @patch('builtins.print')
    def test_a_server_error_or_a_failed_request_on_the_one_try_of_a_held_back_image_waits_again_and_an_outage_still_pauses(self, output, sleep):
        import httpx
        from datetime import timedelta
        from comic_archive.errors import AssetReadUnavailable
        from comic_archive.transport import Transport
        from test_transport_session import Client, Response
        now = self.moving_clock()
        retrieve = self.adapter.retrieve

        def unread():
            error = AssetReadUnavailable('The image was not read.')
            error.network_failure_code = 'read_timeout'
            raise error

        def refused(*args, **kwargs):
            raise httpx.ConnectError('Synthetic connection failure')
        offline = Client([])
        offline.stream = refused

        def asked(client):
            # The image server's own answer, through the real transport, under whatever the job set for this page.
            return lambda: Transport(client=client).get('https://cdn.tapas.io/pc/2.jpg')
        answers = [unread, asked(Client([Response(500)])), asked(offline), asked(Client([Response(503)]))]

        def served(page, max_bytes=None):
            return answers.pop(0)() if page.order == 2 and answers else retrieve(page, max_bytes)
        self.adapter.retrieve = served
        self.observed('82')
        for wait, reason, status in ((30, 'read_timeout', None), (120, 'http_error', 500), (300, 'connect_error', None)):
            with self.subTest(reason=reason):
                result = archive_discovered(self.adapter, self.root)  # It returns: the step did not fail.
                self.assertEqual((result['status'], result['deferred_asset_episode_ids'], result.get('pause_reason'),
                                  result['asset_retry_after_seconds']), ('limited', ['82'], None, wait))
                failure = result['deferred_asset_failures'][0]
                self.assertEqual((failure['page'], failure['reason']), (2, reason))
                if reason != 'read_timeout':
                    self.assertEqual([(a['failure'], a['http_status']) for a in failure['attempts']], [(reason, status)])
                self.assertEqual(self.episode_row('82'), ('queued', 'asset_read_unavailable', 0))
                now[0] += timedelta(seconds=wait)
        # The server saying it is down is not that image's: the step pauses as before, and uses up none of its tries.
        outage = archive_discovered(self.adapter, self.root)
        self.assertEqual((outage['status'], outage['pause_reason'], outage['source_http_status'],
                          outage['deferred_asset_episode_ids']), ('paused', 'network_unavailable', 503, []))
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.db.execute("SELECT failures FROM asset_deferrals WHERE episode_id='82'").fetchone()[0], 3)
        saved = archive_discovered(self.adapter, self.root)
        self.assertEqual((saved['archived_episode_ids'], saved['downloaded_pages']), (['82'], 1))

    @patch('builtins.print')
    def test_only_an_episode_with_a_page_to_try_on_its_own_is_saved_one_image_at_a_time_and_the_summary_says_so(self, output):
        from datetime import timedelta
        from comic_archive.errors import AssetReadUnavailable
        now = self.moving_clock()
        self.observed('82')
        with Inventory(self.root) as inventory:
            inventory.mark('82', 'queued', 'asset_read_unavailable')  # As a wait kept from an earlier version: no page.
        now[0] += timedelta(seconds=30)
        whole = archive_discovered(self.adapter, self.root, download_workers=2)
        self.assertEqual((whole['archived_episode_ids'], whole['download_workers']), (['82'], 2))
        failure = AssetReadUnavailable('The image was not read.')
        failure.page_order = 2
        self.observed('81')
        with Inventory(self.root) as inventory:
            inventory.mark('81', 'queued', 'asset_read_unavailable', asset_failure=failure)
        now[0] += timedelta(seconds=30)
        alone = archive_discovered(self.adapter, self.root, download_workers=2)
        self.assertEqual((alone['archived_episode_ids'], alone['download_workers']), (['81'], 1))

    @patch('builtins.print')
    def test_a_job_waits_for_a_short_library_writer_instead_of_failing_before_its_run(self,output):
        held=threading.Event();release=threading.Event()
        def writer():
            with LibraryLock(self.root):
                held.set();release.wait(5)
        thread=threading.Thread(target=writer);thread.start()
        self.addCleanup(thread.join,5);self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        timer=threading.Timer(.2,release.set);timer.start();self.addCleanup(timer.cancel)
        result=archive_discovered(self.adapter,self.root,self.report,limit=1)
        self.assertEqual((result['status'],result['archived_episode_ids']),('limited',['82']))

    @patch("builtins.print")
    def test_durable_queue_resumes_after_page_limit_and_skips_verified_archives(self, output):
        first = archive_discovered(self.adapter, self.root, self.report, max_pages=1)
        self.assertEqual(first["status"], "limited")
        self.assertEqual(self.adapter.downloads, [1])
        self.assertEqual(list(self.root.rglob("*.cbz")), [])
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.status()["episodes_by_status"], {"queued": 2})
        second = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual(second["archived_episode_ids"], ["82", "81"])
        self.assertEqual(self.adapter.downloads, [1, 2, 1, 2])
        self.assertEqual(verify(self.root), [])
        self.adapter.calls.clear()
        third = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual(third["downloaded_pages"], 0)
        self.assertEqual(self.adapter.calls, ["identity"])
        self.assertEqual(third["inventory"]["episodes_by_status"], {"archived": 2})

    @patch("builtins.print")
    def test_fresh_access_denial_skips_reader_assets_and_continues(self, output):
        self.adapter.denied.add("81")
        result = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual(result["unavailable_episode_ids"], ["81"])
        self.assertEqual(result["archived_episode_ids"], ["82"])
        self.assertEqual(self.adapter.downloads, [1, 2])

    @patch("builtins.print")
    def test_account_binding_blocks_another_account_before_capture(self, output):
        archive_discovered(self.adapter, self.root, self.report, max_pages=1)
        self.adapter.identity = "12"
        self.adapter.calls.clear()
        with self.assertRaises(AuthenticationError):
            archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual(self.adapter.calls, ["identity"])
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.status()["last_run"]["status"], "login_required")
        self.assertNotIn('"12"', (self.root / ".archive-state/last-run.json").read_text())

    @patch("builtins.print")
    def test_sync_checks_retained_series_and_preserves_archives_when_access_ends(self, output):
        archive_discovered(self.adapter, self.root, self.report)
        self.adapter.visible = []
        self.adapter.access["81"] = "unavailable_or_unverified"
        self.adapter.access["83"] = "tapas_free"
        self.adapter.calls.clear()
        result = sync(self.adapter, self.root)
        self.assertIn(("series", "42"), self.adapter.calls)
        self.assertEqual(result["archived_episode_ids"], ["83"])
        self.assertEqual(len(list(self.root.rglob("*.cbz"))), 3)
        self.assertEqual(verify(self.root), [])

    @patch("builtins.print")
    def test_an_episode_refused_by_an_earlier_version_is_saved_once_a_sync_sees_it_readable(self, output):
        # 0.2.3 recorded bought paid-only Tapas episodes as access_denied and skipped them
        # quietly; after updating, the next sync must save them, not keep the old refusal.
        self.adapter.reasons["83"] = "access_denied"
        first = sync(self.adapter, self.root)
        self.assertNotIn("83", first["archived_episode_ids"])
        with Inventory(self.root, read_only=True) as inventory:
            row = inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='83'").fetchone()
            self.assertEqual(tuple(row), ("unavailable", "access_denied"))
        self.adapter.access["83"] = "tapas_unlocked"
        del self.adapter.reasons["83"]
        second = sync(self.adapter, self.root)
        self.assertEqual(second["archived_episode_ids"], ["83"])
        self.assertEqual(second["inventory"]["episodes_by_status"], {"archived": 3})
        self.assertEqual(verify(self.root), [])

    @patch('builtins.print')
    def test_history_links_add_watched_series_but_do_not_grant_episode_access(self, output):
        self.adapter.inspect_transaction_history=lambda max_pages,on_page=None: {'authenticated':True,'complete':False,
            'content_links':['https://tapas.io/series/older-owned-title']}
        self.adapter.series_identity=lambda key: {'source_series_id':'43','title':'Older title'}
        inspect=self.adapter.inspect_series
        def inspected(key,strict_order=False):
            if key=='43':
                return {'authenticated':True,'complete':True,'source_series_id':'43','title':'Older title',
                        'episodes':[{'id':'84','title':'Locked','order':1,'access_state':'unavailable_or_unverified'}]}
            return inspect(key,strict_order)
        self.adapter.inspect_series=inspected
        result=sync(self.adapter,self.root,self.report,include_history=True)
        with Inventory(self.root,read_only=True) as inventory:
            row=inventory.db.execute("SELECT * FROM episodes WHERE id='84'").fetchone()
            self.assertEqual(row['status'],'unavailable')
            series=inventory.db.execute("SELECT * FROM series WHERE id='43'").fetchone()
            self.assertIn('transaction_history',series['provenance'])
            self.assertIsNotNone(inventory.status()['last_completed_scan'])
        self.assertNotIn(('capture','84'),self.adapter.calls)
        self.assertFalse(result['inventory_complete'])
        self.adapter.series_identity=lambda key: self.fail('Known source IDs must not be resolved again')
        sync(self.adapter,self.root,self.report,include_history=True)

    @patch('builtins.print')
    def test_durable_history_discovers_an_old_series_without_granting_access_or_replaying_the_page(self, output):
        sync(self.adapter, self.root, self.report)
        self.adapter.purchase_history_page = Mock(return_value={
            'authenticated': True, 'scope_verified': True, 'record_ids': ['synthetic-record'], 'page_identity': 'index:0',
            'links': ['https://tapas.io/series/older-owned-title'], 'next_cursor': None, 'boundary_verified': True})
        self.adapter.purchase_series_identity = Mock(return_value={'source_series_id': '43', 'title': 'Older title'})
        original = self.adapter.inspect_series

        def inspected(key, strict_order=False):
            if key == '43':
                return {'authenticated': True, 'complete': True, 'source_series_id': '43', 'title': 'Older title',
                        'episodes': [{'id': '84', 'title': 'Locked', 'order': 1, 'access_state': 'unavailable_or_unverified'}]}
            return original(key, strict_order)

        self.adapter.inspect_series = inspected
        result = sync(self.adapter, self.root, self.report, history_round='synthetic-round')
        self.assertEqual(result['refresh']['purchase_history']['status'], 'checked')
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.db.execute("SELECT status FROM episodes WHERE id='84'").fetchone()[0], 'unavailable')
        self.assertNotIn(('capture', '84'), self.adapter.calls)
        sync(self.adapter, self.root, self.report, history_round='synthetic-round')
        self.adapter.purchase_history_page.assert_called_once()

    @patch('builtins.print')
    def test_a_step_writes_down_which_site_the_record_belongs_to(self, output):
        from comic_archive import series_scope, sites
        sync(self.adapter, self.root, self.report)
        for name in ('tapas',):
            self.adapter.site = sites.named(name)
            sync(self.adapter, self.root, self.report, scan_only=True, refresh_lists=False)
            with Inventory(self.root, read_only=True) as inventory:
                self.assertEqual(series_scope._site(inventory.db, None), sites.named(name))

    @patch('builtins.print')
    def test_bounded_discovery_keeps_history_together_before_series(self, output):
        def page(cursor):
            index = cursor['index'] if cursor else 0
            return dict(authenticated=True, scope_verified=True, links=[], record_ids=[str(index)],
                        page_identity=f'index:{index}', boundary_verified=index == 12,
                        next_cursor=None if index == 12 else dict(contract='tapas-transactions-index-v1', index=index+1))

        self.adapter.purchase_history_page = Mock(side_effect=page)
        self.adapter.inspect_series = Mock(wraps=self.adapter.inspect_series)
        options = dict(history_round='mixed', scan_only=True, scan_limit=10, all_series=True)
        sync(self.adapter, self.root, categories=['subscribed'], **options)
        self.adapter.inspect_series.assert_not_called()
        first = sync(self.adapter, self.root, refresh_lists=False, **options)['refresh']
        self.assertEqual(first['purchase_history']['pages_read'], 10)
        self.adapter.inspect_series.assert_not_called()
        last = sync(self.adapter, self.root, refresh_lists=False, **options)['refresh']
        self.assertEqual(last['purchase_history']['status'], 'checked')
        self.assertEqual(last['series_checks_completed'], 1)
        self.assertEqual(self.adapter.purchase_history_page.call_count, 13)

    @patch('builtins.print')
    def test_with_only_paid_chosen_a_step_reads_the_purchase_history_several_pages_at_a_time(self, output):
        from comic_archive import download_selection
        sync(self.adapter, self.root, self.report)

        def page(cursor):
            index = 0 if cursor is None else cursor['index']
            return {'authenticated': True, 'scope_verified': True, 'record_ids': [f'record-{index}'],
                    'page_identity': f'index:{index}', 'links': [], 'boundary_verified': index == 11,
                    'next_cursor': None if index == 11 else {'contract': 'tapas-transactions-index-v1', 'index': index + 1}}

        self.adapter.purchase_history_page = Mock(side_effect=page)
        # Every type chosen: a page a step, as the lists are read beside it.
        first = sync(self.adapter, self.root, self.report, history_round='synthetic-round', scan_only=True, refresh_lists=False)
        self.assertEqual(first['refresh']['purchase_history']['pages'], 1)
        with Inventory(self.root) as inventory:
            download_selection.save(inventory.db, dict.fromkeys(download_selection.TYPES, False) | {'bought': True, 'thorough_ownership': False})
        second = sync(self.adapter, self.root, self.report, history_round='synthetic-round', scan_only=True, refresh_lists=False)
        self.assertEqual((second['refresh']['purchase_history']['pages'], second['refresh']['purchase_history']['status']),
                         (11, 'pending'))
        last = sync(self.adapter, self.root, self.report, history_round='synthetic-round', scan_only=True, refresh_lists=False)
        self.assertEqual((last['refresh']['purchase_history']['pages'], last['refresh']['purchase_history']['status']),
                         (12, 'checked'))

    @patch('builtins.print')
    def test_dedicated_history_retry_resumes_a_large_checkpoint_and_batches_pages(self, output):
        from comic_archive.purchase_history import save
        sync(self.adapter, self.root, self.report)
        round_id = 'large-history'
        cursor = {'contract': 'tapas-transactions-index-v1', 'index': 155}
        with Inventory(self.root) as inventory:
            binding = inventory.db.execute("SELECT value FROM settings WHERE key='account_binding'").fetchone()[0]
            save(inventory, {'version': 1, 'binding': binding, 'round': round_id, 'status': 'partial',
                             'code': 'history_rows_unverified', 'pages': 155, 'discovered': 348,
                             'unresolved': 0, 'cursor': cursor})

        def page(position):
            index = position['index']
            return {'authenticated': True, 'scope_verified': True, 'record_ids': [f'record-{index}'],
                    'page_identity': f'index:{index}', 'links': [], 'boundary_verified': index == 167,
                    'next_cursor': None if index == 167 else cursor | {'index': index + 1}}

        self.adapter.purchase_history_page = Mock(side_effect=page)
        options = {'history_round': round_id, 'history_retry': 'a' * 24, 'scan_only': True,
                   'refresh_lists': False, 'all_series': True}
        first = sync(self.adapter, self.root, **options)['refresh']['purchase_history']
        self.assertEqual((first['status'], first['pages'], first['pages_read']), ('pending', 165, 10))
        second = sync(self.adapter, self.root, **options)['refresh']['purchase_history']
        self.assertEqual((second['status'], second['pages'], second['pages_read']), ('checked', 168, 3))
        asked = [call.args[0]['index'] for call in self.adapter.purchase_history_page.call_args_list]
        self.assertEqual(asked, list(range(155, 168)))

    @patch('builtins.print')
    def test_a_history_page_answered_with_an_error_waits_while_lists_and_series_are_read_and_is_asked_for_again(self, output):
        def refused(status):
            error = ArchiveError('The site answered with an error.')
            error.source_http_status = status
            return error

        self.adapter.purchase_history_page = Mock(side_effect=refused(404))
        self.adapter.purchase_series_identity = Mock()
        with self.assertLogs('comic_archive.download', 'INFO') as logged:
            result = sync(self.adapter, self.root, self.report, history_round='synthetic-round')
        self.assertIn('INFO:comic_archive.download:purchase history: read=skipped http=404', logged.output)
        self.assertEqual(set(result['archived_episode_ids']), {'81', '82'})
        self.assertEqual(result['refresh']['purchase_history']['status'], 'pending')
        self.assertGreater(result['refresh']['series_checks_completed'], 0)
        with Inventory(self.root, read_only=True) as inventory:
            # The round is not over while the page is still owed.
            self.assertIsNone(inventory.status()['last_completed_scan'])
        # With nothing else left to read, the page's own error is the step's.
        with self.assertRaises(ArchiveError) as stopped:
            sync(self.adapter, self.root, self.report, history_round='synthetic-round', scan_only=True, refresh_lists=False)
        self.assertEqual(stopped.exception.source_http_status, 404)
        self.assertEqual(self.adapter.purchase_history_page.call_count, 2)
        self.adapter.purchase_history_page = Mock(return_value={
            'authenticated': True, 'scope_verified': True, 'record_ids': [], 'empty_verified': True,
            'page_identity': 'index:0', 'links': [], 'next_cursor': None, 'boundary_verified': True})
        again = sync(self.adapter, self.root, self.report, history_round='synthetic-round', scan_only=True, refresh_lists=False)
        self.assertEqual(again['refresh']['purchase_history']['status'], 'checked')
        with Inventory(self.root, read_only=True) as inventory:
            self.assertIsNotNone(inventory.status()['last_completed_scan'])

    @patch('builtins.print')
    def test_a_history_page_the_site_refused_or_could_not_be_reached_still_stops_the_step(self, output):
        self.adapter.purchase_history_page = Mock(side_effect=NetworkUnavailable('offline'))
        paused = sync(self.adapter, self.root, self.report, history_round='synthetic-round')
        self.assertEqual(paused.get('pause_reason'), 'network_unavailable')
        for error in (AuthenticationError('signed out'), ArchiveError('no status')):
            self.adapter.purchase_history_page = Mock(side_effect=error)
            with self.assertRaises(type(error)):
                sync(self.adapter, self.root, self.report, history_round='synthetic-round')
        for status in (401, 403, 429):
            error = ArchiveError('refused')
            error.source_http_status = status
            self.adapter.purchase_history_page = Mock(side_effect=error)
            with self.assertRaises(ArchiveError):
                sync(self.adapter, self.root, self.report, history_round='synthetic-round')
        self.assertEqual(self.adapter.calls.count(('capture', '81')), 0)

    @patch('builtins.print')
    def test_history_retry_recovers_a_title_missed_by_lists_and_preserves_existing_archives(self, output):
        from comic_archive.adapters.tapas_history import read_page
        import hashlib
        # The ordinary discovery pass has no trace of the older series.
        initial = sync(self.adapter, self.root, self.report)
        self.assertEqual(set(initial['archived_episode_ids']), {'81', '82'})
        before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.root.rglob('*.cbz')}
        with Inventory(self.root, read_only=True) as inventory:
            self.assertIsNone(inventory.db.execute("SELECT 1 FROM series WHERE id='43'").fetchone())
        inspect = self.adapter.inspect_series
        capture = self.adapter.capture_automatic
        older = Series('older', 'Older', platform_id='43')

        def inspect_series(key, strict_order=False):
            if key == '43':
                return {'authenticated': True, 'complete': True, 'source_series_id': '43', 'title': 'Older',
                        'episodes': [{'id': '84', 'title': 'Owned', 'order': 1, 'access_state': 'tapas_unlocked'}]}
            return inspect(key, strict_order)

        def capture_episode(url):
            if url.endswith('/84'):
                self.adapter.calls.append(('capture', '84'))
                return Manifest(older, (Episode('84', 'older', 'Owned', 1,
                    (Page(1, 'https://us-a.tapas.io/pc/older.jpg', False),), 'tapas_unlocked', url),))
            return capture(url)

        pages = []
        for index, slug in enumerate(('known', 'older')):
            body = ('<div class="tr"><div class="td date" title="2000-01-01">Date</div>'
                    f'<div class="td desc">Unlocked episode of <a href="/series/{slug}" class="bold" target="_blank">Title</a></div>'
                    '<div class="td amount txt-r">Amount</div></div>')
            pages.append(read_page(json.dumps({'code': 200, 'data': {'body': body,
                'pagination': {'index': index, 'has_next': index == 0}}}).encode(), index))
        self.adapter.purchase_history_page = Mock(side_effect=[pages[0], MetadataError('Unverified page'), pages[1]])
        self.adapter.purchase_series_identity = lambda url: {'source_series_id': '43' if url.endswith('/older') else '42', 'title': 'Title'}
        self.adapter.inspect_series = inspect_series
        self.adapter.capture_automatic = capture_episode
        # Authorization is still checked by the normal pipeline, not inferred
        # from a transaction. Normal list answers continue to omit this series.
        access = self.adapter.episode_access
        self.adapter.episode_access = lambda url: {'source_episode_id': '84', 'access_state': 'tapas_unlocked'} if url.endswith('/84') else access(url)
        first = sync(self.adapter, self.root, history_round='one-start', scan_only=True)
        self.assertEqual(first['refresh']['purchase_history']['status'], 'pending')
        second = sync(self.adapter, self.root, history_round='one-start', scan_only=True, refresh_lists=False)
        self.assertEqual(second['refresh']['purchase_history']['status'], 'partial')
        self.assertEqual(second['refresh']['purchase_history']['pages'], 1)
        self.assertNotIn(('capture', '84'), self.adapter.calls)
        retry = sync(self.adapter, self.root, history_round='one-start', scan_only=True, refresh_lists=False)
        self.assertEqual(retry['refresh']['purchase_history']['status'], 'checked',
                         'The same-round retry must fetch the previously unverified page.')
        self.assertEqual(retry['refresh']['purchase_history']['pages'], 2)
        saved = archive_discovered(self.adapter, self.root)
        self.assertEqual(saved['archived_episode_ids'], ['84'])
        self.assertEqual(verify(self.root), [])
        self.assertEqual(len(list(self.root.rglob('*.cbz'))), len(before) + 1)
        for path, digest in before.items():
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        # Further chunks in this round reuse the completed discovery checkpoint.
        sync(self.adapter, self.root, history_round='one-start', scan_only=True, refresh_lists=False)
        self.assertEqual(self.adapter.purchase_history_page.call_count, 3)
        self.assertEqual(self.adapter.calls.count(('capture', '84')), 1)

    @patch('builtins.print')
    def test_history_credentials_are_rejected_before_snapshot_storage(self, output):
        self.adapter.inspect_transaction_history=lambda max_pages,on_page=None:{'authenticated':True,
            'content_links':['https://user:secret@tapas.io/series/s']}
        with self.assertRaises(MetadataError):
            sync(self.adapter,self.root,self.report,include_history=True)
        self.assertFalse((self.root/'.archive-state/history.json').exists())
        self.assertNotIn('secret',(self.root/'.archive-state/last-run.json').read_text())

    @patch('builtins.print')
    def test_rotating_scan_resumes_and_archives_before_finishing_whole_inventory(self,output):
        with Inventory(self.root) as inventory:
            inventory.ingest_report(self.report)
            inventory.observe('43','Another series',[],'recent')
            inventory.observe('44','Older series',[],'recent')
        original = self.adapter.inspect_series
        def inspect(key,strict_order=False):
            if key == '42':
                return original(key,strict_order)
            self.adapter.calls.append(('series',key))
            return {'complete':True,'authenticated':True,'source_series_id':key,'title':'S','episodes':[]}
        self.adapter.inspect_series = inspect
        first = sync(self.adapter,self.root,scan_limit=1,limit=1)
        self.assertEqual(first['archived_episode_ids'],['82'])
        self.assertEqual(first['inventory']['scan_remaining_series_count'],2)
        self.assertIsNone(first['inventory']['last_completed_scan'])
        with Inventory(self.root) as inventory:
            inventory.observe('45','New discovery',[],'transaction_history')
        self.adapter.calls.clear()
        second = sync(self.adapter,self.root,scan_limit=1,limit=1)
        self.assertIn(('series','43'),self.adapter.calls)
        self.assertNotIn(('series','42'),self.adapter.calls)
        self.assertEqual(second['archived_episode_ids'],['81'])
        self.assertEqual(second['inventory']['scan_remaining_series_count'],2)
        sync(self.adapter,self.root,scan_limit=1)
        final = sync(self.adapter,self.root,scan_limit=1)
        self.assertEqual(final['inventory']['scan_remaining_series_count'],0)
        self.assertIsNotNone(final['inventory']['last_completed_scan'])
        self.assertFalse(final['inventory']['inventory_complete'])
        self.assertEqual(verify(self.root),[])

    def test_interrupted_scan_retains_only_successful_series_checkpoints(self):
        with Inventory(self.root) as inventory:
            inventory.observe('42','First',[],'subscribed')
            inventory.observe('43','Second',[],'subscribed')
            self.assertEqual([row['id'] for row in inventory.scan_candidates(2)],['42','43'])
            inventory.record_series_scan('42')
            self.assertFalse(inventory.finish_scan_cycle())
        with Inventory(self.root) as inventory:
            self.assertEqual([row['id'] for row in inventory.scan_candidates(2)],['43'])
            with self.assertRaises(MetadataError):
                inventory.record_series_scan('not-an-id')
            inventory.record_series_scan('43')
            self.assertTrue(inventory.finish_scan_cycle())

    @patch("builtins.print")
    def test_a_round_of_checks_begun_before_an_update_starts_over_and_corrects_old_refusals(self, output):
        # 0.2.3 refused bought episodes in series it checked early in a round; the
        # updated app must check those series again, not only the ones still to come.
        with Inventory(self.root) as inventory:
            inventory.observe("43", "Unchecked", [], "subscribed")
        original = self.adapter.inspect_series
        def inspect(key, strict_order=False):
            if key == "42":
                return original(key, strict_order)
            self.adapter.calls.append(("series", key))
            return {"complete": True, "authenticated": True, "source_series_id": key, "title": "S", "episodes": []}
        self.adapter.inspect_series = inspect
        self.adapter.reasons["83"] = "access_denied"
        first = sync(self.adapter, self.root, scan_limit=1)
        self.assertNotIn("83", first["archived_episode_ids"])
        with Inventory(self.root) as inventory:
            self.assertEqual([row["id"] for row in inventory.scan_candidates()], ["43"])
            # The round as an earlier version left it: no rules recorded.
            inventory.db.execute("DELETE FROM settings WHERE key='scan_cycle_rules'")
            inventory.observe('41', 'Previously checked without refusals', [], 'subscribed')
            inventory.record_series_scan('41')
            inventory.db.execute("UPDATE series_scans SET observed_at='2000-01-01T00:00:00+00:00' WHERE series_id='41'")
            inventory.db.commit()
        self.adapter.access["83"] = "tapas_unlocked"
        del self.adapter.reasons["83"]
        with Inventory(self.root) as inventory:
            inventory.observe("44", "Never checked", [], "subscribed")
            # Before the round starts over, every series counts as still to check, so its first check is progress.
            self.assertEqual(inventory.status()["scan_remaining_series_count"], 4)
        self.adapter.calls.clear()
        # New discoveries come first; older refusals still precede ordinary rechecks.
        second = sync(self.adapter, self.root, scan_limit=1)
        self.assertEqual([call for call in self.adapter.calls if call[0] == "series"], [("series", "43")])
        self.assertEqual(second["archived_episode_ids"], [])
        self.assertEqual(second["inventory"]["scan_remaining_series_count"], 3)
        with Inventory(self.root) as inventory:
            self.assertEqual([row["id"] for row in inventory.scan_candidates()], ["44", "42", "41"])
        self.adapter.calls.clear()
        third = sync(self.adapter, self.root, scan_limit=1)
        self.assertEqual(third['archived_episode_ids'], [])
        self.assertEqual([call for call in self.adapter.calls if call[0] == 'series'], [('series', '44')])
        self.adapter.calls.clear()
        recovered = sync(self.adapter, self.root, scan_limit=1)
        self.assertEqual([call for call in self.adapter.calls if call[0] == 'series'], [('series', '42')])
        self.assertEqual(recovered['archived_episode_ids'], ['83'])
        self.assertEqual(recovered['inventory']['scan_remaining_series_count'], 1)
        with Inventory(self.root) as inventory:
            self.assertEqual([row['id'] for row in inventory.scan_candidates()], ['41'])
        self.assertEqual(verify(self.root), [])

    @patch('builtins.print')
    def test_history_resume_is_forwarded_without_accepting_cursor_values(self,output):
        from unittest.mock import Mock
        self.adapter.inspect_transaction_history = Mock(return_value={'authenticated':True,'content_links':[]})
        sync(self.adapter,self.root,self.report,include_history=True,history_resume=True,scan_limit=1)
        self.assertTrue(self.adapter.inspect_transaction_history.call_args.kwargs['resume'])
        with self.assertRaises(ArchiveError):
            sync(self.adapter,self.root,history_resume=True)

    @patch("builtins.print")
    def test_byte_budget_stops_without_archiving_partial_image(self, output):
        result = archive_discovered(self.adapter, self.root, self.report, max_bytes=1)
        self.assertEqual(result["status"], "limited")
        self.assertEqual(result["downloaded_bytes"], 0)
        self.assertEqual(list(self.root.rglob("*.cbz")), [])

    @patch("builtins.print")
    def test_malformed_sidecar_is_requeued_and_repaired_from_cached_pages(self, output):
        archive_discovered(self.adapter, self.root, self.report)
        path = sidecar_path(next(self.root.rglob('*.cbz')))
        path.write_text('{broken')
        self.adapter.downloads.clear()
        result = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual(len(result['archived_episode_ids']), 1)
        self.assertEqual(self.adapter.downloads, [])
        self.assertEqual(verify(self.root), [])
        progress = json.loads((self.root / '.archive-state/progress.json').read_text())
        self.assertEqual(progress['status'], 'finished')

    @patch("builtins.print")
    def test_sync_time_budget_includes_metadata_scan(self, output):
        clock = [0.0]
        inspect = self.adapter.inspect_library
        def delayed(category):
            result = inspect(category)
            clock[0] = 2.0
            return result
        self.adapter.inspect_library = delayed
        with patch("comic_archive.jobs.time.monotonic", side_effect=lambda: clock[0]):
            result = sync(self.adapter, self.root, self.report, max_seconds=1)
        self.assertEqual(result["status"], "limited")
        self.assertEqual(result["elapsed_seconds"], 2.0)
        self.assertEqual(self.adapter.downloads, [])
        self.assertNotIn(("library", "recent"), self.adapter.calls)

    @patch("builtins.print")
    def test_free_only_does_not_capture_queued_nonfree_episodes(self, output):
        result = archive_discovered(self.adapter, self.root, self.report, free_only=True)
        self.assertEqual(result["archived_episode_ids"], ["81"])
        self.assertNotIn(("capture", "82"), self.adapter.calls)

    @patch("builtins.print")
    def test_ended_free_promotion_is_rejected_before_reader_capture(self, output):
        self.adapter.access["81"] = "tapas_unlocked"
        result = archive_discovered(self.adapter, self.root, self.report, free_only=True)
        self.assertEqual(result["not_free_episode_ids"], ["81"])
        self.assertNotIn(("capture", "81"), self.adapter.calls)
        self.assertEqual(self.adapter.downloads, [])
        result = archive_discovered(self.adapter, self.root, self.report)
        self.assertIn('81', result['archived_episode_ids'])

    @patch("builtins.print")
    def test_old_report_never_requeues_a_freshly_denied_episode(self, output):
        self.adapter.denied.add('81')
        archive_discovered(self.adapter,self.root,self.report)
        self.adapter.calls.clear()
        archive_discovered(self.adapter,self.root,self.report)
        self.assertNotIn(('capture','81'),self.adapter.calls)

    @patch("builtins.print")
    def test_bad_source_order_does_not_block_other_verified_episodes(self, output):
        report = json.loads(self.report.read_text())
        report["series"][0]["accessible_episodes"][0]["order"] = None
        self.report.write_text(json.dumps(report))
        result = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual(result["archived_episode_ids"], ["82"])
        self.assertEqual(result["inventory"]["episodes_by_status"], {"archived": 1, "unsupported": 1})

    @patch("builtins.print")
    def test_process_interruption_is_recorded_and_completed_pages_resume(self, output):
        get = self.adapter.retrieve
        def interrupt(page, max_bytes=None):
            if page.order == 2:
                raise KeyboardInterrupt
            return get(page, max_bytes)
        self.adapter.retrieve = interrupt
        with self.assertRaises(KeyboardInterrupt):
            archive_discovered(self.adapter, self.root, self.report)
        with Inventory(self.root, read_only=True) as inventory:
            self.assertEqual(inventory.status()["last_run"]["status"], "interrupted")
            self.assertEqual(inventory.status()["episodes_by_status"], {"queued": 2})
        self.adapter.retrieve = get
        archive_discovered(self.adapter, self.root, self.report, limit=1)
        self.assertEqual(self.adapter.downloads, [1, 2])

    @patch("builtins.print")
    def test_an_episode_read_under_another_series_identity_is_never_saved_and_is_held_as_failed(self, output):
        self.adapter.series = replace(self.adapter.series, platform_id="99")
        result = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual((result["status"], result["archived_episode_ids"]), ("limited", []))
        self.assertEqual(self.adapter.downloads, [])
        self.assertEqual(list(self.root.rglob("*.cbz")), [])
        saved = json.loads((self.root / ".archive-state/last-run.json").read_text())
        self.assertEqual(saved["inventory"]["episodes_by_status"], {"failed": 2})

    @patch("builtins.print")
    def test_corrupt_archive_is_repaired_using_cached_original_bytes(self, output):
        archive_discovered(self.adapter, self.root, self.report)
        next(self.root.rglob("*.cbz")).write_bytes(b"broken")
        downloads = len(self.adapter.downloads)
        result = archive_discovered(self.adapter, self.root, self.report)
        self.assertEqual(len(result["archived_episode_ids"]), 1)
        self.assertEqual(len(self.adapter.downloads), downloads)
        self.assertEqual(verify(self.root), [])

    @patch("builtins.print")
    def test_title_changes_preserve_existing_paths(self, output):
        archive_discovered(self.adapter, self.root, self.report)
        paths = sorted(self.root.rglob("*.cbz"))
        self.adapter.series = replace(self.adapter.series, title="Changed")
        manifest = self.adapter.capture_automatic("https://tapas.io/episode/81")
        manifest = replace(manifest, episodes=(replace(manifest.episodes[0], title="New name"),))
        with StoreContext(self.root) as store:
            store.archive(manifest, self.adapter, progress=lambda _: None)
        self.assertEqual(sorted(self.root.rglob("*.cbz")), paths)

    def test_cross_process_lock_blocks_second_writer_and_allows_reentrancy(self):
        code = "from pathlib import Path; from comic_archive.archive import Store; from comic_archive.errors import LibraryBusy; import sys\ntry:\n Store(Path(sys.argv[1]))\nexcept LibraryBusy:\n sys.exit(23)\n"
        with LibraryLock(self.root), LibraryLock(self.root):
            result = subprocess.run([sys.executable, "-c", code, str(self.root)], capture_output=True)
            self.assertEqual(result.returncode, 23)
        with LibraryLock(self.root):
            pass

    def test_reusing_one_nested_lock_releases_it_after_the_outer_context(self):
        code="from pathlib import Path; from comic_archive.locking import LibraryLock; from comic_archive.errors import LibraryBusy; import sys\ntry:\n with LibraryLock(Path(sys.argv[1])):pass\nexcept LibraryBusy:sys.exit(23)\n"
        lock=LibraryLock(self.root)
        with lock:
            with lock:
                pass
            result=subprocess.run([sys.executable,'-c',code,str(self.root)],capture_output=True)
            self.assertEqual(result.returncode,23)
        result=subprocess.run([sys.executable,'-c',code,str(self.root)],capture_output=True)
        self.assertEqual(result.returncode,0)


    def test_download_budget_rejects_unusable_limits_before_any_source_request(self):
        for options in ({'max_pages':0},{'max_pages':True},{'max_pages':2.0},{'max_bytes':-1},{'max_bytes':'9'},
                        {'max_seconds':0},{'max_seconds':-5},{'max_seconds':float('nan')},
                        {'max_seconds':float('inf')},{'max_seconds':True},{'max_seconds':'60'}):
            with self.subTest(options=options):
                with self.assertRaises(ArchiveError):DownloadBudget(self.adapter,**options)
                with self.assertRaises(ArchiveError):archive_discovered(self.adapter,self.root,self.report,**options)
        self.assertEqual(self.adapter.calls,[]);self.assertFalse((self.root/'.archive-state').exists())

    def test_download_budget_stops_before_requesting_once_its_byte_allowance_is_spent(self):
        pages=self.adapter.capture_automatic('https://tapas.io/episode/81').episodes[0].pages
        covers=[];requested=[];retrieve=self.adapter.retrieve
        def cover(series,max_bytes=None):
            covers.append(max_bytes);return png(3)
        def recorded(page,max_bytes=None):
            requested.append(page.order);return retrieve(page,max_bytes=max_bytes)
        self.adapter.retrieve_cover=cover;self.adapter.retrieve=recorded
        budget=DownloadBudget(self.adapter,max_bytes=len(png(1)))
        self.assertEqual(budget.retrieve(pages[0]),png(1))
        with self.assertRaises(RunLimit):budget.retrieve(pages[1])
        with self.assertRaises(RunLimit):budget.retrieve_cover(self.adapter.series)
        self.assertEqual(requested,[1]);self.assertEqual(self.adapter.downloads,[1]);self.assertEqual(covers,[])
        self.assertEqual((budget.pages,budget.bytes,budget.covers),(1,len(png(1)),0))
        roomy=DownloadBudget(self.adapter,max_bytes=len(png(3))+5)
        self.assertEqual(roomy.retrieve_cover(self.adapter.series),png(3))
        self.assertEqual((covers,roomy.bytes,roomy.covers),([len(png(3))+5],len(png(3)),1))

    def test_job_options_that_make_no_sense_stop_before_any_source_request(self):
        for options in ({'_scan_only':'yes'},{'_scan_only':True},{'_pipeline':'yes'},
                        {'retry_episode_id':'0'},{'retry_episode_id':81,'limit':1},{'retry_episode_id':'81'},
                        {'retry_episode_id':'81','limit':1,'_refresh':lambda *args:None},
                        {'limit':0},{'limit':True},{'limit':'1'},{'free_only':'yes'},
                        {'min_free_bytes':-1},{'min_free_bytes':True}):
            with self.subTest(options=options),self.assertRaises(ArchiveError):
                archive_discovered(self.adapter,self.root,self.report,**options)
        self.assertEqual(self.adapter.calls,[]);self.assertFalse((self.root/'.archive-state').exists())

    def test_sync_rejects_invalid_scope_options_before_network(self):
        for options in ({'history_pages':0},{'history_pages':501},{'history_pages':True},
                        {'scan_limit':0},{'scan_limit':True},{'scan_limit':'1'},
                        {'categories':['purchased']},{'categories':['recent','recent']},{'categories':[]},
                        {'categories':'recent'},{'categories':[7]}):
            with self.subTest(options=options),self.assertRaises(ArchiveError):
                sync(self.adapter,self.root,**options)
        self.assertEqual(self.adapter.calls,[]);self.assertEqual(self.adapter.downloads,[])

    @patch('builtins.print')
    def test_job_stops_with_its_queue_intact_when_the_free_disk_reserve_is_unavailable(self,output):
        result=archive_discovered(self.adapter,self.root,self.report,min_free_bytes=2**60)
        self.assertEqual(result['status'],'limited');self.assertEqual(result['archived_episode_ids'],[])
        self.assertEqual(result['pending_episode_count'],2);self.assertEqual(self.adapter.downloads,[])
        self.assertFalse(any(isinstance(v,tuple) and v[0]=='capture' for v in self.adapter.calls))
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(inventory.status()['episodes_by_status'],{'queued':2})
            self.assertEqual(inventory.db.execute("SELECT error_code FROM episodes WHERE id='82'").fetchone()[0],'run_limit')

    @patch('builtins.print')
    def test_free_only_job_drops_an_episode_whose_reader_shows_it_is_no_longer_free(self,output):
        capture=self.adapter.capture_automatic
        def converted(url):
            manifest=capture(url)
            return replace(manifest,episodes=(replace(manifest.episodes[0],access='tapas_unlocked'),))
        self.adapter.capture_automatic=converted
        result=archive_discovered(self.adapter,self.root,self.report,free_only=True)
        self.assertEqual(result['not_free_episode_ids'],['81']);self.assertEqual(result['archived_episode_ids'],[])
        self.assertEqual(self.adapter.downloads,[]);self.assertEqual(list(self.root.rglob('*.cbz')),[])
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(inventory.db.execute("SELECT access_state FROM episodes WHERE id='81'").fetchone()[0],'tapas_unlocked')
            self.assertEqual(inventory.pending(True),[])

    @patch('builtins.print')
    def test_archive_that_fails_verification_after_publishing_is_marked_failed_and_repaired_later(self,output):
        with patch('comic_archive.jobs.verify_episode',return_value=['Page hash does not match']):
            self.assertEqual(archive_discovered(self.adapter,self.root,self.report,limit=1)['archived_episode_ids'],[])
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(inventory.status()['episodes_by_status'],{'failed':1,'queued':1})
            self.assertEqual(inventory.status()['last_run']['status'],'limited')
        result=archive_discovered(self.adapter,self.root,self.report)
        self.assertIn('81',result['archived_episode_ids'])
        self.assertEqual(result['inventory']['episodes_by_status'],{'archived':2});self.assertEqual(verify(self.root),[])

    @patch('builtins.print')
    def test_network_policy_pause_ends_the_run_paused_and_requeues_the_work_on_restart(self,output):
        from comic_archive.network import NetworkPolicyHold
        def held(url):raise NetworkPolicyHold('Metered connection')
        self.adapter.capture_automatic=held
        result=archive_discovered(self.adapter,self.root,self.report)
        self.assertEqual((result['status'],result['pause_reason']),('paused','network_policy'))
        self.assertEqual(self.adapter.downloads,[]);self.assertEqual(result['archived_episode_ids'],[])
        with Inventory(self.root) as inventory:
            self.assertEqual([row['id'] for row in inventory.pending()],['82','81'])

    @patch('builtins.print')
    def test_a_library_folder_renamed_while_saving_is_never_made_again_and_no_episode_is_blamed(self,output):
        moved=Path(self.work.name)/'Renamed'
        capture=self.adapter.capture_automatic
        def renamed(url):
            manifest=capture(url)
            if not moved.exists():self.root.rename(moved)  # While the first episode is on its way.
            return manifest
        self.adapter.capture_automatic=renamed
        with archive_paths.kept(self.root):
            with self.assertRaises(LibraryMoved):archive_discovered(self.adapter,self.root,self.report)
        self.assertFalse(self.root.exists())
        self.assertEqual(list(moved.rglob('*.cbz')),[])
        # The record went with the folder: both episodes wait to be saved, neither counted as failing.
        with Inventory(moved,read_only=True) as inventory:
            self.assertEqual(inventory.status()['episodes_by_status'],{'queued':2})
            self.assertEqual({code for code, in inventory.db.execute('SELECT error_code FROM episodes')},{'interrupted',None})
            self.assertEqual(inventory.status()['last_run']['status'],'paused')
        # Opened where it is now, it carries on.
        result=archive_discovered(self.adapter,moved,moved/'discovery.json')
        self.assertEqual(sorted(result['archived_episode_ids']),['81','82'])

    @patch('builtins.print')
    def test_source_refusal_keeps_only_bounded_waits_and_the_exact_retry_candidate(self,output):
        limit=2**31-1
        cases=[(429,'html',120,'82',{'retry_after_seconds':120}),
               (403,'html',30,'82',{'retry_after_seconds':30,'source_retry_episode_id':'82'}),
               (403,'html',None,'81',{}),(403,'challenge',None,'82',{}),
               (403,'html',limit+1,'82',{'source_retry_episode_id':'82'}),
               (403,'html',-1,'82',{'source_retry_episode_id':'82'}),
               (403,'html','30','82',{'source_retry_episode_id':'82'}),
               (403,'html',True,'82',{'source_retry_episode_id':'82'})]
        for index,(status,kind,wait,retry,expected) in enumerate(cases):
            root=Path(self.work.name)/f'Refused{index}'
            def refused(url):
                error=ArchiveError('PRIVATE response');error.source_http_status=status
                error.source_response_kind=kind;error.source_retry_episode_id=retry
                if wait is not None:error.retry_after_seconds=wait
                raise error
            self.adapter.capture_automatic=refused
            with self.subTest(case=index):
                with self.assertRaises(ArchiveError):archive_discovered(self.adapter,root,self.report)
                summary=json.loads((root/'.archive-state/last-run.json').read_text())
                self.assertEqual((summary['pause_reason'],summary['source_http_status'],summary['source_response_kind']),
                                 ('source_refused',status,kind))
                for key in ('retry_after_seconds','source_retry_episode_id'):
                    self.assertEqual(summary.get(key),expected.get(key))
                self.assertNotIn('PRIVATE',json.dumps(summary))
        self.assertEqual(self.adapter.downloads,[])

    @patch('builtins.print')
    def test_history_pages_are_stored_privately_as_they_arrive_and_episode_links_stay_unresolved(self,output):
        state=self.root/'.archive-state';mid_run=[];resolved=[]
        def history(max_pages,on_page=None):
            on_page({'content_links':['https://tapas.io/series/older-owned-title'],'pages':[{'page':1}]})
            snapshot=state/'history.json'
            mid_run.append((json.loads(snapshot.read_text()),snapshot.stat().st_mode&0o777,
                            json.loads((state/'progress.json').read_text())))
            return {'authenticated':True,'pages':[{'page':1},{'page':2}],'blocker':None,
                    'content_links':['https://tapas.io/series/older-owned-title','https://tapas.io/episode/777']}
        self.adapter.inspect_transaction_history=history
        self.adapter.series_identity=lambda key:(resolved.append(key),{'source_series_id':'43','title':'Older title'})[1]
        inspect=self.adapter.inspect_series
        self.adapter.inspect_series=lambda key,strict_order=False:(inspect(key,strict_order) if key=='42' else
            {'authenticated':True,'complete':True,'source_series_id':key,'title':'Older title','episodes':[]})
        sync(self.adapter,self.root,categories=['subscribed'],include_history=True,scan_only=True)
        partial,mode,progress=mid_run[0]
        self.assertEqual(partial['state'],'running');self.assertEqual(partial['content_links'],['https://tapas.io/series/older-owned-title'])
        self.assertEqual(mode,PRIVATE_FILE)
        self.assertEqual((progress['phase'],progress['history_page_count'],progress['observed_history_series_count']),('history',1,1))
        final=json.loads((state/'history.json').read_text())
        self.assertNotIn('state',final);self.assertFalse(final['account_inventory_complete'])
        self.assertEqual(final['unresolved_episode_links'],['https://tapas.io/episode/777'])
        self.assertEqual(len(final['content_links']),2);self.assertEqual((state/'history.json').stat().st_mode&0o777,PRIVATE_FILE)
        self.assertEqual(resolved,['older-owned-title'])
        with Inventory(self.root,read_only=True) as inventory:
            self.assertIn('43',[s['id'] for s in inventory.watched_series()])
        self.assertEqual(self.adapter.downloads,[])

    @patch('builtins.print')
    def test_unverified_account_history_ends_the_run_as_login_required_and_stores_nothing(self,output):
        self.adapter.inspect_transaction_history=lambda max_pages,on_page=None:{'authenticated':False,'content_links':[]}
        with self.assertRaises(AuthenticationError):
            sync(self.adapter,self.root,categories=['subscribed'],include_history=True)
        self.assertFalse((self.root/'.archive-state/history.json').exists())
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(inventory.status()['last_run']['status'],'login_required')
        self.assertEqual(self.adapter.downloads,[])

    @patch('builtins.print')
    def test_unexpected_link_in_a_history_page_is_rejected_before_it_is_stored(self,output):
        for links in (['https://evil.example/series/x'],['http://tapas.io/series/x'],['https://tapas.io/episode/0'],
                      ['https://tapas.io/series/a/b'],'https://tapas.io/series/x',[42]):
            def history(max_pages,on_page=None,links=links):
                on_page({'content_links':links,'pages':[]})
                raise AssertionError('The page checkpoint must stop the history walk')
            self.adapter.inspect_transaction_history=history
            with self.subTest(links=links),self.assertRaises(MetadataError):
                sync(self.adapter,self.root,categories=['subscribed'],include_history=True)
            self.assertFalse((self.root/'.archive-state/history.json').exists())
        with Inventory(self.root,read_only=True) as inventory:self.assertEqual(inventory.watched_series(),[])

    @patch('builtins.print')
    def test_reading_list_with_an_unverified_scope_is_rejected_before_anything_is_observed(self,output):
        def page(category,**changes):
            return {'authenticated':True,'membership_verified':True,'scope':category,
                    'series':[{'source_series_id':'99','title':'S'}]}|changes
        class Paged(AccountAdapter):
            supports_library_checkpoint=True
            def __init__(inner,changes):
                super().__init__();inner.changes=changes
            def inspect_library(inner,category,on_page=None):
                on_page(page(category,**inner.changes))
                raise AssertionError('The unverified checkpoint must stop the list')
        for changes in ({'authenticated':False},{'membership_verified':False},{'scope':'updated'}):
            plain=AccountAdapter()
            plain.inspect_library=lambda category,changes=changes:page(category,**changes)
            for adapter in (plain,Paged(changes)):
                with self.subTest(changes=changes,adapter=type(adapter).__name__),self.assertRaises(MetadataError):
                    sync(adapter,self.root,categories=['recent'])
                self.assertEqual(adapter.downloads,[])
        with Inventory(self.root,read_only=True) as inventory:self.assertEqual(inventory.watched_series(),[])

    @patch('builtins.print')
    def test_reading_list_entries_without_a_source_id_are_ignored_not_stored(self,output):
        class Lists(AccountAdapter):
            supports_library_checkpoint=True
            def inspect_library(inner,category,on_page=None):
                head={'authenticated':True,'membership_verified':True,'scope':category}
                on_page(head|{'series':[{'source_series_id':None,'title':'Hidden'},{'source_series_id':'99','title':'Seen'}]})
                return head|{'series':[{'source_series_id':None,'title':'Hidden'},{'source_series_id':'100','title':'Later'}]}
            def inspect_series(inner,key,strict_order=False):
                return {'authenticated':True,'complete':True,'source_series_id':key,'title':'Series '+key,'episodes':[]}
        result=sync(Lists(),self.root,categories=['recent'],scan_only=True)
        self.assertEqual(result['refresh']['state'],'finished')
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(sorted(s['id'] for s in inventory.watched_series()),['100','99'])

    @patch('builtins.print')
    def test_watched_series_answer_that_is_incomplete_or_for_another_series_is_never_queued(self,output):
        with Inventory(self.root) as inventory:inventory.observe('42','S',[],'fixture')
        valid={'authenticated':True,'complete':True,'title':'S',
               'episodes':[{'id':'81','title':'E81','order':1,'access_state':'tapas_free'}]}
        for change in ({'complete':False},{'authenticated':False},{'source_series_id':'99'}):
            self.adapter.inspect_series=lambda key,strict_order=False,change=change:{'source_series_id':key}|valid|change
            with self.subTest(change=change):
                if 'authenticated' in change:  # About the account: the step stops.
                    with self.assertRaises(MetadataError):sync(self.adapter,self.root,refresh_lists=False)
                else:  # About this series' answer: it is set aside, unqueued, and the round is incomplete.
                    self.assertEqual(sync(self.adapter,self.root,refresh_lists=False)['refresh']['state'],'partial')
                    with Inventory(self.root) as inventory:
                        self.assertEqual([gap['code'] for gap in inventory.scan_gaps()],['series_set_aside'])
                        inventory.forget_series_set_aside(['42'])
        with Inventory(self.root,read_only=True) as inventory:
            self.assertEqual(inventory.status()['episodes_by_status'],{})
            self.assertIsNone(inventory.status()['last_completed_scan'])
        self.assertEqual(self.adapter.downloads,[])

    @patch('builtins.print')
    @patch('comic_archive.metadata.enrich_with_store')
    def test_series_details_are_fetched_once_per_run_not_after_every_episode(self,enrich,output):
        self.adapter.supports_series_metadata=True
        self.adapter.access={'81':'tapas_free','82':'tapas_free'}
        result=archive_discovered(self.adapter,self.root,self.report)
        self.assertCountEqual(result['archived_episode_ids'],['81','82'])
        self.assertEqual(enrich.call_count,1)
        self.assertEqual(enrich.call_args.args[1],'42')
        self.assertEqual(result['enriched_series_ids'],['42'])
        self.assertEqual(result['metadata_unavailable_series'],[])

    @patch('builtins.print')
    def test_series_details_that_are_still_recent_are_not_fetched_again(self,output):
        self.adapter.supports_series_metadata=True
        self.adapter.access={'81':'tapas_free','82':'tapas_free'}
        requested=[]
        def details(key):
            requested.append(key)
            return replace(self.adapter.series,creators=('Artist',),description='A synopsis.',
                           cover_url='https://us-a.tapas.io/cover/page.png')
        self.adapter.series_metadata=details
        self.adapter.retrieve_cover=lambda series,max_bytes=None:png(3)
        first=archive_discovered(self.adapter,self.root,self.report,limit=1)
        self.assertEqual(first['enriched_series_ids'],['42']);self.assertEqual(requested,['42'])
        second=archive_discovered(self.adapter,self.root,limit=1)
        self.assertEqual(len(first['archived_episode_ids']),1);self.assertEqual(len(second['archived_episode_ids']),1)
        self.assertCountEqual(first['archived_episode_ids']+second['archived_episode_ids'],['81','82'])
        self.assertEqual(second['enriched_series_ids'],[]);self.assertEqual(second['metadata_unavailable_series'],[])
        self.assertEqual(requested,['42'])


class StoreContext:
    def __init__(self, root):
        self.store = Store(root)
    def __enter__(self):
        return self.store
    def __exit__(self, *args):
        self.store.close()


if __name__ == "__main__":
    unittest.main()
