import json
import os
import time
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from comic_archive.archive import Store
from comic_archive.inventory import Inventory
from comic_archive.jobs import archive_discovered
from test_jobs import AccountAdapter


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)/'Library'
        self.adapter=AccountAdapter()
        with Inventory(self.root) as inventory:
            inventory.observe('42','Series',[{'id':'81','title':'E','order':1,'access_state':'tapas_free'}],'subscribed')
        with patch('builtins.print'), patch('comic_archive.jobs.Store',Store):archive_discovered(self.adapter,self.root,limit=1)
        self.archive=next(self.root.glob('*/*.cbz'))

    def test_discovery_file_operations_do_not_grow_with_the_archive(self):
        """The normal fixture stays small. COMIC_ARCHIVER_SCALE=1 exercises 50k CBZs and 250k rows."""
        from comic_archive import inventory as module
        from comic_archive.inventory import file_signature, timestamp
        from comic_archive.jobs import sync
        from comic_archive.audit import finish_download
        from unittest.mock import Mock

        large = os.environ.get('COMIC_ARCHIVER_SCALE') == '1'
        saved, series = (50_000, 73_000) if large else (50, 73)
        template = self.archive.read_bytes()
        record = json.loads(self.archive.with_suffix('.json').read_text())
        stamp = timestamp()
        with Inventory(self.root) as inv:
            inv.db.executemany("INSERT INTO series (id,title,provenance,first_seen,last_seen) VALUES (?, 'Fixture', ?, ?, ?)",
                               ((str(1000 + i), '["subscribed"]', stamp, stamp) for i in range(series - 1)))
            def rows():
                for i in range(saved * 5 - 1):
                    key, title = str(i + 1000), str(1000 + i % (series - 1))
                    if i >= saved - 1:
                        yield (key, title, 'unavailable', 'unavailable_or_unverified', None, None, stamp)
                        continue
                    folder = self.root / str(1000 + i // 50)
                    folder.mkdir(exist_ok=True)
                    path = folder / (key + '.cbz')
                    path.write_bytes(template)
                    record.update(source_episode_id=key, source_series_id=title)
                    path.with_suffix('.json').write_text(json.dumps(record))
                    yield (key, title, 'archived', 'tapas_free', path.relative_to(self.root).as_posix(),
                           file_signature(path), stamp)
            inv.db.executemany("INSERT INTO episodes (id,series_id,status,access_state,archive_path,file_signature,"
                               "observed_at,title) VALUES (?,?,?,?,?,?,?,'Episode')", rows())
            inv.db.commit()
        self.adapter.inspect_series = lambda key, **kw: dict(authenticated=True, complete=True,
                                                             source_series_id=key, title='Fixture', episodes=[])
        def page(cursor):
            index = cursor['index'] if cursor else 0
            last = index == 20
            return dict(authenticated=True, scope_verified=True, page_identity=f'index:{index}',
                        record_ids=[str(index)], links=[], boundary_verified=last,
                        next_cursor=None if last else {'contract': 'tapas-transactions-index-v1', 'index': index + 1})
        self.adapter.purchase_history_page = Mock(side_effect=page)
        counts = dict(enumerations=0, signatures=0)
        def count(name, function):
            def measured(*args, **kwargs):
                counts[name] += 1
                return function(*args, **kwargs)
            return measured
        with patch.object(module, 'episode_archives', count('enumerations', module.episode_archives)), \
                patch.object(module, 'file_signature', count('signatures', file_signature)):
            before = time.perf_counter()
            # Two full history batches precede the last page and three batches of ten series.
            for pages, checks in ((10, 0), (20, 0), (21, 10), (21, 10), (21, 10)):
                result = sync(self.adapter, self.root, refresh_lists=False, history_round='scale',
                              scan_only=True, scan_limit=10, all_series=True)
                self.assertEqual(result['refresh']['series_checks_completed'], checks)
                history = result['refresh']['purchase_history']
                self.assertEqual(history['pages'], pages)
                self.assertEqual(history['status'], 'pending' if pages < 21 else 'checked')
                self.assertNotIn('saved_files', result['phase_ms'])
            elapsed = time.perf_counter() - before
            self.assertEqual(counts, dict(enumerations=0, signatures=0))
            before = time.perf_counter()
            final = finish_download(self.root)
            check_seconds = time.perf_counter() - before
            self.assertEqual(final['recorded_archived_episode_count'], saved)
            self.assertTrue(final['completion_check_passed'])
            self.assertGreaterEqual(counts['signatures'], saved)
            self.assertGreater(counts['enumerations'], 0)
        if large:
            print(f'Scale: {saved} archives, {saved*5} episodes, five discovery steps {elapsed:.3f}s, '
                  f'zero archive operations, final check {check_seconds:.3f}s {counts}', flush=True)

    def test_worker_walks_once_for_file_batches_and_recovers_missing_files_at_completion(self):
        from comic_archive.worker import execute
        from comic_archive.jobs import sync
        request = {'operation': 'archive_discovered', 'args': {'limit': 1}}
        audit = {'operation': 'audit_account', 'args': {}}
        updates = []
        self.adapter.access = {'81': 'tapas_free'}
        with patch('comic_archive.jobs.Store', Store), patch('builtins.print'):
            first = execute(self.adapter, request, library=self.root)
            self.assertIn('saved_files', first['phase_ms'])
            with patch.object(Inventory, 'reconcile', side_effect=AssertionError('repeated walk')):
                second = execute(self.adapter, request, library=self.root)
                self.assertNotIn('saved_files', second['phase_ms'])
                sync(self.adapter, self.root, scan_only=True, refresh_lists=False)
            self.archive.unlink()
            result = execute(self.adapter, audit, library=self.root, audit_progress=updates.append)
            self.assertFalse(result['completion_check_passed'])
            self.assertEqual(result['repairable_files'], 1)
            self.assertIn('folders', {p['audit_stage'] for p in updates})
            self.assertEqual(execute(self.adapter, request, library=self.root)['archived_episode_ids'], ['81'])
            self.assertTrue(execute(self.adapter, audit, library=self.root)['completion_check_passed'])
            self.assertIn('saved_files', execute(self.adapter, request, library=self.root)['phase_ms'])

    def test_interrupted_file_check_never_marks_completion_or_creates_a_missing_index(self):
        from comic_archive.worker import execute
        from comic_archive.models import ArchiveError
        task = {'operation': 'audit_account', 'args': {}}
        with patch('comic_archive.task_cancellation.started_stop_requested', return_value=True):
            self.assertEqual(execute(self.adapter, task, library=self.root), {'status': 'cancelled'})
        with self.assertRaises(ArchiveError):
            execute(self.adapter, task, library=self.root / 'Missing')
        self.assertFalse((self.root / 'Missing').exists())

    def test_final_check_recovers_a_rename_and_flags_changed_content(self):
        from comic_archive.audit import finish_download
        folder = self.archive.parent.rename(self.root / 'Moved')
        path = folder / self.archive.name
        self.assertTrue(finish_download(self.root)['completion_check_passed'])
        path.write_bytes(b'broken')
        result = finish_download(self.root)
        self.assertFalse(result['completion_check_passed'])
        self.assertEqual(result['repairable_files'], 1)

    def test_private_archive_shaped_files_cannot_suppress_a_queued_episode(self):
        private=self.root/'.private'
        shutil.copytree(self.archive.parent,private)
        self.archive.unlink();self.archive.with_suffix('.json').unlink()
        with Inventory(self.root) as inventory:
            inventory.reconcile()
            self.assertEqual([row['id'] for row in inventory.pending()],['81'])
            row=inventory.db.execute("SELECT status FROM episodes WHERE id='81'").fetchone()
            self.assertEqual(row['status'],'queued')

    def test_pinned_hidden_outside_and_traversal_paths_are_requeued_without_reading_them(self):
        for relative in ('/tmp/PRIVATE.cbz','../PRIVATE.cbz','.private/x.cbz'):
            with Inventory(self.root) as inventory:
                inventory.db.execute("UPDATE episodes SET status='archived',archive_path=? WHERE id='81'",(relative,))
                inventory.db.commit()
                # Hide the valid public archive temporarily, so automatic
                # adoption cannot obscure the invalid-path recovery result.
                temporary=self.archive.with_suffix('.held')
                self.archive.rename(temporary)
                try:
                    inventory.reconcile()
                    row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
                    self.assertEqual(tuple(row),('queued','archive_path_invalid'))
                finally:temporary.rename(self.archive)

    def test_valid_page_hashes_with_wrong_episode_identity_do_not_preserve_archived_status(self):
        sidecar=self.archive.with_suffix('.json')
        metadata=json.loads(sidecar.read_text());metadata['source_episode_id']='999'
        sidecar.write_text(json.dumps(metadata))
        with Inventory(self.root) as inventory:
            inventory.reconcile()
            row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
            self.assertEqual(tuple(row),('queued','archive_identity_mismatch'))

    def test_non_object_metadata_is_requeued_without_crashing_the_resume_scan(self):
        self.archive.with_suffix('.json').write_text('[]')
        with Inventory(self.root) as inventory:
            inventory.reconcile()
            row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
            self.assertEqual(tuple(row),('queued','archive_corrupt'))

    def test_an_unknown_image_quality_in_a_sidecar_requeues_the_episode_instead_of_failing_the_scan(self):
        # A neutral sidecar, whose image quality is checked before its private record is read.
        self.archive.with_suffix('.json').write_text(json.dumps({'schema_version':2,'export_id':'0'*8+'-0000'*3+'-'+'0'*12,
            'title':'E','format':'cbz','content_type':'comic','image_profile':'PRIVATE','images_recompressed':False}))
        with Inventory(self.root) as inventory:
            inventory.reconcile();inventory.reconcile()  # The archived row, then the folder scan alone.
            row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
            self.assertEqual(tuple(row),('queued','archive_corrupt'))

    def test_numeric_series_id_in_older_sidecars_can_be_reconciled_without_redownloading(self):
        sidecar=self.archive.with_suffix('.json')
        metadata=json.loads(sidecar.read_text());metadata.pop('source_series_id');metadata['series_id']='42'
        sidecar.write_text(json.dumps(metadata))
        with Inventory(self.root) as inventory:
            inventory.mark('81','queued')
            inventory.reconcile()
            self.assertEqual(inventory.status()['episodes_by_status'],{'archived':1})
        with patch('builtins.print'):
            result=archive_discovered(self.adapter,self.root)
        self.assertEqual(result['archived_episode_ids'],[])


    def test_a_saved_episodes_record_is_read_once_and_again_only_when_it_changes(self):
        from comic_archive import inventory as kept, publication
        kept._identities.clear()
        sidecar=self.archive.with_suffix('.json')
        with patch.object(publication,'import_record',wraps=publication.import_record) as read:
            with Inventory(self.root) as inventory:
                inventory.reconcile();inventory.reconcile()
                self.assertEqual(inventory.status()['episodes_by_status'],{'archived':1})
            self.assertEqual(read.call_count,1)  # Not once for each pass over the library, nor once a step.
            metadata=json.loads(sidecar.read_text());metadata['source_episode_id']='999'
            sidecar.write_text(json.dumps(metadata))
            with Inventory(self.root) as inventory:
                inventory.reconcile()
                row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
                self.assertEqual(tuple(row),('queued','archive_identity_mismatch'))
            self.assertEqual(read.call_count,2)
            # A record that cannot be read is never remembered: it is read again each time.
            sidecar.write_text('[]')
            for _ in range(2):
                before=read.call_count
                with Inventory(self.root) as inventory:inventory.reconcile()
                self.assertGreater(read.call_count,before)

    def test_symlinked_archives_are_never_adopted_or_kept_as_saved(self):
        outside=self.root.parent/'outside';outside.mkdir()
        sidecar=self.archive.with_suffix('.json')
        moved,moved_sidecar=outside/self.archive.name,outside/sidecar.name
        shutil.move(self.archive,moved);shutil.move(sidecar,moved_sidecar)
        self.archive.symlink_to(moved);sidecar.symlink_to(moved_sidecar)
        for _ in range(2):
            with Inventory(self.root) as inventory:
                inventory.reconcile()
                row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
                self.assertEqual(tuple(row),('queued','archive_path_invalid'))
                self.assertEqual([r['id'] for r in inventory.pending()],['81'])
        self.assertTrue(moved.is_file());self.assertTrue(moved_sidecar.is_file())


    def test_evicted_archive_stays_saved_only_with_a_matching_cloud_receipt_and_sidecar(self):
        sidecar=self.archive.with_suffix('.json');good=sidecar.read_text()
        wrong=json.dumps(json.loads(good)|{'source_episode_id':'999'})
        receipt={'eviction_requested':True}
        cases=[('receipt and sidecar match',receipt,good,('archived',None)),
               ('no receipt',None,good,('queued','archive_missing')),
               ('sidecar of another episode',receipt,wrong,('queued','archive_missing')),
               ('sidecar lost',receipt,None,('queued','archive_missing'))]
        for label,found,text,expected in cases:
            self.archive.unlink(missing_ok=True)
            if text is None:sidecar.unlink(missing_ok=True)
            else:sidecar.write_text(text)
            with self.subTest(label),patch('comic_archive.cloud.offloaded',return_value=found),Inventory(self.root) as inventory:
                inventory.db.execute("UPDATE episodes SET status='archived',error_code=NULL WHERE id='81'");inventory.db.commit()
                inventory.reconcile()
                row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
                self.assertEqual(tuple(row),expected)


    def test_archived_row_without_a_stored_archive_location_is_requeued_instead_of_trusted(self):
        with Inventory(self.root) as inventory:
            inventory.db.execute("UPDATE episodes SET status='archived',archive_path=NULL,error_code=NULL WHERE id='81'")
            inventory.db.commit()
            # The public archive is still present, but a row with no pinned location cannot vouch for it.
            temporary=self.archive.with_suffix('.held');self.archive.rename(temporary)
            try:
                inventory.reconcile()
                row=inventory.db.execute("SELECT status,error_code FROM episodes WHERE id='81'").fetchone()
                self.assertEqual(tuple(row),('queued','archive_path_invalid'))
            finally:temporary.rename(self.archive)


if __name__=='__main__':unittest.main()
