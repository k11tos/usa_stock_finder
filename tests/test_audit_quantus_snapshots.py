"""Offline contract tests for the Stage A snapshot auditor."""

from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tools.audit_quantus_snapshots import audit

_CLI = [sys.executable, "-B", "-m", "tools.audit_quantus_snapshots"]
_FIXTURES = Path("docs/research/quantus_snapshot_example")
_WINDOW = {"coverage_from": "2027-01-04T14:30:00Z", "as_of": "2027-04-05T13:30:00Z"}


def _write_snapshot(root, number, symbols, **overrides):
    file = root / f"private-original-{number}.csv"
    payload = ("Code\n" + "\n".join(symbols) + "\n").encode()
    file.write_bytes(payload)
    return {
        "path": file.name,
        "source_kind": "raw",
        "verification_status": "verified",
        "expected_sha256": sha256(payload).hexdigest(),
        "selection_date": "2027-01-02",
        "available_at": "2027-01-03T09:00:00+09:00",
        "effective_from": "2027-01-04T09:30:00-05:00",
        "effective_to": "2027-04-05T09:30:00-04:00",
        "provenance_evidence": ["private-review-evidence-never-echo"],
        **overrides,
    }


def _manifest(root, *entries):
    path = root / "private-manifest.json"
    path.write_text(json.dumps({"schema_version": 1, **_WINDOW, "snapshots": entries}), encoding="utf-8")
    return path


def _run_cli(*args):
    return subprocess.run([*_CLI, *args], capture_output=True, check=False, text=True, timeout=10)


def test_canonical_membership_and_byte_identity(tmp_path):
    """A BOM/quoted CSV, order and share-class spelling affect only the byte hash."""
    symbols = [f"ZZS{index}" for index in range(7)] + ["ZZS.A"]
    first = _write_snapshot(tmp_path, 1, symbols)
    second = _write_snapshot(tmp_path, 2, symbols)
    third = _write_snapshot(tmp_path, 3, [], verification_status="unverified")
    payload = ('\ufeffDescription,Code\r\n' + "".join(
        f'"embedded,\r\nline"," {symbol.lower().replace(".", "/")}-us "\r\n'
        for symbol in reversed(symbols)
    )).encode()
    (tmp_path / third["path"]).write_bytes(payload)
    report = audit(_manifest(tmp_path, first, second, third))
    assert report["status"] == "SNAPSHOT_COVERAGE_ATTESTED"
    assert report["unique_byte_snapshots"] == 2
    assert report["coverage"]["snapshot_intervals"] == [
        ["2027-01-04T14:30:00+00:00", "2027-04-05T13:30:00+00:00"],
    ]
    assert [entry["unique_tickers"] for entry in report["snapshots"]] == [8, 8, 8]
    assert [entry["row_count"] for entry in report["snapshots"]] == [8, 8, 8]
    assert len({entry["membership_sha256"] for entry in report["snapshots"]}) == 1
    assert report["snapshots"][2]["byte_sha256"] == sha256(payload).hexdigest()
    identical, same_set, _ = report["comparisons"]
    assert identical["same_bytes"] is True
    assert same_set == {"entries": (1, 3), "same_bytes": False, "same_membership": True,
                        "intersection": 8, "union": 8}


@pytest.mark.parametrize("match", [True, False])
def test_derived_59_rows_require_set_equality(tmp_path, match):
    """Count equality cannot establish the lineage of a derived file."""
    first = [f"ZZS{index}" for index in range(40)]
    second = [f"ZZS{index}" for index in range(9, 59)]
    combined = [*first, *second[31:]]
    if not match:
        combined[-1] = "ZZWRONG"
    report = audit(_manifest(
        tmp_path,
        _write_snapshot(tmp_path, 1, first),
        _write_snapshot(tmp_path, 2, second),
        _write_snapshot(tmp_path, 3, combined, source_kind="derived", component_entries=[1, 2]),
    ))
    assert report["snapshots"][2]["row_count"] == 59
    assert "source_not_raw" in report["snapshots"][2]["replay_exclusions"]
    assert report["union_checks"] == [{
        "derived_entry": 3, "component_entries": [1, 2],
        "status": "EQUAL" if match else "DIFFERENT", "expected_unique": 59,
        "missing": int(not match), "unexpected": int(not match),
    }]


def test_row_diagnostics_and_invalid_csv(tmp_path):
    """Malformed records stay visible and cannot establish valid historical coverage."""
    first = _write_snapshot(tmp_path, 1, ["ZZS-US", "", " zzs ", "ZZS-KR²", "ZZS,extra", "ZZS-US-US"])
    second = _write_snapshot(tmp_path, 2, ['"PRIVATE-MALFORMED'])
    third = _write_snapshot(tmp_path, 3, ["ZZQ"])
    (tmp_path / third["path"]).write_bytes(b"Code,Code\nZZQ,ZZR\n")
    report = audit(_manifest(tmp_path, first, second, third))
    row, syntax_error, bad_header = report["snapshots"]
    assert report["status"] == "INCONCLUSIVE"
    assert [row[key] for key in ("row_count", "blank_rows", "invalid_rows", "duplicate_rows", "unique_tickers")] == [
        6, 1, 3, 1, 1,
    ]
    assert "invalid_rows_or_empty_membership" in row["replay_exclusions"]
    assert "invalid_utf8_or_csv" in syntax_error["replay_exclusions"]
    assert "missing_or_ambiguous_code_header" in bad_header["replay_exclusions"]
    assert all(pair["same_membership"] is None for pair in report["comparisons"])


