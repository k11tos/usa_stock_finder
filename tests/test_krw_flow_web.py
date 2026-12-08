"""Offline HTTP coverage for the authenticated KRW flow management service."""

# The concurrency tests pause the real publisher at an existing build boundary.
# pylint: disable=protected-access

import base64
import errno
import http.client
import json
import shutil
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.parse import urlencode

import pytest

import krw_report_runner as runner
from tests.test_krw_flow_register import incomplete, register, seed, summary  # pylint: disable=unused-import
from tests.test_krw_report_runner import DAY, RUN, FixedTime
from tests.test_krw_twr import attestation, flow, snapshot, stamp, write_csv
from tools import krw_flow_journal, krw_flow_register, krw_flow_web
from tools.broker_equity import HEADERS
from tools.krw_flow_register import FlowRegister
from tools.reviewed_csv import reader_lock, writer_lock

ORIGIN = "https://flows.test"
PASSWORD = b"a-synthetic-test-secret-only-123456"
AUTH = "Basic " + base64.b64encode(b"operator:" + PASSWORD).decode()
FORGED = "https://wrong.test"


class UnixConnection(http.client.HTTPConnection):
    """Drive the actual socket using the standard HTTP client."""

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(self.host)


class HiddenFields(HTMLParser):
    """Read authentically rendered form fields and detect injected elements."""

    def __init__(self, page):
        super().__init__()
        self.fields = {}
        self.elements = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        self.elements.append((tag, values))
        if tag == "input" and values.get("type") == "hidden":
            self.fields[values["name"]] = values["value"]


class Client:
    """Request helper with the same Host and Origin forwarded by the TLS proxy."""

    def __init__(self, server):
        self.server = server

    def request(self, path="/", form=None, *, auth=AUTH, origin=ORIGIN, headers=None):
        credentials = {"Authorization": auth} if auth is not None else {}
        request_headers = {"Host": "flows.test", **credentials, **(headers or {})}
        with closing(UnixConnection(self.server.server_address)) as client:
            if form is None:
                client.request("GET", path, headers=request_headers)
            else:
                request_headers = {"Content-Type": "application/x-www-form-urlencoded",
                                   "Origin": origin, **request_headers}
                client.request("POST", path, urlencode(form), request_headers)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()

    def fields(self, path):
        status, _, page = self.request(path)
        assert status == 200
        return HiddenFields(page).fields

    def preview(self, **override):
        form = self.fields("/add")
        form.update(
            record_id="deposit-1", classification="deposit", amount_krw="50",
            interval=f"{stamp(1)}|{stamp(2)}", effective_at="2026-01-02T16:00:00",
            timing="end", boundary_order="before_closing", verification_status="verified",
            source="synthetic statement", description="synthetic memo", correction_reason="",
        )
        return {**form, **override}

    def confirm(self, form):
        status, _, page = self.request("/preview", form)
        assert status == 200, page
        return {**HiddenFields(page).fields, "confirmed": "yes"}

    def reconciliation(self, record_id="coverage-2", **override):
        fields = self.fields("/reconcile?" + urlencode({"id": record_id}))
        return {**fields, "review_ref": "synthetic-review", "correction_reason": "대조를 완료했습니다",
                "reviewed": "yes", **override}


@pytest.fixture
def web(register, monkeypatch):
    seed(register, [])
    with serve_register(register, monkeypatch) as client:
        yield client


@contextmanager
def serve_register(register, monkeypatch):
    """Serve existing evidence through the management socket."""
    with writer_lock(register.paths.calendar, "Calendar"), writer_lock(register.paths.ledger, "Ledger"):
        pass
    mounted = FlowRegister(register.paths, register.policy, read_only_calendar=True)
    app = krw_flow_web.FlowApplication(mounted, ORIGIN, "http://report.test:8091/latest/", PASSWORD)
    # CRUD journeys exceed the production burst budget. Rate limiting has its own test.
    monkeypatch.setattr(krw_flow_web, "BURST", 128)
    with TemporaryDirectory(prefix="krw-web-") as root:
        with krw_flow_web._service_socket(Path(root) / "app.sock", app) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield Client(server)
            finally:
                server.shutdown()
                thread.join(timeout=5)


