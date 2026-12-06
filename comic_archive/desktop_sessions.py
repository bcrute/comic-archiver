"""Keep desktop site credentials in the user's app data across library changes.

Only the desktop runtime registers a workspace. Workers resolve that registration in
their own process. Standalone sessions and Android keep their existing storage.
"""
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from . import osdep, sites, windows_privacy
from .errors import ArchiveError
from .state_paths import state_location
from .storage import safe_root


def _plain(path):
    path = safe_root(path)
    if osdep.WINDOWS and any(osdep.junction(item) for item in (path, *path.parents)):
        raise ArchiveError('Sign-in storage cannot use a redirected folder.')
    return path


def _folder(path):
    _plain(path).mkdir(mode=0o700, parents=True, exist_ok=True)
    if osdep.WINDOWS:
        windows_privacy.folder(path)
    else:
        path.chmod(0o700)
    return path


def write_state(path, value):
    """Publish a complete private file across filesystems and after an interrupted write."""
    _plain(path)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.session-')
    temp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            osdep.private_file(stream.fileno())
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        osdep.replace_file(temp, path)
        osdep.sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _location(directory):
    return hashlib.sha256(os.fsencode(os.path.normcase(str(directory.absolute())))).hexdigest()


def _profile(reference):
    try:
        value = _plain(reference).read_text(encoding='ascii')
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ArchiveError('The private sign-in location could not be read.') from None
    # Private references carry only a provider key and a locally assigned profile ID.
    site, _, slot = value.partition('/')
    if sites.find(site) is None or not re.fullmatch(r'default|[0-9a-f]{64}', slot):
        raise ArchiveError('The private sign-in location is invalid.')
    return site, slot


def state_file(directory):
    directory = Path(directory)
    if directory.name == '.comic-session' and not hasattr(sys, 'getandroidapilevel'):
        accounts = state_location() / 'accounts'
        profile = _profile(accounts / 'locations' / _location(directory))
        if profile is not None:
            return _plain(accounts.joinpath(*profile, 'state.json'))
    return directory / 'state.json'


def has_profile(site):
    accounts = state_location() / 'accounts'
    profile = _profile(accounts / site.key / 'current')
    return bool(profile and profile[0] == site.key and _plain(accounts.joinpath(*profile, 'state.json')).is_file())


def open_session(directory, site, workspace_id, library_root):
    """Migrate before publishing the mapping. Remove the old bytes only after both are durable."""
    if sites.find(site.key) is None or not re.fullmatch(r'[0-9a-f]{32}', workspace_id):
        raise ArchiveError('Choose a supported site for private sign-in storage.')
    identity = _location(directory)
    if osdep.WINDOWS:
        # The user may mount the library drive at a junction. Resolve only that
        # root; keep checking every app-owned entry below it for redirection.
        if directory.is_relative_to(library_root):
            directory = library_root.resolve(strict=True) / directory.relative_to(library_root)
    _plain(directory)
    if (directory / 'site').exists() and sites.of_session(directory) != site:
        raise ArchiveError('The library sign-in belongs to another site.')
    accounts = _folder(state_location() / 'accounts')
    provider = _folder(accounts / site.key)
    mapping = _folder(accounts / 'locations') / identity
    current = provider / 'current'
    # The archive's stable workspace ID survives moving or renaming its drive.
    workspace = _folder(provider / 'libraries') / workspace_id
    profile = _profile(workspace)
    legacy = _plain(directory / 'state.json')
    if legacy.exists() and not stat.S_ISREG(legacy.lstat().st_mode):
        raise ArchiveError('The saved sign-in must be a regular file.')
    if profile is None:
        # An existing library can belong to a different account. Keep its previous
        # login in a separate slot. A new library follows the site's current profile.
        if legacy.is_file():
            # A different library may now occupy the same folder name.
            profile = site.key, hashlib.sha256(workspace_id.encode('ascii')).hexdigest()
        else:
            profile = _profile(current) or (site.key, 'default')
    if profile[0] != site.key:
        raise ArchiveError('The private sign-in location belongs to another site.')
    target = _plain(_folder(provider / profile[1]) / 'state.json')
    if legacy.is_file():
        if not target.exists():
            write_state(target, legacy.read_bytes())
        elif target.read_bytes() != legacy.read_bytes():
            raise ArchiveError('The saved sign-in changed during migration. Both copies are retained.')
    # Workers still use the workspace provider label even when it has no legacy cookies.
    if not (directory / 'site').exists():
        write_state(directory / 'site', site.key.encode('ascii'))
    reference = '/'.join(profile).encode('ascii')
    for link in (workspace, mapping, current):
        if _profile(link) != profile:
            write_state(link, reference)
    # A previous version could leave an unfinished secret write in this folder.
    partial = _plain(directory / 'state.tmp')
    if partial.is_file():
        if not target.is_file():
            write_state(target.with_name('interrupted-state'), partial.read_bytes())
        partial.unlink()
    if legacy.exists():
        legacy.unlink()
        osdep.sync_directory(directory)
    return target


def forget_profiles(site):
    """Clear the site's private credentials even when a previously used drive is absent."""
    provider = _plain(state_location() / 'accounts' / site.key)
    if provider.is_dir():
        for profile in provider.iterdir():
            if re.fullmatch(r'default|[0-9a-f]{64}', profile.name):
                _plain(profile)
                for filename in ('state.json', 'interrupted-state'):
                    (profile / filename).unlink(missing_ok=True)
                for temp in profile.glob('.session-*'):
                    temp.unlink()
                osdep.sync_directory(profile)
