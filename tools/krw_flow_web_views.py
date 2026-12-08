"""Escaped Korean HTML for the private KRW flow register."""

import json
from decimal import Decimal, localcontext
from html import escape
from urllib.parse import urlencode

from tools.krw_flow_evidence import BOUNDARY_ORDER, pair
from tools.krw_twr import INBOUND, OUTBOUND, _timestamp

CLASSIFICATIONS = {
    "deposit": "입금", "withdrawal": "출금",
    "domestic_to_overseas": "국내 → 해외 이체", "overseas_to_domestic": "해외 → 국내 이체",
}
TIMINGS = {"unknown": "순서 또는 시각 미확인", "intraday": "관측 사이", "start": "시작 경계", "end": "종료 경계"}
ORDERS = {"after_opening": "시작 평가 후에 반영", "before_closing": "종료 평가 전에 반영"}
VERIFICATION = {"pending": "증빙 확인 대기", "verified": "이 거래의 증빙 확인"}
INTERVAL_STATUS = {
    "selected_interval": "현재 관측 구간",
    "awaiting_calendar": "수집 일정 확인 필요",
    "awaiting_selected_interval": "관측 구간 재확인 필요",
}
REPORT_STATUS = {
    "published": "현재 입력으로 보고서 생성 완료",
    "pending": "보고서 생성 중",
    "failed": "보고서 생성 실패",
    "retry_required": "현재 입력으로 보고서 재생성 필요",
}
ACTIONS = {"add": "등록", "edit": "수정", "delete": "삭제", "reconcile": "구간 검토"}


def h(value):
    """Escape text and attribute values."""
    return escape(str(value), quote=True)


def hidden(**fields):
    return "".join(f'<input type="hidden" name="{name}" value="{h(value)}">' for name, value in fields.items())


def layout(title, body, report_url):
    """Return the complete responsive page."""
    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{h(title)} · KRW 자금 관리</title><link rel="stylesheet" href="/style.css"></head>
<body><header><nav aria-label="주 메뉴"><a class="brand" href="/">KRW 자금 관리</a>
<a href="{h(report_url)}">성과 보고서 ↗</a></nav></header>
<main><h1>{h(title)}</h1>{body}</main></body></html>"""


def _options(values, chosen):
    return "".join(
        f'<option value="{h(key)}"{" selected" if key == chosen else ""}>{h(label)}</option>'
        for key, label in values.items()
    )


def _select(name, label, values, chosen, *, required=True):
    return (f'<label>{label}<select name="{name}"{" required" if required else ""}>'
            f'{_options(values, chosen)}</select></label>')


def _input(name, label, value="", *, required=True, maxlength=128, input_type="text"):
    return (f'<label>{label}<input type="{input_type}" name="{name}" value="{h(value)}"'
            f' maxlength="{maxlength}"{" required" if required else ""}></label>')


def _amount_totals(records):
    amounts = [Decimal(row["amount_krw"]) for row in records]
    with localcontext() as context:
        if amounts:
            context.prec = (max(value.adjusted() for value in amounts)
                            - min(value.as_tuple().exponent for value in amounts) + len(str(len(amounts))) + 2)
        totals = [sum((value for value in amounts if value > 0), Decimal(0)),
                  sum((-value for value in amounts if value < 0), Decimal(0)), sum(amounts, Decimal(0))]
        return [format(value, ",f") for value in totals]


def _kst(effective):
    return _timestamp(effective).isoformat() if len(effective) > 10 else effective


def _event_actions(row):
    return " ".join(
        f'<a href="/{action}?{h(urlencode({"id": row["record_id"]}))}">{ACTIONS[action]}</a>'
        for action in ("edit", "delete")
    )


def _event(row):
    runs = row.get("selected_runs")
    run_label = f" · 실행 {h(runs[0])} → {h(runs[1])}" if runs else ""
    kind = row["classification"]
    start, end = pair(row)
    amount_class = "in" if kind in INBOUND else "out"
    prior = row.get("bound_runs")
    binding = f"<dt>기존 관측 실행</dt><dd>{h(' → '.join(prior))}</dd>" if prior and prior != runs else ""
    return f"""<article class="event">
