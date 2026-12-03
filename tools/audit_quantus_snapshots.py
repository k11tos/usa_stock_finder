"""Audit archived Quantus snapshots offline without exporting constituents."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from hashlib import sha256
import io
from itertools import combinations
import json
from pathlib import Path
import re
from typing import NoReturn

from tools.build_quantus_union import normalize_symbol

_SCHEMA_VERSION = 1
_CHECKOUT = Path(__file__).resolve().parents[1]
_TICKER = re.compile(r"[A-Z][A-Z0-9]{0,19}(?:[-.][A-Z0-9]{1,10})?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class AuditError(ValueError):
    """An input failure with a fixed, non-sensitive diagnostic code."""


@dataclass
class Capture:  # pylint: disable=too-many-instance-attributes
    """Private manifest entry with explicitly supplied provenance."""

    path: str
    source_kind: str
    verification_status: str
    selection_date: date | None
    available_at: datetime | None
    effective_from: datetime | None
    effective_to: datetime | None
    evidence_count: int
    expected_sha256: str | None


@dataclass
class Inventory:  # pylint: disable=too-many-instance-attributes
    """Aggregate file diagnostics and a private working set."""

    byte_sha256: str | None = None
    membership_sha256: str | None = None
    mtime_hint_utc: str | None = None
    row_count: int | None = None
    blank_rows: int | None = None
    invalid_rows: int | None = None
    duplicate_rows: int | None = None
    error: str | None = None
    symbols: set[str] = field(default_factory=set, repr=False)
    ordered_symbols: list[str] = field(default_factory=list, repr=False)


def parse_timestamp(value: object) -> datetime:
    """Parse a timestamp with an explicit, known offset and normalize to UTC."""
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value) or value.endswith("-00:00"):
        raise AuditError("invalid_timestamp")
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError):
        raise AuditError("invalid_timestamp") from None


def is_canonical_symbol(value: str) -> bool:
    """Check an already normalized ticker against the archive's syntax."""
    return "." not in value and _TICKER.fullmatch(value) is not None


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _external_root(manifest: Path) -> Path:
    root = manifest.parent.resolve()
    if root.is_relative_to(_CHECKOUT) or _CHECKOUT.is_relative_to(root):
        raise AuditError("external_directory_required")
    return root


