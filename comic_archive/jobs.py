"""Reusable jobs for CLI, a private website or a worker; no purchase actions."""
import json
import math
import logging
import shutil
import time
import traceback
import re
from pathlib import Path
from contextlib import contextmanager, nullcontext
from urllib.parse import urlsplit
from . import estimate, sites
from .publication import PublicationStore as Store
from .archive import atomic_json, verify_episode
from .errors import (AccessDenied, AssetReadUnavailable, AuthenticationError, LibraryBusy, LibraryMoved, MetadataError,
                     NetworkUnavailable, RunLimit, UnsupportedContent)
from .inventory import Inventory, MAX_FAILED_ATTEMPTS, UNSUPPORTED_REASONS, failing
from .models import ArchiveError
from .cancellation import RunCancellation, RunCancelled
from .support_log import describe
from .adapters.pagination import EpisodeCountMismatch
from .adapters.tapas_http import capture_headers


# A verified series batch can open the next task only during a short worker handover.
SCAN_HANDOVER_SECONDS = 30
MAX_CONSECUTIVE_ASSET_FAILURES = 3
MAX_DEFERRED_ASSET_FAILURES = 5
# A short audit or backup holding the library is waited for; failing here would leave the batch without a receipt.
LIBRARY_WAIT_SECONDS = 30
# This many series in a row failing the same way is one wider fault (a site change), not that many odd series.
MAX_SERIES_SET_ASIDE_IN_A_ROW = 3
# The same for episodes: this many in a row, each of another series, failing the same way.
MAX_EPISODE_FAILURES_IN_A_ROW = 3


def image_only(error, retry_page=None):
    """Whether a typed image failure is that one image's own, so that its episode waits and the queue goes on:
    a read that failed, or whatever failed on the single try of the page an earlier failure held back."""
    from .transfer_metrics import NETWORK_FAILURE_CODES
    code = getattr(error, 'network_failure_code', None)
    return isinstance(error, AssetReadUnavailable) and (code in {'read_timeout', 'read_error'} or (
        retry_page is not None and error.page_order == retry_page and code in NETWORK_FAILURE_CODES | {'http_error'}))


def retain_partial_series(inventory,error):
    """Retain returned candidates while preserving an explicit count gap."""
    partial=getattr(error,'partial_inspection',None)
    if partial is None:return False
    if (not isinstance(partial,dict) or partial.get('authenticated') is not True
            or partial.get('complete') is not False or partial.get('source_series_id')!=error.series_id
            or not isinstance(partial.get('episodes'),list) or len(partial['episodes'])!=error.observed_count
            or type(partial.get('episode_count')) is not int or partial['episode_count']!=error.observed_count
            or not isinstance(partial.get('title'),str)):
        raise MetadataError('The partial episode list does not match its observed series/count gap.')
    inventory.observe(error.series_id,partial['title'],partial['episodes'],'partial_series_list')
    return True


def stops_the_step(error):
    """An error about the account, the connection, the site refusing, the library or the step itself; any other
    error in one series' check, or in saving one episode, is about that one's data, which never holds up the rest."""
    from .network import NetworkPolicyHold
    from .cloud_errors import CloudTransferError
    if isinstance(error, (AuthenticationError, AccessDenied, RunLimit, NetworkUnavailable, NetworkPolicyHold,
                          LibraryBusy, LibraryMoved, CloudTransferError)) or not isinstance(error, ArchiveError):
        return True
    status = getattr(error, 'source_http_status', None)
    return type(status) is int and (status in {401, 403, 407, 408, 429} or status >= 500)


def job_progress(root,run_id,**fields):
    path=Path(root)/'.archive-state/progress.json'
    atomic_json(path,{'run_id':run_id,'status':'running','cancellation_supported':True,**fields})
    path.chmod(0o600)


def validated_history_links(links):
    if (not isinstance(links,list) or len(links)>10000 or any(not isinstance(url,str) or
            not re.fullmatch(r'https://tapas\.io/(?:series/[A-Za-z0-9_-]{1,100}(?:/info)?|episode/[1-9][0-9]{0,19})',url)
            for url in links)):
        raise MetadataError('History returned an unexpected public content link; no snapshot will be written.')
    return links


class DownloadBudget:
    def __init__(self, adapter, max_pages=None, max_bytes=None, max_seconds=None):
        for value in (max_pages, max_bytes):
            if value is not None and (type(value) is not int or value < 1):
                raise ArchiveError("Page and byte limits must be positive integers.")
        if max_seconds is not None and (type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or max_seconds <= 0):
            raise ArchiveError("Time limit must be a finite positive number.")
        self.adapter = adapter
        self.max_pages, self.max_bytes, self.max_seconds = max_pages, max_bytes, max_seconds
        self.started = time.monotonic()
        self.phase_ms = {}
        self.phase = 'setup'
        self.phase_started = time.monotonic_ns()
        self.pages = self.bytes = self.covers = self.chapters = 0
        self.cancellation=None
        self.reserved_pages = self.reserved_bytes = 0
        from .downloads import adapter_profile
        self.download_profile = adapter_profile(adapter)

    def enter_phase(self, name):
        now = time.monotonic_ns()
        elapsed = (now - self.phase_started) // 1_000_000
        self.phase_ms[self.phase] = self.phase_ms.get(self.phase, 0) + elapsed
        self.phase, self.phase_started = name, now

    def check(self):
        if self.cancellation is not None:
            self.cancellation.check()
        binding_check = getattr(self.adapter, 'check_session_binding', None)
        if callable(binding_check):
            binding_check()
        if self.max_seconds is not None and time.monotonic() - self.started >= self.max_seconds:
            raise RunLimit("The job time budget is exhausted; its queue is retained.")

    def access_check(self):
        if self.cancellation is not None: self.cancellation.check()
        binding_check = getattr(self.adapter, 'check_session_binding', None)
        if callable(binding_check):
            binding_check()

    def retrieve(self, page):
        self.check()
        self.access_check()
        if self.max_pages is not None and self.pages >= self.max_pages:
            raise RunLimit("The job page budget is exhausted; completed pages remain cached.")
        remaining = self.max_bytes - self.bytes if self.max_bytes is not None else None
        if remaining is not None and remaining < 1:
            raise RunLimit("The job byte budget is exhausted; its queue is retained.")
        data = self.adapter.retrieve(page, max_bytes=remaining) if remaining is not None else self.adapter.retrieve(page)
        self.pages += 1
        self.bytes += len(data)
        return data

    def refresh(self, episode):
        self.check()
        return self.adapter.refresh(episode)

    def consume_novel(self, episode):
        """A text chapter consumes one transfer unit and its preserved UTF-8 bytes."""
        self.check()
        size = len(episode.text_html.encode('utf-8')) + sum(map(len, episode.illustrations))
        units = 1 + len(episode.illustrations)
        if ((self.max_pages is not None and self.pages + units > self.max_pages)
                or (self.max_bytes is not None and self.bytes + size > self.max_bytes)):
            raise RunLimit('The novel chapter exceeds the remaining transfer budget; its queue is retained.')
        self.pages += units
        self.chapters += 1
        self.bytes += size

    def asset_request(self, page):
        """Reserve worst-case bytes before submission; SQLite/checks stay here."""
        from .downloads import AssetDownload, MAX_PAGE_BYTES
        self.check()
        self.access_check()
        prepare = getattr(self.adapter, 'asset_request', None)
        if not callable(prepare):
            return None
        if self.max_pages is not None and self.pages + self.reserved_pages >= self.max_pages:
            return None
        remaining = self.max_bytes - self.bytes - self.reserved_bytes if self.max_bytes is not None else MAX_PAGE_BYTES
        if remaining < 1 or (self.reserved_pages and remaining < MAX_PAGE_BYTES):
            return None
        allowance = min(MAX_PAGE_BYTES, remaining)
        request = prepare(page, max_bytes=allowance)
        if request is None:
            return None
        self.reserved_pages += 1
        self.reserved_bytes += allowance

        def accept(data):
            request.finish(data)
            self.pages += 1
            self.bytes += len(data)

        def release():
            request.cancel()
            self.reserved_pages -= 1
            self.reserved_bytes -= allowance

        return AssetDownload(request.fetch, accept, release)

    def episode_extras(self, key):
        seen = getattr(self.adapter, 'episode_extras', None)
        return seen(key) if callable(seen) else None

    def retrieve_extra(self, url, max_bytes):
        """An episode's music: its bytes count toward the job's byte budget, as covers do."""
        self.check()
        if self.max_bytes is not None:
            max_bytes = min(max_bytes, self.max_bytes - self.bytes - self.reserved_bytes)
            if max_bytes < 1:
                raise RunLimit('The download byte budget is exhausted; completed archives are retained.')
        data = self.adapter.retrieve_extra(url, max_bytes)
        self.bytes += len(data)
        return data

    def episode_comments(self, key, limit):
        """Each page of comments is one more request: Pause and the time limit are looked at before every one."""
        self.check()

        def between_pages():
            if self.cancellation is not None:
                self.cancellation.check()
            if self.max_seconds is not None and time.monotonic() - self.started >= self.max_seconds:
                raise RunLimit("The job time budget is exhausted; its queue is retained.")
        return self.adapter.episode_comments(key, limit, between_pages)

    def retrieve_cover(self,series):
        self.check()
        remaining=self.max_bytes-self.bytes if self.max_bytes is not None else None
        if remaining is not None and remaining<1:
            raise RunLimit('The download byte budget is exhausted; completed archives are retained.')
        data=self.adapter.retrieve_cover(series,max_bytes=remaining)
        self.bytes+=len(data)
        self.covers+=1
        return data


