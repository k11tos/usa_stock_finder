"""Publish staged scheduled reports to the existing Linux report directories."""

import ctypes
import os
import shutil
import stat
from pathlib import Path

from tools.krw_dashboard import publication_pending
from tools.performance_report import REPORT_CHARTS, REPORT_FILES
from tools.reviewed_csv import sync_directory

AT_FDCWD = -100
RENAME_EXCHANGE = 2


def _install_directory(staged: Path, target: Path) -> None:
    """Keep an existing directory continuously available during replacement."""
    try:
        previous = target.lstat()
    except FileNotFoundError:
        staged.rename(target)
        return
    if not stat.S_ISDIR(previous.st_mode):
        raise ValueError("Report destination must be a real directory.")
    # Preserve the existing access boundary when taking over a legacy latest.
    incoming = staged.stat()
    if (previous.st_uid, previous.st_gid) != (incoming.st_uid, incoming.st_gid):
        os.chown(staged, previous.st_uid, previous.st_gid)
    staged.chmod(stat.S_IMODE(previous.st_mode))
    exchange = ctypes.CDLL(None, use_errno=True).renameat2
    exchange.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    exchange.restype = ctypes.c_int
    if exchange(AT_FDCWD, os.fsencode(staged), AT_FDCWD, os.fsencode(target), RENAME_EXCHANGE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _replace_root(staged: Path, output: Path, identity: dict, *, durable=False) -> None:
    # The output root can itself be a bind mount. Withdraw its compatibility
    # index/summary during the per-file update so they cannot claim success.
    pending = staged.parent / "pending.html"
    pending.write_text(publication_pending(identity), encoding="utf-8")
    if durable:
        with pending.open("rb") as handle:
            os.fsync(handle.fileno())
    pending.replace(output / "index.html")
    (output / "performance_summary.json").unlink(missing_ok=True)
    charts = output / "charts"
    charts.mkdir(exist_ok=True)
    names = [
        *(Path(name) for name in REPORT_FILES if name not in {"index.html", "performance_summary.json"}),
        *(Path("charts") / name for name in REPORT_CHARTS),
        Path("performance_summary.json"), Path("index.html"),
    ]
    for name in names:
        source = staged / name
        destination = output / name
        if source.is_file():
            source.replace(destination)
        else:
            destination.unlink(missing_ok=True)


def _sync_bundle(directory):
    for root, _, files in os.walk(directory, topdown=False):
        for name in files:
            with (Path(root) / name).open("rb") as handle:
                os.fsync(handle.fileno())
        sync_directory(root)


def _share_bundle(staged, output, owner, history):
    """When stock publishes as root, give the non-root publisher reclaimable directories."""
    for name in ("charts", "history") if history else ("charts",):
        directory = output / name
        directory.mkdir(exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Shared report directories must be real directories.")
        if (info.st_uid, info.st_gid) != owner:
            os.chown(directory, *owner)
    for root, _, files in os.walk(staged):
        os.chown(root, *owner)
        for name in files:
            os.chown(Path(root) / name, *owner)


def publish_report(staged: Path, output: Path, *, identity: dict, latest: bool, history: bool,
                   durable: bool = False, shared_owner=None) -> None:
    """Publish a complete bundle per destination under the report writer lock."""
    # Stage copies belong to the invoking publisher until all of them are prepared.
    if durable:
        _sync_bundle(staged)
    if latest:
        latest_stage = staged.parent / "latest"
        shutil.copytree(staged, latest_stage)
        if durable:
            _sync_bundle(latest_stage)
    if history:
        history_dir = output / "history"
        history_dir.mkdir(exist_ok=True)
        history_stage = staged.parent / "history"
        shutil.copytree(staged, history_stage)
        if durable:
            _sync_bundle(history_stage)
        if shared_owner is not None:
            _share_bundle(history_stage, output, shared_owner, history)
        _install_directory(history_stage, history_dir / identity["report_id"])
        if durable:
            sync_directory(history_dir)
    if shared_owner is not None:
        _share_bundle(staged, output, shared_owner, history)
        if latest:
            _share_bundle(latest_stage, output, shared_owner, history)
    _replace_root(staged, output, identity, durable=durable)
    if latest:
        _install_directory(latest_stage, output / "latest")
    if durable:
        if latest:
            sync_directory(output / "latest")
        sync_directory(output / "charts")
        sync_directory(output)
        sync_directory(output.parent)
