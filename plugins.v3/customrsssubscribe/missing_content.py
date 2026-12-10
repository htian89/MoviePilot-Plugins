"""Confirm disappearance of a completed torrent's own directory or single file."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import sys


_UNKNOWN = ('unknown', None)


def _absolute(value):
    if not isinstance(value, str) or not value or '\0' in value or value.startswith(('//', '\\\\')):
        raise ValueError
    windows = PureWindowsPath(value)
    path = windows if windows.drive and windows.is_absolute() else PurePosixPath(value)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError
    return path


def _relative(value):
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or '..' in path.parts or '\\' in value or '\0' in value:
        raise ValueError
    return path


def _content_path(service, row):
    """Use the named downloader's reverse mapping and reject non-local storage URIs."""
    if service.type == 'qbittorrent':
        save = _absolute(row['save_path'])
        content = _absolute(row['content_path'])
    else:
        save = _absolute(row.fields['downloadDir'])
        name = _relative(row.fields['name'])
        if len(name.parts) != 1:
            raise ValueError
        content = save / name
    suffix = content.relative_to(save)
    if not suffix.parts:
        raise ValueError  # Flattened torrents can share the save directory with other tasks.
    mappings = service.config.path_mapping
    if mappings and not any(save.is_relative_to(_absolute(remote)) for _, remote in mappings):
        raise ValueError

    def local(remote):
        value = service.module.normalize_return_path(Path(remote.as_posix()), service.name)
        path = Path(value)
        if not path.is_absolute() or '..' in path.parts or str(value).startswith('//'):
            raise ValueError
        return path

    target = local(content)
    if target != local(save).joinpath(*suffix.parts):
        raise ValueError
    return save, content, target


def _members(service, client, task_hash):
    if service.type == 'qbittorrent':
        rows = client.torrents_files(torrent_hash=task_hash)
        return [(_relative(r['name']), r['size'], r['priority'] > 0) for r in rows]
    fields = client.get_torrent(task_hash, arguments=['files', 'wanted']).fields
    return [(_relative(f['name']), f['length'], bool(w)) for f, w in zip(fields['files'], fields['wanted'], strict=True)]


def _verify_files(service, client, task_hash, target, suffix, directory):
    try:
        members = _members(service, client, task_hash)
    except Exception:
        # This task can disappear or its detail RPC can fail after the batch lookup.
        return False
    if not directory and len(members) != 1:
        return False
    witnessed = False
    for path, size, wanted in members:
        relative = path.relative_to(PurePosixPath(suffix.as_posix()))
        if bool(relative.parts) != directory:
            return False
        if wanted and size > 0:
            member = target.joinpath(*relative.parts)
            entry = member.lstat()
            if (not stat.S_ISREG(entry.st_mode) or entry.st_size != size
                    or not member.resolve(strict=True).is_relative_to(target.resolve(strict=True))):
                return False
            witnessed = True
    return witnessed


def _is_mount(target, parent_info, entry):
    if parent_info.st_dev != entry.st_dev or os.path.ismount(target):
        return True
    if sys.platform.startswith('linux'):
        # ismount cannot detect a bind mount on the same filesystem. A separate
        # mount can disappear independently of its otherwise healthy parent.
        mountpoint = os.fsencode(target.resolve(strict=True))
        for char, escaped in ((b'\\', br'\134'), (b' ', br'\040'), (b'\t', br'\011'), (b'\n', br'\012')):
            mountpoint = mountpoint.replace(char, escaped)
        with open('/proc/self/mountinfo', 'rb') as mounts:
            return any(line.split()[4] == mountpoint for line in mounts)
    return False


def observe_content(service, client, task_hash, row, digest, added, kind, baseline):
    if service.type != kind:
        return 'detached', None
    try:
        if kind == 'qbittorrent':
            birth = row['added_on']
            complete = row['progress'] == 1 and row['state'] in (
                'uploading', 'stalledUP', 'forcedUP', 'queuedUP', 'pausedUP', 'stoppedUP')
            reported_loss = row['state'] == 'missingFiles'
        else:
            birth = row.fields['addedDate']
            complete = (row.percent_done == 1 and row.status in ('stopped', 'seed pending', 'seeding')
                        and row.error in (0, 1, 2))
            reported_loss = row.status == 'stopped' and row.error == 3
        if type(birth) is not int or birth <= 0 or type(added) is not int or added <= 0:
            return _UNKNOWN
        if birth != added:
            return 'detached', None
        if not complete and not (baseline and reported_loss):
            return _UNKNOWN
        save, content, target = _content_path(service, row)
        parent = target.parent.resolve(strict=True)
        anchor = parent.stat()
        if not stat.S_ISDIR(anchor.st_mode):
            return _UNKNOWN
        data = [service.name, kind, digest, added, save.as_posix(), content.as_posix(),
                str(target), str(parent), anchor.st_dev, anchor.st_ino]
        token = hashlib.sha256(json.dumps(data).encode()).hexdigest()
        try:
            entry = target.lstat()
        except FileNotFoundError:
            # A vanished mount/parent must never look like an absent child.
            if baseline != token:
                return _UNKNOWN
            with os.scandir(parent) as siblings:
                next(siblings, None)  # A cached stat can survive loss of share access.
            if os.path.samestat(anchor, target.parent.stat()):
                return 'missing', token
            return _UNKNOWN
        directory = stat.S_ISDIR(entry.st_mode)
        if not directory and not stat.S_ISREG(entry.st_mode):
            return _UNKNOWN
        if baseline == token:
            return 'present', token
        if complete and not _is_mount(target, anchor, entry) and _verify_files(
                service, client, task_hash, target, content.relative_to(save), directory):
            return 'present', token
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        # Offline mounts, permission failures, unmappable/renamed paths and
        # incomplete metadata cannot establish either presence or disappearance.
        pass
    return _UNKNOWN
