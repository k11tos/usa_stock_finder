"""Offline tests of operational KRW report transitions and delivery."""

import fcntl
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import AsyncMock

import pytest

import krw_report_diagnostics as diagnostics
from krw_report_runner import ReportOutcome
from tools.reviewed_csv import writer_lock


@pytest.fixture
def setup(tmp_path, monkeypatch):
    output = tmp_path / "report"
    (output / "latest").mkdir(parents=True)
    path = tmp_path / "private.json"
    monkeypatch.setenv("PERFORMANCE_REPORT_OUTPUT_DIR", str(output))
    monkeypatch.setenv("PERFORMANCE_REPORT_URL", "http://breadpig:8091/latest/")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "fake-chat")
    send = AsyncMock()
    monkeypatch.setattr(diagnostics, "send_private_telegram_message", send)

    def result(day=5, *, evidence=(), freshness="current_new", publication="published",
               validated=False, generation="generated", report_id="id", benchmark=None, latest=True, history=False):
        iso = f"2026-01-{day:02d}"
        identity = {"run_id": f"202601{day:02d}_200000", "observation_date": iso,
                    "freshness": freshness, "report_id": report_id}
        summary = {"scheduled_report": identity, "returns_validated": validated,
                   "benchmark_status": {} if benchmark is None else {"SPY": benchmark},
                   "volatility_unavailable_reason": "Mixed elapsed interval durations",
                   "data_quality_warnings": ["private broker payload"], "latest_equity_krw": "private amount"}
        targets = {"root": output}
        if latest:
            targets["latest"] = output / "latest"
        if history:
            targets["history"] = output / "history" / report_id
        if publication == "published":
            for directory in targets.values():
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "performance_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        return ReportOutcome(identity, generation, "validated" if validated else "diagnostic",
                             publication, latest, summary=summary, evidence_issues=list(evidence),
                             publication_targets=tuple(targets))

    return path, send, result, output


def missing(start, end):
    return "flow_missing", f"2026-01-{start:02d}", f"2026-01-{end:02d}"


def payload(send):
    return send.await_args.args[2]


def state(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_growth_dedup_independent_failures_recovery_and_recurrence(setup):
    path, send, result, _ = setup
    first = result(evidence=[missing(4, 5)])
    diagnostics.notify_krw_report(first, "new", path=path)
    send.assert_awaited_once()
    assert "[flow_missing]" in payload(send)
    assert "2026-01-04 ~ 2026-01-05 KST, 1구간" in payload(send)
    assert "http://breadpig:8091/latest/" in payload(send)
    assert "private" not in payload(send)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.with_suffix(".json.lock").stat().st_mode & 0o777 == 0o600

    diagnostics.notify_krw_report(result(evidence=[missing(4, 5)], report_id="rebuild"), "unchanged", path=path)
    diagnostics.notify_krw_report(result(6, evidence=[missing(4, 5), missing(5, 6)]), "new", path=path)
    send.assert_awaited_once()
    assert state(path)["episodes"][0]["count"] == 2

    evidence = [missing(4, 5), missing(5, 6), ("flow_pending", "2026-01-06", "2026-01-07"), missing(7, 8)]
    diagnostics.notify_krw_report(result(8, evidence=evidence), "new", path=path)
    assert send.await_count == 2
    assert "[flow_pending]" in payload(send)
    assert "2026-01-07 ~ 2026-01-08 KST, 1구간" in payload(send)
    assert "2026-01-04" not in payload(send)

    diagnostics.notify_krw_report(result(9, validated=True), "new", path=path)
    assert send.await_count == 3
    assert "복구 확인 [flow_missing]" in payload(send)
    assert "복구 확인 [flow_pending]" in payload(send)
    assert state(path)["episodes"] == []

    diagnostics.notify_krw_report(result(10, evidence=[missing(9, 10)]), "new", path=path)
    assert send.await_count == 4
    assert "복구 확인" not in payload(send)


def test_missing_credentials_and_failed_send_remain_retryable(setup, monkeypatch, caplog):
    path, send, result, _ = setup
    failure = result(evidence=[missing(4, 5)])
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    monkeypatch.delenv("telegram_api_key", raising=False)
    diagnostics.notify_krw_report(failure, "new", path=path)
    send.assert_not_awaited()
    assert state(path)["episodes"][0]["delivery"] == "pending"
    assert "configure Telegram credentials" in caplog.text
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "private-token")
    send.side_effect = RuntimeError("private-token fake-chat raw-broker-payload")
    diagnostics.notify_krw_report(failure, "unchanged", path=path)
    assert state(path)["episodes"][0]["delivery"] == "pending"
    assert "private-token" not in caplog.text and "raw-broker-payload" not in caplog.text
    send.side_effect = None
    diagnostics.notify_krw_report(failure, "unchanged", path=path)
    assert state(path)["episodes"][0]["delivery"] == "sent"
    assert send.await_count == 2


