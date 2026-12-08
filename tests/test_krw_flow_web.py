"""Offline HTTP coverage for the authenticated KRW flow management service."""

# The concurrency tests pause the real publisher at an existing build boundary.
# pylint: disable=protected-access

import base64
import errno
import http.client
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.parse import urlencode

import pytest

import krw_report_runner as runner
from tests.test_krw_flow_register import register, seed, summary  # pylint: disable=unused-import
from tests.test_krw_report_runner import DAY, RUN, FixedTime
from tests.test_krw_twr import attestation, flow, stamp
from tools import krw_flow_register, krw_flow_web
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


@pytest.fixture
def web(register, monkeypatch):
    seed(register, [])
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
    assert "현재 입력으로 보고서 재생성 필요" in web.request("/")[2]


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
