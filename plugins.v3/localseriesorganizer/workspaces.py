"""Locate owned work directories using the same ledger key before and after migration."""
import os
import re
import stat
from contextlib import ExitStack, contextmanager

HOME = ".localseries"
PREFIX = ".localseries-"
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY


def short_name(work):
    if not re.fullmatch(r"\.localseries-[0-9a-f]{32}", work):
        raise ValueError("无效的暂存目录标识")
    return work[len(PREFIX):]


@contextmanager
def home(root, create=False):
    if create:
        try:
            os.mkdir(HOME, 0o700, dir_fd=root)
            os.fsync(root)
        except FileExistsError:
            pass
    fd = os.open(HOME, DIRECTORY, dir_fd=root)
    try:
        yield fd
    finally:
        os.close(fd)


def _identity(parent, name):
    try:
        st = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else ()


@contextmanager
def location(root, work, identity):
    """Yield the verified parent descriptor and basename; never traverse a replaced directory."""
    name = short_name(work)
    with ExitStack() as stack:
        try:
            folder = stack.enter_context(home(root))
        except FileNotFoundError:
            folder = None
        new = _identity(folder, name) if folder is not None else None
        if new == identity and identity:
            yield folder, name
            return
        old = _identity(root, work)
        if old == identity and identity:
            yield root, work
            return
        if old is not None or new is not None:
            raise ValueError("暂存目录在运行后已改变")
        raise FileNotFoundError(work)


def migrate(root, work, identity, rename):
    """Move a legacy directory on the same filesystem. Its inode and logical journal key survive."""
    name = short_name(work)
    if _identity(root, work) != identity:
        return False
    with home(root, create=True) as folder:
        if _identity(folder, name) is not None:
            return False
        try:
            rename(root, work, folder, name)
        except FileExistsError:
            return False
        os.fsync(folder)
        os.fsync(root)
    return True