def test_failed_recovery_retries_only_after_verified_publication(setup):
    path, send, result, _ = setup
    diagnostics.notify_krw_report(result(evidence=[missing(4, 5)]), "new", path=path)
    send.side_effect = RuntimeError()
    diagnostics.notify_krw_report(result(6, validated=True), "new", path=path)
    assert state(path)["episodes"][0]["delivery"] == "recovery"
    send.side_effect = None
    diagnostics.notify_krw_report(result(7, freshness="stale"), "unchanged", path=path)
    assert "[snapshot_stale]" in payload(send)
    assert "복구 확인" not in payload(send)
    diagnostics.notify_krw_report(result(8, validated=True), "new", path=path)
    assert "복구 확인 [flow_missing]" in payload(send)
    assert "복구 확인 [snapshot_stale]" in payload(send)
    assert state(path)["episodes"] == []


@pytest.mark.parametrize(
    ("freshness", "publication", "collection", "error"),
    [("superseded", "published", "unchanged", None), ("current_new", "superseded", "new", None),
     ("collector_disabled", "published", "disabled", None), ("unchecked", "skipped", "new", "report_disabled")],
)
def test_skipped_runs_keep_state_untouched(setup, freshness, publication, collection, error):
    path, send, result, _ = setup
    diagnostics.notify_krw_report(result(evidence=[missing(4, 5)]), "new", path=path)
    before = path.read_bytes()
    skipped = result(6, freshness=freshness, publication=publication)
    skipped.error = error
    diagnostics.notify_krw_report(skipped, collection, path=path)
    send.assert_awaited_once()
    assert path.read_bytes() == before


