"""Button-driven Backblaze B2 sign-in in the desktop app.

Credentials are confined to memory and private provider config. Only fixed
status fields are returned to the UI.
"""
import configparser
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import uuid

from . import cloud
from .archive_paths import directory
from .models import ArchiveError
from .locking import LibraryLock


# A sign-in takes seconds. A working folder older than this was left by one that was ended before it finished.
STALE_SECONDS = 3600


def sweep(folder):
    """Remove the working folders, each holding a key, that sign-ins ended before they finished left behind.

    One still going on, as another site's that shares this folder may be, is recent and is left alone.
    """
    from .osdep import junction
    for work in Path(folder).glob('signin-*'):
        try:
            if (work.is_dir() and not work.is_symlink() and not junction(work)
                    and time.time() - work.stat().st_mtime > STALE_SECONDS):
                shutil.rmtree(work, ignore_errors=True)
        except OSError:
            continue


def validate(provider, credentials):
    if not isinstance(provider, str) or provider not in cloud.PROVIDERS or not isinstance(credentials, dict):
        raise ArchiveError('Choose a cloud provider.')
    from .b2_auth import validate as validate_b2
    validate_b2(credentials)


def retire(root, folder, config):
    """Delete the connection file a new sign-in replaced, with the sign-in it holds.

    As when a library is first linked, a test still to be cleaned up keeps the file it names. A file
    named on the command line stays, and so does one any library sharing cloud storage still uses.
    """
    if folder != cloud.connection_folder(root) or config.parent != folder or not config.name.startswith('connection-'):
        return
    from . import shared
    store = folder.parent if folder != root / '.archive-state/cloud' else None
    if store is None:
        _retire(config, [root])
        return
    from .sites import ARCHIVE_SITES, folder as site_folder
    libraries = [root, *(site_folder(store.parent, site) / 'Library' for site in ARCHIVE_SITES)]
    with LibraryLock(store):
        _retire(config, [library for library in dict.fromkeys(libraries)
                         if library == root or (library / shared.LINK).is_file() and shared.folder(library) == store])


def _retire(config, libraries):
    for library in libraries:
        if any(t['config'] == str(config) for t in (cloud.settings(library) or {'targets': {}})['targets'].values()):
            return
        for receipt in (library / '.archive-state/cloud/tests').glob('*.json'):
            record = cloud._json(receipt)
            if (record.get('state') != 'cleaned' and isinstance(record.get('connection'), dict)
                    and record['connection'].get('config') == str(config)):
                return
    config.unlink(missing_ok=True)


def clear(root, folder):
    """Delete the connection files, each holding a key, that nothing names any more.

    A sign-in ended at the wrong moment leaves one, as does a file that could not be deleted when it was
    replaced. One just written, as by a sign-in still going on for another site that shares this folder, is
    recent and is left alone. So is one a connection from an earlier version still names. If anything cannot
    be read, nothing is deleted.
    """
    try:
        targets = list((cloud._own(root) or {'targets': {}})['targets'].values())
        if folder != root / '.archive-state/cloud':
            targets += cloud._shared(folder).values()
        named = {Path(target['config']).name for target in targets}
        for config in sorted(folder.glob('connection-*.conf')):
            if config.name not in named and time.time() - config.lstat().st_mtime > STALE_SECONDS:
                retire(root, folder, config)
    except (ArchiveError, OSError):
        pass


def _finished(root, provider):
    """Whether the saved connection is noted as set up on this computer, noting it now when that is what failed."""
    from .cloud_runtime import trust, trusted
    try:
        target = cloud.settings(root)['targets'][provider]
        trust(target)
        return trusted(target) is True
    except (ArchiveError, OSError, KeyError, TypeError):
        return False


def _named(root, provider, config):
    """Whether the library's saved settings use this connection file. Unreadable settings name nothing."""
    try:
        target = (cloud.settings(root) or {'targets': {}})['targets'].get(provider)
    except (ArchiveError, OSError):
        return False
    return bool(target) and Path(target['config']).name == config.name