def test_unknown_effective_date_and_future_availability(tmp_path):
    """File names, mtime and a verified label cannot fill an unknown interval."""
    unknown = _write_snapshot(tmp_path, 20260331, ["ZZQ"], effective_from=None, effective_to=None)
    future = _write_snapshot(tmp_path, 2, ["ZZS"], available_at="2027-05-01T00:00:00Z")
    report = audit(_manifest(tmp_path, unknown, future))
    unknown_row, future_row = report["snapshots"]
    assert unknown_row["mtime_hint_utc"]
    assert unknown_row["effective_from"] is None
    assert "unknown_availability_or_effective_interval" in unknown_row["replay_exclusions"]
    assert "future_availability" in future_row["replay_exclusions"]
    assert "invalid_point_in_time_order" in future_row["replay_exclusions"]
    assert report["coverage"]["snapshot_intervals"] == []
    assert report["coverage"]["snapshot_gaps"] == [report["coverage"]["window"]]


def test_overlap_excludes_both_and_touching_boundaries_pass(tmp_path):
    """Distinct simultaneous snapshots cannot be chosen by manifest order."""
    first = _write_snapshot(tmp_path, 1, ["ZZQ"], effective_to="2027-02-01T14:30:00Z")
    second = _write_snapshot(tmp_path, 2, ["ZZS"], effective_from="2027-02-01T14:30:00Z")
    manifest = _manifest(tmp_path, first, second)
    assert audit(manifest)["status"] == "SNAPSHOT_COVERAGE_ATTESTED"
    second["effective_from"] = "2027-02-01T14:29:59Z"
    report = audit(_manifest(tmp_path, first, second))
    assert report["coverage"]["snapshot_intervals"] == []
    assert all("overlapping_active_interval" in row["replay_exclusions"] for row in report["snapshots"])


def test_cli_redacts_values_and_never_writes(tmp_path, monkeypatch):
    """No payload, identifying path, evidence or tickers reach either output stream."""
    entry = _write_snapshot(tmp_path, 1, ["ZZSECRETTICKER"])
    manifest = _manifest(tmp_path, entry)
    before = {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in tmp_path.iterdir()}
    sample = _run_cli("--manifest", str(manifest))
    assert sample.returncode == 0 and not sample.stderr
    for private in (str(tmp_path), "private-original", "private-manifest", "private-review", "ZZSECRETTICKER"):
        assert private not in sample.stdout
    assert before == {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in tmp_path.iterdir()}

    fake_checkout = tmp_path / "checkout"
    protected = fake_checkout / "portfolio" / "portfolio.csv"
    protected.parent.mkdir(parents=True)
    protected.write_bytes(b"unchanged")
    direct_write = _run_cli("--manifest", str(manifest), "--output", str(protected))
    assert direct_write.returncode == 2 and not direct_write.stderr
    assert str(protected) not in direct_write.stdout
    assert protected.read_bytes() == b"unchanged"

    auditor = import_module("tools.audit_quantus_snapshots")
    monkeypatch.setattr(auditor, "_CHECKOUT", fake_checkout)
    with pytest.raises(auditor.AuditError, match="external_directory_required"):
        audit(fake_checkout / "portfolio" / "manifest.json")


def test_private_archive_cannot_follow_symlink_outside(tmp_path):
    """A symlink to another directory cannot expose a source's fingerprint."""
    external = tmp_path / "inputs"
    external.mkdir()
    private = tmp_path / "other-private.csv"
    private.write_bytes(b"Code\nZZOTHER\n")
    entry = _write_snapshot(external, 1, ["ZZS"])
    path = external / entry["path"]
    path.unlink()
    path.symlink_to(private)
    report = audit(_manifest(external, entry))
    assert report["status"] == "BLOCKED_INPUT"
    assert report["snapshots"][0]["byte_sha256"] is None
    assert "unsafe_input_path" in report["snapshots"][0]["replay_exclusions"]


@pytest.mark.parametrize("value", ["2027-01-01", "2027-01-01T10:00:00", "2027-01-01T10:00:00+12:99"])
def test_wall_clock_requires_valid_offset(tmp_path, value):
    """Ambiguous and malformed offsets fail schema validation with a fixed code."""
    entry = _write_snapshot(tmp_path, 1, ["ZZS"], effective_from=value)
    report = _run_cli("--manifest", str(_manifest(tmp_path, entry)))
    assert report.returncode == 2 and not report.stderr
    assert json.loads(report.stdout)["error"] == "invalid_timestamp"
    assert value not in report.stdout


def test_missing_inputs_and_checked_in_example(tmp_path):
    """The checked-in example is runnable from an external directory."""
    assert json.loads(_run_cli().stdout)["status"] == "BLOCKED_INPUT"
    assert audit(tmp_path / "missing.json")["status"] == "BLOCKED_INPUT"
    example = tmp_path / "example"
    shutil.copytree(_FIXTURES, example)
    run = _run_cli("--manifest", str(example / "manifest.json"))
    assert run.returncode == 0 and not run.stderr
    report = json.loads(run.stdout)
    assert report["status"] == "SNAPSHOT_COVERAGE_ATTESTED"
    assert report["union_checks"][0]["status"] == "EQUAL"
    assert all(value == "NOT_ASSESSED" for value in report["market_data_coverage"].values())