@pytest.mark.parametrize("path", ["/", "/add", "/edit?id=a", "/style.css", "/flows.csv", "/preview", "/retry"])
def test_private_reads_and_writes_require_authentication(web, path):
    form = {} if path in {"/preview", "/retry"} else None
    status, headers, page = web.request(path, form, auth=None)
    assert status == 401
    assert "WWW-Authenticate" in headers
    assert "no-store" == headers["Cache-Control"]
    assert "synthetic" not in page
    assert web.request(path, form, auth="Basic invalid")[0] == 401


def test_write_requires_host_origin_csrf_and_bounded_form(web, register):
    form = web.preview()
    for header in ({**form, "csrf": "bad"}, {**form, "csrf": "💣"}):
        assert web.request("/preview", header)[0] == 403
    # These checks must reject the headers without waiting for a body.
    assert web.request("/retry", {}, origin=FORGED)[0] == 403
    assert web.request("/preview", {}, origin="")[0] == 403
    assert web.request("/preview", {}, origin="null")[0] == 403
    assert web.request("/preview", {}, headers={"Host": "wrong.test"})[0] == 403
    assert web.request("/preview", {}, headers={"Content-Length": str(krw_flow_web.MAX_BODY + 1)})[0] == 413
    assert web.request("/preview", {}, headers={"Content-Type": "text/plain"})[0] == 415
    assert web.request("/preview", list(form.items()) + [("action", "add")])[0] == 400
    assert web.request("/retry")[0] == 404
    assert web.request("/apply")[0] == 404
    assert web.request("/../../flows.csv")[0] == 404
    assert register.list()["records"] == []


def test_preview_is_bound_to_exact_evidence_and_one_explicit_confirm(web, register):
    form = web.preview(description='"><script>alert(1)</script>')
    status, headers, page = web.request("/preview", form)
    assert status == 200
    parsed = HiddenFields(page)
    assert parsed.fields["description"] == form["description"]
    assert all(tag != "script" for tag, _ in parsed.elements)
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["Referrer-Policy"] == "same-origin"
    assert web.request("/apply", parsed.fields)[0] == 403
    assert web.request("/apply", {**parsed.fields, "confirmed": "yes", "amount_krw": "99"})[0] == 403
    assert web.request("/apply", {**parsed.fields, "confirmed": "yes", "plan_id": "bad"})[0] == 403
    confirmed = {**parsed.fields, "confirmed": "yes"}
    status, _, page = web.request("/apply", confirmed)
    assert status == 200 and "거래 변경 저장 완료" in page
    status, _, page = web.request("/apply", confirmed)
    assert status == 200 and "이미 저장된 요청" in page
    assert summary(register)["cumulative_return_pct"] == 10
    assert len(register.list()["records"]) == 1
    assert web.request("/preview", web.preview())[0] == 409
    status, _, page = web.request("/")
    assert status == 200 and "&lt;script&gt;" in page
    assert all(tag != "script" for tag, _ in HiddenFields(page).elements)


@pytest.mark.parametrize(("kind", "amount", "timing", "at", "order", "expected"), [
    ("withdrawal", "12", "end", "2026-01-02T16:00:00", "before_closing", 400),
    ("deposit", "-12", "end", "2026-01-02T16:00:00", "before_closing", 400),
    ("deposit", "12", "end", "2026-01-02T16:00:00", "", 400),
    ("deposit", "12", "end", "2026-01-02T15:59:59", "before_closing", 400),
    ("overseas_to_domestic", "-12", "unknown", "2026-01-02", "", 200),
    ("domestic_to_overseas", "12", "intraday", "2026-01-02T15:30:00", "", 200),
])
def test_signed_amounts_and_timing(web, register, kind, amount, timing, at, order, expected):
    form = web.preview(classification=kind, amount_krw=amount, timing=timing, effective_at=at, boundary_order=order)
    assert web.request("/preview", form)[0] == expected
    if expected == 200:
        assert web.request("/apply", web.confirm(form))[0] == 200
        assert register.list()["records"][0]["amount_krw"] == amount
        assert summary(register)["cumulative_return_pct"] is None