def _opening_identity(adapter, inventory, scan_start):
    # Only the next step of this uninterrupted Start can use the previous closing check.
    # Never persist the identity or carry it across browser replacement or a long wait.
    previous = getattr(adapter, '_verified_scan', None)
    if previous is not None:
        adapter._verified_scan = None
    if scan_start and previous:
        start, root, context, checked, identity = previous
        if (start == scan_start and root == inventory.root and context is getattr(adapter, 'context', None)
                and time.monotonic() - checked < SCAN_HANDOVER_SECONDS
                and inventory.account_binding_state(identity) == 'matches'):
            logging.getLogger('comic_archive.download').info('series batch: opening_check=previous_batch')
            return identity
    return adapter.account_identity()


def _verify_series_account(adapter, inventory, budget):
    budget.enter_phase('authentication')
    budget.check()
    identity = adapter.account_identity()
    if identity != adapter.expected_account_id or inventory.account_binding_state(identity) != 'matches':
        raise AuthenticationError('The signed-in account changed during the series check.')
    budget.check()


@contextmanager
def _series_batch(adapter, inventory, budget, counts):
    """A signed-out episode list can look complete with every purchase locked."""
    log = logging.getLogger('comic_archive.download')
    try:
        with inventory.series_batch():
            try:
                yield
            except ArchiveError as error:
                # Isolated bad series have already been set aside. Recheck a wider data
                # failure or a login signal, respecting site refusals and network holds.
                status = getattr(error, 'source_http_status', None)
                if status == 401 or (status is None and (
                        isinstance(error, (AuthenticationError, AccessDenied)) or not stops_the_step(error))):
                    _verify_series_account(adapter, inventory, budget)
                raise
            _verify_series_account(adapter, inventory, budget)
    except Exception as error:
        log.info('series batch: discarded=%s reason=%s', counts['series_checks_completed'], type(error).__name__)
        raise
    log.info('series batch: verified=%s', counts['series_checks_completed'])