<div class="event-top"><div><strong>{h(CLASSIFICATIONS[kind])}</strong><br>
<span class="muted">{h(row["record_id"])}</span></div>
<strong class="amount {amount_class}">{h(row["amount_krw"])}원</strong></div>
<p>{h(_kst(row["effective_at"]) or "유효 시각 미확인")} · {h(TIMINGS[row["timing"]])}
 · {h(VERIFICATION[row["verification_status"]])}</p>
<details><summary>관측 구간 및 증빙</summary>
<dl><dt>시작 · 종료 (KST)</dt><dd>{h(start.isoformat())} → {h(end.isoformat())}{run_label}</dd>
{binding}
<dt>구간 상태</dt><dd>{h(INTERVAL_STATUS.get(row["interval_status"], "확인 필요"))}</dd>
<dt>출처</dt><dd>{h(row["source"])}</dd><dt>메모</dt><dd>{h(row["description"])}</dd></dl>
</details><div class="actions">{_event_actions(row)}</div></article>"""


def report_status(report, csrf):
    """Show generation state independently of the ledger save result."""
    status = report.get("generation_status")
    observation = report.get("fetched_at_kst")
    observed = f'<p class="muted">기준 관측 {h(observation)} (KST)</p>' if observation else ""
    return f"""<section class="panel status" aria-label="보고서 상태">
<div><strong>{h(REPORT_STATUS.get(status, "보고서 상태 확인 필요"))}</strong>{observed}
<p class="muted">생성 완료 후에도 근거가 부족한 구간의 수익률은 N/A로 표시됩니다.</p></div>
<form method="post" action="/retry">{hidden(csrf=csrf)}
<button class="secondary">보고서 재생성</button></form></section>"""


def register_page(state, filters, csrf):
    """Render a filtered event list, exact signed totals and a generation summary."""
    if not state["initialized"]:
        return ('<p class="notice">등록부가 초기화되지 않았습니다. 운영 문서에 따라 초기화한 후 '
                '다시 열어 주세요. 현재 외부 자금 흐름은 확인할 수 없습니다.</p>')
    rows = []
    for row in state["records"]:
        kind = row["classification"]
        if kind not in INBOUND | OUTBOUND or (filters["kind"] and kind != filters["kind"]):
            continue
        close_date = pair(row)[1].date().isoformat()
        if (not filters["start"] or close_date >= filters["start"]) and (
                not filters["end"] or close_date <= filters["end"]):
            rows.append(row)
    rows.sort(key=lambda row: (pair(row)[1], row["record_id"]), reverse=True)
    totals = _amount_totals(rows)
    amounts = "".join(
        f"<div><dt>{label}</dt><dd>{h(value)}원</dd></div>"
        for label, value in zip(("유입", "유출", "순유입"), totals)
    )
    events = "".join(map(_event, rows)) or "<p class='notice'>조건에 맞는 외부 자금 내역이 없습니다.</p>"
    return f"""{report_status(state["report"], csrf)}{_reconciliation_queue(state["reconciliation"])}