def test_interval_tampering_and_stale_edits(web, register):
    form = web.preview()
    assert web.request("/preview", {**form, "interval": f"{stamp(1)}|2026-01-02T16:01:00+09:00"})[0] == 400
    one, two = web.confirm(form), web.confirm(web.preview(record_id="second"))
    assert web.request("/apply", one)[0] == 200
    assert web.request("/apply", two)[0] == 409
    stale = {**form, "action": "edit", "amount_krw": "40"}
    assert web.request("/preview", stale)[0] == 409
    edit = {**form, **web.fields("/edit?id=deposit-1"), "amount_krw": "40"}
    assert web.request("/apply", web.confirm(edit))[0] == 200
    assert summary(register)["cumulative_return_pct"] == 20


def test_reviewed_delete_requires_reason_and_confirmation(web, register):
    seed(register, [flow(50), attestation()])
    before = register.paths.ledger.read_bytes()
    target = next(row["record_id"] for row in register.list()["records"] if row["classification"] == "deposit")
    deletion = {**web.fields(f"/delete?id={target}"), "correction_reason": ""}
    assert web.request("/preview", deletion)[0] == 400
    deletion["correction_reason"] = "Reviewed synthetic statement correction"
    confirm = web.confirm(deletion)
    assert web.request("/apply", {**confirm, "confirmed": ""})[0] == 403
    assert register.paths.ledger.read_bytes() == before
    assert web.request("/apply", confirm)[0] == 200
    assert [row["classification"] for row in register.list()["records"]] == ["incomplete"]
    assert summary(register)["cumulative_return_pct"] is None


def test_scope_totals_and_failure_recovery(web, register, monkeypatch):
    build = krw_flow_register._build_bundle

    def failed(*_args):
        raise RuntimeError("synthetic render error")

    monkeypatch.setattr(krw_flow_register, "_build_bundle", failed)
    status, _, body = web.request("/apply", web.confirm(web.preview()))
    assert status == 503 and "거래 변경 저장 완료" in body and "보고서 생성 실패" in body
    assert summary(register)["generation_status"] == "failed"
    assert summary(register)["cumulative_return_pct"] is None
    monkeypatch.setattr(krw_flow_register, "_build_bundle", build)
    assert web.request("/retry", web.fields("/"))[0] == 200
    assert summary(register)["cumulative_return_pct"] == 10
    assert len(register.list()["records"]) == 1
    body = web.request("/?kind=deposit&start=2026-01-02&end=2026-01-02")[2]
    assert "1건" in body and "50원" in body
    assert "0건" in web.request("/?end=2026-01-01")[2]
    assert "0건" in web.request("/?kind=withdrawal")[2]
    assert web.request("/?start=2026-01-03&end=2026-01-02")[0] == 400


def test_pending_web_generation_holds_scheduled_publication_lock(web, register, monkeypatch):
    monkeypatch.setattr(runner, "datetime", FixedTime)
    monkeypatch.setenv("PERFORMANCE_REPORT_KRW_FLOW_POLICY", "operator_managed_v1")
    monkeypatch.setenv("KRW_FLOW_CUTOVER_RUN", register.policy.effective_from_run_id)
    monkeypatch.setenv("KRW_FLOW_CUTOVER_KST", register.policy.effective_from_kst)
    staged, release, scheduled = Event(), Event(), Event()
    build, generate = krw_flow_register._build_bundle, runner._generate_and_publish

    def delay(*args):
        staged.set()
        assert release.wait(10)
        return build(*args)

    def notify(*args):
        scheduled.set()
        return generate(*args)

    monkeypatch.setattr(krw_flow_register, "_build_bundle", delay)
    monkeypatch.setattr(runner, "_generate_and_publish", notify)
    confirmation = web.confirm(web.preview())
    with ThreadPoolExecutor(max_workers=2) as executor:
        saved = executor.submit(web.request, "/apply", confirmation)
        try:
            assert staged.wait(10)
            assert "보고서 생성 중" in web.request("/")[2]
            later = executor.submit(runner.run_krw_report, RUN, DAY, output=register.paths.output,
                                    benchmarks=[], latest=True, history=False)
            assert not scheduled.wait(.2)
        finally:
            release.set()
        assert saved.result(timeout=10)[0] == 200
        result = later.result(timeout=10)
        assert result.publication == "published"
    assert summary(register)["scheduled_report"]["report_id"] == result.identity["report_id"]
    assert "보고서 생성 완료" in web.request("/")[2]
    assert register.list()["report"]["report_id"] == result.identity["report_id"]