def archive_discovered(adapter, output=Path("Library"), report=None, limit=None,
                       max_pages=None, max_bytes=None, max_seconds=None, free_only=False,
                       min_free_bytes=256 * 1024 * 1024, _refresh=None,
                       download_workers=1, _pipeline=False, _scan_only=False, _session=None,
                       retry_episode_id=None, failed_wait=False, history_retry=None, _scan_start=None):
    from .downloads import adapter_profile, validate_download_workers
    from .network import NetworkPolicyHold, bind_adapter
    bind_adapter(adapter, output)
    profile = adapter_profile(adapter)
    if type(_scan_only) is not bool or (_scan_only and _refresh is None):
        raise ArchiveError('Scan-only jobs require an explicit inventory refresh.')
    validate_download_workers(download_workers, profile)
    if type(_pipeline) is not bool:
        raise ArchiveError('Metadata lookahead must be an explicit boolean.')
    if retry_episode_id is not None and (not isinstance(retry_episode_id, str)
            or not re.fullmatch(r'[1-9][0-9]{0,19}', retry_episode_id)
            or limit != 1 or _refresh is not None or _scan_only):
        raise ArchiveError('Reader recovery probes select one observed pending episode.')
    # Looking ahead is the Tapas fast reader's; another site's reader on Fast only saves more images at once.
    if profile == 'fast' and not free_only and callable(getattr(adapter, 'prefetch_episode', None)):
        _pipeline = True
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ArchiveError("Episode limit must be a positive integer.")
    if type(free_only) is not bool or type(min_free_bytes) is not int or min_free_bytes < 0:
        raise ArchiveError("Job filtering and disk reserve options are invalid.")
    if (type(_pipeline) is not bool or (_pipeline and (free_only
            or not callable(getattr(adapter, 'prefetch_episode', None))))):
        raise ArchiveError('Metadata lookahead requires a compatible browser adapter.')
    budget = DownloadBudget(adapter, max_pages, max_bytes, max_seconds)
    from .transfer_metrics import TransferMetrics, NETWORK_FAILURE_CODES
    from .transport import Transport
    metrics = TransferMetrics()
    previous_asset_metrics = getattr(adapter, 'asset_metrics', None)
    transport = getattr(adapter, 'transport', None)
    assets = getattr(transport, 'assets', transport)
    previous_transport_metrics = assets.metrics if isinstance(assets, Transport) else None
    adapter.deadline = budget.started + max_seconds if max_seconds is not None else None
    output = Path(output).absolute()
    from .locking import wait_for_library
    with wait_for_library(output, LIBRARY_WAIT_SECONDS), Inventory(output) as inventory:
        run_id = inventory.start_run()
        budget.cancellation=RunCancellation(output,run_id)
        previous_cancel_check=getattr(adapter,'cancel_check',None)
        adapter.cancel_check=budget.access_check
        adapter.asset_metrics=metrics
        if isinstance(assets,Transport):assets.metrics=metrics
        summary = {"run_id": run_id, "status": "running", "archived_episode_ids": [],
                   "unavailable_episode_ids": [], "unsupported_episode_ids": [],
                   "not_free_episode_ids": [],
                   'excluded_episode_ids': [], 'extras_episode_ids': [],
                   'deferred_asset_episode_ids':[], 'set_aside_episode_ids': [], 'failed_episode_ids': [],
                   'enriched_series_ids':[],'metadata_unavailable_series':[],
                   "downloaded_pages": 0, "downloaded_bytes": 0, "inventory_complete": False,
                   'scan_elapsed_seconds':0.0, 'download_workers':download_workers}
        if retry_episode_id is not None:
            summary.update(reader_probe_episode_id=retry_episode_id, reader_probe_succeeded=False)
        current = None
        metadata_seen=set()
        consecutive_asset_failures = 0
        workers_used = 0

        def pending():
            if history_retry:
                return inventory.pending(free_only, history_retry=history_retry)
            return inventory.pending(free_only)

        def enrich_metadata(series_key,store):
            budget.check()
            metadata_seen.add(series_key)
            job_progress(output,run_id,phase='metadata',series_id=series_key,
                         completed=len(summary['archived_episode_ids']),downloaded_pages=budget.pages,
                         downloaded_bytes=budget.bytes)
            try:
                from .metadata import enrich_with_store
                enrich_with_store(adapter,series_key,store,cover_adapter=budget)
                summary['enriched_series_ids'].append(series_key)
            except (AuthenticationError,NetworkUnavailable,RunLimit,RunCancelled):
                raise
            except ArchiveError as error:
                summary['metadata_unavailable_series'].append({'series_id':series_key,'code':type(error).__name__})
            budget.check()

        def checkpoint(status):
            budget.enter_phase('checkpoint')
            remaining = pending()
            _, asset_wait = inventory.archive_selection(remaining)
            summary.pop('asset_retry_after_seconds', None)
            if status == 'limited' and asset_wait is not None:
                summary['asset_retry_after_seconds'] = asset_wait
            summary['asset_metrics']=metrics.snapshot()
            summary.update(status=status, downloaded_pages=budget.pages, downloaded_bytes=budget.bytes,
                           downloaded_chapters=budget.chapters,
                           downloaded_covers=budget.covers,
                           metadata_unavailable_series_count=len(summary['metadata_unavailable_series']),
                           pending_episode_count=len(remaining),
                           elapsed_seconds=round(time.monotonic() - budget.started, 3),
                           inventory=inventory.status())
            # Omit the current run's unfinished embedded summary to avoid recursion.
            summary["inventory"].pop("last_run", None)
            budget.enter_phase('done')
            summary['phase_ms'] = dict(budget.phase_ms)
            inventory.finish_run(run_id, status, summary)
            atomic_json(output / ".archive-state/last-run.json", summary)
            (output / ".archive-state/last-run.json").chmod(0o600)
            atomic_json(output / ".archive-state/progress.json", {
                "run_id": run_id, "status": status, "completed": len(summary["archived_episode_ids"]),
                "downloaded_pages": budget.pages, "downloaded_chapters": budget.chapters, "downloaded_bytes": budget.bytes})
            (output / ".archive-state/progress.json").chmod(0o600)

        boundary = getattr(adapter, 'batch_boundary', None) if _pipeline else None
        try:
            with capture_headers(), boundary() if callable(boundary) else nullcontext():
                budget.enter_phase('authentication')
                job_progress(output,run_id,phase='authentication')
                from .task_cancellation import started_stop_requested
                if started_stop_requested(output):
                    # Pause came before this run was recorded and left its stop with the task.
                    raise RunCancelled('This import was stopped; completed archives and cached pages are retained.')
                identity = _opening_identity(adapter, inventory, _scan_start)
                inventory.bind_account(identity)
                adapter.expected_account_id = identity
                if getattr(adapter, 'supports_series_seed', False) is True:
                    inventory.enable_series_header_fallback()
                if getattr(adapter, 'supports_novels', False) is True:
                    inventory.enable_novels()
                if getattr(adapter,'supports_expiring_access',False) is True:
                    inventory.enable_temporary_access()
                if report is not None:
                    inventory.ingest_report(report)
                if _refresh is not None:
                    scan_started=time.monotonic()
                    try:refresh_result = _refresh(inventory, budget, run_id)
                    except RunCancelled:raise
                    except RunLimit:
                        # A limit that ends the refresh itself still reports the scan checkpoint it leaves.
                        summary['refresh'] = {'state':'limited',
                                              'remaining_series_count':inventory.status()['scan_remaining_series_count']}
                        raise
                    finally:summary['scan_elapsed_seconds']=round(max(0,time.monotonic()-scan_started),3)
                    if refresh_result is not None:
                        summary['refresh'] = refresh_result
                if _scan_only:
                    summary['scan_only'] = True
                    checkpoint('limited' if refresh_result.get('state') == 'limited' else 'finished')
                    if _scan_start and refresh_result.get('series_checks_completed') and summary['status'] == 'finished':
                        adapter._verified_scan = (_scan_start, inventory.root, getattr(adapter, 'context', None),
                                                  time.monotonic(), identity)
                    return summary
                # A worker owns one browser session, including its short-lived fast readers.
                # A new worker or an interrupted publication must recover from disk again.
                checked = _session is not None and getattr(_session, '_checked_library', None) == output
                if not checked:
                    budget.enter_phase('saved_files')
                    def progress(fields):
                        budget.check()
                        job_progress(output, run_id, **fields)
                    inventory.reconcile(progress=progress)
                    if _session is not None:
                        _session._checked_library = output
                budget.enter_phase('queue')
                candidates = pending()
                if failed_wait:
                    # Lists or series are still to be read: an episode that failed is tried again after them, at
                    # the end of everything, never between this step and what has not been looked at yet.
                    candidates = [row for row in candidates if not failing(row)]
                if free_only:
                    summary['priority_policy']='recent_free'
                    summary['recent_free_candidate_count']=sum(row.get('recent_free_candidate')==1 for row in candidates)
                else:
                    summary['priority_policy']='unlocked_first'
                selected, _ = inventory.archive_selection(candidates, limit)
                # Series an episode failed in, before this step or in it, whose other episodes come after every
                # other series'; and this step's failures in a row that look the same.
                failed_series, failure_streak = inventory.failing_series(), []
                if retry_episode_id is not None:
                    # Recheck the exact refused episode, without inventing an
                    # identity or letting healthy work masquerade as recovery.
                    selected = [row for row in candidates if row['id'] == retry_episode_id]
                if free_only:
                    summary['recent_free_selected_count']=sum(row.get('recent_free_candidate')==1 for row in selected)
                if getattr(adapter, 'supports_series_seed', False) is True:
                    selected_series = {row['series_id'] for row in selected}
                    for row in inventory.watched_series():
                        if row['id'] in selected_series:
                            adapter.seed_series(row['id'], row['title'])
                budget.enter_phase('saving')
                with_store = Store(output, min_free_bytes=min_free_bytes,
                                   cache_journal='wal' if profile == 'fast' else None)
                try:
                    for selected_index, current in enumerate(selected):
                        budget.check()
                        if shutil.disk_usage(output).free < min_free_bytes:
                            raise RunLimit("The configured free disk reserve was reached; its queue is retained.")
                        key = current["id"]
                        if current.get('extras_only'):
                            from .extras_backfill import collect
                            # Exceptions must never turn an already saved archive back into queued work.
                            extra_row, current = current, None
                            job_progress(output, run_id, phase='archive', episode_id=key,
                                         completed=len(summary['archived_episode_ids']),
                                         downloaded_pages=budget.pages, downloaded_bytes=budget.bytes)
                            collect(inventory, adapter, budget, extra_row, free_only)
                            summary['extras_episode_ids'].append(key)
                            continue
                        episode_started = time.monotonic()
                        archived_series=None
                        prepared = False
                        inventory.mark(key, "downloading")
                        print(f"Archiving episode {key}; {len(summary['archived_episode_ids'])} episodes completed in this run.", flush=True)
                        try:
                            if free_only:
                                from .expiry import daily_candidate
                                state = adapter.episode_access(adapter.episode_url(key))
                                access = state['access_state']; expires_at=state.get('access_expires_at')
                                inventory.record_access(key, access, expires_at=expires_at)
                                if not daily_candidate(access,expires_at):
                                    summary['not_free_episode_ids'].append(key)
                                    current = None
                                    continue
                            manifest = adapter.capture_automatic(adapter.episode_url(key))
                            if (manifest.series.platform_id != current["series_id"] or len(manifest.episodes) != 1
                                    or manifest.episodes[0].id != key):
                                raise MetadataError("Captured episode does not match the queued source identities.")
                            episode=manifest.episodes[0]
                            if free_only and not daily_candidate(episode.access,episode.access_expires_at):
                                inventory.record_access(key, episode.access, expires_at=episode.access_expires_at, reader_confirmed=True)
                                summary["not_free_episode_ids"].append(key)
                                current = None
                                continue
                            inventory.record_access(key, episode.access, expires_at=episode.access_expires_at, reader_confirmed=True)
                            from .download_selection import selected as selected_for_download
                            if not selected_for_download(inventory.db, key):
                                inventory.mark(key, 'queued')
                                summary['excluded_episode_ids'].append(key)
                                logging.getLogger('comic_archive.download').info(
                                    'Episode %s: excluded by saved download choices after reader classification; page_assets_requested=false archive_published=false', key)
                                current = None
                                continue
                            if retry_episode_id is not None:
                                summary['reader_probe_succeeded'] = True
                            inventory.mark(key, 'downloading')
                            last_progress = [None]
                            def progress(line, last_progress=last_progress, key=key):
                                now = time.monotonic()
                                force = line.endswith(('archive and JSON saved', 'already archived and verified'))
                                if not force and last_progress[0] is not None and now - last_progress[0] < 0.25:
                                    return
                                last_progress[0] = now
                                print(line, flush=True)
                                atomic_json(output / ".archive-state/progress.json", {
                                    "run_id": run_id, "status": "running", "episode_id": key,
                                    "message": line, "completed": len(summary["archived_episode_ids"]),
                                    "downloaded_pages": budget.pages, "downloaded_bytes": budget.bytes,
                                    'downloaded_chapters':budget.chapters,
                                    'cancellation_supported':True})
                                (output / ".archive-state/progress.json").chmod(0o600)
                            if (_pipeline and selected_index + 1 < len(selected)
                                    and not selected[selected_index + 1].get('extras_only')):
                                units = (len(manifest.episodes[0].pages) if manifest.episodes[0].content_type == 'comic'
                                         else 1 + len(manifest.episodes[0].illustrations))
                                if budget.max_pages is None or budget.pages + units < budget.max_pages:
                                    budget.check()
                                    adapter.prefetch_episode(adapter.episode_url(selected[selected_index + 1]['id']))
                                    prepared = True
                            retry = inventory.db.execute('SELECT failed_page FROM asset_deferrals WHERE episode_id=?',
                                                         (key,)).fetchone()
                            with_store.retry_page = retry[0] if retry else None
                            # Only a page to try on its own needs the episode's images one at a time. The summary
                            # says the most workers an episode of this run had, not the number asked for.
                            workers = 1 if with_store.retry_page is not None else download_workers
                            workers_used = max(workers_used, workers)
                            summary['download_workers'] = workers_used
                            with_store.archive(manifest, budget, progress=progress, download_workers=workers)
                            budget.enter_phase('verification')
                            path = with_store.episode_path(manifest.series, manifest.episodes[0])
                            if verify_episode(path) and not inventory.cloud_archive_matches(path, {'id':key, 'series_id':current['series_id']}):
                                raise ArchiveError("Newly published archive failed verification; repair is required.")
                            inventory.mark(key, "archived", path=path)
                            budget.enter_phase('saving')
                            summary["archived_episode_ids"].append(key)
                            from .extras import save_episode as save_extras
                            try:
                                save_extras(output, inventory.db, budget, manifest.series, manifest.episodes[0])
                            except BaseException:
                                current = None  # The episode itself is saved; only the job stops.
                                raise
                            estimate.record_duration(inventory.db, "save", time.monotonic() - episode_started)
                            archived_series=manifest.series
                            consecutive_asset_failures = 0
                            failure_streak.clear()
                        except AssetReadUnavailable as error:
                            # Only a typed CDN read failure is episode-local. Auth,
                            # metadata, HTTP refusals and rate limits remain holds.
                            if not image_only(error, with_store.retry_page):
                                raise
                            if inventory.mark(key,'queued','asset_read_unavailable', asset_failure=error):
                                # Its last try: held as failed until a later Go, and the queue goes on.
                                summary['set_aside_episode_ids'].append(key)
                                print(f"Episode {key} of series {current['series_id']}: job_failed.", flush=True)
                            summary['deferred_asset_episode_ids'].append(key)
                            consecutive_asset_failures += 1
                            failure = {'episode': key, 'page': error.page_order, 'page_count': error.page_count,
                                       'reason': error.network_failure_code, 'attempts': list(error.attempts)}
                            summary.setdefault('deferred_asset_failures', []).append(failure)
                            print(f'Episode {key}: image read failed after retries; cached pages retained. '
                                  + json.dumps(failure, separators=(',', ':')), flush=True)
                            if (consecutive_asset_failures >= MAX_CONSECUTIVE_ASSET_FAILURES
                                    or len(summary['deferred_asset_episode_ids']) >= MAX_DEFERRED_ASSET_FAILURES):
                                raise
                        except AccessDenied:
                            inventory.record_reader_denial(key)
                            inventory.record_access(key, 'unavailable_or_unverified')
                            inventory.mark(key, "unavailable", "access_denied")
                            summary["unavailable_episode_ids"].append(key)
                            print(f"Episode {key} of series {current['series_id']}: not saved, access_denied.", flush=True)
                        except UnsupportedContent as error:
                            code = getattr(error,'code',None)
                            if not isinstance(code,str) or code not in UNSUPPORTED_REASONS:
                                code = 'content_unsupported'
                            diagnostic = None
                            if code == 'novel_manifest_incomplete':
                                from .novels import novel_diagnostics
                                diagnostic = novel_diagnostics(error)
                            inventory.mark(key, "unsupported", code, novel_failure=diagnostic)
                            summary["unsupported_episode_ids"].append(key)
                            details = ''.join(f' {name}={value}' for name, value in (diagnostic or {}).items())
                            print(f"Episode {key} of series {current['series_id']}: not saved, {code}{details} ({describe(error)}).",
                                  flush=True)
                            if code=='reader_manifest_incomplete':
                                current=None
                                raise MetadataError('Reader manifest is unavailable; this run paused for authorized browser inspection.') from None
                        except ArchiveError as error:
                            # Its own data could not be read or saved: only this episode waits, held as failed, and
                            # the queue goes on. Whatever is about the account, the connection, the site refusing,
                            # the library or the step still stops the step, as does the one episode of a probe.
                            if current is None or retry_episode_id is not None or stops_the_step(error) or not output.is_dir():
                                raise
                            log = logging.getLogger('comic_archive.download')
                            series_key = current['series_id']
                            first = series_key not in failed_series
                            if first:
                                # Only the first failure of a series counts: the rest of a broken series is one
                                # fault, not a run of them.
                                failure = (type(error).__name__, str(error))
                                if failure_streak and failure_streak[-1] != failure:
                                    failure_streak.clear()
                                failure_streak.append(failure)
                                if len(failure_streak) >= MAX_EPISODE_FAILURES_IN_A_ROW:
                                    # The same failure series after series is the site, not the episodes: the
                                    # step stops on it as before, instead of setting episodes aside one by one.
                                    log.info('episode saving stopped: episode=%s series=%s error=%s reason=same_failure_in_a_row count=%s',
                                             key, series_key, type(error).__name__, len(failure_streak))
                                    raise
                            inventory.mark(key, 'failed', 'job_failed', attempted=True, download_failure=error)
                            # A try used up is something the step did: its few tries are not waited between.
                            summary['failed_episode_ids'].append(key)
                            if current['attempts'] + 1 >= MAX_FAILED_ATTEMPTS:
                                # Its last try: held as failed until a later Go.
                                summary['set_aside_episode_ids'] += [key]
                            print(f"Episode {key} of series {series_key}: not saved, job_failed ({describe(error)}).", flush=True)
                            log.warning('episode not saved: episode=%s series=%s error=%s reason=episode_data_unreadable '
                                        'tries=%s tried_again=after_the_rest', key, series_key, type(error).__name__,
                                        current['attempts'] + 1)
                            if first:
                                failed_series.add(series_key)
                                # The episode already being prepared stays next; the reader holds only that one.
                                start = selected_index + (2 if prepared else 1)
                                rest = [row for row in selected[start:]
                                        if not row.get('extras_only') and row['series_id'] == series_key]
                                selected[start:] = [row for row in selected[start:]
                                                    if row.get('extras_only') or row['series_id'] != series_key] + rest
                        current = None
                        if archived_series is not None and getattr(adapter,'supports_series_metadata',False) is True:
                            series_key=archived_series.platform_id or archived_series.id
                            if series_key not in metadata_seen:
                                if not with_store.metadata_ready(archived_series):
                                    enrich_metadata(series_key,with_store)
                                else:
                                    metadata_seen.add(series_key)
                        # Preserve a readable live checkpoint without finishing the run.
                        atomic_json(output / ".archive-state/progress.json", {
                            "run_id": run_id, "status": "running", "completed": len(summary["archived_episode_ids"]),
                            "downloaded_pages": budget.pages, "downloaded_bytes": budget.bytes,
                            'downloaded_chapters':budget.chapters,
                            'cancellation_supported':True})
                    remaining = len(pending())
                    summary["pending_episode_count"] = remaining
                    checkpoint("finished" if remaining == 0 else "limited")
                    return summary
                finally:
                    with_store.close()
        except RunCancelled:
            if current is not None:
                inventory.mark(current['id'],'queued','cancelled')
            checkpoint('cancelled')
            return summary
        except RunLimit:
            if current is not None:
                inventory.mark(current["id"], "queued", "run_limit")
            checkpoint("limited")
            return summary
        except AuthenticationError as error:
            if current is not None:
                inventory.mark(current["id"], "queued", "login_required")
            checkpoint("login_required")
            from .run_receipts import retain_failure_receipt
            retain_failure_receipt(error, summary)
            raise
        except NetworkUnavailable as error:
            if current is not None:
                local_asset_failure=image_only(error, with_store.retry_page)
                if not local_asset_failure or current['id'] not in summary['deferred_asset_episode_ids']:
                    inventory.mark(current['id'],'queued','asset_read_unavailable' if local_asset_failure else 'network_unavailable')
            summary['pause_reason']='network_unavailable'
            from .retry_after import MAX_RETRY_AFTER
            delay = getattr(error, 'retry_after_seconds', None)
            if type(delay) is int and 0 <= delay <= MAX_RETRY_AFTER:
                summary['retry_after_seconds'] = delay
            failure_code=getattr(error,'network_failure_code',None)
            if isinstance(failure_code,str) and failure_code in NETWORK_FAILURE_CODES:
                summary['network_failure_code']=failure_code
            failure=getattr(error,'browser_failure_code',None)
            if isinstance(failure,str) and failure in {'timeout','browser_error'}:summary['browser_failure_code']=failure
            source_status=getattr(error,'source_http_status',None)
            if type(source_status) is int and source_status in {502,503,504}:
                summary['source_http_status']=source_status
            checkpoint('paused')
            return summary
        except NetworkPolicyHold:
            summary['pause_reason'] = 'network_policy'
            checkpoint('paused')
            return summary
        except BaseException as error:
            if not isinstance(error, KeyboardInterrupt) and not output.is_dir():
                # The library folder was renamed, moved or deleted: whatever failed, that is why. The episode is
                # not to blame, and nothing more is saved; the record is open still and goes with the folder.
                if current is not None:
                    inventory.mark(current['id'], 'queued', 'interrupted')
                summary['pause_reason'] = 'library_moved'
                try:
                    checkpoint('paused')
                except OSError:
                    pass  # Its status files cannot be written where the folder was; the record has the run.
                if isinstance(error, LibraryMoved):
                    raise
                raise LibraryMoved() from error
            source_status = getattr(error, 'source_http_status', None)
            if type(source_status) is int and source_status in {403, 429}:
                summary.update(pause_reason='source_refused', source_http_status=source_status)
                from .source_response import source_response_diagnostics
                summary.update(source_response_diagnostics(vars(error)))
                retry_id = getattr(error, 'source_retry_episode_id', None)
                if (source_status == 403 and summary.get('source_response_kind') == 'html'
                        and current is not None and retry_id == current['id']):
                    summary['source_retry_episode_id'] = retry_id
                from .retry_after import MAX_RETRY_AFTER
                delay = getattr(error, 'retry_after_seconds', None)
                if type(delay) is int and 0 <= delay <= MAX_RETRY_AFTER:
                    summary['retry_after_seconds'] = delay
            summary["diagnostic"] = {"exception_class": type(error).__name__, "frames": [
                {"module": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                for frame in traceback.extract_tb(error.__traceback__)
                if Path(frame.filename).suffix == ".py"]}
            if current is not None:
                # A refusal is the site's, not the episode's: it is not counted towards parking the episode. Nor is
                # the failure of the next episode, which the reader had begun, counted against this one.
                code = ("interrupted" if isinstance(error, KeyboardInterrupt)
                        else "source_refused" if summary.get('pause_reason') == 'source_refused'
                        else "interrupted" if getattr(error, 'prepared_episode_failure', False) is True
                        else "job_failed")
                # Only a failure of the episode's own counts: a start that Pause, a limit, an outage or a refusal
                # cut short says nothing against the episode.
                inventory.mark(current["id"], "queued" if code == "interrupted" else "failed", code,
                               attempted=code == "job_failed",
                               download_failure=error if code == 'job_failed' else None)
                print(f"Episode {current['id']} of series {current['series_id']}: {code}.", flush=True)
            print(f'This step stopped: {describe(error)}.', flush=True)
            checkpoint("interrupted" if isinstance(error, KeyboardInterrupt) else "paused")
            from .run_receipts import retain_failure_receipt
            retain_failure_receipt(error, summary)
            raise
        finally:
            # A failed publication might have reached disk without a durable row.
            if _session is not None and summary['status'] in ('running', 'interrupted', 'paused'):
                _session._checked_library = None
            adapter.cancel_check=previous_cancel_check
            adapter.asset_metrics=previous_asset_metrics
            if isinstance(assets,Transport):assets.metrics=previous_transport_metrics


def sync(adapter, output=Path("Library"), report=None, categories=None, include_history=False,history_pages=100,history_resume=False,scan_limit=None,refresh_lists=True,scan_only=False,metadata_speed='normal', history_round=None, all_series=False, catalog_round=None, history_retry=None, scan_start=None, **options):
    """Refresh observed lists and watched series, reserving time to archive.

    Mixed runs reserve half their time for saving. Bounded Tapas series tasks
    publish each group after verifying its account. Later runs continue from
    the last verified group. Each reader still needs fresh authorization.
    """
    from .discovery import CATEGORIES
    if type(scan_only) is not bool:
        raise ArchiveError('Scan-only mode must be an explicit boolean.')
    if type(all_series) is not bool or all_series and not scan_only:
        raise ArchiveError('Reading all series requires metadata-only mode.')
    from .fast_import import validate_speed, FAST_METADATA_INTERVAL, relative_policy
    validate_speed(metadata_speed)
    if metadata_speed != 'normal' and not scan_only:
        raise ArchiveError('Named metadata pacing requires scan-only mode.')
    if type(refresh_lists) is not bool or (not refresh_lists and (categories is not None or include_history)):
        raise ArchiveError('Watched-only sync cannot also request reading-list categories or account history.')
    if type(include_history) is not bool or type(history_resume) is not bool or (history_resume and not include_history):
        raise ArchiveError('History discovery must be an explicit boolean.')
    if history_round is not None and (not isinstance(history_round, str) or not history_round or len(history_round) > 100 or include_history):
        raise ArchiveError('Durable purchase discovery needs a bounded round identity and cannot use the exploratory history reader.')
    if type(history_pages) is not int or not 1 <= history_pages <= 500:
        raise ArchiveError('History page limit must be from 1 to 500.')
    if scan_limit is not None and (type(scan_limit) is not int or scan_limit < 1):
        raise ArchiveError('Series scan limit must be a positive integer.')
    bounded = scan_only and not refresh_lists and scan_limit is not None and scan_limit <= 10
    if scan_start is not None and (not bounded or not isinstance(scan_start, str) or not 0 < len(scan_start) <= 100):
        raise ArchiveError('A scan start requires a bounded series-only task.')
    batched = bounded and callable(getattr(type(adapter), 'inspect_batch_series', None))
    provider = getattr(adapter, 'site', None)
    defaults = provider.lists if isinstance(provider, sites.Site) else CATEGORIES
    categories = list(defaults) if categories is None else categories
    if (not isinstance(categories, (list, tuple)) or not categories or
            any(not isinstance(c, str) or c not in sites.LISTS for c in categories)
            or len(set(categories)) != len(categories)):
        raise ArchiveError("Use distinct account lists of the site.")
    if catalog_round is not None and (not isinstance(catalog_round, str) or not 0 < len(catalog_round) <= 100
                                      or categories != ['public_catalog'] or not refresh_lists):
        raise ArchiveError('A catalog checkpoint requires a single Tapas catalog step.')
    scan_counts = {'series_checks_completed':0,'successful_series_checks':0,
                   'held_series_checks':0,'series_check_target_count':0}
    reading_lists = []
    purchase_check = {}
    history_skipped = []
    # Give the account lists their normal short turns. Once they are in, keep
    # Tapas's sequential pager moving across bounded, cancellable tasks.
    history_first = bounded or catalog_round is not None
    def reconcile_history(inventory, budget, run_id):
        from . import series_scope
        if history_round is not None:
            budget.enter_phase('history')
            from .purchase_history import reconcile
            job_progress(inventory.root, run_id, phase='purchase_history')
            try:
                def progress(current, target):
                    job_progress(inventory.root, run_id, phase='purchase_history',
                                 history_replayed=current, history_target=target)
                pages = 10 if history_retry or history_first or series_scope.purchases_only(inventory.db) else 1
                purchase_check.update(reconcile(adapter, inventory, history_round, budget.check, pages=pages,
                                                links=10, retry=history_retry, progress=progress))
            except ArchiveError as error:
                # A purchase-history page the site answered with an error must not keep the lists and the series
                # from being read. It stays pending, so every later step of the round asks for it again.
                status = getattr(error, 'source_http_status', None)
                if (isinstance(error, (AuthenticationError, RunLimit, NetworkUnavailable))
                        or type(status) is not int or status in {401, 403, 429}):
                    raise
                logging.getLogger('comic_archive.download').info('purchase history: read=skipped http=%s', status)
                history_skipped.append(error)

    def refresh_inventory(inventory, budget, run_id):
        from . import series_scope
        if isinstance(provider, sites.Site):
            series_scope.remember_site(inventory.db, provider)
        # Give the first history page the same exact card matches as later pages.
        # Catalog scheduling still needs the history checkpoint before it picks work.
        lists_first = (refresh_lists and 'subscribed' in categories
                       and 'public_catalog' not in categories and not history_retry)
        if not lists_first:
            reconcile_history(inventory, budget, run_id)
        if include_history:
            budget.enter_phase('history')
            budget.check()
            job_progress(inventory.root,run_id,phase='history')
            def history_checkpoint(value):
                budget.check()
                validated_history_links(value['content_links'])
                path=inventory.root/'.archive-state/history.json'
                atomic_json(path,{'schema_version':1,'document_type':'tapas_transaction_discovery',
                    'source':'tapas','account_inventory_complete':False,'pages':value.get('pages',[]),
                    'content_links':value['content_links'],'state':'running'})
                path.chmod(0o600)
                job_progress(inventory.root,run_id,phase='history',history_page_count=len(value.get('pages',[])),
                             observed_history_series_count=len(value['content_links']))
            history_options = {'max_pages':history_pages,'on_page':history_checkpoint}
            if history_resume:
                history_options['resume'] = True
            history = adapter.inspect_transaction_history(**history_options)
            if history.get('authenticated') is not True:
                raise AuthenticationError('Account history authentication was not verified.')
            validated_history_links(history['content_links'])
            snapshot=inventory.root/'.archive-state/history.json'
            atomic_json(snapshot,{'schema_version':1,'document_type':'tapas_transaction_discovery',
                'source':'tapas','account_inventory_complete':False,'pages':history.get('pages',[]),
                'content_links':history['content_links'],'blocker':history.get('blocker'),
                'unresolved_episode_links':[u for u in history['content_links'] if '/episode/' in u]})
            snapshot.chmod(0o600)
            for url in history['content_links']:
                budget.check()
                match = re.fullmatch(r'/series/([A-Za-z0-9_-]{1,100})(?:/info)?',urlsplit(url).path)
                if '/episode/' in url:
                    continue  # Retain the explicit association gap in the snapshot.
                if not match or urlsplit(url).hostname!='tapas.io' or urlsplit(url).scheme!='https':
                    raise MetadataError('History returned an unexpected content link.')
                job_progress(inventory.root,run_id,phase='history_series',source_slug=match[1])
                identity = inventory.known_series_link(url) or adapter.series_identity(match[1])
                inventory.observe(identity['source_series_id'],identity['title'],[],'transaction_history')
                inventory.remember_series_link(url,identity['source_series_id'])
        priority_candidates = None
        if refresh_lists:
            budget.enter_phase('lists')
        for category in (categories if refresh_lists else []):
            budget.check()
            job_progress(inventory.root,run_id,phase='account_list',category=category)
            if category == 'public_catalog':
                from . import download_selection, tapas_catalog
                if provider != sites.DEFAULT:
                    raise ArchiveError('Public catalog discovery requires Tapas.')
                from .purchase_history import pending as history_pending
                scope = catalog_round or run_id
                free = download_selection.read(inventory.db)['free']
                if catalog_round and free:
                    priority_candidates = tapas_catalog.account_candidates(inventory, scope, all_series)
                if free and not priority_candidates and not history_pending(inventory):
                    if priority_candidates is not None:
                        with inventory.db:
                            inventory.db.execute("INSERT OR REPLACE INTO settings VALUES ('catalog_account_checked',?)", (scope,))
                    priority_candidates = None
                    reading_lists.append(tapas_catalog.reconcile(adapter, inventory, scope, budget.check))
                else:
                    reading_lists.append(dict(category=category, catalog_pending=True, complete=False, observed_series_count=0))
                continue
            library_series = set()
            library_page_count = 0
            resolved_cards = {}
            def observe_card(item, category=category, resolved_cards=resolved_cards):
                key, url, title = item.get('source_series_id'), item.get('source_url'), item['title']
                if provider == sites.DEFAULT and isinstance(url, str):
                    from . import tapas_catalog
                    match = tapas_catalog.SERIES.fullmatch(url.removesuffix('/info'))
                    if key is None and match:
                        if url not in resolved_cards:
                            budget.check()
                            try:
                                resolved_cards[url] = adapter.series_identity(match[1])
                            except ArchiveError as error:
                                if stops_the_step(error):
                                    raise
                                resolved_cards[url] = {}
                        key = resolved_cards[url].get('source_series_id')
                        title = resolved_cards[url].get('title', title)
                    if key is not None:
                        tapas_catalog.remember_list_link(inventory.db, history_round, url, key)
                if key is not None:
                    inventory.observe(key, title, [], category)
                return key
            def library_checkpoint(value, category=category, library_series=library_series, observe_card=observe_card):
                nonlocal library_page_count
                if value.get('authenticated') is not True or value.get('membership_verified') is not True or value.get('scope')!=category:
                    raise MetadataError('The account reading-list checkpoint scope was not verified.')
                for item in value['series']:
                    key = observe_card(item)
                    if key is not None:
                        library_series.add(key)
                library_page_count += 1
                job_progress(inventory.root,run_id,phase='account_list',category=category,
                             reading_list_page_count=library_page_count,
                             observed_library_series_count=len(library_series))
                budget.check()
            observed = set()
            for attempt in range(2):
                if getattr(adapter,'supports_library_checkpoint',False) is True:
                    library = adapter.inspect_library(category=category,on_page=library_checkpoint)
                else:
                    library = adapter.inspect_library(category=category)
                if (category in ('free_episodes', 'wait_until_free') and library.get('unavailable_filter') == category
                        and library.get('authenticated') is True and library.get('complete') is False
                        and library.get('series') == [] and not library.get('pages')):
                    # The signed-in Library had no usable control. Keep its missing source visible
                    # and continue to independent sources, without accepting any unverified cards.
                    complete = False
                    break
                if library.get("authenticated") is not True or library.get("membership_verified") is not True or library.get("scope") != category:
                    raise MetadataError("The account reading-list scope was not verified.")
                complete = library.get('complete') is True
                for item in library["series"]:
                    key = observe_card(item)
                    observed.add(key or item.get('source_url'))
                    if key is None:
                        complete = False
                # Repeated titles at a page boundary can push an unseen series onto
                # a page already read. Keep both passes' finds and retry only once.
                if (attempt or complete or library.get('boundary_observed') is not True
                        or not library.get('duplicate_series_on_later_pages')):
                    break
                budget.check()
            reading_lists.append({'category': category,
                                  'boundary_observed': library.get('boundary_observed') is True,
                                  'complete': complete,
                                  'observed_series_count': len(observed)})
        if lists_first:
            reconcile_history(inventory, budget, run_id)
        # A refused page must still let independent series work through.
        if (scan_only and purchase_check.get('status') == 'pending'
                and (purchase_check.get('pages_read') or purchase_check.get('links_processed'))):
            return
        budget.enter_phase('series')
        if history_retry:
            from .purchase_history import retry_series
            priority_candidates = retry_series(inventory, list_only=all_series)
        candidates = (inventory.scan_candidates(scan_limit, all_series=all_series) if priority_candidates is None
                      else priority_candidates[:scan_limit])
        scan_counts['series_check_target_count'] = len(candidates)
        if candidates and batched:
            with _series_batch(adapter, inventory, budget, scan_counts):
                scan_series(inventory, budget, run_id, candidates, adapter.inspect_batch_series)
        elif candidates:
            scan_series(inventory, budget, run_id, candidates, adapter.inspect_series)
        if history_skipped and not reading_lists and not scan_counts['series_checks_completed']:
            # Nothing else was left for this step to do, so the page's own error is the step's.
            raise history_skipped[0]
        from .purchase_history import pending as history_pending
        if not history_retry and not history_pending(inventory) and not any(r.get('catalog_pending') for r in reading_lists):
            inventory.finish_scan_cycle(all_series=all_series)

    def scan_series(inventory, budget, run_id, candidates, inspect):
        from . import tapas_catalog
        log = logging.getLogger('comic_archive.download')
        seeds = getattr(adapter, 'supports_series_seed', False) is True
        use_cards = batched and seeds and history_round and not history_retry and provider == sites.DEFAULT
        reused_headers = 0
        set_aside_streak = []
        def series_checkpoint(series_id, held=False):
            if history_retry:
                with inventory.series_write():
                    inventory.db.execute('UPDATE history_retry_series SET checked=1 WHERE id=?', (series_id,))
            if not held:
                estimate.record_duration(inventory.db, "check", time.monotonic() - check_started, commit=not batched)
                set_aside_streak.clear()
            scan_counts['series_checks_completed'] += 1
            scan_counts['held_series_checks' if held else 'successful_series_checks'] += 1
            job_progress(inventory.root,run_id,phase='scan',series_id=series_id,**scan_counts)
        def download_ready():
            # The controller drains candidates before its next series step.
            # End the batch early to verify and publish these candidates, including partial lists.
            ready = scan_only and not all_series and not refresh_lists and inventory.has_selected_pending()
            if ready:
                logging.getLogger('comic_archive.download').info(
                    'scan yield: reason=download_candidates_ready checked=%s target=%s held=%s',
                    scan_counts['series_checks_completed'], scan_counts['series_check_target_count'],
                    scan_counts['held_series_checks'])
            return ready
        def set_aside(series_id, error):
            if stops_the_step(error):
                log.info('series check stopped: series=%s error=%s', series_id, type(error).__name__)
                raise error
            failure = (type(error).__name__, str(error))
            if set_aside_streak and set_aside_streak[-1][0] != failure:
                set_aside_streak.clear()
            set_aside_streak.append((failure, series_id))
            if len(set_aside_streak) >= MAX_SERIES_SET_ASIDE_IN_A_ROW:
                # The same failure series after series is the site, not the series: stop as before, and take back
                # the set-asides it made, or each later step would set aside a few more and hide the fault.
                inventory.forget_series_set_aside([key for _, key in set_aside_streak[:-1]])
                log.info('series check stopped: series=%s error=%s reason=same_failure_in_a_row count=%s',
                         series_id, type(error).__name__, len(set_aside_streak))
                raise error
            inventory.record_series_set_aside(series_id)
            log.warning('series set aside: series=%s error=%s reason=series_data_unreadable checked_again=after_the_rest',
                        series_id, type(error).__name__)
            series_checkpoint(series_id, held=True)
        for series in candidates:
            # Leave time for the closing check on slow connections or unusually long series.
            if batched and scan_counts['series_checks_completed'] and budget.close_batch():
                break
            budget.check()
            check_started = time.monotonic()
            job_progress(inventory.root,run_id,phase='scan',series_id=series['id'],**scan_counts)
            try:
                if seeds and series['title'].strip():
                    adapter.seed_series(series['id'], series['title'])
                extra={'comic_only':True} if (getattr(adapter,'supports_comic_series_classification',False) is True
                        and getattr(adapter,'supports_novels',False) is not True) else {}
                if (use_cards and not extra
                        and tapas_catalog.has_list_identity(inventory.db, history_round, series['id'], series['title'])):
                    extra['use_list_title'] = True
                    reused_headers += 1
                inspected = inspect(series["id"], strict_order=False,**extra)
            except EpisodeCountMismatch as error:
                if error.series_id!=series['id']:
                    logging.getLogger('comic_archive.download').info(
                        'series check stopped: series=%s error=%s', series['id'], type(error).__name__)
                    raise MetadataError('The pagination gap does not match the requested series.') from None
                retain_partial_series(inventory,error)
                settled=inventory.record_scan_gap(series['id'],error.observed_count,error.reported_count)
                series_checkpoint(series['id'],held=not settled)
                if download_ready():
                    break
                continue
            except MetadataError as error:
                status=getattr(error,'source_http_status',None)
                if (type(status) is not int or status not in {404,410}
                        or getattr(error,'source_series_id',None)!=series['id']
                        or getattr(error,'source_route',None) not in {f"/series/{series['id']}", f"/series/{series['id']}/episodes"}):
                    set_aside(series['id'], error)
                    continue
                inventory.record_series_unavailable(series['id'],status)
                series_checkpoint(series['id'],held=True)
                continue
            except ArchiveError as error:
                # The log names the series, so that one odd series can be told from a wider fault.
                set_aside(series['id'], error)
                continue
            if inspected.get('episode_enumeration_skipped') is True:
                flags=inspected.get('series_content_flags')
                if (inspected.get('authenticated') is not True or inspected.get('complete') is not False
                        or inspected.get('source_series_id')!=series['id'] or inspected.get('episodes')!=[]
                        or inspected.get('unsupported_series_reason')!='novel'
                        or not isinstance(flags,dict) or flags.get('book') is not True or flags.get('comic') is not False):
                    raise MetadataError('The skipped content classification does not match the watched series.')
                inventory.record_novel_series_hold(series['id'])
                series_checkpoint(series['id'],held=True)
                continue
            if inspected.get("authenticated") is not True:
                if batched:
                    raise AuthenticationError('The account could not be verified while checking series.')
                raise MetadataError("Watched series refresh is incomplete or inconsistent.")
            try:
                if inspected.get("complete") is not True or inspected.get("source_series_id") != series["id"]:
                    raise MetadataError("Watched series refresh is incomplete or inconsistent.")
                inventory.observe(series["id"], inspected["title"], inspected["episodes"], "sync")
            except MetadataError as error:
                set_aside(series['id'], error)
                continue
            inventory.record_series_scan(series['id'])
            series_checkpoint(series['id'])
            if download_ready():
                break

        if reused_headers:
            log.info('series batch: list_headers_reused=%s', reused_headers)

    def refresh(inventory, budget, run_id):
        # Establish the persistent cycle before list pagination can exhaust
        # its window; newly observed series then contribute to remaining work.
        budget.enter_phase('index')
        if not history_retry and (all_series or not inventory.db.execute(
                "SELECT 1 FROM settings WHERE key='completion_retry'").fetchone()):
            inventory.begin_scan_cycle()
        history_pages_before = 0
        if history_round is not None:
            from .purchase_history import state as history_state
            before = history_state(inventory)
            if before.get('round') == history_round:
                history_pages_before = before['pages']
        deadline = adapter.deadline
        scan_seconds = budget.max_seconds if scan_only else (budget.max_seconds / 2 if budget.max_seconds is not None else None)
        scan_deadline = budget.started + scan_seconds if scan_seconds is not None else None

        class MetadataBudget:
            enter_phase = budget.enter_phase
            def close_batch(self):
                return scan_seconds is not None and time.monotonic() - budget.started >= scan_seconds / 2

            def check(self):
                budget.check()
                if scan_deadline is not None and time.monotonic() >= scan_deadline:
                    raise RunLimit('The metadata window ended; retaining its scan checkpoint for the next run.')

        adapter.deadline = scan_deadline
        result = {'state': 'finished', 'lists_refreshed':refresh_lists,
                  'reading_lists': reading_lists,
                  'time_budget_seconds': scan_seconds}
        try:
            refresh_inventory(inventory, MetadataBudget(), run_id)
        except RunLimit:
            # Only the elapsed metadata window permits continuing. A real
            # overall limit or another premature limit keeps the job stopped.
            budget.check()
            if scan_deadline is None or time.monotonic() < scan_deadline:
                raise
            result['state'] = 'limited'
        finally:
            adapter.deadline = deadline
            if history_round is not None:
                from .purchase_history import summary as history_summary
                kept = history_summary(inventory)
                kept['pages_read'] = max(0, kept.get('pages', 0) - history_pages_before)
                purchase_check.update(kept)
        budget.enter_phase('index')
        scan_status=inventory.status(all_series=all_series)
        result.update(scan_counts)
        if purchase_check:
            result['purchase_history'] = purchase_check
        result['remaining_series_count'] = scan_status['scan_remaining_series_count']
        result['series_scan_gaps']=scan_status['series_scan_gaps']
        if result['series_scan_gaps'] and result['state']=='finished':
            result['state']='partial'
        if result['state'] == 'finished' and result['remaining_series_count']:
            result['state'] = 'partial'
        return result
    previous = getattr(adapter, 'metadata_interval', 1.0)
    adapter.metadata_interval = (FAST_METADATA_INTERVAL if metadata_speed == 'fast' else
                                 relative_policy(metadata_speed)['metadata_interval'] if metadata_speed != 'normal' else 1.0)
    from .transport import Transport
    transport = getattr(adapter, 'transport', None)
    previous_interval = getattr(transport, 'interval', None)
    if metadata_speed in ('medium', 'slow') and isinstance(transport, Transport):
        transport.interval = relative_policy(metadata_speed)['metadata_interval']
    try:
        if history_retry:
            options['history_retry'] = history_retry
        if batched and scan_start:
            options['_scan_start'] = scan_start
        return archive_discovered(adapter, output, report, _refresh=refresh, _scan_only=scan_only, **options)
    finally:
        adapter.metadata_interval = previous
        if metadata_speed in ('medium', 'slow') and isinstance(transport, Transport):
            transport.interval = previous_interval