<section class="panel">
<div class="heading"><h2>등록 내역</h2><a class="button" href="/add">외부 자금 등록</a></div>
<form class="filters" method="get" action="/">
{_select("kind", "유형", {"": "전체", **CLASSIFICATIONS}, filters["kind"], required=False)}
{_input("start", "종료 관측일 시작", filters["start"], input_type="date", required=False)}
{_input("end", "종료 관측일 끝", filters["end"], input_type="date", required=False)}
<button class="secondary">조회</button></form>
<p class="muted">위 조건에 포함된 등록 내역 {len(rows)}건의 합계입니다. 날짜는 종료 관측일(KST) 기준입니다.</p>
<dl class="totals">{amounts}</dl>
<p class="notice">유효한 등록부에 외부 자금 내역이 없는 적용 구간은 0원으로 가정합니다.
증권사 거래 내역 전체를 대조한 결과는 아닙니다.</p></section>
<section class="events" aria-label="외부 자금 내역">{events}</section>"""


def _review_blockers(item):
    blockers = []
    if not item["runs"]:
        blockers.append("현재 시작·종료 관측을 찾을 수 없습니다. 선택 관측과 수집 기록을 확인하세요.")
    elif not item["calendar_ok"]:
        blockers.append("검증된 수집 일정과 관측이 필요합니다. 빠진 일정이나 관측을 확인하세요.")
    if item["overlap"]:
        blockers.append("새 관측 시각과 겹치는 기존 증빙을 먼저 정정하세요.")
    if any(event["verification_status"] == "pending" for event in item["events"]):
        blockers.append("증빙 확인 대기 중인 거래를 먼저 수정하거나 삭제하세요.")
    if any(event["interval_status"] == "awaiting_selected_interval" for event in item["events"]):
        blockers.append("관측이 변경된 거래의 증빙과 관측 순서를 다시 확인한 후 정정하세요.")
    return blockers


def _review_marker(item):
    marker = item["marker"]
    if marker is None:
        return ""
    status = "불완전한 구간 증빙" if marker["classification"] == "incomplete" else "관측 변경으로 재검토가 필요한 구간 증빙"
    return f'<p>{status} · {h(marker["record_id"])}</p>'


def _reconciliation_queue(items):
    if not items:
        return ""
    entries = []
    for item in items:
        marker = item["marker"]
        actions = (
            f'<a class="button secondary" href="/reconcile?{h(urlencode({"id": marker["record_id"]}))}">구간 검토</a>'
            if marker else "".join(
                f'<div><strong>{h(row["record_id"])}</strong><div class="actions">{_event_actions(row)}</div></div>'
                for row in item["events"]
                if row["verification_status"] == "pending" or row["interval_status"] == "awaiting_selected_interval"
            )
        )
        reasons = "".join(f'<p class="muted">{h(reason)}</p>' for reason in _review_blockers(item))
        entries.append(f'<article class="event"><strong>{h(" → ".join(item["interval"]))} (KST)</strong>'
                       f'{_review_marker(item)}{reasons}{actions}</article>')
    return (f'<section class="panel"><h2>확인이 필요한 구간</h2>'
            f'<div class="events">{"".join(entries)}</div></section>')


def _observations(interval, runs):
    if not runs:
        return '<p class="notice">현재 선택된 관측 구간을 확인할 수 없습니다.</p>'
    return f"""<dl><dt>현재 시작 관측 (KST)</dt><dd>{h(interval[0])} · 실행 {h(runs[0])}</dd>