def test_read_only_calendar_requires_the_existing_shared_sidecar(tmp_path):
    calendar = tmp_path / "calendar.csv"
    with pytest.raises(FileNotFoundError), reader_lock(calendar, "Calendar"):
        pytest.fail("A reader must never create a sidecar.")
    with writer_lock(calendar, "Calendar"):
        with pytest.raises(TimeoutError), reader_lock(calendar, "Calendar", timeout=0):
            pytest.fail("Reader must not pass a calendar writer.")
    sidecar = calendar.with_suffix(".csv.lock")
    sidecar.chmod(0o400)
    with reader_lock(calendar, "Calendar"), reader_lock(calendar, "Calendar"):
        assert sidecar.stat().st_mode & 0o777 == 0o400
    sidecar.chmod(0o666)
    with pytest.raises(ValueError, match="privately"), reader_lock(calendar, "Calendar"):
        pytest.fail("Publicly writable sidecars must be rejected.")


def test_get_does_not_create_ledger_sidecar(web, register):
    sidecar = register.paths.ledger.with_suffix(".csv.lock")
    sidecar.unlink()
    assert web.request("/")[0] == 503
    assert not sidecar.exists()


def test_pending_event_correction_then_web_reconciliation(web, register):
    seed(register, [incomplete(), flow(50, record_id="deposit-1", verification_status="pending")])
    page = web.request("/?kind=withdrawal")[2]
    assert "확인이 필요한 구간" in page and "불완전한 구간 증빙" in page
    assert "증빙 확인 대기 중인 거래" in page
    detail = web.request("/reconcile?id=coverage-2")[2]
    assert "deposit-1" in detail and "20260101_160000" in detail and RUN in detail
    assert 'action="/preview"' not in detail

    edit = {**web.preview(amount_krw="40"), **web.fields("/edit?id=deposit-1")}
    assert web.request("/apply", web.confirm(edit))[0] == 200
    assert summary(register)["cumulative_return_pct"] is None
    form = web.reconciliation()
    assert json.loads(form["event_ids"]) == ["deposit-1"]
    status, _, page = web.request("/apply", web.confirm(form))
    assert status == 200 and "구간 증빙 저장 완료" in page and "보고서 생성 완료" in page
    assert summary(register)["cumulative_return_pct"] == 20
    assert summary(register)["returns_validated"]
    assert "확인이 필요한 구간" not in web.request("/")[2]


def test_deleted_pending_event_can_be_reviewed_as_zero(web, register):
    seed(register, [flow(50, record_id="deposit-1", verification_status="pending")])
    assert "증빙 확인 대기 중인 거래" in web.request("/")[2]
    assert "확인이 필요한 구간" in web.request("/")[2]
    deletion = {**web.fields("/delete?id=deposit-1"), "correction_reason": ""}
    assert web.request("/apply", web.confirm(deletion))[0] == 200
    assert summary(register)["cumulative_return_pct"] is None
    marker = register.list()["records"][0]["record_id"]
    form = web.reconciliation(marker)
    assert json.loads(form["event_ids"]) == []
    assert web.request("/apply", web.confirm(form))[0] == 200
    assert summary(register)["cumulative_return_pct"] == 60
    assert summary(register)["interval_return_counts"]["verified_zero"] == 1


@pytest.mark.parametrize(("timing", "effective", "expected"), [
    ("end", stamp(2), 60), ("unknown", "2026-01-02", None),
    ("intraday", "2026-01-02T12:30:00+09:00", None),
])
def test_web_review_includes_all_offsetting_events(web, register, timing, effective, expected):
    deposit = flow(50, timing, effective_at=effective)
    withdrawal = flow(-50)
    seed(register, [incomplete(), deposit, withdrawal])
    form = web.reconciliation()
    event_ids = [deposit["record_id"], withdrawal["record_id"]]
    assert json.loads(form["event_ids"]) == event_ids
    assert web.request("/preview", {**form, "event_ids": "[]"})[0] == 400
    assert web.request("/preview", {**form, "event_ids": json.dumps(event_ids[:1])})[0] == 400
    status, _, page = web.request("/preview", form)
    assert status == 200 and all(event_id in page for event_id in event_ids)
    assert "synthetic-review" in page and "대조를 완료했습니다" in page
    assert web.request("/apply", {**HiddenFields(page).fields, "confirmed": "yes"})[0] == 200
    report = summary(register)
    assert report["cumulative_return_pct"] == expected
    assert report["interval_return_counts"]["verified_zero"] == 0
    if expected is None:
        assert any("timing" in reason for reason in report["twr_unavailable_reasons"])
        assert register.list()["records"][0]["classification"] == "complete"
    else:
        assert report["interval_return_counts"]["verified_nonzero"] == 1


