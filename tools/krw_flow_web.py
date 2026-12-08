"""Serve the private KRW flow register over a Unix socket behind an HTTPS proxy."""

import argparse
import base64
import csv
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import socket
import socketserver
import stat
import threading
import time
from contextlib import contextmanager, suppress
from datetime import date
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from tools import krw_flow_web_views as views
from tools.krw_evidence_paths import require_configured, resolve_evidence
from tools.krw_flow_evidence import FlowChange, FlowReconciliation
from tools.krw_flow_register import FlowRegister, RegisterPaths
from tools.krw_twr import INBOUND, OUTBOUND, OperatorFlowPolicy
from tools.reviewed_csv import writer_lock

MAX_BODY = 48 * 1024
MAX_ACTIVE = 8
BURST = 32
REQUESTS_PER_SECOND = 4
SOCKET_TIMEOUT = 8
FORM_KEYS = {"action", "request_id", "record_id", "input_revision", "correction_reason"}
EVENT_FIELDS = (
    "amount_krw", "effective_at", "classification", "timing", "source", "description", "verification_status",
)
EVENT_KEYS = {*EVENT_FIELDS, "interval", "boundary_order"}
REVIEW_KEYS = {"opening_run_id", "closing_run_id", "event_ids", "review_ref", "reviewed"}
CSS = Path(__file__).with_name("krw_flow_web.css")
LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?")


class FormError(ValueError):
    """A user-facing input error whose text is safe to show."""

    def __init__(self, message, *, status=400):
        super().__init__(message)
        self.status = status


def _fields(data):
    try:
        pairs = parse_qsl(data, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=24)
    except ValueError as exc:
        raise FormError("요청 형식을 확인해 주세요.") from exc
    result = dict(pairs)
    if len(result) != len(pairs):
        raise FormError("요청에 중복 입력 항목이 있습니다.")
    return result


def _filters(query):
    fields = _fields(query)
    if fields.keys() - {"kind", "start", "end"} or fields.get("kind", "") not in {"", *INBOUND, *OUTBOUND}:
        raise FormError("조회 조건을 확인해 주세요.")
    filters = {key: fields.get(key, "") for key in ("kind", "start", "end")}
    try:
        for key in ("start", "end"):
            if filters[key] and date.fromisoformat(filters[key]).isoformat() != filters[key]:
                raise ValueError
        if filters["start"] and filters["end"] and filters["start"] > filters["end"]:
            raise ValueError
    except ValueError as exc:
        raise FormError("조회 시작일과 종료일을 확인해 주세요.") from exc
    return filters


def _change(fields):
    action = fields.get("action")
    if action == "reconcile":
        return _reconciliation(fields)
    if action not in views.ACTIONS:
        raise FormError("지원하지 않는 작업입니다.")
    expected = FORM_KEYS if action == "delete" else FORM_KEYS | EVENT_KEYS
    if fields.keys() != expected or any(len(value) > 1024 for value in fields.values()):
        raise FormError("거래 입력 항목을 확인해 주세요.")
    event, order = None, None
    if action != "delete":
        start, separator, end = fields["interval"].partition("|")
        if not (separator and start and end):
            raise FormError("시작 및 종료 관측을 선택해 주세요.")
        event = {key: fields[key] for key in EVENT_FIELDS}
        actual = event["effective_at"]
        if LOCAL_TIME.fullmatch(actual):
            event["effective_at"] = actual + "+09:00"
        event.update(interval_start=start, interval_end=end)
        order = fields["boundary_order"] or None
    return FlowChange(action, fields["request_id"], fields["record_id"], event, order,
                      fields["correction_reason"] or None)


def _reconciliation(fields):
    if (fields.keys() != FORM_KEYS | REVIEW_KEYS or fields["reviewed"] != "yes"
            or any(len(value) > 1024 or "\x00" in value for key, value in fields.items() if key != "event_ids")):
        raise FormError("전체 거래 목록과 구간 증빙을 확인해 주세요.")
    try:
        event_ids = json.loads(fields["event_ids"])
    except (ValueError, RecursionError) as exc:
        raise FormError("구간의 거래 목록을 확인해 주세요.") from exc
    return FlowReconciliation(
        request_id=fields["request_id"], record_id=fields["record_id"], opening_run_id=fields["opening_run_id"],
        closing_run_id=fields["closing_run_id"], event_ids=event_ids, review_ref=fields["review_ref"],
        correction_reason=fields["correction_reason"], reviewed=True,
    )