<dt>현재 종료 관측 (KST)</dt><dd>{h(interval[1])} · 실행 {h(runs[1])}</dd></dl>"""


def reconciliation_page(item, revision, request_id, csrf):
    """Render current identities, affected evidence and the explicit whole-interval review."""
    marker, events = item["marker"], item["events"]
    blockers = _review_blockers(item)
    prior = marker.get("bound_runs")
    prior_runs = f' · 실행 {h(" → ".join(prior))}' if prior else ""
    previous = f'<p class="muted">등록된 구간 (KST) {h(" → ".join(item["previous"]))}{prior_runs}</p>'
    event_list = "".join(map(_event, events)) or '<p>등록된 외부 자금 거래가 없습니다.</p>'
    body = f"""<section class="panel">{_review_marker(item)}{previous}
{_observations(item["interval"], item["runs"])}</section>
<section class="panel"><h2>구간에 등록된 거래 {len(events)}건</h2>
<p class="muted">입금과 출금이 상쇄되어도 각 거래를 증빙과 대조하세요.
관측 사이 또는 시점 미확인 거래가 있으면 구간 수익률은 N/A입니다.</p>
<div class="events">{event_list}</div></section>"""
    if blockers:
        return body + ''.join(f'<p class="notice">{h(reason)}</p>' for reason in blockers)
    event_ids = json.dumps([row["record_id"] for row in events], ensure_ascii=False)
    opening, closing = item["runs"]
    assertion = ("현재 관측 구간의 전체 증빙을 대조했고 위 목록이 모든 외부 자금 거래를 포함함을 확인했습니다."
                 if events else "현재 관측 구간의 전체 증빙을 대조했고 외부 자금 거래가 0건임을 확인했습니다.")
    return body + f"""<form class="panel stack" method="post" action="/preview">
{hidden(action="reconcile", record_id=marker["record_id"], request_id=request_id, input_revision=revision,
         opening_run_id=opening, closing_run_id=closing, event_ids=event_ids, csrf=csrf)}
{_input("review_ref", "전체 대조 증빙 참조 ID")}
<p class="muted">영문자와 숫자, 점, 밑줄, 하이픈으로 작성한 내부 참조 ID를 사용하세요.</p>
{_input("correction_reason", "정정 사유", maxlength=1024)}
<label class="check"><input type="checkbox" name="reviewed" value="yes" required>{assertion}</label>
<div class="actions"><button>검토 화면으로</button><a href="/">취소</a></div></form>"""


def _event_fields(row, intervals):
    choices = {"": "시작·종료 관측 선택"}
    chosen = ""
    original = pair(row) if row else None
    for interval in reversed(intervals):
        start, end = interval["start"], interval["end"]
        key = f"{start}|{end}"
        opening, closing = interval["runs"]
        calendar = "" if interval["calendar_covered"] else " · 일정 확인 필요"
        choices[key] = f"{start} [{opening}] → {end} [{closing}]{calendar}"
        if original and tuple(value.isoformat() for value in original) == (start, end):
            chosen = key
    return f"""<div class="fields">
{_select("classification", "유형", CLASSIFICATIONS, row.get("classification", "deposit"))}
{_input("amount_krw", "부호를 포함한 금액 (원)", row.get("amount_krw", ""), maxlength=38)}
{_input("effective_at", "실제 유효 시각 (KST)", _kst(row.get("effective_at", "")), maxlength=64)}
{_select("verification_status", "거래 증빙 상태", VERIFICATION, row.get("verification_status", "pending"))}
</div><p class="muted">입금·국내→해외는 양수, 출금·해외→국내는 음수입니다.
시각은 2026-01-02T16:00:00 형식으로 입력하세요. 시각을 모르면 날짜만 입력할 수 있습니다.</p>
{_select("interval", "정확한 시작 관측 → 종료 관측 (KST)", choices, chosen)}
<div class="fields">{_select("timing", "구간 내 시점", TIMINGS, row.get("timing", "unknown"))}
{_select("boundary_order", "별도로 확인한 경계 순서", {"": "순서 미확인", **ORDERS}, "")}</div>
<p class="notice">시작 경계는 시작 평가 후, 종료 경계는 종료 평가 전에 흐름이 반영됐다는 증빙이 필요합니다.
시각이 같아도 순서를 확인할 수 없으면 미확인으로 기록하세요. 관측 사이 및 미확인 흐름은 정확한 구간 수익률을 계산할 수 없습니다.</p>
{_input("source", "증빙 출처 / 참조 ID", row.get("source", ""), maxlength=1024)}
<label>메모<textarea name="description" maxlength="1024" required>{h(row.get("description", ""))}</textarea></label>"""


def form_page(action, row, state, request_id, csrf):
    """Render an add, edit or delete form bound to the displayed evidence."""
    details = _event(row) if row and action == "delete" else ""
    fields = "" if action == "delete" else _event_fields(row, state["intervals"])
    record_id = hidden(record_id=row["record_id"]) if row else _input(
        "record_id", "거래 ID (같은 거래에는 같은 ID 사용)",
    )
    return f"""{details}<form class="panel stack" method="post" action="/preview">
{hidden(action=action, request_id=request_id, input_revision=state["input_revision"], csrf=csrf)}{record_id}
{fields}
{_input("correction_reason", "정정 사유 (검증된 과거 증빙 수정 시 필수)", required=False, maxlength=1024)}
<p class="muted">정정으로 증빙이 달라지면 해당 구간의 기존 거래 전체 확인이 무효화될 수 있습니다.</p>
<div class="actions"><button>검토 화면으로</button><a href="/">취소</a></div></form>"""


def _event_confirmation(change, plan):
    event = change.event or {}
    labels = {
        "classification": "유형", "amount_krw": "부호 포함 금액 (원)", "effective_at": "유효 시각 (KST)",
        "interval_start": "시작 관측 (KST)", "interval_end": "종료 관측 (KST)", "timing": "시점",
        "verification_status": "증빙 상태", "source": "증빙 출처", "description": "메모",
    }
    descriptions = {"classification": CLASSIFICATIONS, "timing": TIMINGS, "verification_status": VERIFICATION}
    if event:
        event = {**event, "effective_at": _kst(event["effective_at"])}
    rows = "".join(
        f"<dt>{label}</dt><dd>{h(descriptions.get(key, {}).get(event[key], event[key]))}</dd>"
        for key, label in labels.items() if key in event
    )
    affected = ", ".join(plan["affected_records"])
    runs = " → ".join(plan["selected_runs"] or [])
    status = INTERVAL_STATUS.get(plan["interval_status"].get(change.record_id), "")
    ordering = ORDERS.get(change.boundary_order, "미확인")
    return f"""<section class="panel"><dl>