@pytest.mark.parametrize("closing", [stamp(2), "2026-01-02T16:01:00+09:00"])
def test_web_rechecks_superseded_verified_zero_observation(web, register, closing):
    seed(register, [incomplete()])
    assert web.request("/apply", web.confirm(web.reconciliation()))[0] == 200
    previous_csv = register.paths.ledger.read_bytes()
    replacement = "20260102_160100"
    write_csv(register.paths.snapshots, HEADERS, [
        snapshot(1, 100, run_id="20260101_160000"), snapshot(2, 160, run_id=replacement, fetched_at_kst=closing),
    ])
    before = web.request("/")[2]
    assert "관측 변경으로 재검토가 필요한 구간 증빙" in before
    assert web.request("/retry", web.fields("/"))[0] == 200
    assert summary(register)["cumulative_return_pct"] is None
    detail = web.request("/reconcile?id=coverage-2")[2]
    assert RUN in detail and replacement in detail and closing in detail
    form = web.reconciliation(review_ref="new-observation-review")
    assert form["closing_run_id"] == replacement
    assert web.request("/preview", {**form, "closing_run_id": RUN})[0] == 400
    assert web.request("/apply", web.confirm(form))[0] == 200
    assert summary(register)["cumulative_return_pct"] == 60
    assert register.list()["records"][0]["interval_end"] == closing
    entries = krw_flow_journal.FlowJournal(register.paths.ledger).entries()
    assert entries[-1]["before_csv"].encode() == previous_csv
    assert entries[-1]["plan"]["selected_runs"] == ["20260101_160000", replacement]
    assert entries[-1]["change"]["event_ids"] == []


def test_reconciliation_authorization_confirmation_staleness_and_duplicate(web, register):
    seed(register, [incomplete()])
    form = web.reconciliation()
    assert web.request("/reconcile?id=coverage-2", auth=None)[0] == 401
    assert web.request("/preview", {}, auth=None)[0] == 401
    assert web.request("/apply", {}, auth=None)[0] == 401
    assert web.request("/preview", {}, origin=FORGED)[0] == 403
    assert web.request("/apply", {}, origin=FORGED)[0] == 403
    assert web.request("/preview", {**form, "csrf": "forged"})[0] == 403
    assert web.request("/preview", {**form, "reviewed": ""})[0] == 400
    assert web.request("/preview", {**form, "review_ref": "<script>"})[0] == 400
    assert web.request("/preview", {**form, "correction_reason": " "})[0] == 400
    confirm = web.confirm(form)
    assert web.request("/apply", {**confirm, "confirmed": ""})[0] == 403
    assert web.request("/apply", {**confirm, "review_ref": "tampered"})[0] == 403
    assert web.request("/apply", {**confirm, "csrf": "forged"})[0] == 403
    with register.paths.snapshots.open("ab") as snapshots:
        snapshots.write(b"\n")
    assert web.request("/apply", confirm)[0] == 409
    assert web.request("/preview", form)[0] == 409
    assert register.list()["records"][0]["classification"] == "incomplete"
    fresh = web.confirm(web.reconciliation())
    assert web.request("/apply", fresh)[0] == 200
    status, _, page = web.request("/apply", fresh)
    assert status == 200 and "이미 저장된 요청" in page
    assert len(krw_flow_journal.FlowJournal(register.paths.ledger).entries()) == 1


