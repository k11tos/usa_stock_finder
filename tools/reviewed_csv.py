"""POSIX writer locking and durable replacement for reviewed CSVs."""

import fcntl
import os
import stat
from contextlib import contextmanager
from tempfile import NamedTemporaryFile

READ_FLAGS = os.O_NONBLOCK | os.O_NOFOLLOW


@contextmanager
def writer_lock(path, label, *, blocking=True, private=False):
    # The sidecar stays at the same inode across CSV replacements.
    lock_path = path.with_name(path.name + ".lock")
    with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | READ_FLAGS, 0o600), "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & (0o077 if private else 0o022):
            raise ValueError(f"{label} sidecar must be a regular, privately writable file.")
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


@contextmanager
def read_locked(path, label, *, optional=False, max_bytes=None, blocking=True):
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
        fcntl.flock(handle, fcntl.LOCK_SH | (0 if blocking else fcntl.LOCK_NB))
        raw = handle.read(max_bytes + 1) if max_bytes is not None else handle.read()
        if max_bytes is not None and len(raw) > max_bytes:
            raise ValueError(f"{label} exceeds the permitted size.")
        yield raw, info


def validated_copy(content, loader, **kwargs):
    with NamedTemporaryFile() as staged:
        staged.write(content)
        staged.flush()
        return loader(staged.name, **kwargs)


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