def _validation_message(error):
    message = str(error)
    for parts, translated in (
        (("Stale", "exact current selected"), "관측 또는 등록부가 바뀌었습니다. 목록에서 다시 검토해 주세요."),
        (("already exists", "already belongs"), "이미 사용한 거래 또는 작업 ID입니다. 등록 내역을 확인해 주세요."),
        (("explicit correction reason",), "검증된 기록을 정정하려면 정정 사유를 입력해 주세요."),
        (("evidence reference",), "전체 대조 증빙의 내부 참조 ID를 확인해 주세요."),
        (("explicit review and a correction reason", "nonblank correction reason"), "전체 거래를 확인하고 정정 사유를 입력해 주세요."),
        (("match every registered event", "unique event IDs"), "누락이나 중복 없이 구간의 모든 거래를 확인해 주세요."),
        (("pending or superseded event",), "대기 중이거나 관측이 바뀐 거래를 먼저 정정해 주세요."),
        (("valid observation calendar",), "검증된 수집 일정과 정확한 시작·종료 관측을 확인해 주세요."),
        (("overlapping evidence", "Current ledger is invalid"), "겹치거나 충돌하는 등록부 증빙을 먼저 정정해 주세요."),
        (("superseded or incomplete attestation ID",), "구간 증빙의 상태가 바뀌었습니다. 목록을 새로 확인해 주세요."),
        (("ordering",), "선택한 경계에 맞는 실제 반영 순서를 확인해 주세요."),
        (("amount", "cash classification"), "유형과 금액의 부호를 확인해 주세요."),
        (("no event change",), "변경 사항이 없습니다."),
        (("Initialize",), "등록부 초기화가 필요합니다."),
    ):
        if any(part in message for part in parts):
            return translated
    return "거래 ID, 유효 시각, 관측 구간, 증빙을 확인한 뒤 다시 검토해 주세요."


class FlowApplication:
    """Fixed-origin authenticated presentation of a locally configured register."""

    def __init__(self, register, origin, report_url, password):
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or origin != f"https://{parsed.netloc}" or not parsed.netloc.isascii()):
            raise ValueError("Configure an exact HTTPS origin without a trailing slash.")
        report = urlsplit(report_url)
        if report.scheme not in {"http", "https"} or not report.hostname or report.username or report.password:
            raise ValueError("Configure an absolute HTTP(S) report URL.")
        if not re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", password):
            raise ValueError("The password file must contain a randomly generated URL-safe secret.")
        self.register = register
        self.origin = origin
        self.host = parsed.netloc
        self.report_url = report_url
        credential = b"Basic " + base64.b64encode(b"operator:" + password)
        self.credential_digest = hashlib.sha256(credential).digest()
        self.signing_key = secrets.token_bytes(32)
        self.styles = CSS.read_bytes()

    @property
    def csrf(self):
        return hmac.new(self.signing_key, b"csrf", "sha256").hexdigest()

    def authenticated(self, header):
        digest = hashlib.sha256(header.encode("latin-1")).digest()
        return hmac.compare_digest(self.credential_digest, digest)

    def approval(self, fields, plan_id):
        request = json.dumps([fields, plan_id], ensure_ascii=False, sort_keys=True).encode()
        return hmac.new(self.signing_key, request, "sha256").hexdigest()

    def get_page(self, path, query):
        if path == "/":
            filters = _filters(query)
            try:
                state = self.register.list(include_reconciliation=True, read_only=True)
            except (OSError, ValueError, csv.Error) as exc:
                logging.warning("KRW register read failed (%s)", type(exc).__name__)
                body = ('<p class="notice">등록부를 읽을 수 없습니다. 운영자에게 저장 상태와 입력 파일 확인을 요청하세요.</p>'
                        + views.report_status({}, self.csrf))
                return 503, "외부 자금 흐름", body
            return 200, "외부 자금 흐름", views.register_page(state, filters, self.csrf)
        action = path.removeprefix("/")
        if action not in views.ACTIONS:
            return 404, "페이지를 찾을 수 없습니다", ""
        fields = _fields(query)
        if fields.keys() != (set() if action == "add" else {"id"}):
            raise FormError("거래 ID를 확인해 주세요.")
        reviewing = action == "reconcile"
        state = self.register.list(include_intervals=not reviewing, include_reconciliation=reviewing, read_only=True)
        if not state["initialized"]:
            return 409, "등록부 초기화 필요", '<p>운영 문서에 따라 등록부를 초기화해 주세요.</p>'
        if reviewing:
            item = next((item for item in state["reconciliation"]
                         if item["marker"] and item["marker"]["record_id"] == fields["id"]), None)
            if item is None:
                return 404, "검토할 구간을 찾을 수 없습니다", '<p><a href="/">등록 목록 열기</a></p>'
            return 200, "외부 자금 구간 검토", views.reconciliation_page(
                item, state["input_revision"], uuid4().hex, self.csrf,
            )
        row = next((row for row in state["records"]
                    if row["record_id"] == fields.get("id") and row["classification"] in INBOUND | OUTBOUND), {})
        if action != "add" and not row:
            return 404, "거래를 찾을 수 없습니다", '<p><a href="/">등록 목록 열기</a></p>'
        if action != "delete" and not state["intervals"]:
            return 409, "선택 가능한 관측 구간 없음", '<p>선택 관측과 수집 일정을 확인해 주세요.</p>'
        return 200, f"외부 자금 {views.ACTIONS[action]}", views.form_page(action, row, state, uuid4().hex, self.csrf)

    def post_page(self, path, fields):
        if path == "/retry":
            if fields:
                raise FormError("재생성 요청을 확인해 주세요.")
            report = self.register.retry()
            return self.result(report, "보고서 재생성 결과")
        if path not in {"/preview", "/apply"}:
            return 404, "페이지를 찾을 수 없습니다", ""
        if path == "/preview":
            change = _change(fields)
            try:
                plan = self.register.preview(change, expected_input_revision=fields["input_revision"],
                                             require_selected=isinstance(change, FlowChange)
                                             and change.event is not None)
            except ValueError as exc:
                conflict = str(exc).startswith(("Stale", "Event ID already"))
                raise FormError(_validation_message(exc), status=409 if conflict else 400) from exc
            return 200, "변경 내용 확인", views.confirmation_page(
                change, plan, fields, self.approval(fields, plan["plan_id"]), self.csrf,
            )
        plan_id = fields.pop("plan_id", "")
        signature = fields.pop("approval", "")
        confirmed = fields.pop("confirmed", "")
        change = _change(fields)
        if (confirmed != "yes" or not re.fullmatch(r"[0-9a-f]{64}", signature)
                or not hmac.compare_digest(signature, self.approval(fields, plan_id))):
            return 403, "변경 승인이 필요합니다", '<p><a href="/">목록에서 다시 검토하기</a></p>'
        try:
            result = self.register.apply(change, plan_id, expected_input_revision=fields["input_revision"])
        except ValueError as exc:
            if str(exc).startswith("Stale"):
                return 409, "변경 내용 충돌", '<p>관측 또는 등록부가 바뀌었습니다. <a href="/">다시 검토하세요.</a></p>'
            raise
        title = "구간 증빙 저장 완료" if change.action == "reconcile" else "거래 변경 저장 완료"
        if result["duplicate"]:
            title = "이미 저장된 요청"
        return self.result(result["report"], title)

    def result(self, report, title):
        return (503 if report.get("generation_status") == "failed" else 200, title,
                views.report_status(report, self.csrf) + '<p><a href="/">등록 목록 열기</a></p>')