class SignIn:
    def __init__(self, root):
        self.root = Path(root)
        self._lock = threading.RLock()
        self._state = {'status': 'idle'}
        self._cancel = threading.Event()
        self._thread = None

    def status(self):
        with self._lock:
            return dict(self._state)

    def _update(self, **fields):
        with self._lock:
            self._state.update(fields)

    def start(self, provider, credentials):
        validate(provider, credentials)
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise ArchiveError('Cloud sign-in is already in progress.')
            self._cancel = threading.Event()
            self._state = {'status': 'running', 'provider': provider}
            self._thread = threading.Thread(target=self._run, args=(provider, dict(credentials)), daemon=True)
            self._thread.start()
        return self.status()

    def cancel(self):
        with self._lock:
            self._cancel.set()
            return self.status()

    def close(self):
        self.cancel()
        if self._thread:
            self._thread.join(timeout=3)

    def _run(self, provider, credentials):
        try:
            root = cloud.safe_root(self.root)
            from .cloud_runtime import ensure
            self._update(stage='preparing')
            ensure(root, self._cancel)
            self._update(stage='authenticating')
            folder = directory(cloud.connection_folder(root)); folder.chmod(0o700)
            from .windows_privacy import folder as protect_folder
            protect_folder(folder)
            sweep(folder)
            with tempfile.TemporaryDirectory(prefix='signin-', dir=folder) as work:
                config = Path(work) / 'rclone.conf'
                config.touch(mode=0o600)
                from .b2_auth import connection
                self._update(stage='checking_b2')
                parser = configparser.ConfigParser(interpolation=None)
                parser['b2'] = connection(root, credentials, self._cancel)
                credentials.clear()
                with config.open('w') as stream:
                    parser.write(stream)
                if self._cancel.is_set():
                    raise ArchiveError('Cloud sign-in stopped.')
                # Each attempt has a new config; failed/cancelled repairs cannot
                # damage the previous authenticated connection or its receipts.
                destination = folder / ('connection-' + uuid.uuid4().hex + '.conf')
                # Only the library is held while the connection is checked and saved: how the sign-in stands can
                # still be asked meanwhile.
                with LibraryLock(root):
                    if self._cancel.is_set():
                        raise ArchiveError('Cloud sign-in stopped.')
                    os.replace(config, destination); destination.chmod(0o600)
                    previous, unfinished = None, False
                    try:
                        value = cloud.settings(root)
                        previous = value and value['targets'].get(provider)
                        cloud.configure_target(root, provider, config=destination)
                    except BaseException as error:
                        # A file the library's settings already name is the connection now: deleting it would
                        # leave them naming nothing. Only one that was never saved is deleted.
                        if not _named(root, provider, destination):
                            destination.unlink(missing_ok=True)
                            raise
                        if not isinstance(error, Exception):
                            raise
                        # What failed came after the save. All that is left to do is noting the connection as
                        # set up on this computer: done now, or the sign-in says it could not be finished.
                        unfinished = not _finished(root, provider)
                    if previous:
                        try:
                            retire(root, folder, Path(previous['config']))
                        except (ArchiveError, OSError):
                            pass  # The old file stays; the new connection is saved either way.
                    clear(root, folder)
                    if unfinished:
                        self._update(status='error', code='signin_unfinished')
                    else:
                        self._update(status='connected')
        except Exception as error:
            from .network import NetworkPolicyHold
            code = ('signin_network_held' if isinstance(error, NetworkPolicyHold)
                    else cloud.safe_code(error) if isinstance(error, cloud.CloudTransferError) else 'signin_failed')
            self._update(status='cancelled' if self._cancel.is_set() else 'error',
                         code='signin_cancelled' if self._cancel.is_set() else code)
        finally:
            credentials.clear()
