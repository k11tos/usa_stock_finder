"""Synthetic coverage for canonical evidence, migration and operator cutover."""

import json
import os
from argparse import Namespace
from pathlib import Path

import pytest

from tests.test_krw_twr import attestation, snapshot, stamp, write_csv, write_test_calendar
from tools import broker_equity, migrate_krw_evidence as migration, performance_report
from tools.krw_evidence_paths import DEDICATED, ENV_VARS, LEGACY, resolve_evidence
from tools.krw_twr import FLOW_HEADERS, load_external_flow_ledger, load_observation_calendar


@pytest.fixture
def layout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("data/live").mkdir(parents=True)
    Path("backup").mkdir(mode=0o700)
    write_csv(LEGACY["snapshots"], broker_equity.HEADERS, [
        snapshot(1, 100), snapshot(2, 120), snapshot(3, 130),
    ])
    write_test_calendar(LEGACY["calendar"], {1, 2, 3})
    write_csv(LEGACY["ledger"], FLOW_HEADERS, [attestation()])
    for kind in ("ledger", "calendar"):
        LEGACY[kind].chmod(0o600)
        LEGACY[kind].with_suffix(".csv.lock").touch(mode=0o600)
    return [
        "--data", "data", "--backup", "backup", "--service-uid", str(os.geteuid() or 23081),
        "--service-gid", str(os.getegid() or 23081), "--cutover-run", "run-2", "--cutover-kst", stamp(2),
    ]


@pytest.mark.usefixtures("layout")
def test_runtime_precedence_and_no_fallback(monkeypatch):
    assert resolve_evidence().ledger == LEGACY["ledger"].absolute()
    assert load_external_flow_ledger().initialized
    for kind, value in DEDICATED.items():
        monkeypatch.setenv(ENV_VARS[kind], str(value))
    assert resolve_evidence().snapshots == DEDICATED["snapshots"].absolute()
    assert broker_equity.load_broker_equity().daily.empty
    assert not load_external_flow_ledger().initialized
    assert not load_observation_calendar().days
    assert load_external_flow_ledger(LEGACY["ledger"]).initialized
    args = Namespace(krw_snapshots=LEGACY["snapshots"], krw_external_flows=LEGACY["ledger"],
                     krw_observation_calendar=LEGACY["calendar"], output=Path("report"),
                     start_date=None, end_date=None)
    loaded = performance_report._load_krw_report_inputs(args)  # pylint: disable=protected-access
    assert len(loaded.observations.daily) == 3 and loaded.ledger.initialized


@pytest.mark.parametrize("path", ["", "data/../escape.csv", "outputs/performance/ledger.csv", "alias/evidence.csv"])
@pytest.mark.usefixtures("layout")
def test_unsafe_config_rejected(monkeypatch, path):
    Path("alias").symlink_to("data", target_is_directory=True)
    monkeypatch.setenv(ENV_VARS["ledger"], path)
    with pytest.raises(ValueError):
        resolve_evidence()


def test_migration_preserves_bytes_and_is_repeatable(layout, capsys):
    assert migration.main(layout) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["verified_observation_count"] == 2
    assert not Path("data/krw").exists() and not list(Path("backup").iterdir())
    apply = [*layout, "--apply", plan["plan_id"], "--quiesced"]
    assert migration.main(apply) == 0
    for kind, source in LEGACY.items():
        assert DEDICATED[kind].read_bytes() == source.read_bytes()
    lock = DEDICATED["ledger"].with_suffix(".csv.lock")
    before = lock.stat().st_ino
    assert migration.main(apply) == 0
    assert lock.stat().st_ino == before
    assert len(list(Path("backup").iterdir())) == 1
    DEDICATED["ledger"].write_bytes(b"new canonical evidence")
    assert migration.main(apply) == 1
    assert DEDICATED["ledger"].read_bytes() == b"new canonical evidence"


@pytest.mark.parametrize("damage", ["journal", "pending", "path", "permissions", "partial", "dest-link", "stale-plan"])
def test_migration_stops_without_overwriting(layout, capsys, damage):
    assert migration.main(layout) == 0
    plan = json.loads(capsys.readouterr().out)
    ledger = LEGACY["ledger"]
    if damage in {"journal", "pending"}:
        journal = ledger.with_name(ledger.name + ".operator-v1")
        journal.mkdir(mode=0o700)
        if damage == "pending":
            (journal / "pending.json").touch(mode=0o600)
    if damage == "path":
        ledger.rename("foreign.csv")
        ledger.symlink_to(Path("foreign.csv").absolute())
    if damage == "permissions":
        ledger.chmod(0o666)
    if damage == "partial":
        DEDICATED["ledger"].parent.mkdir(parents=True)
    if damage == "dest-link":
        Path("data/krw").symlink_to("live", target_is_directory=True)
    if damage == "stale-plan":
        LEGACY["snapshots"].write_bytes(LEGACY["snapshots"].read_bytes().replace(b",130,", b",131,"))
    assert migration.main([*layout, "--apply", plan["plan_id"], "--quiesced"]) == 1
    assert not list(Path("backup").iterdir())
    assert not DEDICATED["ledger"].exists()


