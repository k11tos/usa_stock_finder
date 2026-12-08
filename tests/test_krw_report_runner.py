"""Offline tests through the scheduled KRW report builder and publisher."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import krw_report_runner as runner
from tests.test_broker_equity_report import record, write_records
from tests.test_krw_twr import attestation, flow, write_csv, write_test_calendar
from tools import krw_benchmarks, report_publication
from tools.broker_equity import KST
from tools.krw_twr import FLOW_HEADERS

DAY = "2026-01-02"
RUN = "20260102_160000"
OPEN = "2026-01-01T16:00:01.000001+09:00"
CLOSE = "2026-01-02T16:00:01.123456789+09:00"


class FixedTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 3, 20, tzinfo=KST).astimezone(tz)


@pytest.fixture
def trial(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "datetime", FixedTime)
    folder = Path("data/live")
    folder.mkdir(parents=True)
    snapshot, ledger, calendar = (folder / name for name in (
        "broker_equity_snapshots.csv", "krw_external_flows.csv", "krw_observation_calendar.csv",
    ))
    rows = [
        dict(record(), fetched_at_kst=OPEN),
        dict(record(DAY, equity="1050000"), fetched_at_kst=CLOSE),
    ]
    write_records(snapshot, rows)
    write_csv(ledger, FLOW_HEADERS, [attestation(interval_start=OPEN, interval_end=CLOSE)])
    write_test_calendar(calendar, {1, 2})
    return snapshot, ledger, calendar, rows, tmp_path / "report"


def report(output, **kwargs):
    return runner.run_krw_report(RUN, DAY, output=output, benchmarks=[], latest=True, history=True, **kwargs)


def published(output):
    return json.loads((output / "latest/performance_summary.json").read_text(encoding="utf-8"))


def test_cli_uses_exact_persisted_observation_and_only_reports(trial, monkeypatch, capsys):
    import broker_equity_snapshot_runner
    import krw_report_diagnostics
    import main
    import telegram_utils

    blocked = MagicMock(side_effect=AssertionError("report-only ran operational code"))
    monkeypatch.setattr(broker_equity_snapshot_runner, "fetch_overseas_portfolio_equity", blocked)
    monkeypatch.setattr(main, "collect_broker_equity_snapshot_safely", blocked)
    monkeypatch.setattr(main, "main", blocked)
    monkeypatch.setattr(main, "send_telegram_message", blocked)
    monkeypatch.setattr(telegram_utils, "send_telegram_message", blocked)
    monkeypatch.setattr(krw_report_diagnostics, "send_private_telegram_message", blocked)
    monkeypatch.setenv("PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED", "true")
    snapshot, ledger, calendar, _, output = trial
    originals = [path.read_bytes() for path in (snapshot, ledger, calendar)]
    args = ["--run-id", RUN, "--observation-date", DAY, "--output", str(output),
            "--benchmarks", "--publish-latest", "--history"]
    assert runner.main(args) == 0
    status = json.loads(capsys.readouterr().out)
    summary = published(output)
    assert status["freshness"] == "current_persisted"
    assert status["fetched_at_kst"] == CLOSE
    assert status["generation"] == "generated"
    assert status["validation"] == "validated"
    assert status["publication"] == "published"
    assert summary["cumulative_return_pct"] == pytest.approx(5)
    assert summary["scheduled_report"]["report_id"] == status["report_id"]
    assert summary["end_date"] == DAY
    assert CLOSE in (output / "latest/index.html").read_text(encoding="utf-8")
    assert (output / "history" / status["report_id"] / "equity_curve.csv").is_file()
    assert originals == [path.read_bytes() for path in (snapshot, ledger, calendar)]
    blocked.assert_not_called()
    assert not krw_report_diagnostics.STATE_PATH.exists()

    assert runner.main(args) == 0
    retry_status = json.loads(capsys.readouterr().out)
    assert retry_status["report_id"] != status["report_id"]
    assert published(output)["scheduled_report"]["report_id"] == retry_status["report_id"]
    assert len(list((output / "history").iterdir())) == 2


@pytest.mark.parametrize(
    "state", ["missing", "rejected", "ambiguous", "superseded", "stale", "before_run", "malformed"],
)
def test_unusable_observation_replaces_prior_artifacts_with_diagnostic(trial, state):
    snapshot, _, _, rows, output = trial
    # Simulate an earlier legacy publication with a now-invalid chart.
    (output / "latest/charts").mkdir(parents=True)
    (output / "latest/charts/cumulative_return.png").write_bytes(b"old")
    if state == "missing":
        rows.pop()
    elif state == "rejected":
        rows[-1]["total_asset_krw"] = "private-invalid-content"
    elif state == "ambiguous":
        rows.append(dict(rows[-1], run_id="20260102_160001"))
    elif state == "superseded":
        rows.append(record(DAY, hour="17"))
    elif state == "stale":
        rows.append(record("2026-01-03", hour="17"))
    elif state == "before_run":
        rows[-1]["fetched_at_kst"] = f"{DAY}T15:59:59.999999999+09:00"
    write_records(snapshot, rows)
    if state == "malformed":
        snapshot.write_text("invalid header\nprivate-invalid-content", encoding="utf-8")
    result = report(output)
    assert result.identity["freshness"] == {"malformed": "rejected", "before_run": "stale"}.get(state, state)
    assert result.validation == "diagnostic"
    assert result.publication == "published"
    assert published(output)["cumulative_return_pct"] is None
    html = (output / "latest/index.html").read_text(encoding="utf-8")
    assert DAY in html and "기간 수익률 (TWR) <strong>N/A</strong>" in html and "private-invalid-content" not in html
    assert not (output / "latest/charts/cumulative_return.png").exists()


@pytest.mark.parametrize("missing_input", [1, 2])
def test_current_observation_with_incomplete_evidence_is_diagnostic(trial, missing_input):
    output = trial[-1]
    trial[missing_input].unlink()
    result = report(output)
    assert result.identity["freshness"] == "current_persisted"
    assert result.validation == "diagnostic"
    assert result.publication == "published"
    assert published(output)["end_date"] == DAY
    assert published(output)["cumulative_return_pct"] is None


def test_mismatch_in_explicit_expected_metadata_has_no_side_effects(trial):
    output = trial[-1]
    result = runner.run_krw_report(RUN, "2026-01-03", output=output)
    assert result.error == "invalid_expected_run"
    assert result.identity["run_id"] is None
    assert not output.exists()


def test_collection_disabled_and_report_disabled(trial, monkeypatch):
    output = trial[-1]
    monkeypatch.setenv("PERFORMANCE_REPORT_ENABLED", "false")
    result = report(output, collection="new")
    assert result.error == "report_disabled"
    assert result.generation == result.publication == "skipped"
    assert not output.exists()

    monkeypatch.setenv("PERFORMANCE_REPORT_ENABLED", "true")
    result = report(output, collection="disabled")
    assert result.identity["freshness"] == "collector_disabled"
    assert result.validation == "diagnostic"
    assert result.publication == "published"


def test_benchmark_provider_failure_preserves_validated_portfolio(trial, monkeypatch):
    monkeypatch.setattr(krw_benchmarks, "fetch_series", MagicMock(side_effect=RuntimeError("private payload")))
    result = runner.run_krw_report(RUN, DAY, output=trial[-1], benchmarks=["SPY"], latest=True)
    summary = published(trial[-1])
    assert result.validation == "validated"
    assert summary["report_status"] == "validated_with_warnings"
    assert summary["cumulative_return_SPY_pct"] is None
    assert "private payload" not in json.dumps(summary)


def test_build_failure_publishes_dated_diagnostic_and_discards_partial_files(trial, monkeypatch):
    def fail_build(args):
        args.output.mkdir()
        (args.output / "equity_curve.csv").write_text("partial raw data", encoding="utf-8")
        raise RuntimeError("private payload")

    monkeypatch.setattr(runner, "build_report", fail_build)
    result = report(trial[-1])
    assert result.generation == "failed"
    assert result.validation == "diagnostic"
    assert result.publication == "published"
    assert result.error == "RuntimeError"
    assert not (trial[-1] / "latest/equity_curve.csv").exists()
    assert "private payload" not in json.dumps(published(trial[-1]))


def test_missing_staged_chart_prevents_validated_publication(trial, monkeypatch):
    real_builder = runner.build_report

    def drop_chart(args):
        result = real_builder(args)
        (args.output / "charts/cumulative_return.png").unlink()
        return result

    monkeypatch.setattr(runner, "build_report", drop_chart)
    result = report(trial[-1])
    assert result.generation == "failed"
    assert result.validation == "diagnostic"
    assert result.publication == "published"
    assert published(trial[-1])["returns_validated"] is False


def test_publication_failure_leaves_existing_latest_bundle_and_reports_failure(trial, monkeypatch):
    output = trial[-1]
    first = report(output)
    real_install = report_publication._install_directory  # pylint: disable=protected-access

    def fail_latest(staged, target):
        if target.name == "latest":
            raise OSError("private path")
        real_install(staged, target)

    monkeypatch.setattr(report_publication, "_install_directory", fail_latest)
    result = report(output)
    assert result.generation == "generated"
    assert result.validation == "validated"
    assert result.publication == "failed"
    assert not result.latest_published
    assert result.error == "OSError"
    assert published(output)["scheduled_report"] == first.identity
    assert (output / "latest/equity_curve.csv").is_file()


def test_changed_selected_observation_during_generation_invalidates_staged_metrics(trial, monkeypatch):
    snapshot, _, _, rows, output = trial
    real_builder = runner.build_report

    def change_selection(args):
        result = real_builder(args)
        write_records(snapshot, [*rows, record(DAY, hour="17")])
        return result

    monkeypatch.setattr(runner, "build_report", change_selection)
    result = report(output)
    assert result.identity["freshness"] == "inputs_changed"
    assert result.identity["fetched_at_kst"] is None
    assert result.validation == "diagnostic"
    assert result.latest_published
    assert not (output / "latest/twr_curve.csv").exists()


def test_concurrent_report_retries_publish_complete_independent_bundles(trial):
    output = trial[-1]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (task.result(timeout=20) for task in [
            pool.submit(report, output), pool.submit(report, output),
        ])
    for result in (first, second):
        assert result.publication == "published"
        history = output / "history" / result.identity["report_id"]
        assert result.identity["report_id"] in (history / "performance_summary.json").read_text(encoding="utf-8")
        assert (history / "charts/cumulative_return.png").stat().st_size > 0
    current = published(output)["scheduled_report"]
    assert current in (first.identity, second.identity)
    assert not list(output.glob(".krw-report-*"))


def test_old_retry_does_not_replace_newer_publication(trial):
    output = trial[-1]
    first = report(output)
    retry = runner.run_krw_report("20260101_160000", "2026-01-01", output=output, benchmarks=[], latest=True)
    assert retry.identity["freshness"] == "stale"
    assert retry.publication == "superseded"
    assert published(output)["scheduled_report"] == first.identity


@pytest.mark.parametrize("defect", ["flow_missing", "flow_pending", "flow_timing", "calendar_gap",
                                    "calendar_conflict", "scheduled_observation_missing"])
def test_scheduled_report_exposes_structured_evidence_issues(trial, defect):
    snapshot, ledger, calendar, rows, output = trial
    bounds = {"interval_start": OPEN, "interval_end": CLOSE}
    start = OPEN
    if defect == "flow_missing":
        ledger.unlink()
    elif defect == "flow_pending":
        write_csv(ledger, FLOW_HEADERS, [attestation(**bounds, verification_status="pending")])
    elif defect == "flow_timing":
        write_csv(ledger, FLOW_HEADERS, [attestation(**bounds), flow(
            123, "intraday", **bounds, effective_at=f"{DAY}T12:00:00+09:00", source="private reference",
        )])
    elif defect == "calendar_gap":
        calendar.unlink()
        ledger.unlink()
    elif defect == "calendar_conflict":
        write_test_calendar(calendar, {2})
    else:
        start = "2025-12-31T16:00:01+09:00"
        write_records(snapshot, [dict(record("2025-12-31"), fetched_at_kst=start), rows[-1]])
        append = calendar.read_text(encoding="utf-8") + "2025-12-31,scheduled,verified,test,test\n"
        calendar.write_text(append, encoding="utf-8")
        write_csv(ledger, FLOW_HEADERS, [attestation(interval_start=start, interval_end=CLOSE)])
    result = report(output, diagnostics=True)
    expected = [(defect, start[:10], DAY)]
    if defect == "calendar_gap":
        expected.append(("flow_missing", start[:10], DAY))
    assert result.evidence_issues == expected
    assert result.validation == "diagnostic"
    assert result.publication == "published"
    assert published(output)["cumulative_return_pct"] is None
    assert "evidence_issues" not in published(output)


@pytest.mark.parametrize("register_state", ["initialized", "missing", "corrupt", "partial_config", "wrong_anchor"])
def test_scheduled_operator_policy_requires_exact_cutover_and_initialized_register(trial, monkeypatch, register_state):
    _, ledger, _, _, output = trial
    write_csv(ledger, FLOW_HEADERS, [])
    if register_state == "missing":
        ledger.unlink()
    elif register_state == "corrupt":
        ledger.write_text("bad header\n")
    monkeypatch.setenv("PERFORMANCE_REPORT_KRW_FLOW_POLICY", "operator_managed_v1")
    monkeypatch.setenv("KRW_FLOW_CUTOVER_RUN", "20260101_160000")
    if register_state != "partial_config":
        monkeypatch.setenv("KRW_FLOW_CUTOVER_KST", CLOSE if register_state == "wrong_anchor" else OPEN)
    result = report(output, diagnostics=True)
    summary = published(output)
    assert summary["returns_validated"] is False
    assert summary["scheduled_report"] == result.identity
    if register_state == "initialized":
        assert result.validation == "computed_under_assumptions"
        assert summary["returns_computable"] is True
        assert summary["interval_return_counts"]["assumed_zero"] == 1
        assert summary["cumulative_return_pct"] == 5
        assert result.evidence_issues == []
    else:
        assert result.validation == "diagnostic"
        assert summary["cumulative_return_pct"] is None
        if register_state == "partial_config":
            assert result.generation == "failed"
        else:
            assert result.evidence_issues == [("flow_missing", "2026-01-01", "2026-01-02")]