def test_publication_failure_and_latest_mismatch_never_clear_prior_issue(setup):
    path, send, result, output = setup
    diagnostics.notify_krw_report(result(evidence=[missing(4, 5)]), "new", path=path)
    diagnostics.notify_krw_report(result(6, validated=True, publication="failed"), "new", path=path)
    assert "[publication_failed]" in payload(send)
    assert "이전 latest가 남아 있을 수 있음" in payload(send)
    assert "breadpig" not in payload(send) and "복구 확인" not in payload(send)

    matching = result(7, validated=True)
    summary = dict(matching.summary, scheduled_report={"report_id": "old"})
    (output / "latest/performance_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    diagnostics.notify_krw_report(matching, "new", path=path)
    assert "[publication_mismatch]" in payload(send)
    assert "복구 확인" not in payload(send)
    assert {ep["code"] for ep in state(path)["episodes"]} == {
        "flow_missing", "publication_failed", "publication_mismatch",
    }
    diagnostics.notify_krw_report(result(8, validated=True, latest=False), "new", path=path)
    assert "복구 확인 [flow_missing]" in payload(send)
    assert "복구 확인 [publication_mismatch]" not in payload(send)
    assert "breadpig" not in payload(send)
    diagnostics.notify_krw_report(result(9, validated=True, history=True), "new", path=path)
    assert "복구 확인 [publication_mismatch]" in payload(send)


def test_requested_history_identity_is_verified(setup):
    path, send, result, output = setup
    broken = result(publication="failed", history=True)
    diagnostics.notify_krw_report(broken, "new", path=path)
    fixed = result(6, validated=True, history=True)
    (output / "history/id/performance_summary.json").unlink()
    diagnostics.notify_krw_report(fixed, "new", path=path)
    assert "[publication_mismatch]" in payload(send)
    assert "복구 확인" not in payload(send)
    diagnostics.notify_krw_report(result(7, validated=True, history=True), "new", path=path)
    assert "복구 확인 [publication_failed]" in payload(send)
    assert "복구 확인 [publication_mismatch]" in payload(send)


def test_older_outcomes_cannot_undo_state(setup):
    path, send, result, _ = setup
    old = result(5, validated=True)
    diagnostics.notify_krw_report(result(6, evidence=[missing(5, 6)]), "new", path=path)
    diagnostics.notify_krw_report(old, "new", path=path)
    send.assert_awaited_once()
    assert state(path)["run"] == "20260106_200000"


def test_benchmark_is_independent_and_expected_volatility_never_alerts(setup):
    path, send, result, _ = setup
    diagnostics.notify_krw_report(result(validated=True), "new", path=path)
    send.assert_not_awaited()
    diagnostics.notify_krw_report(result(6, validated=True, benchmark="unavailable"), "new", path=path)
    assert "[benchmark_unavailable]" in payload(send)
    assert "포트폴리오 TWR 검증 완료" in payload(send)
    diagnostics.notify_krw_report(result(7, validated=True), "new", path=path)
    send.assert_awaited_once()
    diagnostics.notify_krw_report(result(8, evidence=[missing(7, 8)], benchmark="unavailable"), "new", path=path)
    assert "benchmark_unavailable" not in payload(send)
    diagnostics.notify_krw_report(result(9, validated=True, benchmark="available"), "new", path=path)
    assert "복구 확인 [benchmark_unavailable]" in payload(send)


@pytest.mark.parametrize(("freshness", "collection", "generation", "code"), [
    ("missing", "failed", "generated", "collector_failed"),
    ("missing", "unchanged", "generated", "snapshot_missing"),
    ("rejected", "unchanged", "generated", "snapshot_rejected"),
    ("ambiguous", "new", "generated", "snapshot_ambiguous"),
    ("inputs_changed", "new", "generated", "inputs_changed"),
    ("current_new", "new", "failed", "generation_failed"),
])
def test_reason_comes_from_structured_report_outcome(setup, freshness, collection, generation, code):
    path, send, result, _ = setup
    diagnostics.notify_krw_report(result(freshness=freshness, generation=generation), collection, path=path)
    assert f"[{code}]" in payload(send)


@pytest.mark.parametrize("kind", ["json", "schema", "duplicates", "oversized", "insecure", "symlink"])
def test_corrupt_or_unsafe_state_fails_closed(setup, kind, caplog):
    path, send, result, _ = setup
    raw = {
        "json": b"private corruption",
        "schema": b'{"version":true,"run":"20260105_200000","episodes":[]}',
        "duplicates": b'{"version":2,"version":1,"run":"20260105_200000","episodes":[]}',
        "oversized": b" " * (diagnostics.MAX_STATE_BYTES + 1),
    }.get(kind, b"private corruption")
    if kind == "symlink":
        target = path.with_name("target")
        target.write_bytes(raw)
        path.symlink_to(target)
    else:
        path.write_bytes(raw)
        path.chmod(0o644 if kind == "insecure" else 0o600)
    diagnostics.notify_krw_report(result(evidence=[missing(4, 5)]), "new", path=path)
    send.assert_not_awaited()
    assert "restore a verified backup" in caplog.text
    assert "private corruption" not in caplog.text
    assert path.read_bytes() == raw


def test_atomic_write_failure_leaves_previous_state_and_skips_send(setup, monkeypatch):
    path, send, result, _ = setup
    diagnostics.notify_krw_report(result(validated=True), "new", path=path)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*_args):
            raise OSError("private target pathname")

        patch.setattr(diagnostics, "replace_csv", fail)
        diagnostics.notify_krw_report(result(6, evidence=[missing(5, 6)]), "new", path=path)
    send.assert_not_awaited()
    assert path.read_bytes() == before
    diagnostics.notify_krw_report(result(6, evidence=[missing(5, 6)]), "new", path=path)
    send.assert_awaited_once()


def test_concurrent_send_and_report_lock_order(setup):
    path, send, result, output = setup
    first = result(evidence=[missing(4, 5)])
    started, release = Event(), Event()

    def deliver(*_args, **_kwargs):
        # A publisher can take its own lock while notification holds the private lock.
        with writer_lock(output / "scheduled-report", "Report", blocking=False):
            started.set()
        assert release.wait(2)

    send.side_effect = deliver
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(diagnostics.notify_krw_report, first, "new", path=path)
        try:
            assert started.wait(2)
            contender = pool.submit(diagnostics.notify_krw_report, first, "new", path=path)
            contender.result(timeout=1)
        finally:
            release.set()
        owner.result(timeout=2)
    send.assert_awaited_once()


def test_busy_report_or_state_inode_defers_without_new_issue(setup):
    path, send, result, output = setup
    first = result(evidence=[missing(4, 5)])
    with writer_lock(output / "scheduled-report", "Report"):
        diagnostics.notify_krw_report(first, "new", path=path)
    assert not path.exists()
    diagnostics.notify_krw_report(first, "new", path=path)
    second = result(6, validated=True)
    with path.open("rb") as old:
        fcntl.flock(old, fcntl.LOCK_EX)
        diagnostics.notify_krw_report(second, "new", path=path)
    send.assert_awaited_once()
    assert state(path)["episodes"][0]["delivery"] == "sent"