def test_reconciliation_preserves_save_when_report_fails(web, register, monkeypatch):
    seed(register, [incomplete(), flow(50)])
    approved = web.confirm(web.reconciliation())

    def failure(*_args):
        raise RuntimeError("synthetic report failure")

    with monkeypatch.context() as patch:
        patch.setattr(krw_flow_register, "_build_bundle", failure)
        status, _, page = web.request("/apply", approved)
    assert status == 503 and "구간 증빙 저장 완료" in page and "보고서 생성 실패" in page
    assert summary(register)["cumulative_return_pct"] is None
    assert register.list()["records"][0]["classification"] == "complete"
    assert web.request("/retry", web.fields("/"))[0] == 200
    assert summary(register)["cumulative_return_pct"] == 10
    assert len(krw_flow_journal.FlowJournal(register.paths.ledger).entries()) == 1


def test_reconciliation_rejects_pending_conflicting_and_invalid_calendar(web, register):
    seed(register, [incomplete()])
    form = web.reconciliation()
    pending = flow(50, verification_status="pending")
    seed(register, [incomplete(), pending])
    revision = register.list(include_reconciliation=True)["input_revision"]
    assert web.request("/preview", {**form, "input_revision": revision,
                                    "event_ids": json.dumps([pending["record_id"]])})[0] == 400
    seed(register, [incomplete(), attestation(record_id="conflicting-coverage")])
    assert web.request("/")[0] == 503
    seed(register, [incomplete()])
    register.paths.calendar.unlink()
    assert "검증된 수집 일정과 관측이 필요합니다" in web.request("/")[2]
    revision = register.list(include_reconciliation=True)["input_revision"]
    assert web.request("/preview", {**form, "input_revision": revision})[0] == 400
    assert register.list()["records"][0]["classification"] == "incomplete"


def test_superseded_event_requires_its_own_correction_before_interval_review(web, register):
    seed(register, [incomplete()])
    add = web.preview()
    assert web.request("/apply", web.confirm(add))[0] == 200
    stale_form = web.reconciliation()
    new_run = "20260102_160100"
    write_csv(register.paths.snapshots, HEADERS, [
        snapshot(1, 100, run_id="20260101_160000"), snapshot(2, 160, run_id=new_run),
    ])
    detail = web.request("/reconcile?id=coverage-2")[2]
    assert "관측이 변경된 거래" in detail and "기존 관측 실행" in detail and RUN in detail
    assert 'action="/preview"' not in detail
    revision = register.list(include_reconciliation=True)["input_revision"]
    assert web.request("/preview", {**stale_form, "input_revision": revision, "closing_run_id": new_run})[0] == 400
    correction = {**add, **web.fields("/edit?id=deposit-1"), "source": "rechecked evidence",
                  "correction_reason": "Reviewed against the current observation"}
    assert web.request("/apply", web.confirm(correction))[0] == 200
    assert web.request("/apply", web.confirm(web.reconciliation()))[0] == 200
    assert summary(register)["cumulative_return_pct"] == 10


def test_changed_observation_times_cannot_move_overlapping_event_evidence(web, register):
    seed(register, [incomplete(), flow(50)])
    form = web.reconciliation()
    assert web.request("/apply", web.confirm(form))[0] == 200
    original = register.paths.ledger.read_bytes()
    replacement = "20260102_160100"
    write_csv(register.paths.snapshots, HEADERS, [
        snapshot(1, 100, run_id="20260101_160000"),
        snapshot(2, 160, run_id=replacement, fetched_at_kst="2026-01-02T16:01:00+09:00"),
    ])
    assert "겹치는 기존 증빙" in web.request("/reconcile?id=coverage-2")[2]
    revision = register.list(include_reconciliation=True)["input_revision"]
    forged = {**form, "input_revision": revision, "closing_run_id": replacement, "event_ids": "[]"}
    assert web.request("/preview", forged)[0] == 400
    assert register.paths.ledger.read_bytes() == original


