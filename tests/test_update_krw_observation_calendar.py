"""Exercise the offline calendar CLI with synthetic schedule evidence only."""

import csv
import fcntl
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_krw_twr import attestation, snapshot, write_csv

from tools import update_krw_observation_calendar as updater
from tools.broker_equity import HEADERS, load_broker_equity
from tools.krw_twr import (CALENDAR_HEADERS, FLOW_HEADERS, calculate_twr,
                           load_external_flow_ledger, load_observation_calendar)

ROOT = Path(__file__).resolve().parents[1]
HEADER = ",".join(CALENDAR_HEADERS).encode()


@pytest.fixture
def policy():
    return {
        "schema_version": 1, "revision": "example-v1", "timezone": "Asia/Seoul",
        "effective_start": "2026-01-16", "effective_end": "2026-01-21",
        "weekdays": ["mon", "tue", "wed", "thu", "fri"], "reviewed": True,
        "review_ref": "review-example", "exceptions": [],
    }


@pytest.fixture
def files(tmp_path, policy):
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    return tmp_path / "calendar.csv", policy_path


def arguments(files, start="2026-01-16", end="2026-01-21", *, apply=False):
    calendar, policy_path = files
    args = ["--calendar", str(calendar), "--policy", str(policy_path), "--start", start, "--end", end]
    return [*args, "--apply"] if apply else args


def test_plan_is_nonmutating_and_apply_is_repeatable(files, capsys):
    calendar, _ = files
    assert updater.main(arguments(files)) == 0
    assert "Plan: additions=6 no-ops=0 conflicts=0" in capsys.readouterr().out
    assert sorted(file.name for file in calendar.parent.iterdir()) == ["policy.json"]
    assert updater.main(arguments(files, apply=True)) == 0
    assert load_observation_calendar(calendar).days == {
        "2026-01-16": "scheduled", "2026-01-17": "closed", "2026-01-18": "closed",
        "2026-01-19": "scheduled",  # US market holiday. The collector is still scheduled.
        "2026-01-20": "scheduled", "2026-01-21": "scheduled",
    }
    lock = calendar.with_suffix(".csv.lock")
    assert stat.S_IMODE(calendar.stat().st_mode) == stat.S_IMODE(lock.stat().st_mode) == 0o600
    old_inode = calendar.stat().st_ino
    capsys.readouterr()
    assert updater.main(arguments(files, apply=True)) == 0
    assert "Applied: additions=0 no-ops=6 conflicts=0" in capsys.readouterr().out
    assert calendar.stat().st_ino == old_inode


def test_reviewed_exceptions_and_provenance(files, policy):
    calendar, policy_path = files
    policy["exceptions"] = [
        {"date": "2026-01-19", "collection": "closed", "reviewed": True, "review_ref": "pause-example"},
        {"date": "2026-01-18", "collection": "scheduled", "reviewed": True, "review_ref": "extra-example"},
    ]
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    assert updater.main(arguments(files, apply=True)) == 0
    with calendar.open(newline="", encoding="utf-8") as handle:
        rows = {row["date"]: row for row in csv.DictReader(handle)}
    assert rows["2026-01-19"]["collection"] == "closed"
    assert rows["2026-01-18"]["collection"] == "scheduled"
    assert rows["2026-01-19"]["source"] == (
        "policy=example-v1 review=review-example effective=2026-01-16/2026-01-21 exception=pause-example"
    )
    assert rows["2026-01-19"]["verification_status"] == "verified"


def test_history_preserves_exact_bytes_and_mode(files):
    calendar, _ = files
    original = HEADER + (
        '\n2026-01-12,scheduled,verified," Origin, 예시 ","multiline\nrecord"'
        '\n2026-01-16,scheduled,verified,manual,existing in range'
    ).encode()
    calendar.write_bytes(original)
    calendar.chmod(0o640)
    assert updater.main(arguments(files)) == 0
    assert calendar.read_bytes() == original
    assert updater.main(arguments(files, apply=True)) == 0
    assert calendar.read_bytes().startswith(original + b"\r\n")
    assert len(load_observation_calendar(calendar).days) == 7
    assert stat.S_IMODE(calendar.stat().st_mode) == 0o640


def test_historical_conflict_aborts_all_additions(files, capsys):
    calendar, _ = files
    original = HEADER + b"\n2026-01-19,closed,verified,manual,reviewed closure\n"
    calendar.write_bytes(original)
    assert updater.main(arguments(files, apply=True)) == 3
    assert calendar.read_bytes() == original
    out = capsys.readouterr().out
    assert "additions=5 no-ops=0 conflicts=1" in out
    assert "2026-01-19 existing=closed requested=scheduled" in out


@pytest.mark.parametrize("start,end", [
    ("2026-01-15", "2026-01-21"),
    ("2026-01-16", "2026-01-22"),
    ("2026-01-21", "2026-01-16"),
    ("2026-01-15T15:00:00Z", "2026-01-21"),
])
def test_horizon_requires_bounded_kst_dates(files, start, end):
    assert updater.main(arguments(files, start, end, apply=True)) == 1
    assert not files[0].exists()