def test_report_url_omits_userinfo_query_fragment_and_controls(setup, monkeypatch):
    path, send, result, _ = setup
    for index, url in enumerate(("https://secret@example.com/r", "https://example.com/?token=secret",
                                "https://example.com/#secret", "https://example.com/\nsecret")):
        monkeypatch.setenv("PERFORMANCE_REPORT_URL", url)
        failed = result(5 + index * 2, evidence=[missing(4 + index * 2, 5 + index * 2)])
        diagnostics.notify_krw_report(failed, "new", path=path)
        assert "example.com" not in payload(send)
    assert send.await_count == 4


def test_many_evidence_spans_fit_in_one_telegram_message(setup):
    _, _, result, _ = setup
    spans = [diagnostics.Episode(code, "2026-01-01", "2026-01-06", 3)
             for code in diagnostics.ACTIONS]
    # pylint: disable=protected-access
    text = diagnostics._message(result(), spans * 25 + [replace(ep, delivery="recovery") for ep in spans], True)
    assert len(text.encode("utf-16-le")) <= 8192


@pytest.mark.parametrize("old_delivered", [True, False])
def test_policy_transition_retires_missing_episode_without_claiming_recovery(setup, old_delivered):
    path, send, result, output = setup
    if not old_delivered:
        send.side_effect = RuntimeError("synthetic failure")
    diagnostics.notify_krw_report(result(evidence=[missing(4, 5)]), "new", path=path)
    assert state(path)["episodes"][0]["delivery"] == ("sent" if old_delivered else "pending")
    send.reset_mock(side_effect=True)

    assumed = result(6, benchmark="available")
    assumed.validation = "computed_under_assumptions"
    assumed.summary.update(returns_computable=True, report_status="computed_under_assumptions",
                           computable_flow_ranges=[["assumed", "2026-01-04", "2026-01-06"]])
    def publish():
        for target in (output, output / "latest"):
            (target / "performance_summary.json").write_text(json.dumps(assumed.summary), encoding="utf-8")

    publish()
    diagnostics.notify_krw_report(assumed, "new", path=path)
    assert state(path)["episodes"] == []
    send.assert_not_awaited()
    diagnostics.notify_krw_report(assumed, "unchanged", path=path)
    send.assert_not_awaited()

    # An unrelated provider failure still sends once and retries after failed delivery.
    assumed.summary["benchmark_status"]["SPY"] = "unavailable"
    publish()
    send.side_effect = RuntimeError("synthetic failure")
    diagnostics.notify_krw_report(assumed, "new", path=path)
    assert "[benchmark_unavailable]" in payload(send)
    assert "운영자 입출금 가정 적용" in payload(send)
    assert "복구 확인" not in payload(send) and "flow_missing" not in payload(send)
    assert state(path)["episodes"][0]["delivery"] == "pending"
    send.side_effect = None
    diagnostics.notify_krw_report(assumed, "unchanged", path=path)
    diagnostics.notify_krw_report(assumed, "unchanged", path=path)
    assert send.await_count == 2
    assumed.summary["benchmark_status"]["SPY"] = "available"
    publish()
    diagnostics.notify_krw_report(assumed, "unchanged", path=path)
    assert "복구 확인 [benchmark_unavailable]" in payload(send)
    assert "운영자 입출금 가정 적용" in payload(send)
    assert state(path)["episodes"] == []


def test_partial_policy_cannot_retire_missing_flow_outside_computable_coverage(setup):
    path, send, result, output = setup
    diagnostics.notify_krw_report(result(6, evidence=[missing(4, 5), missing(5, 6)]), "new", path=path)
    assumed = result(7, evidence=[("calendar_gap", "2026-01-06", "2026-01-07")])
    assumed.summary.update(returns_computable=False,
                           computable_flow_ranges=[["assumed", "2026-01-05", "2026-01-06"]])
    for target in (output, output / "latest"):
        (target / "performance_summary.json").write_text(json.dumps(assumed.summary), encoding="utf-8")
    diagnostics.notify_krw_report(assumed, "new", path=path)
    assert "[calendar_gap]" in payload(send) and "복구 확인" not in payload(send)
    assert {episode["code"] for episode in state(path)["episodes"]} == {"calendar_gap", "flow_missing"}
