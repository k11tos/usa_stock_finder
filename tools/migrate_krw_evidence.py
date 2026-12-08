"""Plan or install a quiesced, byte-preserving KRW evidence layout."""

import argparse
import ctypes
import json
import os
import re
import shutil
import stat
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.broker_equity import parse_broker_equity
from tools.krw_evidence_paths import (
    DIRECTORIES, FILENAMES, absolute_path, audit_path, lock_path, private_paths,
)
from tools.krw_flow_journal import digest, encode_json, require_settled
from tools.krw_twr import OperatorFlowPolicy, calculate_twr, load_external_flow_ledger, load_observation_calendar
from tools.reviewed_csv import read_locked, sync_directory, validated_copy


def _source_paths(data):
    live = data / "live"
    snapshots, calendar, ledger = (live / name for name in FILENAMES.values())
    return {
        Path("observations") / snapshots.name: snapshots,
        Path("calendar") / calendar.name: calendar,
        Path("calendar") / lock_path(calendar).name: lock_path(calendar),
        Path("ledger") / ledger.name: ledger,
        Path("ledger") / lock_path(ledger).name: lock_path(ledger),
    }


def _capture(sources):
    ledger = sources[Path("ledger") / FILENAMES["ledger"]]
    require_settled(ledger)
    if os.path.lexists(audit_path(ledger)):
        raise ValueError("Existing journal requires a separately reviewed path-binding migration.")
    contents, files = {}, {}
    with ExitStack() as stack:
        for relative, source in sources.items():
            lock = relative.name.endswith(".lock")
            raw, info = stack.enter_context(read_locked(
                source, "Migration source", blocking=False, max_bytes=0 if lock else None))
            mode = stat.S_IMODE(info.st_mode)
            allowed = 0o644 if relative.parts[0] == "observations" else 0o640
            if mode & ~allowed or not mode & 0o400 or info.st_dev != source.parent.stat().st_dev:
                raise ValueError("Unexpected source permissions or mount. Review original files privately.")
            contents[relative] = raw
            files[str(relative)] = {
                "sha256": digest(raw), "bytes": len(raw), "uid": info.st_uid, "gid": info.st_gid,
                "mode": mode, "device": info.st_dev, "inode": info.st_ino,
            }
    return contents, files


def _baseline(contents, policy):
    snapshots = contents[Path("observations") / FILENAMES["snapshots"]]
    loaded = parse_broker_equity(snapshots)
    if loaded.runs.malformed_input or loaded.rejected_records or loaded.ambiguous_selection:
        raise ValueError("Snapshot evidence is malformed, conflicting or ambiguous.")
    calendar = validated_copy(contents[Path("calendar") / FILENAMES["calendar"]], load_observation_calendar)
    ledger = validated_copy(contents[Path("ledger") / FILENAMES["ledger"]], load_external_flow_ledger)
    if not calendar.days or not ledger.initialized:
        raise ValueError("Calendar or ledger evidence is invalid.")
    cutover = next((i for i, row in enumerate(loaded.daily.to_dict("records")) if policy.matches(row)), None)
    if cutover is None:
        raise ValueError("Approved observation is missing or superseded.")
    kwargs = {"calendar": calendar}
    strict, baseline = calculate_twr(loaded.daily.iloc[:cutover + 1], ledger, **kwargs)
    if not baseline["returns_validated"]:
        raise ValueError("Historical TWR is not strictly verified through the approved observation.")
    assumed, _ = calculate_twr(loaded.daily, ledger, flow_policy=policy, **kwargs)
    if not strict.equals(assumed.loc[:cutover, strict.columns]):
        raise ValueError("The policy changes observations or returns in the strict historical prefix.")
    return len(strict)


def _identity(directory, uid, gid):
    return (uid if directory == "ledger" else os.geteuid(), gid)


def _mode(relative):
    if relative.parts[0] == "ledger":
        return 0o600
    return 0o640


def _check_tree(root, contents, uid, gid):
    if not os.path.lexists(root):
        return False
    absolute_path(root)
    if not root.is_dir() or set(p.name for p in root.iterdir()) != set(DIRECTORIES.values()):
        raise ValueError("Destination contains an incomplete or unexpected evidence layout.")
    if stat.S_IMODE(root.stat().st_mode) != 0o750 or (root.stat().st_uid, root.stat().st_gid) != (os.geteuid(), gid):
        raise ValueError("Destination evidence root ownership or mode differs.")
    for directory in DIRECTORIES.values():
        parent = absolute_path(root / directory)
        owner = _identity(directory, uid, gid)
        info = parent.stat()
        expected_mode = 0o700 if directory == "ledger" else 0o750
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (*owner, expected_mode):
            raise ValueError("Destination evidence directory ownership or mode differs.")
        if {p.name for p in parent.iterdir()} != {p.name for p in contents if p.parts[0] == directory}:
            raise ValueError("Destination contains unexpected files or operator history.")
    for relative, expected in contents.items():
        path = absolute_path(root / relative)
        with read_locked(path, "Destination", blocking=False, max_bytes=len(expected)) as (raw, info):
            if raw != expected or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
                    *_identity(relative.parts[0], uid, gid), _mode(relative)):
                raise ValueError("Destination contents, ownership or mode differ. Preserve newer evidence.")
    return True


def _write(path, raw, mode, uid, gid):
    with path.open("xb") as handle:
        os.fchmod(handle.fileno(), mode)
        os.fchown(handle.fileno(), uid, gid)
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())


