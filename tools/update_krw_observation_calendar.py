"""Plan or atomically extend the KRW calendar from a reviewed KST policy."""

from __future__ import annotations

import argparse
import csv
import fcntl
import io
import json
import os
import re
import stat
import sys
from contextlib import contextmanager, nullcontext
from datetime import date, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from tools.broker_equity import KST
from tools.krw_twr import CALENDAR_HEADERS, load_observation_calendar

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
POLICY_FIELDS = {
    "schema_version", "revision", "timezone", "effective_start", "effective_end",
    "weekdays", "reviewed", "review_ref", "exceptions",
}
EXCEPTION_FIELDS = {"date", "collection", "reviewed", "review_ref"}
READ_FLAGS = os.O_NONBLOCK | os.O_NOFOLLOW


def _iso_date(value: str) -> date:
    try:
        day = date.fromisoformat(value)
    except (ValueError, TypeError):
        raise ValueError("Use ISO dates in YYYY-MM-DD format.") from None
    if day.isoformat() != value:
        raise ValueError("Use ISO dates in YYYY-MM-DD format.")
    return day


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Policy contains duplicate JSON keys.")
    return obj


def _reviewed(record, fields):
    if not isinstance(record, dict) or record.keys() != fields or record["reviewed"] is not True:
        raise ValueError("Policy and exceptions require the exact schema and explicit review.")
    _reference(record["review_ref"])


def _reference(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", value):
        raise ValueError("Use a short, opaque revision or review reference.")


def _planned_rows(policy_path, start, end):
    with policy_path.open(encoding="utf-8") as handle:
        policy = json.load(handle, object_pairs_hook=_unique_keys)
    _reviewed(policy, POLICY_FIELDS)
    version = policy["schema_version"]
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise ValueError("Unsupported policy schema version.")
    if policy["timezone"] != KST.key:
        raise ValueError("Policy timezone must be Asia/Seoul.")
    _reference(policy["revision"])
    first, last = _iso_date(policy["effective_start"]), _iso_date(policy["effective_end"])
    if not first <= start <= end <= last:
        raise ValueError("Requested inclusive dates must be ordered and within the policy effective dates.")
    weekdays = policy["weekdays"]
    if (not isinstance(weekdays, list) or any(day not in WEEKDAYS for day in weekdays)
            or len(weekdays) != len(set(weekdays))):
        raise ValueError("Policy weekdays must be a list of unique mon through sun codes.")
    exceptions = _reviewed_exceptions(policy["exceptions"], first, last)
    return _schedule_rows(policy, exceptions, start, end)


def _reviewed_exceptions(records, first, last):
    if not isinstance(records, list):
        raise ValueError("Policy exceptions must be a list.")
    exceptions = {}
    for record in records:
        _reviewed(record, EXCEPTION_FIELDS)
        day = _iso_date(record["date"])
        if not first <= day <= last or day in exceptions:
            raise ValueError("Policy contains an out-of-bounds or duplicate exception date.")
        if record["collection"] not in ("scheduled", "closed"):
            raise ValueError("Exception collection must be scheduled or closed.")
        exceptions[day] = record
    return exceptions


def _schedule_rows(policy, exceptions, start, end):
    source = (f"policy={policy['revision']} review={policy['review_ref']} "
              f"effective={policy['effective_start']}/{policy['effective_end']}")
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        if day in exceptions:
            exception = exceptions[day]
            yield (day.isoformat(), exception["collection"], "verified",
                   f"{source} exception={exception['review_ref']}", "Reviewed KST collector exception")
        else:
            collection = "scheduled" if WEEKDAYS[day.weekday()] in policy["weekdays"] else "closed"
            yield day.isoformat(), collection, "verified", source, "Reviewed KST collector weekdays"


@contextmanager
def _writer_lock(path):
    # The sidecar stays at the same inode across calendar replacements.
    lock_path = path.with_name(path.name + ".lock")
    with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | READ_FLAGS, 0o600), "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o022:
            raise ValueError("Calendar sidecar must be a regular, privately writable file.")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read_existing(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | READ_FLAGS)
    except FileNotFoundError:
        return b"", None
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Existing calendar must be a regular file.")
        fcntl.flock(handle, fcntl.LOCK_SH)
        return handle.read(), info


def _validated_days(staged):
    staged.flush()
    calendar = load_observation_calendar(staged.name)
    if calendar.warnings:
        raise ValueError("Calendar CSV is invalid according to the KRW report loader.")
    return calendar.days


def _additions(rows, existing):
    additions, conflicts = [], []
    no_ops = 0
    for row in rows:
        day, collection = row[:2]
        if day not in existing:
            additions.append(row)
        elif existing[day] == collection:
            no_ops += 1
        else:
            conflicts.append((day, existing[day], collection))
    return additions, no_ops, conflicts


def _append_rows(staged, original, additions):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    if not original:
        writer.writerow(CALENDAR_HEADERS)
    elif not original.endswith((b"\r", b"\n")):
        output.write("\r\n")
    writer.writerows(additions)
    staged.write(output.getvalue().encode("utf-8"))


def _replace(staged, path, previous):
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
                "Calendar replaced, but directory sync failed. Verify the target before retrying."
            ) from exc
    finally:
        os.close(directory)


def _update(path, rows, apply):
    original, previous = _read_existing(path)
    # A plan never creates files in the calendar directory.
    with NamedTemporaryFile(dir=path.parent if apply else None, delete_on_close=False) as staged:
        staged.write(original)
        existing = _validated_days(staged) if previous is not None else {}
        additions, no_ops, conflicts = _additions(rows, existing)
        if additions and not conflicts:
            _append_rows(staged, original, additions)
            _validated_days(staged)
            if apply:
                _replace(staged, path, previous)
    return additions, no_ops, conflicts


def main(argv=None) -> int:
    """Return 0 for success, 1 for invalid input or I/O, 2 for usage, 3 for conflicts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calendar", required=True, type=Path, help="Explicit calendar CSV path")
    parser.add_argument("--policy", required=True, type=Path, help="Operator-reviewed JSON policy")
    parser.add_argument("--start", required=True, help="First KST date, inclusive")
    parser.add_argument("--end", required=True, help="Last KST date, inclusive")
    parser.add_argument("--apply", action="store_true", help="Write changes (default is plan only)")
    args = parser.parse_args(argv)
    try:
        rows = _planned_rows(args.policy, _iso_date(args.start), _iso_date(args.end))
        with _writer_lock(args.calendar) if args.apply else nullcontext():
            additions, no_ops, conflicts = _update(args.calendar, rows, args.apply)
    except (OSError, ValueError) as exc:
        if isinstance(exc, OSError):
            message = exc.strerror or "file operation failed"
        elif isinstance(exc, (UnicodeError, json.JSONDecodeError)):
            message = "Invalid policy or calendar encoding, syntax or field types."
        else:
            message = str(exc)
        print(f"Calendar update failed. {message}", file=sys.stderr)
        return 1
    status = "Applied" if args.apply else "Plan"
    if conflicts:
        status = "Conflict (no changes written)"
    print(f"{status}: additions={len(additions)} no-ops={no_ops} conflicts={len(conflicts)}")
    for day, collection, _, source, _ in additions:
        print(f"  + {day} {collection} {source}")
    for day, existing, requested in conflicts:
        print(f"  ! {day} existing={existing} requested={requested}")
    return 3 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
