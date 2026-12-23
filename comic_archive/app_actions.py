"""What the window asks of the open library, and what it reads back: the app's own calls, without Qt.

Each call runs on a thread of the window's, never on the window's own: some take seconds. Calls that change the
library take turns, as one request at a time once did; reading saved files does not wait for them. A refusal comes
back as Refused, worded for the person. Nothing here names a path, a key or an account in what it says or logs.
"""
import logging
import re
import threading
import time
from urllib.parse import urlencode

from . import cloud_runtime, sites
from .dashboard_model import LIBRARY_SECONDS, NETWORK_SECONDS, Message, error_text
from .errors import DeviceFileOpenUnavailable, LibraryBusy, SpeedChangeError, DownloadSelectionChangeError
from .library_model import NO_OPENER, UNAVAILABLE
from .local_library import LOCAL_OWNER
from .models import ArchiveError
from .storage_model import task_text
from .messages import say

LOG = logging.getLogger('comic_archive.desktop')
STORAGE_MODES = ('shared', 'separate')
TASK_ID = re.compile(r'job-[a-f0-9]{24}')


class Refused(Exception):
    """An action the library did not take, or a read it could not answer; str() is what the person is told."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def described(error):
    from .app_runtime import describe
    return describe(error)


class Actions:
    """One site's calls to its library, for whichever runtime the window has for it now: a folder change replaces it."""

    def __init__(self, runtime):
        self._runtime = runtime  # A callable: the site's runtime now, or None while it is not open.
        self._turn = threading.RLock()

    def _registry(self):
        runtime = self._runtime()
        registry = runtime.registry if runtime is not None else None
        if registry is None:
            raise Refused('service_unavailable', error_text('service_unavailable'))
        return runtime, registry

    def _call(self, name, *args, locked=True, failed=None, **options):
        runtime, registry = self._registry()
        site = runtime.site.name
        started = time.monotonic()
        try:
            if not locked:
                return getattr(registry, name)(LOCAL_OWNER, registry.workspace_id, *args, **options)
            with self._turn:
                return getattr(registry, name)(LOCAL_OWNER, registry.workspace_id, *args, **options)
        except LibraryBusy:
            raise Refused('library_busy', error_text('library_busy', site)) from None
        except SpeedChangeError as error:
            LOG.warning('Speed change failed site=%s reason=%s', site, error.reason)
            raise Refused('speed_change_failed', str(error)) from None
        except DownloadSelectionChangeError as error:
            LOG.warning('Download choice change failed site=%s reason=%s', site, error.reason)
            raise Refused('download_selection_change_failed', str(error)) from None
        except DeviceFileOpenUnavailable:
            raise Refused('device_file_open_unavailable', NO_OPENER) from None
        except ArchiveError:
            raise Refused('request_unavailable', failed or error_text('request_unavailable', site)) from None
        except Exception as error:
            # Exceptions can carry account data and local paths: the log names the kind and the place only.
            LOG.error('the library did not answer %s: %s', name, described(error))
            raise Refused('service_unavailable', failed or error_text('service_unavailable', site)) from None
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= 1:
                LOG.info('Slow library read site=%s operation=%s seconds=%.3f', site, name, elapsed)

    def context(self):
        """What the window shows around the library: the sites, the site's own folder and the folder chosen for
        every site."""
        runtime, registry = self._registry()
        cloud_offered = cloud_runtime.offered()
        if cloud_offered:
            workspace = registry.resolve(LOCAL_OWNER, registry.workspace_id)
            cloud_offered = workspace.session.parent == workspace.root
        return {'sites': sites.choices(runtime.site), 'library_folder': str(runtime.folder), 'library_root': str(runtime.root),
                'cloud_offered': cloud_offered, 'workspace_id': registry.workspace_id}

    def support_records(self):
        """(this site's part of a log saved for support, its library folder to be left out of that file)."""
        runtime, registry = self._registry()
        from .support_log import site_records
        try:
            workspace = registry.resolve(LOCAL_OWNER, registry.workspace_id)
        except ArchiveError:
            return f'=== {runtime.site.name}: its library cannot be read now', str(runtime.root)
        return site_records(runtime.site.name, workspace.session, workspace.library), str(runtime.root)

    def poll(self, task=None, network=True, cloud=True, library=False, refresh=False):
        """One refresh of the dashboard: every read it needs, together, or Refused if any failed."""
        reading = {'status': self._call('status'), 'account': self._call('account_status'),
                   'site_auth': self._call('site_signin_status')}
        if cloud:
            reading['cloud'] = self._call('cloud_status')
            reading['cloud_auth'] = self._call('cloud_signin_status')
        if task is not None:
            reading['task'] = self.task(task)
        if network:
            reading['network'] = self._call('network_status')
        if library:
            # Its own failure only says that the counts are unavailable (False); the rest of the refresh stands.
            try:
                reading['summary'] = self.saved_files(summary=True, refresh=refresh)
            except Refused:
                reading['summary'] = False
        return reading

    def go(self):
        return self._call('start_account')

    def retry_purchase_history(self):
        return self._call('start_account', retry_history=True)

    def get_episode_list(self):
        return self._call('start_account', list_only=True)

    def pause(self):
        return self._call('pause_account')

    def signin(self):
        return self._call('start_site_signin')

    def sign_out(self):
        return self._call('sign_out_site')

    def account(self):
        """Read this site's saved controller state without contacting its provider."""
        return self._call('account_status')

    def speed(self, value):
        return self._call('choose_speed', value)

    def download_types(self, value):
        from .download_selection import validate
        try:
            value = validate(value)
        except ArchiveError:
            raise Refused('request_unavailable', say('action.select_at_least_one_episode_type')) from None
        return self._call('choose_download_types', value)

    def wifi_only(self, value):
        if type(value) is not bool:
            raise Refused('request_unavailable', error_text('request_unavailable'))
        return self._call('configure_network', value)

    def cloud_enable(self, provider, enabled):
        return self._call('configure_cloud', provider, enabled)

    def cloud_confirm(self, provider, use):
        """The person's answer for a cloud connection the library folder brought: use it here, or not."""
        from .cloud import PROVIDERS
        if provider not in PROVIDERS or type(use) is not bool:
            raise Refused('request_unavailable', error_text('request_unavailable'))
        return self._call('confirm_cloud', provider, use)

    def choose_storage(self, chosen, targets):
        """One place at a time: whatever was chosen before is turned off first, then the new one on."""
        for target in targets:
            if target.get('enabled') and target.get('provider') != chosen:
                self.cloud_enable(target['provider'], False)
        if chosen != 'device':
            self.cloud_enable(chosen, True)
        return self._call('cloud_status')

    def cloud_storage(self, mode):
        if mode not in STORAGE_MODES:
            raise Refused('request_unavailable', error_text('request_unavailable'))
        return self._call('choose_cloud_storage', mode)

    def cloud_signin(self, provider, credentials):
        from .cloud_auth import validate
        try:
            validate(provider, credentials)
        except ArchiveError:
            raise Refused('request_unavailable', error_text('request_unavailable')) from None
        return self._call('start_cloud_signin', provider, credentials)

    def cloud_cancel(self):
        return self._call('cancel_cloud_signin')

    def cloud_test(self, provider='b2'):
        from .cloud import PROVIDERS
        if provider not in PROVIDERS:
            raise Refused('request_unavailable', error_text('request_unavailable'))
        return self._call('test_cloud', provider)

    def cloud_upload(self):
        return self._call('upload_cloud')

    def cloud_cleanup(self, test_id):
        from .publication import valid_export_id
        if not valid_export_id(test_id):
            raise Refused('request_unavailable', error_text('request_unavailable'))
        return self._call('cleanup_cloud_test', test_id)

    def task(self, task_id):
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
            raise Refused('request_unavailable', error_text('request_unavailable'))
        return self._call('task', task_id)

    def episode_inventory(self, series_id=None, offset=0, provider=None, *, saved_only=False, **search):
        """One local index page, without blocking acquisition controls."""
        from .discovery import observed_id
        site = sites.named(provider) if provider is not None else None
        from .episode_index import validate_search
        try:
            if search and (series_id is not None or search.keys() - {'query', 'initial', 'order'}):
                raise ValueError
            validate_search(search.get('query', ''), search.get('initial', ''), search.get('order', 'asc'))
        except (ValueError, ArchiveError):
            raise Refused('request_unavailable', say('action.choose_a_recorded_series_and_a')) from None
        if (provider is not None and site is None
                or series_id is not None and not observed_id(series_id)
                or type(offset) is not int or not 0 <= offset <= 1_000_000):
            raise Refused('request_unavailable', say('action.choose_a_recorded_series_and_a'))
        if site is not None:
            # The selected all-sites root belongs to this local user. Read an
            # unopened provider there without initializing its runtime/session.
            runtime, registry = self._registry()
            try:
                from pathlib import Path
                from .episode_index import page
                registry.resolve(LOCAL_OWNER, registry.workspace_id)
                return page(sites.folder(Path(runtime.root), site) / 'Library', series_id=series_id,
                            offset=offset, saved_only=saved_only, **search)
            except Exception as error:
                LOG.warning('Episode index unavailable site=%s reason=%s', site.key, described(error))
                raise Refused('request_unavailable', say('action.the_episode_list_could_not_be')) from None
        if saved_only:
            search['saved_only'] = True
        return self._call('episode_inventory', locked=False, series_id=series_id, offset=offset, **search,
                          failed=say('action.the_episode_list_could_not_be'))

    def unsupported_titles(self, offset):
        from .episode_index import unsupported_titles
        from .inventory import Inventory
        _, registry = self._registry()
        workspace = registry.resolve(LOCAL_OWNER, registry.workspace_id)
        with Inventory(workspace.library, read_only=True) as inventory:
            return unsupported_titles(inventory, offset)

    def library_series_count(self, cleared):
        """Count unopened sites without building their tree rows."""
        from pathlib import Path
        from .episode_index import page
        runtime, registry = self._registry()
        registry.resolve(LOCAL_OWNER, registry.workspace_id)
        return sum(page(sites.folder(Path(runtime.root), site) / 'Library', limit=1,
                        saved_only=site.key in cleared)['eligible'] for site in sites.SITES if site.available)

    def library_comic_choices(self):
        """Read every provider's policy in the current working library."""
        from pathlib import Path
        from .episode_index import comic_choices

        runtime, registry = self._registry()
        registry.resolve(LOCAL_OWNER, registry.workspace_id)
        root = Path(runtime.root)
        return {site.key: comic_choices(sites.folder(root, site) / 'Library')
                for site in sites.SITES if site.available}

    def choose_comics(self, chosen, provider=None, series_id=None, episode_id=None):
        from .discovery import observed_id
        site = sites.find(provider) if isinstance(provider, str) else None
        if (type(chosen) is not bool or provider is not None and (site is None or not site.available)
                or series_id is not None and (site is None or not observed_id(series_id))
                or episode_id is not None and (series_id is None or not observed_id(episode_id))):
            raise Refused('request_unavailable', 'Choose a recorded comic and an explicit download choice.')
        runtime, _ = self._registry()
        options = {'episode_id': episode_id} if episode_id is not None else {}
        return self._call('choose_library_comics', runtime.root, chosen, provider=provider, series_id=series_id, **options)

    def saved_files(self, **options):
        """A page of the saved-file catalog. Read behind the catalog's own lock: a slow scan does not hold up Pause or Go."""
        return self._call('saved_files', locked=False, failed=UNAVAILABLE, **checked(options))

    def saved_snapshot(self, refresh=False):
        """Every saved file of this site, unpaged, for the list over every site."""
        return self._call('saved_snapshot', locked=False, failed=UNAVAILABLE, refresh=bool(refresh))


