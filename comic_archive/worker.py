"""The desktop app's background downloader, fed through a private filesystem queue.

The app starts it as `python -m comic_archive browser-worker`. Operations are
fixed; arbitrary code/URLs are not accepted. Automatic archives verify access;
discovery never unlocks episodes.
"""
import json
import re
import time
import traceback
import os
import secrets
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
WORKER_VERSION = 87
ADMISSION_WAIT_SECONDS = 10
from pathlib import Path
from . import sites
from .adapters.tapas import TapasAdapter
from .archive import atomic_json, directory
from .models import ArchiveError, identifier
from .osdep import linked
from .errors import AuthenticationError
from .support_log import describe
from .state_paths import queue_directory_identity
from .queue_directory import open_queue


def status_fields(value):
    return value | {"worker_version": WORKER_VERSION, "updated_at": datetime.now(timezone.utc).isoformat()}


def private_json(path, value):
    if path.name == "status.json" and path.parent.name == "worker" and isinstance(value, dict):
        value = status_fields(value)
    atomic_json(path, value)
    path.chmod(0o600)


def discard_request(queue, name):
    """Remove one consumed request file; a file that cannot be removed must not stop the worker.

    A request left behind is retried after the next restart, where its published response
    (when one exists) has the worker remove it again instead of repeating the task.
    """
    try:
        queue.unlink(name)
    except OSError:
        print(f"Could not remove worker request {name}; it is retried after the next restart.", flush=True)


def execute(adapter, request, *, fast_session=None, audit_progress=None, library=None):
    """Run one task. The worker names its library folder; a caller that names none means the one in the
    folder it runs from."""
    try:
        return _execute(adapter, request, fast_session=fast_session, audit_progress=audit_progress,
                        library=Path('Library') if library is None else library)
    except ArchiveError:
        raise
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        local = [f for f in frames if 'comic_archive' in Path(f.filename).parts]
        locations = ", ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in (local[-4:] or frames[-2:]))
        failure = ArchiveError(f"Worker task failed ({type(error).__name__}; {locations}); credential details are suppressed.")
        from .run_receipts import carry_failure_receipt
        carry_failure_receipt(error, failure)
        raise failure from None