def test_reconciliation_pages_fit_390px_in_chromium(web, register, tmp_path):
    browser = shutil.which("chromium") or shutil.which("google-chrome")
    node = shutil.which("node")
    root = Path(__file__).resolve().parents[1]
    if browser is None or node is None or subprocess.run(
        [node, "-p", "require.resolve('playwright')"], cwd=root, check=False, capture_output=True, timeout=10,
    ).returncode:
        pytest.skip("Chromium and Node.js Playwright are required for the layout regression.")

    seed(register, [incomplete(), flow(50, record_id="deposit-" + "long-" * 20), flow(-50)])
    pages = [web.request("/")[2], web.request("/reconcile?id=coverage-2")[2]]
    form = web.reconciliation()
    status, _, preview = web.request("/preview", form)
    assert status == 200
    result = web.request("/apply", {**HiddenFields(preview).fields, "confirmed": "yes"})
    assert result[0] == 200
    # Render the served HTML and stylesheet with no external browser requests.
    pages.extend([preview, result[2]])
    css = krw_flow_web.CSS.read_text(encoding="utf-8")
    documents = [page.replace('<link rel="stylesheet" href="/style.css">', f"<style>{css}</style>") for page in pages]
    fixture = tmp_path / "reconciliation-layout.json"
    fixture.write_text(json.dumps(documents, ensure_ascii=False), encoding="utf-8")
    script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require('playwright');

async function checkLayout() {
  const browser = await chromium.launch({ executablePath: process.argv[1], args: ['--no-sandbox'] });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    for (const documentHtml of JSON.parse(fs.readFileSync(process.argv[2], 'utf8'))) {
      await page.setContent(documentHtml);
      const widths = await page.evaluate(() => [document.documentElement.clientWidth,
                                                document.documentElement.scrollWidth]);
      assert.deepEqual(widths, [390, 390]);
    }
  } finally {
    await browser.close();
  }
}

checkLayout().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run([node, "-e", script, browser, str(fixture)], cwd=root, check=True, timeout=45)


def test_socket_restart_recovers_abandoned_path_and_serializes_startup():
    with TemporaryDirectory(prefix="krw-web-") as root:
        address = Path(root) / "app.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as abandoned:
            abandoned.bind(str(address))
            abandoned.listen()
        assert address.is_socket()

        with krw_flow_web._service_socket(address, None):
            inode = address.stat().st_ino
            with pytest.raises(BlockingIOError), krw_flow_web._service_socket(address, None):
                pytest.fail("A second instance must not reclaim the socket.")
            assert address.stat().st_ino == inode
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(address))
        assert not address.exists()
        lock = address.with_suffix(".sock.lock")
        lock_inode = lock.stat().st_ino
        with krw_flow_web._service_socket(address, None):
            assert address.is_socket()
            assert lock.stat().st_ino == lock_inode


def test_socket_restart_preserves_live_listener_without_sidecar():
    with TemporaryDirectory(prefix="krw-web-") as root:
        address = Path(root) / "app.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as running:
            running.bind(str(address))
            running.listen()
            inode = address.stat().st_ino
            with pytest.raises(OSError) as error, krw_flow_web._service_socket(address, None):
                pytest.fail("An existing listener must retain its socket.")
            assert error.value.errno == errno.EADDRINUSE
            assert address.stat().st_ino == inode
            connection, _ = running.accept()
            connection.close()


@pytest.mark.parametrize("symlink", [False, True])
def test_socket_restart_preserves_unexpected_path(tmp_path, symlink):
    source = tmp_path / "sentinel"
    source.write_text("preserve", encoding="utf-8")
    address = tmp_path / "app.sock" if symlink else source
    if symlink:
        address.symlink_to(source)
    with pytest.raises(ValueError, match="socket owned"), krw_flow_web._service_socket(address, None):
        pytest.fail("Only abandoned sockets can be reclaimed.")
    assert source.read_text(encoding="utf-8") == "preserve"
    assert address.is_symlink() == symlink


def test_request_limit_and_configuration(web, monkeypatch, tmp_path):
    monkeypatch.setattr(krw_flow_web, "REQUESTS_PER_SECOND", 0)
    web.server.tokens = 1
    assert web.request("/style.css")[0] == 200
    assert web.request("/")[0] == 429
    with pytest.raises(ValueError, match="HTTPS"):
        krw_flow_web.FlowApplication(None, "http://flows.test", "http://report.test/", PASSWORD)
    with pytest.raises(ValueError, match="report URL"):
        krw_flow_web.FlowApplication(None, ORIGIN, "javascript:alert(1)", PASSWORD)
    path = tmp_path / "password"
    path.write_bytes(PASSWORD)
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        krw_flow_web._password(path)