def checked(options):
    """The saved-file list's options as the catalog takes them, or Refused."""
    from .saved_library import options as parsed
    values = {k: ('1' if v else '0') if type(v) is bool else str(v) for k, v in options.items() if k != 'query'}
    if options.get('query'):
        values['q'] = options['query']
    try:
        return parsed(urlencode(values))
    except ArchiveError:
        raise Refused('request_unavailable', error_text('request_unavailable')) from None


def due(state, now):
    """What the next refresh reads besides the dashboard itself: (network, library, recount)."""
    return (now - state.network_at > NETWORK_SECONDS, state.library_refresh or now - state.library_at > LIBRARY_SECONDS,
            state.library_refresh)


def received(state, reading, now, task=None):
    """Put a whole refresh on the window's state. Returns True when the B2 key fields are to be emptied: the key
    has just connected. task is the cloud task the refresh asked about; one started since is left alone."""
    previous_account, previous_auth = (state.account or {}).get('status'), (state.cloud_auth or {}).get('status')
    state.received_status(reading['status'], now, transfer=(reading.get('account') or {}).get('transfer'))
    state.received_account(reading['account'], now)
    state.received_site_auth(reading['site_auth'], now)
    for name in ('cloud', 'cloud_auth', 'network'):
        if name in reading:
            setattr(state, name, reading[name])
    if 'network' in reading:
        state.network_at = now
    if 'summary' in reading:
        state.summary, state.library_at, state.library_refresh = reading['summary'], now, False
        if reading['summary']:
            state.locations = reading['summary'].get('locations') or []
    state.loaded = True
    state.refreshed(now)
    result = reading.get('task')
    if result and task == state.task and result.get('status') in ('ok', 'error'):
        text, error = task_text(state.task_kind, result, state.site())
        state.cloud_message = Message(text, error)
        if error:
            state.failed(text, now)
        state.task = state.task_kind = None
        state.library_refresh = True
    if previous_account is not None and previous_account != 'finished' and state.account.get('status') == 'finished':
        state.library_refresh = True
    if (state.saving and state.account.get('status') != 'running'
            and ((state.status or {}).get('worker') or {}).get('reported_state') != 'busy'):
        # Paused or held as well as finished, and the downloader has put down what it was saving: counted once more.
        state.saving, state.library_refresh = False, True
    connected = previous_auth != 'connected' and (state.cloud_auth or {}).get('status') == 'connected'
    if connected:
        state.bucket_draft, state.library_refresh = None, True
    return connected