def _execute(adapter, request, *, fast_session=None, upload_first=True, audit_progress=None, library=Path('Library')):
    adapter.deadline = None
    operation = request.get("operation")
    args = request.get("args", {})
    if not isinstance(args, dict):
        raise ArchiveError("Worker task arguments must be an object.")
    if operation in {'cloud_test', 'cloud_cleanup'}:
        from .cloud import validate_test_action, smoke_test, cleanup_test
        validate_test_action(operation, args)
        if operation == 'cloud_test':
            options = {'episodes': 2}
            from .cloud import STREAM_PROVIDERS
            if args['provider'] in STREAM_PROVIDERS:
                options['stream'] = True
            return smoke_test(library, args['provider'], **options)
        return cleanup_test(library, args['test_id'])
    if operation == 'cloud_upload':
        if args:
            raise ArchiveError('Cloud upload accepts no paths or authentication options.')
        from .cloud import upload_pending
        return upload_pending(library, limit=3)
    if operation == 'audit_account':
        if args:
            raise ArchiveError('Account audits accept no paths or source options.')
        # Keep the queue operation compatible with existing controller records;
        # automatic completion no longer runs the explicit full-file audit.
        from .audit import check_completion
        return check_completion(library)
    if operation in {"archive_discovered", "sync"}:
        all_series = args.get('all_series', False)
        if type(all_series) is not bool or all_series and (operation != 'sync' or args.get('scan_only') is not True):
            raise ArchiveError('Reading all series requires metadata-only mode.')
        if upload_first and not all_series:
            from .cloud import upload_pending
            from .network import NetworkPolicyHold
            from .cloud_errors import safe_code
            try:
                upload_pending(library, limit=10)
                held = None
            except NetworkPolicyHold:
                # The job meets the same connection rule and pauses for it with a receipt of its own.
                return _execute(adapter, request, fast_session=fast_session, upload_first=False, library=library)
            except (ArchiveError, OSError) as error:
                held = safe_code(error)
            if held:
                # A stuck upload, an expired sign-in or a full cloud must not stop saving here; the result says why.
                result = _execute(adapter, request, fast_session=fast_session, upload_first=False, library=library)
                return result | {'cloud_upload_error_code': held} if isinstance(result, dict) else result
        allowed = {"limit", "max_pages", "max_bytes", "max_seconds", "free_only",'request_interval', 'download_workers'}
        from .purchase_history import validate_retry
        validate_retry(args, operation)
        allowed.add('history_retry')
        if operation == 'archive_discovered':
            allowed.add('retry_episode_id')
            allowed.add('failed_wait')
            if type(args.get('failed_wait', False)) is not bool:
                raise ArchiveError('Leaving failed episodes for later is a yes or a no.')
            retry_id = args.get('retry_episode_id')
            if retry_id is not None and (not isinstance(retry_id, str)
                    or not re.fullmatch(r'[1-9][0-9]{0,19}', retry_id) or args.get('limit') != 1):
                raise ArchiveError('Reader recovery probes require one numeric episode identity.')
        from .fast_import import FAST_OPERATIONS, FastImportAdapter, fast_options, validate_speed
        speed = validate_speed(args.get('speed', 'normal'))
        if operation in FAST_OPERATIONS:
            allowed.add('speed')
        elif speed != 'normal' or 'speed' in args:
            raise ArchiveError('Fast imports save known or chosen series; refresh the collection first.')
        if operation == "sync":
            allowed.add('metadata_speed')
            allowed.add('scan_only')
            allowed.add('all_series')
            allowed.add("categories")
            allowed.add('refresh_lists')
            allowed.add('include_history')
            allowed.add('history_pages')
            allowed.add('history_resume')
            allowed.add('history_round')
            allowed.add('catalog_round')
            allowed.add('scan_limit')
        if set(args) - allowed or type(args.get("free_only", False)) is not bool:
            raise ArchiveError("Archive jobs accept only fixed limits, a free-only boolean and sync reading-list categories.")
        from .jobs import archive_discovered, sync
        options = {key: value for key, value in args.items() if key != "categories"}
        options.pop('speed', None)
        interval=options.pop('request_interval',getattr(adapter,'interval',1.0))
        from .downloads import validate_request_interval
        validate_request_interval(interval)
        from .downloads import validate_download_workers
        validate_download_workers(options.get('download_workers', 1))
        # The faster engine is Tapas's own; another site's reader saves at its normal pace.
        other_site = isinstance(getattr(adapter, 'site', None), sites.Site) and adapter.site != sites.DEFAULT
        if speed == 'fast' and not other_site:
            if fast_session is not None:
                with fast_session.batch() as fast:
                    return archive_discovered(fast, library, _discovery_report(library), **fast_options(options))
            session = getattr(adapter, 'session', None)
            with FastImportAdapter(session, getattr(adapter, 'preferred_browser', 'auto'),
                                   headless=getattr(adapter, 'headless', False)) as fast:
                return archive_discovered(fast, library, _discovery_report(library), **fast_options(options))
        with paced_adapter(adapter, speed, interval, other_site, options):
            if operation == "sync":
                return sync(adapter, library, _discovery_report(library), args.get("categories"), **options)
            return archive_discovered(adapter, library, _discovery_report(library), **options)

    raise ArchiveError("Worker accepts only fixed archive, account audit and cloud tasks.")