def test_retry_after_interrupted_staging(layout, capsys, monkeypatch):
    assert migration.main(layout) == 0
    plan = json.loads(capsys.readouterr().out)
    apply = [*layout, "--apply", plan["plan_id"], "--quiesced"]
    original = migration._write  # pylint: disable=protected-access

    def fail_stage(path, *args):
        if path.name == LEGACY["ledger"].name and ".krw-layout-" in str(path):
            raise OSError("synthetic interrupted staging")
        original(path, *args)

    with monkeypatch.context() as scope:
        scope.setattr(migration, "_write", fail_stage)
        assert migration.main(apply) == 1
    assert not Path("data/krw").exists()
    backup = Path("backup") / plan["plan_id"]
    assert (backup / LEGACY["ledger"].name).read_bytes() == LEGACY["ledger"].read_bytes()
    assert migration.main(apply) == 0


def test_configured_collector_appends_to_migrated_inode(layout, capsys, monkeypatch):
    import broker_equity_snapshot_runner as collector  # pylint: disable=import-outside-toplevel

    monkeypatch.setenv("PERFORMANCE_KRW_SNAPSHOT_ENABLED", "true")
    monkeypatch.setenv(ENV_VARS["snapshots"], str(DEDICATED["snapshots"]))
    requests = []

    def fetch():
        requests.append(True)
        return {
            **dict.fromkeys(broker_equity.AMOUNT_FIELDS, 0),
            "total_asset_krw": 150, "fetched_at_kst": stamp(4),
            "source": broker_equity.EXPECTED_SOURCE,
            "query_parameters": {"WCRC_FRCR_DVSN_CD": "01", "NATN_CD": "840", "TR_MKET_CD": "00",
                                 "INQR_DVSN_CD": "00"},
        }

    monkeypatch.setattr(collector, "fetch_overseas_portfolio_equity", fetch)
    assert collector.collect_broker_equity_snapshot("run-4", "2026-01-04") == collector.CollectionOutcome.FAILED
    assert not requests
    assert migration.main(layout) == 0
    plan = json.loads(capsys.readouterr().out)
    assert migration.main([*layout, "--apply", plan["plan_id"], "--quiesced"]) == 0
    canonical = DEDICATED["snapshots"]
    inode = canonical.stat().st_ino
    legacy = LEGACY["snapshots"].read_bytes()
    assert collector.collect_broker_equity_snapshot("run-4", "2026-01-04") == collector.CollectionOutcome.NEW
    assert collector.collect_broker_equity_snapshot("run-4", "2026-01-04") == collector.CollectionOutcome.UNCHANGED
    assert requests == [True]
    assert canonical.stat().st_ino == inode and canonical.read_bytes().startswith(legacy)
    assert LEGACY["snapshots"].read_bytes() == legacy
    assert broker_equity.load_broker_equity().daily.iloc[-1]["run_id"] == "run-4"


def test_dedicated_batch_writer_does_not_create_missing_sidecar(layout, capsys):
    from tools import update_krw_external_flows as writer  # pylint: disable=import-outside-toplevel

    assert migration.main(layout) == 0
    plan = json.loads(capsys.readouterr().out)
    assert migration.main([*layout, "--apply", plan["plan_id"], "--quiesced"]) == 0
    capsys.readouterr()
    ledger = DEDICATED["ledger"]
    original = ledger.read_bytes()
    lock = ledger.with_suffix(".csv.lock")
    lock.unlink()
    args = ["--snapshots", str(DEDICATED["snapshots"]), "--calendar", str(DEDICATED["calendar"]),
            "--ledger", str(ledger), "--start", "2026-01-02", "--end", "2026-01-03",
            "--zero", "--reviewed", "--review-ref", "synthetic", "--apply", "--plan-id", "a" * 64]
    assert writer.main(args) == 1
    assert "No such file" in capsys.readouterr().err
    assert not lock.exists() and ledger.read_bytes() == original
