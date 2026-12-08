"""POSIX writer locking and durable replacement for reviewed CSVs."""

import errno
import fcntl
import os
import stat
import time
from contextlib import contextmanager
from tempfile import NamedTemporaryFile

READ_FLAGS = os.O_NONBLOCK | os.O_NOFOLLOW
LOCK_TIMEOUT = 15


def _acquire(handle, mode, blocking, timeout):
    if timeout is None:
        fcntl.flock(handle, mode | (0 if blocking else fcntl.LOCK_NB))
        return
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError(errno.ETIMEDOUT, "Timed out waiting for file lock.") from exc
            time.sleep(0.05)


def lock_shared(handle, *, blocking=True, timeout=None):
    """Hold an inode's read lock until the caller closes the open file."""
    _acquire(handle, fcntl.LOCK_SH, blocking, timeout)


@contextmanager
def writer_lock(path, label, *, blocking=True, private=False, timeout=None, create=True):
    # The sidecar stays at the same inode across CSV replacements.
    lock_path = path.with_name(path.name + ".lock")
    flags = os.O_RDWR | READ_FLAGS
    if create:
        flags |= os.O_CREAT
    with os.fdopen(os.open(lock_path, flags, 0o600), "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & (0o077 if private else 0o022):
            raise ValueError(f"{label} sidecar must be a regular, privately writable file.")
        _acquire(lock, fcntl.LOCK_EX, blocking, timeout)
        yield


@contextmanager
def reader_lock(path, label, *, timeout=None):
    """Share an existing writer sidecar through a read-only mount."""
    lock_path = path.with_name(path.name + ".lock")
    with read_locked(lock_path, label, max_bytes=0, timeout=timeout) as (_, info):
        if info.st_mode & 0o022:
            raise ValueError(f"{label} sidecar must be privately writable.")
        yield


@contextmanager
def read_locked(path, label, *, optional=False, max_bytes=None, blocking=True, timeout=None):
    try:
        descriptor = os.open(path, os.O_RDONLY | READ_FLAGS)
    except FileNotFoundError:
        if not optional:
            raise
        yield None, None
        return
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{label} must be a regular file with a single link.")
        lock_shared(handle, blocking=blocking, timeout=timeout)
        raw = handle.read(max_bytes + 1) if max_bytes is not None else handle.read()
        if max_bytes is not None and len(raw) > max_bytes:
            raise ValueError(f"{label} exceeds the permitted size.")
        yield raw, info


def validated_copy(content, loader, **kwargs):
    with NamedTemporaryFile() as staged:
        staged.write(content)
        staged.flush()
        return loader(staged.name, **kwargs)


def sync_directory(path):
    """Persist directory entry updates."""
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def replace_csv(staged, path, previous, label):
    descriptor = staged.fileno()
    if previous is not None:
        info = os.fstat(descriptor)
        if (info.st_uid, info.st_gid) != (previous.st_uid, previous.st_gid):
            os.fchown(descriptor, previous.st_uid, previous.st_gid)
    mode = stat.S_IMODE(previous.st_mode) if previous is not None else 0o600
    os.fchmod(descriptor, mode)
    os.fsync(descriptor)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.replace(staged.name, path)
        try:
            os.fsync(directory)
        except OSError as exc:
            raise ValueError(
                f"{label} replaced, but directory sync failed. Verify the target before retrying."
            ) from exc
    finally:
        os.close(directory)


def replace_bytes(path, content, previous, label):
    """Write and fsync a private staged file before replacing its destination."""
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staged:
        staged.write(content)
        staged.flush()
        replace_csv(staged, path, previous, label)