@contextmanager
def paced_adapter(adapter, speed, interval, other_site, options):
    """Fixed named policies, including the ordinary Android HTTP/browser reader.

    Queue arguments have already passed normal caps. Only these internal
    policies may expand them. Every override is restored even after a refusal.
    """
    from .fast_import import relative_policy
    from .transport import Transport
    absent = object()
    previous = {key: getattr(adapter, key, absent) for key in ('interval', 'download_profile', 'metadata_interval')}
    transport = getattr(adapter, 'transport', None)
    old_image_interval = getattr(transport, 'image_interval', absent)
    try:
        adapter.interval = interval
        if speed != 'normal':
            policy = relative_policy(speed, other_site=other_site)
            options['download_workers'] = policy['download_workers']
            adapter.download_profile = 'fast'
            if other_site:
                transport.image_interval = policy['image_interval']
                if speed != 'fast':  # Fast retains the existing metadata pace.
                    adapter.interval = policy['metadata_interval']
            else:
                adapter.metadata_interval = policy['metadata_interval']
                adapter.interval = policy['image_interval']
                if isinstance(transport, Transport):
                    # The ordinary native reader shares one canonical client.
                    adapter.interval = policy['metadata_interval']
                    transport.image_interval = policy['image_interval']
        yield
    finally:
        for key, value in previous.items():
            if value is absent:
                if hasattr(adapter, key):
                    delattr(adapter, key)
            else:
                setattr(adapter, key, value)
        if transport is not None and old_image_interval is not absent:
            transport.image_interval = old_image_interval


def _discovery_report(library=Path('Library')):
    path = library / 'discovery.json'
    # A new user's inventory does not require a legacy discovery report.
    # Existing and unsafe paths still go through the importer validation.
    return path if path.exists() or path.is_symlink() else None


@contextmanager
def admission(session):
    """The admission lock, waited for: a stop request holds it for a moment, and that must not fail the task."""
    from .errors import LibraryBusy
    from .task_cancellation import admission_lock
    deadline=time.monotonic()+ADMISSION_WAIT_SECONDS
    while True:
        try:
            lock=admission_lock(session)
            lock.__enter__()
            break
        except LibraryBusy:
            if time.monotonic()>=deadline:raise
            time.sleep(.05)
    try:
        yield
    finally:
        lock.__exit__(None,None,None)


def reader(site):
    """The class that reads one site's pages for the downloader."""
    if site.key == sites.DEFAULT.key:
        return TapasAdapter
    if site.key == 'webtoon':
        from .adapters.webtoon import WebtoonAdapter
        return WebtoonAdapter
    if site.key == 'tappytoon':
        from .adapters.tappytoon import TappytoonAdapter
        return TappytoonAdapter
    raise ArchiveError(f'Saving from {site.name} is not available yet.')


def run_worker(session, preferred="firefox", headless=False, interval=1.0, adapter_factory=None,
               fast_session_factory=None):
    from .locking import LibraryLock
    from .archive_paths import kept
    # Nothing is made, read or removed through a folder that leads somewhere else.
    if any(linked(Path(session)/name) for name in ('','worker','worker/requests','worker/responses')):
        raise ArchiveError('A folder the worker reads its tasks from is a link; the worker does not start.')
    # One process consumes each private queue; separate user workers remain independent.
    session = Path(session).absolute()
    directory(session, mode=0o700)
    session_identity = queue_directory_identity(session)
    with open_queue(session, session_identity) as queue:
        root, root_identity = queue.directory('worker')
    # The site's folder holds the library and this queue; if it moves, the worker stops rather than make it again.
    with kept(session.parent), _runtime_lock(LibraryLock(root/'.runtime')):
        return _run_worker(session, preferred, headless, interval, adapter_factory, fast_session_factory,
                           identities={session: session_identity, root: root_identity})


@contextmanager
def _runtime_lock(lock, wait=1.0):
    # A status check takes the runtime lock for an instant to see whether a worker holds it.
    # Only a lock still taken after a short wait is another worker.
    from .errors import LibraryBusy
    deadline = time.monotonic() + wait
    while True:
        try:
            lock.__enter__()
            break
        except LibraryBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        yield lock
    finally:
        lock.__exit__(None, None, None)


@contextmanager
def _embedded_reader(factory):
    # Constructor ownership does not run __enter__: that performs authentication
    # on HTTP readers, whereas held startup must make no source request.
    adapter = factory()
    problem = None
    try:
        yield adapter
    except BaseException as error:
        problem = error
        raise
    finally:
        close = getattr(adapter, 'close', None)
        if not callable(close):
            close = getattr(getattr(adapter, 'transport', None), 'close', None)
        if callable(close):
            try:
                close()
            except Exception:
                if problem is None:
                    raise