def _readable_file(root: Path, value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise AuditError("unsafe_input_path")
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise AuditError("unsafe_input_path")
    if not resolved.is_file():
        raise FileNotFoundError
    return resolved


def read_external_bytes(path: Path) -> bytes:
    """Read a file under an external, operator-controlled directory."""
    return _readable_file(_external_root(path), path.name).read_bytes()


def _parse_capture(item: dict) -> Capture:  # pylint: disable=too-many-locals
    path = item.get("path")
    kind = item.get("source_kind")
    status = item.get("verification_status")
    evidence = item.get("provenance_evidence", [])
    digest = item.get("expected_sha256")
    if not isinstance(path, str) or not path:
        raise AuditError("invalid_snapshot_path")
    if kind not in ("raw", "derived", "unknown"):
        raise AuditError("invalid_source_kind")
    if status not in ("verified", "unverified", "rejected"):
        raise AuditError("invalid_verification_status")
    if not isinstance(evidence, list) or not all(isinstance(ref, str) and ref.strip() for ref in evidence):
        raise AuditError("invalid_provenance_evidence")
    if digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
        raise AuditError("invalid_expected_sha256")
    selection = item.get("selection_date")
    if selection is not None:
        if not isinstance(selection, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", selection):
            raise AuditError("invalid_selection_date")
        try:
            selection = date.fromisoformat(selection)
        except ValueError:
            raise AuditError("invalid_selection_date") from None
    times = [item.get(key) for key in ("available_at", "effective_from", "effective_to")]
    available, start, end = (parse_timestamp(value) if value is not None else None for value in times)
    return Capture(path, kind, status, selection, available, start, end, len(evidence), digest)


def _parse_rows(payload: bytes, result: Inventory) -> None:
    reader = csv.reader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    header = [column.strip() for column in next(reader, [])]
    if header.count("Code") != 1:
        raise AuditError("missing_or_ambiguous_code_header")
    code_index = header.index("Code")
    rows = blanks = invalid = duplicates = 0
    symbols: set[str] = set()
    for row in reader:
        rows += 1
        if not any(value.strip() for value in row):
            blanks += 1
            continue
        if len(row) != len(header):
            invalid += 1
            continue
        raw = row[code_index].strip()
        if not raw:
            blanks += 1
            continue
        symbol = normalize_symbol(raw).replace(".", "-")
        if not raw.isascii() or raw.upper().endswith("-US-US") or not is_canonical_symbol(symbol):
            invalid += 1
            continue
        if symbol in symbols:
            duplicates += 1
        else:
            result.ordered_symbols.append(symbol)
        symbols.add(symbol)
    result.row_count = rows
    result.blank_rows = blanks
    result.invalid_rows = invalid
    result.duplicate_rows = duplicates
    result.symbols = symbols
    canonical = "".join(f"{symbol}\n" for symbol in sorted(symbols)).encode("ascii")
    result.membership_sha256 = sha256(canonical).hexdigest()


def _inventory(root: Path, capture: Capture) -> Inventory:
    result = Inventory()
    try:
        path = _readable_file(root, capture.path)
        payload = path.read_bytes()
        result.byte_sha256 = sha256(payload).hexdigest()
        result.mtime_hint_utc = _iso(datetime.fromtimestamp(path.stat().st_mtime, UTC))
        _parse_rows(payload, result)
    except AuditError as exc:
        result.error = str(exc)
    except (UnicodeError, csv.Error):
        result.error = "invalid_utf8_or_csv"
    except FileNotFoundError:
        result.error = "missing_snapshot_file"
    except (OSError, RuntimeError, ValueError, OverflowError):
        result.error = "unreadable_snapshot_file"
    return result


def _exclusions(capture: Capture, inventory: Inventory, as_of: datetime) -> list[str]:
    issues = []
    if inventory.error:
        issues.append(inventory.error)
    elif inventory.invalid_rows or not inventory.symbols:
        issues.append("invalid_rows_or_empty_membership")
    if capture.source_kind != "raw":
        issues.append("source_not_raw")
    if capture.verification_status != "verified" or not capture.evidence_count:
        issues.append("unverified_provenance")
    if not capture.expected_sha256:
        issues.append("missing_expected_sha256")
    elif capture.expected_sha256 != inventory.byte_sha256:
        issues.append("source_sha256_mismatch")
    available, start, end = capture.available_at, capture.effective_from, capture.effective_to
    if available is None or start is None or end is None:
        issues.append("unknown_availability_or_effective_interval")
    if available is not None and available > as_of:
        issues.append("future_availability")
    if start is not None:
        if start >= as_of:
            issues.append("outside_as_of")
        if (end is not None and end <= start) or (available is not None and available > start):
            issues.append("invalid_point_in_time_order")
    return issues


def _snapshot_report(capture: Capture, inventory: Inventory, as_of: datetime) -> dict:
    return {
        "source_kind": capture.source_kind,
        "verification_status": capture.verification_status,
        "selection_date": _iso(capture.selection_date),
        "available_at": _iso(capture.available_at),
        "effective_from": _iso(capture.effective_from),
        "effective_to": _iso(capture.effective_to),
        "provenance_evidence_count": capture.evidence_count,
        "expected_sha256_matches": (
            inventory.byte_sha256 == capture.expected_sha256 if capture.expected_sha256 else None
        ),
        "byte_sha256": inventory.byte_sha256,
        "membership_sha256": inventory.membership_sha256,
        "mtime_hint_utc": inventory.mtime_hint_utc,
        "row_count": inventory.row_count,
        "unique_tickers": len(inventory.symbols) if inventory.row_count is not None else None,
        "blank_rows": inventory.blank_rows,
        "invalid_rows": inventory.invalid_rows,
        "duplicate_rows": inventory.duplicate_rows,
        "replay_exclusions": _exclusions(capture, inventory, as_of),
    }


def _compare(pair: tuple[int, int], files: list[Inventory]) -> dict:
    left, right = (files[index - 1] for index in pair)
    # Even malformed sources can have identical bytes. Membership comparisons
    # require successful parsing, nonempty sets and zero invalid rows.
    comparable = all(file.symbols and not file.invalid_rows for file in (left, right))
    return {
        "entries": pair,
        "same_bytes": left.byte_sha256 == right.byte_sha256 if left.byte_sha256 and right.byte_sha256 else None,
        "same_membership": left.symbols == right.symbols if comparable else None,
        "intersection": len(left.symbols & right.symbols) if comparable else None,
        "union": len(left.symbols | right.symbols) if comparable else None,
    }


def _check_union(spec: dict, target: int, files: list[Inventory], captures: list[Capture]) -> dict:
    sources = spec.get("component_entries")
    if (
        not isinstance(sources, list) or not sources
        or any(
            not isinstance(index, int) or isinstance(index, bool) or not 1 <= index <= len(files)
            for index in sources
        )
        or len(set(sources)) != len(sources) or target in sources
        or captures[target - 1].source_kind != "derived"
        or any(captures[index - 1].source_kind != "raw" for index in sources)
    ):
        raise AuditError("invalid_union_definition")
    actual = files[target - 1]
    components = [files[index - 1] for index in sources]
    result = {"derived_entry": target, "component_entries": sources, "status": "INCONCLUSIVE"}
    if all(file.symbols and not file.invalid_rows for file in [actual, *components]):
        expected = set().union(*(file.symbols for file in components))
        result.update(
            status="EQUAL" if actual.symbols == expected else "DIFFERENT",
            expected_unique=len(expected),
            missing=len(expected - actual.symbols),
            unexpected=len(actual.symbols - expected),
        )
    return result


def _intervals(captures: list[Capture], reports: list[dict]) -> list[tuple[datetime, datetime]]:
    eligible = {}
    for capture, report in zip(captures, reports, strict=True):
        if not report["replay_exclusions"]:
            key = (report["byte_sha256"], capture.effective_from, capture.effective_to)
            eligible.setdefault(key, []).append(report)
    clashes = set()
    for left, right in combinations(eligible, 2):
        if max(left[1], right[1]) < min(left[2], right[2]):
            clashes.update((left, right))
    for key in clashes:
        for report in eligible[key]:
            report["replay_exclusions"].append("overlapping_active_interval")
    return sorted((start, end) for digest, start, end in eligible if (digest, start, end) not in clashes)


def _coverage(intervals: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> dict:
    covered = []
    gaps = []
    cursor = start
    for lower, upper in intervals:
        lower, upper = max(lower, start), min(upper, end)
        if lower >= upper:
            continue
        if cursor < lower:
            gaps.append([_iso(cursor), _iso(lower)])
        covered.append([_iso(lower), _iso(upper)])
        cursor = upper
    if cursor < end:
        gaps.append([_iso(cursor), _iso(end)])
    return {"window": [_iso(start), _iso(end)], "snapshot_intervals": covered, "snapshot_gaps": gaps}


@dataclass(frozen=True)
class Snapshot:
    """Private attested capture in original row order and its clipped interval."""

    start: datetime
    end: datetime
    symbols: tuple[str, ...]
    digest: str


def _read_archive(manifest: Path) -> tuple:
    root = _external_root(manifest)
    payload = _readable_file(root, manifest.name).read_bytes()
    spec = json.loads(payload.decode("utf-8-sig"))
    if not isinstance(spec, dict):
        raise AuditError("invalid_manifest_schema")
    version = spec.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != _SCHEMA_VERSION:
        raise AuditError("unsupported_schema_version")
    start = parse_timestamp(spec.get("coverage_from"))
    end = parse_timestamp(spec.get("as_of"))
    if start >= end:
        raise AuditError("invalid_coverage_window")
    entries = spec.get("snapshots")
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise AuditError("invalid_snapshots")
    captures = [_parse_capture(item) for item in entries]
    files = [_inventory(root, capture) for capture in captures]
    return payload, entries, start, end, captures, files


def load_snapshots(manifest: Path) -> tuple[tuple[Snapshot, ...], str]:
    """Read verified, nonoverlapping captures for local simulation."""
    payload, _, start, stop, captures, files = _read_archive(manifest)
    reports = [
        _snapshot_report(capture, file, stop)
        for capture, file in zip(captures, files, strict=True)
    ]
    _intervals(captures, reports)
    snapshots = {}
    for capture, file, report in zip(captures, files, reports, strict=True):
        if report["replay_exclusions"]:
            continue
        lower, upper = max(capture.effective_from, start), min(capture.effective_to, stop)
        if lower < upper:
            key = (lower, upper, file.byte_sha256)
            snapshots[key] = Snapshot(lower, upper, tuple(file.ordered_symbols), file.byte_sha256)
    return tuple(sorted(snapshots.values(), key=lambda item: item.start)), sha256(payload).hexdigest()


def audit(manifest: Path | None) -> dict:  # pylint: disable=too-many-locals
    """Read a private manifest and return only aggregate diagnostics."""
    result = {
        "schema_version": _SCHEMA_VERSION,
        "status": "BLOCKED_INPUT",
        "coverage": None,
        "market_data_coverage": {
            "exchange_sessions": "NOT_ASSESSED",
            "prices": "NOT_ASSESSED",
            "listings_and_delistings": "NOT_ASSESSED",
            "corporate_actions": "NOT_ASSESSED",
        },
    }
    if manifest is None:
        return result
    try:
        payload, entries, start, end, captures, files = _read_archive(manifest)
    except FileNotFoundError:
        return result
    reports = [_snapshot_report(capture, file, end) for capture, file in zip(captures, files, strict=True)]
    comparisons = [_compare(pair, files) for pair in combinations(range(1, len(files) + 1), 2)]
    unions = [
        _check_union(item, index, files, captures)
        for index, item in enumerate(entries, 1) if "component_entries" in item
    ]
    coverage = _coverage(_intervals(captures, reports), start, end)
    byte_hashes = {file.byte_sha256 for file in files if file.byte_sha256}
    memberships = {file.membership_sha256 for file in files if file.symbols and not file.invalid_rows}
    status = "INCONCLUSIVE" if coverage["snapshot_gaps"] else "SNAPSHOT_COVERAGE_ATTESTED"
    if not byte_hashes:
        status = "BLOCKED_INPUT"
    return {
        **result,
        "status": status,
        "coverage": coverage,
        "unique_byte_snapshots": len(byte_hashes),
        "unique_valid_memberships": len(memberships),
        "manifest_sha256": sha256(payload).hexdigest(),
        "snapshots": reports,
        "comparisons": comparisons,
        "union_checks": unions,
    }


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse's normal errors can echo private paths or other input values.
        raise AuditError("invalid_arguments")


def main(argv: list[str] | None = None) -> int:
    """Print redacted JSON to stdout; never open an output file."""
    parser = _ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--manifest", type=Path, help="manifest in a private external directory")
    try:
        report = audit(parser.parse_args(argv).manifest)
    except AuditError as exc:
        report = {"schema_version": _SCHEMA_VERSION, "status": "INVALID_INPUT", "error": str(exc)}
    except (OSError, RuntimeError, ValueError, OverflowError):
        report = {"schema_version": _SCHEMA_VERSION, "status": "INVALID_INPUT", "error": "unreadable_manifest"}
    print(json.dumps(report, indent=2))
    return 2 if report["status"] == "INVALID_INPUT" else 0


if __name__ == "__main__":
    raise SystemExit(main())