def _install_new_directory(staged, target):
    """Linux atomic rename that fails even if a concurrent destination is empty."""
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    at_current_directory = -100
    no_replace = 1
    if rename(at_current_directory, os.fsencode(staged), at_current_directory, os.fsencode(target), no_replace):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _backup(root, contents, plan):
    """Persist originals and recovery metadata before installing the new layout."""
    target = root / plan["plan_id"]
    backups = {relative.name: raw for relative, raw in contents.items()}
    backups["plan.json"] = encode_json(plan)
    if os.path.lexists(target):
        if not absolute_path(target).is_dir() or stat.S_IMODE(target.stat().st_mode) != 0o700:
            raise ValueError("Existing recovery backup is not a private directory.")
        if {p.name for p in target.iterdir()} != set(backups):
            raise ValueError("Existing recovery backup is incomplete or has unexpected files.")
        for name, raw in backups.items():
            with read_locked(absolute_path(target / name), "Backup", max_bytes=len(raw), blocking=False) as saved:
                if saved[0] != raw or stat.S_IMODE(saved[1].st_mode) != 0o600:
                    raise ValueError("Existing recovery backup differs from the approved plan.")
        return
    with TemporaryDirectory(prefix=".krw-backup-", dir=root) as temporary:
        staged = Path(temporary) / "backup"
        staged.mkdir(mode=0o700)
        for name, raw in backups.items():
            _write(staged / name, raw, 0o600, os.geteuid(), os.getegid())
        sync_directory(staged)
        _install_new_directory(staged, target)
        sync_directory(root)


def _install(data, sources, contents, plan):
    uid, gid = plan["service_uid"], plan["service_gid"]
    target = data / "krw"
    with TemporaryDirectory(prefix=".krw-layout-", dir=data) as temporary:
        staged = Path(temporary) / "krw"
        staged.mkdir(mode=0o750)
        os.chown(staged, os.geteuid(), gid)
        staged.chmod(0o750)
        for name in DIRECTORIES.values():
            path = staged / name
            path.mkdir(mode=0o700)
            os.chown(path, *_identity(name, uid, gid))
            path.chmod(0o700 if name == "ledger" else 0o750)
        for relative, raw in contents.items():
            _write(staged / relative, raw, _mode(relative), *_identity(relative.parts[0], uid, gid))
        _check_tree(staged, contents, uid, gid)
        for name in DIRECTORIES.values():
            sync_directory(staged / name)
        sync_directory(staged)
        if _capture(sources)[1] != plan["sources"]:
            raise ValueError("Source changed during preparation. Preserve the backup and preview again.")
        if not _check_tree(target, contents, uid, gid):
            _install_new_directory(staged, target)
        sync_directory(data)


def _plan(data, backup, uid, gid, policy):
    sources = _source_paths(data)
    private_paths([*sources.values(), audit_path(sources[Path("ledger") / FILENAMES["ledger"]]), data / "krw", backup])
    if not data.is_dir() or not backup.is_dir() or stat.S_IMODE(backup.stat().st_mode) != 0o700:
        raise ValueError("Use an existing data directory and a separate mode-0700 backup directory.")
    if backup.is_relative_to(data) or data.is_relative_to(backup):
        raise ValueError("Keep recovery backups outside the persistent data tree.")
    contents, files = _capture(sources)
    count = _baseline(contents, policy)
    installed = _check_tree(data / "krw", contents, uid, gid)
    needed = sum(len(raw) for raw in contents.values()) + 65536
    same_device = data.stat().st_dev == backup.stat().st_dev
    if not installed and shutil.disk_usage(data).free < needed * (2 if same_device else 1):
        raise ValueError("Insufficient free space on the data filesystem.")
    if shutil.disk_usage(backup).free < needed and not installed:
        raise ValueError("Insufficient free space on the backup filesystem.")
    plan = {
        "version": 1, "data": str(data), "backup": str(backup), "sources": files,
        "service_uid": uid, "service_gid": gid, "stock_uid": os.geteuid(),
        "cutover_run": policy.effective_from_run_id, "cutover_kst": policy.effective_from_kst,
        "verified_observation_count": count,
    }
    plan["plan_id"] = digest(encode_json(plan))
    return plan, sources, contents, installed


def main(argv=None):
    """Emit a private plan by default; never stop services or modify configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "backup"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    for name in ("service-uid", "service-gid"):
        parser.add_argument(f"--{name}", required=True, type=int)
    parser.add_argument("--cutover-run", required=True)
    parser.add_argument("--cutover-kst", required=True)
    parser.add_argument("--apply", metavar="PLAN_ID")
    parser.add_argument("--quiesced", action="store_true")
    args = parser.parse_args(argv)
    if args.apply and (not args.quiesced or not re.fullmatch(r"[a-f0-9]{64}", args.apply)):
        parser.error("--apply requires the approved plan ID and --quiesced")
    if min(args.service_uid, args.service_gid) <= 0:
        parser.error("Management UID and GID must both be non-root")
    try:
        data, backup = absolute_path(args.data), absolute_path(args.backup)
        policy = OperatorFlowPolicy(args.cutover_run, args.cutover_kst)
        plan, sources, contents, installed = _plan(data, backup, args.service_uid, args.service_gid, policy)
        if args.apply:
            if args.apply != plan["plan_id"]:
                raise ValueError("Plan changed. Obtain a new approval before applying.")
            _backup(backup, contents, plan)
            if not installed:
                _install(data, sources, contents, plan)
            else:
                sync_directory(data)
    except (OSError, ValueError, TypeError) as exc:
        print(f"KRW evidence migration blocked: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({**plan, "status": "installed" if installed or args.apply else "preview"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