<dt>작업 및 거래 ID</dt><dd>{h(ACTIONS[change.action])} · {h(change.record_id)}</dd>
{rows}<dt>경계 순서</dt><dd>{h(ordering)}</dd>
<dt>선택한 관측 실행</dt><dd>{h(runs or "—")} {h(status)}</dd>
<dt>정정 사유</dt><dd>{h(change.correction_reason or "—")}</dd>
<dt>영향 받는 기록</dt><dd>{h(affected)}</dd></dl></section>"""


def _reconciliation_confirmation(change, plan):
    ids = "".join(f"<li>{h(event_id)}</li>" for event_id in plan["reviewed_event_ids"])
    evidence = f"<ul>{ids}</ul>" if ids else "<p>외부 자금 거래 0건을 확인했습니다.</p>"
    return f"""<section class="panel">
{_observations(plan["reviewed_interval"], plan["selected_runs"])}
<dl><dt>구간 증빙 ID</dt><dd>{h(change.record_id)}</dd>
<dt>전체 대조 증빙 참조 ID</dt><dd>{h(change.review_ref)}</dd>
<dt>정정 사유</dt><dd>{h(change.correction_reason)}</dd></dl>
<h2>확인한 전체 거래 목록</h2>{evidence}</section>"""


def confirmation_page(change, plan, fields, signature, csrf):
    """Render the exact validated proposal and require an explicit POST confirmation."""
    if change.action == "reconcile":
        details = _reconciliation_confirmation(change, plan)
        approval = "위 관측과 전체 거래 목록, 증빙 참조 및 정정 사유를 확인하고 구간 증빙의 저장을 승인합니다."
    else:
        details = _event_confirmation(change, plan)
        approval = f"위 {ACTIONS[change.action]} 내용과 관련 과거 증빙의 정정을 확인하고 승인합니다."
    return f"""{details}<form class="panel stack" method="post" action="/apply">
{hidden(**fields, plan_id=plan["plan_id"], approval=signature, csrf=csrf)}
<label class="check"><input type="checkbox" name="confirmed" value="yes" required>{h(approval)}</label>
<div class="actions"><button>{h(ACTIONS[change.action])} 확정</button><a href="/">취소</a></div></form>"""