@pytest.mark.parametrize("overrides", [
    {"timezone": "UTC"},
    {"reviewed": False},
    {"review_ref": "raw detail\n"},
    {"revision": 3},
    {"schema_version": True},
    {"effective_start": None},
    {"weekdays": ["mon", "mon"]},
    {"weekdays": [{}]},
    {"exceptions": [{"date": "2026-01-19", "collection": "closed", "review_ref": "review"}]},
    {"exceptions": [{"date": "2026-01-22", "collection": "closed", "reviewed": True, "review_ref": "review"}]},
    {"exceptions": [{"date": "2026-01-19", "collection": "unknown", "reviewed": True, "review_ref": "review"}]},
    {"exceptions": [{"date": "2026-01-19", "collection": "closed", "reviewed": True, "review_ref": "review"}] * 2},
])
def test_invalid_policy(files, policy, overrides):
    calendar, policy_path = files
    policy_path.write_text(json.dumps(policy | overrides), encoding="utf-8")
    assert updater.main(arguments(files, apply=True)) == 1
    assert not calendar.exists()


@pytest.mark.parametrize("contents", ['{broken', '{"schema_version": 1, "schema_version": 1}'])
def test_malformed_json(files, contents):
    files[1].write_text(contents, encoding="utf-8")
    assert updater.main(arguments(files, apply=True)) == 1
    assert not files[0].exists()


@pytest.mark.parametrize("contents", [
    b"", HEADER + b"\n", b"wrong,header\n",
    HEADER + b"\n2026-01-19,scheduled,pending,manual,review needed\n",
    HEADER + b"\n2026-01-19,scheduled,verified,manual,reviewed\n" * 2,
    HEADER + b'\n2026-01-19,scheduled,verified,manual,"unclosed quote\n',
])
def test_malformed_existing_csv_fails_closed(files, contents):
    calendar, _ = files
    calendar.write_bytes(contents)
    assert updater.main(arguments(files, apply=True)) == 1
    assert calendar.read_bytes() == contents


@pytest.mark.parametrize("interval,reason", [
    ((16, "2026-01-16T00:00:00+09:00", 20, "2026-01-20T00:00:00+09:00"),
     "Missing scheduled observation on 2026-01-19"),
    ((16, "2026-01-16T23:59:59+09:00", 17, "2026-01-17T00:00:00+09:00"),
     "Unexpected observation on closed collection date 2026-01-17"),
])
def test_generated_calendar_fails_closed_at_kst_boundaries(files, monkeypatch, interval, reason):
    calendar, _ = files
    assert updater.main(arguments(files, apply=True)) == 0
    start, start_at, end, end_at = interval
    snapshots = calendar.parent / "equity.csv"
    ledger = calendar.parent / "flows.csv"
    monkeypatch.setattr("tools.broker_equity.BROKER_EQUITY_PATH", snapshots)
    write_csv(snapshots, HEADERS, [
        snapshot(start, 100, fetched_at_kst=start_at), snapshot(end, 110, fetched_at_kst=end_at),
    ])
    write_csv(ledger, FLOW_HEADERS, [attestation(interval_start=start_at, interval_end=end_at)])
    curve, summary = calculate_twr(load_broker_equity().daily, load_external_flow_ledger(ledger),
                                   calendar=load_observation_calendar(calendar))
    assert reason in curve.iloc[1]["reason"]
    assert not summary["returns_validated"]
    assert summary["cumulative_return_pct"] is summary["max_drawdown_pct"] is None


def test_failure_before_replacement_holds_lock_and_preserves_original(files, monkeypatch):
    calendar, _ = files
    assert updater.main(arguments(files, end="2026-01-16", apply=True)) == 0
    original = calendar.read_bytes()
    sidecar = calendar.with_suffix(".csv.lock")
    lock_inode = sidecar.stat().st_ino

    def fail_replace(source, target):
        assert Path(source).parent == calendar.parent
        assert target == calendar
        with sidecar.open("rb") as handle, pytest.raises(BlockingIOError):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise OSError("simulated")

    monkeypatch.setattr(updater.os, "replace", fail_replace)
    assert updater.main(arguments(files, apply=True)) == 1
    assert calendar.read_bytes() == original
    assert sidecar.stat().st_ino == lock_inode
    assert sorted(p.name for p in calendar.parent.iterdir()) == ["calendar.csv", "calendar.csv.lock", "policy.json"]


def test_concurrent_writers_keep_both_ranges(files):
    calendar, _ = files
    module = [sys.executable, "-m", "tools.update_krw_observation_calendar"]
    first = module + arguments(files, end="2026-01-18", apply=True)
    second = module + arguments(files, start="2026-01-19", apply=True)
    with subprocess.Popen(first, cwd=ROOT, stdout=subprocess.PIPE) as process:
        subprocess.run(second, cwd=ROOT, check=True, capture_output=True, timeout=15)
        stdout, _ = process.communicate(timeout=15)
        assert process.returncode == 0, stdout
    assert len(load_observation_calendar(calendar).days) == 6


@pytest.mark.parametrize("target_name", ["calendar.csv", "calendar.csv.lock"])
def test_symlink_targets_are_rejected(files, target_name):
    calendar, _ = files
    unrelated = calendar.parent / "unrelated"
    unrelated.write_bytes(b"unchanged")
    (calendar.parent / target_name).symlink_to(unrelated)
    assert updater.main(arguments(files, apply=True)) == 1
    assert unrelated.read_bytes() == b"unchanged"


def test_replacement_preserves_private_mode_despite_umask(files):
    calendar, _ = files
    old_mask = os.umask(0)
    try:
        assert updater.main(arguments(files, end="2026-01-16", apply=True)) == 0
        assert updater.main(arguments(files, apply=True)) == 0
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE(calendar.stat().st_mode) == 0o600