class FlowHandler(BaseHTTPRequestHandler):
    """Serve only the fixed register routes and bundled stylesheet."""

    def setup(self):
        self.request.settimeout(SOCKET_TIMEOUT)
        super().setup()

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        # Avoid logging credentials, query strings, record IDs or request bodies.
        return

    def _send(self, status, payload, media_type, *, authenticate=False):
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; form-action 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Keep the Origin on same-origin browser form POSTs and omit cross-origin referrers.
        self.send_header("Referrer-Policy", "same-origin")
        if authenticate:
            self.send_header("WWW-Authenticate", 'Basic realm="KRW flow register"')
        self.end_headers()
        self.wfile.write(payload)

    def _page(self, status, title, body="", *, authenticate=False):
        payload = views.layout(title, body, self.server.app.report_url).encode()
        self._send(status, payload, "text/html; charset=utf-8", authenticate=authenticate)

    def send_error(self, code, message=None, explain=None):
        self._page(code, "요청을 처리할 수 없습니다")

    def _has_header(self, name, value):
        return self.headers.get_all(name) == [value]

    def _authorize(self):
        app = self.server.app
        if not self.server.allow_request():
            self._page(429, "요청이 너무 많습니다")
        elif not self._has_header("Host", app.host):
            self._page(403, "허용되지 않은 호스트")
        elif len(self.headers.get_all("Authorization", [])) != 1 or not app.authenticated(
                self.headers["Authorization"]):
            self._page(401, "운영자 인증 필요", authenticate=True)
        else:
            return True
        return False

    def _dispatch(self, *, post=False):
        if not self._authorize():
            return
        try:
            if len(self.path) > 2048 or not self.path.startswith("/") or self.path.startswith("//"):
                raise FormError("요청 경로를 확인해 주세요.")
            route = urlsplit(self.path)
            if route.fragment or (post and route.query):
                raise FormError("요청 경로를 확인해 주세요.")
            if post:
                self._post(route.path)
            elif route.path == "/style.css" and not route.query:
                self._send(200, self.server.app.styles, "text/css; charset=utf-8")
            else:
                self._page(*self.server.app.get_page(route.path, route.query))
        except FormError as exc:
            self._page(exc.status, str(exc), '<p><a href="/">목록에서 다시 검토하기</a></p>')
        except (OSError, ValueError, csv.Error) as exc:
            logging.warning("KRW register request failed (%s)", type(exc).__name__)
            self._page(503, "저장 또는 생성 상태 확인 필요",
                       '<p><a href="/">등록 목록과 보고서 상태를 확인해 주세요.</a></p>')

    def _post(self, path):
        app = self.server.app
        if not self._has_header("Origin", app.origin):
            self._page(403, "허용되지 않은 요청 출처")
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"\d{1,6}", lengths[0]):
            self._page(400, "잘못된 요청 길이")
            return
        size = int(lengths[0])
        if size > MAX_BODY:
            self._page(413, "요청이 너무 큽니다")
            return
        if len(self.headers.get_all("Content-Type", [])) != 1 or (
                self.headers.get_content_type() != "application/x-www-form-urlencoded"):
            self._page(415, "지원하지 않는 요청 형식")
            return
        body = self.rfile.read(size)
        if len(body) != size:
            raise FormError("요청 본문이 중단되었습니다.")
        fields = _fields(body.decode("ascii"))
        token = fields.pop("csrf", "")
        if not token.isascii() or not hmac.compare_digest(app.csrf, token):
            self._page(403, "요청 확인에 실패했습니다")
            return
        self._page(*app.post_page(path, fields))

    def do_GET(self):  # pylint: disable=invalid-name
        self._dispatch()

    def do_POST(self):  # pylint: disable=invalid-name
        self._dispatch(post=True)


class FlowServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Bound application concurrency and request rate on the private socket."""

    daemon_threads = False
    request_queue_size = MAX_ACTIVE

    def __init__(self, address, app):
        self.app = app
        self.slots = threading.BoundedSemaphore(MAX_ACTIVE)
        self.guard = threading.Lock()
        self.tokens = BURST
        self.updated = time.monotonic()
        super().__init__(str(address), FlowHandler)

    def allow_request(self):
        with self.guard:
            now = time.monotonic()
            self.tokens = min(BURST, self.tokens + (now - self.updated) * REQUESTS_PER_SECOND)
            self.updated = now
            if self.tokens < 1:
                return False
            self.tokens -= 1
            return True

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):  # pylint: disable=consider-using-with
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, _request, _client_address):
        logging.error("Unhandled private KRW register request error.")


def _password(path):
    if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_mode & 0o077:
        raise ValueError("The credential must be an owner-only regular file.")
    with path.open("rb") as handle:
        return handle.read(130).rstrip(b"\r\n")


def _stop(_signum, _frame):
    raise KeyboardInterrupt


def _unlink_socket(address, expected):
    if not os.path.samestat(address.lstat(), expected):
        raise ValueError("The socket path changed.")
    address.unlink()


def _remove_abandoned_socket(address):
    try:
        existing = address.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
        raise ValueError("The existing socket path must be a socket owned by the service user.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        try:
            probe.connect(str(address))
        except ConnectionRefusedError:
            _unlink_socket(address, existing)
            return
    raise OSError(errno.EADDRINUSE, "The existing socket has a listener.")


@contextmanager
def _service_socket(address, app):
    # Keep the sidecar inode stable so concurrent starts cannot race socket reclamation.
    with writer_lock(address, "Service socket", blocking=False, private=True):
        _remove_abandoned_socket(address)
        with FlowServer(address, app) as server:
            bound = address.lstat()
            try:
                address.chmod(0o660)
                yield server
            finally:
                with suppress(FileNotFoundError):
                    _unlink_socket(address, bound)


def main(argv=None):
    """Start a single isolated service using an explicit private socket."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshots", "calendar", "ledger"):
        parser.add_argument(f"--{name}", type=Path)
    for name in ("socket", "password-file", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    for name in ("origin", "report-url", "effective-from-run-id", "effective-from-kst"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    require_configured(parser, args, "snapshots", "calendar", "ledger")
    try:
        info = args.socket.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
            raise ValueError("Use a private socket directory writable only by the service owner.")
        evidence = resolve_evidence(args.snapshots, args.calendar, args.ledger, output=args.output)
        paths = RegisterPaths(evidence.snapshots, evidence.calendar, evidence.ledger, args.output)
        policy = OperatorFlowPolicy(args.effective_from_run_id, args.effective_from_kst)
        app = FlowApplication(FlowRegister(paths, policy, read_only_calendar=True),
                              args.origin, args.report_url, _password(args.password_file))
        signal.signal(signal.SIGTERM, _stop)
        with _service_socket(args.socket, app) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as exc:
        parser.exit(1, f"KRW management startup failed ({type(exc).__name__}). "
                    "Check socket, credential and input configuration.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
