"""Run Stage C against synthetic observations, calendars and review evidence."""

import csv
import errno
import fcntl
import multiprocessing
import os
import stat

import pandas as pd
import pytest
from test_krw_twr import attestation, flow, snapshot, stamp, write_csv, write_test_calendar

from tools import update_krw_external_flows as cli
from tools.broker_equity import HEADERS, load_broker_equity
from tools.krw_twr import CALENDAR_HEADERS, FLOW_HEADERS, calculate_twr, load_external_flow_ledger


@pytest.fixture
def trial(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "data/live"
    folder.mkdir(parents=True)
    paths = {
        "snapshots": folder / "broker_equity_snapshots.csv",
        "calendar": folder / "krw_observation_calendar.csv",
        "ledger": folder / "krw_external_flows.csv",
        "manifest": tmp_path / "review.csv",
    }
    write_csv(paths["snapshots"], HEADERS, [snapshot(9, 100), snapshot(12, 110)])
    write_test_calendar(paths["calendar"], {9, 12})
    return paths


def arguments(trial, start="2026-01-09", end="2026-01-12"):
    return [f"--{key}={trial[key]}" for key in ("snapshots", "calendar", "ledger")] + [
        "--start", start, "--end", end,
    ]


def evidence(trial, rows):
    write_csv(trial["manifest"], cli.MANIFEST_HEADERS,
              [{key: row[key] for key in cli.MANIFEST_HEADERS} for row in rows])
    return ["--manifest", str(trial["manifest"]), "--reviewed", "--review-ref", "review-example"]


ZERO = ["--zero", "--reviewed", "--review-ref", "review-example"]


def plan_id(args, capsys):
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    return output.split("Plan ID: ")[1].strip(), output


def apply_args(args, capsys):
    token, _ = plan_id(args, capsys)
    return [*args, "--apply", "--plan-id", token]


def report(trial):
    return calculate_twr(load_broker_equity().daily, load_external_flow_ledger(trial["ledger"]))


def test_zero_plan_precision_weekend_apply_and_no_op(trial, capsys):
    early = snapshot(9, 99, run_id="run-earlier")
    start = "2026-01-09T16:00:00.000000001+09:00"
    end = "2026-01-12T16:00:00.00187+09:00"
    write_csv(trial["snapshots"], HEADERS,
              [early, snapshot(9, 100, fetched_at_kst=start), snapshot(12, 110, fetched_at_kst=end)])
    before = {path: path.read_bytes() for path in trial["ledger"].parent.iterdir()}
    args = arguments(trial)
    assert cli.main(args) == 0
    assert "missing=1 proposed_rows=0" in capsys.readouterr().out
    token, output = plan_id([*args, *ZERO], capsys)
    assert "duplicate observation date" in output and "proposed_rows=1" in output
    assert start in output and pd.Timestamp(end).isoformat() in output
    assert {path: path.read_bytes() for path in trial["ledger"].parent.iterdir()} == before
    assert not report(trial)[1]["returns_validated"]

    assert cli.main([*args, *ZERO, "--apply", "--plan-id", token]) == 0
    assert stat.S_IMODE(trial["ledger"].stat().st_mode) == 0o600
    original = trial["ledger"].read_bytes()
    assert len(load_external_flow_ledger(trial["ledger"]).intervals) == 1
    curve, summary = report(trial)
    assert summary["cumulative_return_pct"] == pytest.approx(10)
    assert curve.iloc[-1]["flow_status"] == "verified_zero"
    token, output = plan_id([*args, *ZERO], capsys)
    assert "proposed_rows=0 no_op_intervals=1" in output
    assert cli.main([*args, *ZERO, "--apply", "--plan-id", token]) == 0
    assert trial["ledger"].read_bytes() == original


@pytest.mark.parametrize(("kind", "message"), [
    ("clamp", "Missing validated endpoint"),
    ("calendar gap", "Observation calendar coverage unknown"),
    ("scheduled gap", "Missing scheduled observation"),
    ("closed endpoint", "Unexpected observation"),
    ("invalid", "Rejected broker observations"),
    ("tie", "Duplicate fetch timestamps"),
    ("missing snapshots", "Missing validated endpoint"),
])
def test_snapshot_and_calendar_conflicts_block_writes(trial, capsys, kind, message):
    args = arguments(trial)
    if kind == "clamp":
        args = arguments(trial, start="2026-01-08")
    elif kind == "calendar gap":
        with trial["calendar"].open() as handle:
            rows = [row for row in csv.DictReader(handle) if row["date"] != "2026-01-10"]
        write_csv(trial["calendar"], CALENDAR_HEADERS, rows)
    elif kind == "scheduled gap":
        write_test_calendar(trial["calendar"], {9, 11, 12})
    elif kind == "closed endpoint":
        write_test_calendar(trial["calendar"], {9})
    elif kind == "invalid":
        write_csv(trial["snapshots"], HEADERS, [snapshot(9, 100), snapshot(12, 110),
                                                snapshot(10, "private-bad-value")])
    elif kind == "tie":
        write_csv(trial["snapshots"], HEADERS, [snapshot(9, 100), snapshot(12, 110),
                                                snapshot(12, 111, run_id="private-tie-id")])
    else:
        trial["snapshots"].unlink()
    assert cli.main([*args, *ZERO, "--apply", "--plan-id", "0" * 64]) == 3
    output = capsys.readouterr().out
    assert message in output and "private-" not in output
    assert not trial["ledger"].exists()


@pytest.mark.parametrize("changed", ["new-selected", "same-stamp-value", "ledger", "calendar", "review"])
def test_apply_rechecks_entire_plan_identity(trial, capsys, changed):
    args = apply_args([*arguments(trial), *ZERO], capsys)
    if changed == "new-selected":
        write_csv(trial["snapshots"], HEADERS, [snapshot(9, 100), snapshot(12, 110),
                  snapshot(12, 111, run_id="retry", fetched_at_kst=stamp(12).replace("16:", "17:"))])
    elif changed == "same-stamp-value":
        write_csv(trial["snapshots"], HEADERS, [snapshot(9, 100), snapshot(12, 111)])
    elif changed == "ledger":
        write_csv(trial["ledger"], FLOW_HEADERS, [])
        trial["ledger"].chmod(0o600)
    elif changed == "calendar":
        with trial["calendar"].open("ab") as handle:
            handle.write(b"\n")
    elif changed == "review":
        args[args.index("review-example")] = "different-review"
    before = trial["ledger"].read_bytes() if trial["ledger"].exists() else None
    assert cli.main(args) == 3
    assert "Stale plan ID" in capsys.readouterr().out
    assert (trial["ledger"].read_bytes() if trial["ledger"].exists() else None) == before


@pytest.mark.parametrize("kind", ["event", "zero net", "pending", "incomplete", "overlap", "duplicate ID", "malformed"])
def test_existing_conflict_aborts_whole_batch(trial, capsys, kind):
    start = stamp(8) if kind == "overlap" else stamp(9)
    rows = [attestation(12, interval_start=start)]
    if kind in {"event", "zero net"}:
        rows = [flow(50, day=12, interval_start=start)]
        if kind == "zero net":
            rows += [flow(-50, day=12, interval_start=start), attestation(12, interval_start=start)]
    if kind == "pending":
        rows[0]["verification_status"] = "pending"
    if kind == "incomplete":
        rows[0]["classification"] = "incomplete"
    if kind == "duplicate ID":
        rows *= 2
    write_csv(trial["ledger"], FLOW_HEADERS if kind != "malformed" else FLOW_HEADERS[:-1],
              rows if kind != "malformed" else [])
    trial["ledger"].chmod(0o600)
    before = trial["ledger"].read_bytes()
    write_csv(trial["snapshots"], HEADERS, [snapshot(9, 100), snapshot(12, 110), snapshot(13, 111)])
    write_test_calendar(trial["calendar"], {9, 12, 13})

    assert cli.main([*arguments(trial, end="2026-01-13"), *ZERO, "--apply", "--plan-id", "0" * 64]) == 3
    assert "conflicts=" in capsys.readouterr().out
    assert trial["ledger"].read_bytes() == before


@pytest.mark.parametrize(("timing", "effective", "validated"), [
    ("end", stamp(12), True),
    ("intraday", stamp(11), False),
    ("unknown", "2026-01-11", False),
    ("unknown", "", False),
])
def test_manifest_preserves_events_and_timing(trial, capsys, timing, effective, validated):
    event = flow(5, timing, 12, interval_start=stamp(9), effective_at=effective)
    coverage = attestation(12, interval_start="2026-01-09T07:00:00Z")
    args = [*arguments(trial), *evidence(trial, [event, coverage])]
    assert cli.main(apply_args(args, capsys)) == 0
    curve, summary = report(trial)
    assert summary["returns_validated"] == validated
    assert curve.iloc[-1]["flow_status"] == "verified_nonzero"
    assert summary["cumulative_return_pct"] == (5 if validated else None)
    with trial["ledger"].open() as handle:
        written = list(csv.DictReader(handle))
    assert written[0]["effective_at"] == effective and written[0]["amount_krw"] == "5"
    assert written[0]["source"] == "review=review-example"
    assert cli.main(apply_args(args, capsys)) == 0
    assert "no_op_intervals=1" in capsys.readouterr().out


def test_manifest_requires_all_existing_events_and_preserves_bytes(trial, capsys):
    event = flow(5, day=12, interval_start=stamp(9), description='Existing, reviewed\n"note"')
    historical = attestation(8)
    write_csv(trial["ledger"], FLOW_HEADERS, [historical, event])
    trial["ledger"].write_bytes(trial["ledger"].read_bytes().rstrip(b"\r\n"))
    trial["ledger"].chmod(0o640)
    state = trial["ledger"].stat()
    before = trial["ledger"].read_bytes()
    coverage = attestation(12, interval_start=stamp(9))
    assert cli.main([*arguments(trial), *evidence(trial, [coverage])]) == 3
    assert "enumerate all events" in capsys.readouterr().out
    assert trial["ledger"].read_bytes() == before
    assert cli.main(apply_args([*arguments(trial), *evidence(trial, [event, coverage])], capsys)) == 0
    assert trial["ledger"].read_bytes().startswith(before + b"\r\n")
    current = trial["ledger"].stat()
    assert (stat.S_IMODE(current.st_mode), current.st_uid, current.st_gid) == (0o640, state.st_uid, state.st_gid)
    assert report(trial)[1]["returns_validated"]


def test_manifest_supports_incomplete_review_without_validating_twr(trial, capsys):
    event = flow(5, day=12, interval_start=stamp(9), verification_status="pending")
    coverage = attestation(12, interval_start=stamp(9), classification="incomplete")
    args = [*arguments(trial), *evidence(trial, [event, coverage])]
    assert cli.main(apply_args(args, capsys)) == 0
    assert not report(trial)[1]["returns_validated"]
    changed = dict(event, verification_status="verified")
    assert cli.main([*arguments(trial), *evidence(trial, [changed])]) == 3
    assert "changes a pre-existing event" in capsys.readouterr().out


@pytest.mark.parametrize(("kind", "exit_code"), [("duplicate", 1), ("stale interval", 3), ("reused ID", 3)])
def test_bad_manifest_is_rejected(trial, capsys, kind, exit_code):
    row = attestation(12, interval_start=stamp(9))
    if kind == "stale interval":
        row["interval_start"] = stamp(9).replace("16:", "15:")
    elif kind == "reused ID":
        write_csv(trial["ledger"], FLOW_HEADERS, [attestation(8, record_id=row["record_id"])])
    args = [*arguments(trial), *evidence(trial, [row] * (2 if kind == "duplicate" else 1))]
    assert cli.main(args) == exit_code
    output = capsys.readouterr()
    assert "Plan ID:" not in output.out
    assert row["record_id"] not in output.out + output.err


def test_apply_requires_explicit_review_and_plan(trial, capsys):
    assert cli.main([*arguments(trial), "--zero", "--review-ref", "private-reference"]) == 1
    assert cli.main([*arguments(trial), *ZERO, "--apply"]) == 1
    assert cli.main([*arguments(trial), "--apply", "--plan-id", "0" * 64]) == 1
    assert cli.main([*arguments(trial, start="private-input"), *ZERO]) == 1
    assert "private-" not in capsys.readouterr().err
    assert not trial["ledger"].exists()


def test_replace_failure_holds_snapshot_and_writer_locks(trial, capsys, monkeypatch):
    write_csv(trial["ledger"], FLOW_HEADERS, [attestation(8)])
    trial["ledger"].chmod(0o600)
    before = trial["ledger"].read_bytes()

    def fail_replace(_, target):
        assert target == trial["ledger"]
        for path in (trial["snapshots"], trial["ledger"].with_suffix(".csv.lock"),
                     trial["calendar"].with_suffix(".csv.lock")):
            with path.open("rb") as handle, pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise OSError(errno.EIO, "forced failure before replacement")

    monkeypatch.setattr(os, "replace", fail_replace)
    assert cli.main(apply_args([*arguments(trial), *ZERO], capsys)) == 1
    assert trial["ledger"].read_bytes() == before
    assert len(list(trial["ledger"].parent.iterdir())) == 5


def _concurrent_run(args, start, results):
    start.wait()
    results.put(cli.main(args))


def test_concurrent_applies_do_not_duplicate_entries(trial, capsys):
    args = apply_args([*arguments(trial), *ZERO], capsys)
    ctx = multiprocessing.get_context("fork")
    start, results = ctx.Event(), ctx.Queue()
    processes = [ctx.Process(target=_concurrent_run, args=(args, start, results)) for _ in range(2)]
    for process in processes:
        process.start()
    try:
        start.set()
        assert sorted(results.get(timeout=10) for _ in processes) == [0, 3]
    finally:
        for process in processes:
            process.join(timeout=10)
            if process.is_alive():
                process.terminate()
                process.join()
            assert process.exitcode == 0
        results.close()
    assert len(next(iter(load_external_flow_ledger(trial["ledger"]).intervals.values()))) == 1


@pytest.mark.parametrize("unsafe", ["world writable", "symlink", "hard link"])
def test_refuses_unsafe_ledger_target(trial, capsys, unsafe):
    path = trial["ledger"]
    args = apply_args([*arguments(trial), *ZERO], capsys)
    target = path.with_name("other.csv")
    if unsafe == "world writable":
        write_csv(path, FLOW_HEADERS, [])
        path.chmod(0o666)
        target = path
    else:
        write_csv(target, FLOW_HEADERS, [])
        if unsafe == "symlink":
            path.symlink_to(target)
        else:
            path.hardlink_to(target)
    before = target.read_bytes()
    assert cli.main(args) == 1
    assert target.read_bytes() == before


def test_synthetic_35_observation_batch(trial, capsys):
    dates = pd.bdate_range("2026-01-05", periods=35)
    snapshots = [snapshot(i, 100 + i, run_date=f"{day:%Y-%m-%d}",
                          fetched_at_kst=f"{day:%Y-%m-%d}T20:12:00+09:00")
                 for i, day in enumerate(dates)]
    write_csv(trial["snapshots"], HEADERS, snapshots)
    write_csv(trial["calendar"], CALENDAR_HEADERS, [
        {"date": f"{day:%Y-%m-%d}", "collection": "scheduled" if day.weekday() < 5 else "closed",
         "verification_status": "verified", "source": "synthetic", "description": "Test weekday policy"}
        for day in pd.date_range(dates[0], dates[-1])
    ])
    args = arguments(trial, f"{dates[0]:%Y-%m-%d}", f"{dates[-1]:%Y-%m-%d}")
    assert cli.main(apply_args([*args, *ZERO], capsys)) == 0
    assert "intervals=34 missing=34 proposed_rows=34" in capsys.readouterr().out
    _, summary = report(trial)
    assert summary["valid_interval_return_count"] == 34 and summary["returns_validated"]
    assert summary["cumulative_return_pct"] == pytest.approx(34)