class _EmbeddedFastUnavailable:
    def batch(self):
        raise ArchiveError('The native Fast reader is unavailable. Choose Medium or Slow, or update Android System WebView.')


def controller_ticks():
    """The download controllers the worker ticks between tasks, by name, in the order they run."""
    from .download_control import worker_tick
    return (('download', worker_tick),)


def _run_worker(session, preferred="firefox", headless=False, interval=1.0, adapter_factory=None,
                fast_session_factory=None, *, identities):
    root = session / "worker"
    for folder, identity in identities.items():
        if queue_directory_identity(folder) != identity:
            raise ArchiveError('The worker queue changed during startup.')
    with ExitStack() as queues:
        control = queues.enter_context(open_queue(root, identities[root], private=True))
        requests, request_identity = control.directory('requests')
        responses, response_identity = control.directory('responses')
        identities.update({requests: request_identity, responses: response_identity})
        pending = queues.enter_context(open_queue(requests, request_identity, private=True))
        results = queues.enter_context(open_queue(responses, response_identity, private=True))
        return _serve_worker(session, preferred, headless, interval, adapter_factory, fast_session_factory,
                             identities, control, pending, results)


def _serve_worker(session, preferred, headless, interval, adapter_factory, fast_session_factory,
                  identities, control, pending, results):
    place = session.parent
    # Several workers can share one process without sharing a current directory.
    library = place / 'Library'
    worker_id = secrets.token_hex(16)
    worker_fields = {"worker_version": WORKER_VERSION, "worker_id": worker_id,
                     "headless": headless, "pid": os.getpid()}
    startup_complete = False
    last_error = None
    queue_changed = False

    def moved():
        nonlocal queue_changed
        if queue_changed:
            return True
        if not place.is_dir():
            print('The library folder was renamed, moved or deleted; the worker stops.', flush=True)
            queue_changed = True
        elif any(linked(folder) for folder in identities):
            print('A folder the worker reads its tasks from became a link; the worker stops.', flush=True)
            queue_changed = True
        else:
            try:
                queue_changed = any(queue_directory_identity(folder) != identity for folder, identity in identities.items())
            except (OSError, ArchiveError):
                queue_changed = True
            if queue_changed:
                print('The worker queue changed ownership, permissions or directory; the worker stops.', flush=True)
        return queue_changed

    def publish(value):
        if not moved():
            control.write('status.json', status_fields(worker_fields | value))

    def progress(fields, task_id):
        if not moved():
            control.write('progress.json', fields | {'task_id': task_id})

    def draining():
        try:
            value = json.loads(control.read('drain.json', 16384))
        except FileNotFoundError:
            return False
        except (OSError, ValueError, RecursionError):
            raise ArchiveError('Worker control state is invalid; no process was stopped.') from None
        if not isinstance(value, dict):
            raise ArchiveError('Worker control state is invalid; no process was stopped.')
        return value.get('worker_id') == worker_id

    try:
        if moved():
            return
        publish({"state": "starting"})
        site = sites.of_session(session)
        if adapter_factory is not None:
            adapter_source = _embedded_reader(adapter_factory)
            # An embedded worker must never fall back to a desktop browser launch.
            fast_source = fast_session_factory() if fast_session_factory is not None else nullcontext(_EmbeddedFastUnavailable())
        else:
            from .fast_import import FastWorkerSession
            # The faster second engine is Tapas's own; other sites read with the one adapter.
            adapter_source = reader(site)(session, preferred, headless=headless, interval=interval)
            fast_source = (FastWorkerSession(session, preferred, headless=headless)
                           if site == sites.DEFAULT else nullcontext())
        with adapter_source as adapter, fast_source as fast_session:
            if moved():
                return
            publish({"state": "ready"})
            startup_complete = True
            print(f"Browser worker v{WORKER_VERSION} ready. Stop with stop-worker or Ctrl+C.", flush=True)
            print('Task logging is enabled.', flush=True)
            print("Archives check account access and capture HTML page manifests automatically.", flush=True)
            print("Comic images may show broken icons in this browser: originals download separately into compressed archives. No scrolling is needed for automatic imports.", flush=True)
            failing = set()

            while True:
                if moved():
                    return
                if draining():
                    return
                for name, tick in controller_ticks():
                    # Each controller holds itself on a failure it expects; anything else must not stop the queue.
                    try:
                        if moved():
                            return
                        tick(session, library)
                        failing.discard(name)
                    except Exception as error:
                        if name not in failing:
                            failing.add(name)
                            print(f"The {name} controller failed ({describe(error)}); queued tasks continue.", flush=True)
                if moved():
                    return
                for name in pending.requests():
                    if moved():
                        return
                    if not pending.ordinary(name):
                        continue
                    # One wrongly named request must not stop the worker or the
                    # tasks behind it; a name is not task content, so it is dropped.
                    try:
                        task_id = identifier(Path(name).stem)
                    except ArchiveError:
                        print(f"Ignoring worker request with an invalid name: {name}", flush=True)
                        discard_request(pending, name)
                        continue
                    response = f"{task_id}.json"
                    if results.entry(response) is not None:
                        discard_request(pending, name)
                        continue
                    print(f"Starting task {task_id}", flush=True)
                    try:
                        data = pending.read(name, 16384)
                        request = json.loads(data)
                        if not isinstance(request, dict):
                            raise ArchiveError("Worker request must be an object.")
                        from .task_cancellation import queued_stop_requested, cancelled_result
                        with admission(session):
                            if moved() or draining():
                                return
                            stopped=(bool(re.fullmatch(r'job-[a-f0-9]{24}',task_id))
                                     and queued_stop_requested(session,task_id))
                            if not stopped and callable(getattr(adapter, 'begin_task', None)):
                                adapter.begin_task()
                            publish({"state": "busy", "task_id": task_id})
                        if moved():
                            return
                        result = (cancelled_result(library,request.get('operation'))
                                  if stopped else execute(adapter, request, fast_session=fast_session, library=library,
                                      audit_progress=lambda fields, task_id=task_id: progress(fields, task_id)))
                        value = {"task_id": task_id, "status": "ok", "result": result}
                    except ArchiveError as error:
                        value = {"task_id": task_id, "status": "error", "error": str(error),
                                 'error_code':'login_required' if isinstance(error,AuthenticationError) else 'job_failed'}
                        from .cloud_errors import CloudTransferError, safe_code
                        if isinstance(error, CloudTransferError):
                            value['error_code'] = safe_code(error)
                        from .run_receipts import failure_result
                        partial = failure_result(error)
                        if partial is not None:
                            value['result'] = partial
                            if partial.get('pause_reason') == 'source_refused':
                                value['error_code'] = 'source_refused'
                    except Exception as error:
                        value = {"task_id": task_id, "status": "error",
                                 "error": "Worker task failed; raw exceptions suppressed to protect credentials."}
                        print(f"Task {task_id} failed unexpectedly: {describe(error)}", flush=True)
                    if moved():
                        return
                    try:
                        results.write(response, value)
                    except (OSError, TypeError, ValueError):
                        # A result that cannot be saved still ends its task, so it is not run again.
                        value = {"task_id": task_id, "status": "error", 'error_code': 'job_failed',
                                 "error": "Worker could not save the task result."}
                        try:
                            if not moved():
                                results.write(response, value)
                        except OSError:
                            pass
                    if value["status"] == "error":
                        print(f"Task {task_id} failed: {value['error']}", flush=True)
                    else:
                        print(f"Task {task_id} completed.", flush=True)
                    if moved():
                        return
                    discard_request(pending, name)
                    publish({"state": "ready"})
                time.sleep(0.5)
    except ArchiveError:
        if not startup_complete:
            last_error = 'startup_failed'
        raise
    finally:
        # A status that went with a moved folder stays as it was: the runtime lock tells the window it has stopped.
        if not moved():
            publish({"state": "stopped", **({"last_error_code":last_error} if last_error else {})})
            if draining():
                try:
                    control.unlink('drain.json')
                except FileNotFoundError:
                    pass
