"""Render the private broker KRW report and its unavailable states."""

import os
from decimal import Decimal
from html import escape
from urllib.parse import urlsplit

if __package__:
    from .krw_periods import PERIODS
else:
    from krw_periods import PERIODS

CSS = """
* { box-sizing: border-box; }
:root { color: #152b27; background: #edf3f0; font: 16px/1.55 system-ui, sans-serif; }
body { margin: 0; }
main { max-width: 69rem; margin: auto; padding: clamp(.85rem, 3vw, 2rem); overflow-wrap: anywhere; }
h1, h2, p, dl { margin: 0; }
h1 { font-size: clamp(1.45rem, 3vw, 2rem); }
h2 { font-size: 1.15rem; margin-bottom: .75rem; }
a { color: #075a4b; text-underline-offset: .2em; }
header { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .45rem 1rem; }
section, details { margin-top: .85rem; padding: clamp(.85rem, 2.5vw, 1.35rem); background: #fff; border-radius: .7rem;
                   border: 1px solid #ceddd7; }
.hero { color: #f4fbf7; background: #123e35; border-color: #123e35; }
.hero h2 { color: #d1e8dc; margin: 0; }
.balance { display: block; font-size: clamp(1.75rem, 6vw, 3rem); line-height: 1.2; margin: .3rem 0; }
.number { font-variant-numeric: tabular-nums; }
.muted { color: #436058; font-size: .9rem; }
.hero .muted { color: #d1e8dc; }
.delta { margin-top: .65rem; }
.state, .metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .6rem; }
dt { color: #436058; font-size: .85rem; }
dd { margin: 0; font-weight: 650; }
.metrics > div { display: flex; flex-direction: column; }
.metrics dd { margin-top: auto; font-size: clamp(1.05rem, 3vw, 1.55rem); }
.notice { padding: .65rem .75rem; background: #fff3da; color: #673b04; border-left: 3px solid #9b5912;
          margin-top: .8rem; font-size: .9rem; }
.scope { margin-top: .6rem; }
.scope-times { display: flex; flex-wrap: wrap; column-gap: .75rem; }
.prefix { border-top: 1px solid #ceddd7; margin-top: .9rem; padding-top: .7rem; }
.prefix h3 { font-size: 1rem; margin: 0; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; font-variant-numeric: tabular-nums; }
th { font-weight: 650; }
th, td { border-bottom: 1px solid #dfe8e4; padding: .45rem .25rem; text-align: right; }
th:first-child { text-align: left; }
.charts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .75rem; margin-top: .8rem; }
figure { margin: 0; min-width: 0; }
img { display: block; width: 100%; max-width: 100%; height: auto; }
figcaption { font-size: .9rem; font-weight: 650; }
summary { cursor: pointer; font-weight: 650; }
details p, details ul { margin: .5rem 0; }
ul { padding-left: 1.25rem; }
.periods { margin: .85rem 0 0; padding: 0; border: 0; min-width: 0; }
.periods legend { font-size: .9rem; font-weight: 650; padding: 0; }
.period-choice { position: absolute; width: 1px; height: 1px; clip-path: inset(50%); }
.period-label { display: inline-flex; justify-content: center; align-items: center; min-height: 44px;
                min-width: 44px; padding: 0 .65rem; margin: .25rem .25rem 0 0; cursor: pointer;
                color: #075a4b; background: #fff; border: 1px solid #9fbcb1; border-radius: .45rem; }
.period-choice:checked + .period-label { background: #123e35; color: #fff; border-color: #123e35; font-weight: 700; }
.period-choice:focus-visible + .period-label { outline: 3px solid #13765f; outline-offset: 2px; }
.period-panel { display: none; }
@media (max-width: 600px) {
  .state, .charts { grid-template-columns: 1fr; }
  .state > div { display: grid; grid-template-columns: 6rem minmax(0, 1fr); gap: .35rem; }
}
@page { size: A4; margin: 12mm; }
@media print {
  :root { color: #151f1d; background: #fff; font-size: 10pt; }
  main { padding: 0; max-width: none; }
  h1 { font-size: 17pt; }
  h2 { font-size: 12pt; margin-bottom: .35rem; }
  h2, h3, figcaption { break-after: avoid; }
  header a, .period-choice, .period-label { display: none; }
  .period-choice:checked + .period-label { display: inline; color: inherit; padding: 0; border: 0; }
  section, details { margin-top: .45rem; padding: .55rem .7rem; border-radius: 0; }
  section:not(.chart-section), figure, tr, .prefix { break-inside: avoid; }
  .hero, .hero h2, .hero .muted { background: #fff; color: #152b27; border-color: #ceddd7; }
  .balance { font-size: 21pt; }
  .state, .metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .state > div { display: block; }
  .metrics dd { font-size: 12pt; }
  .charts { display: block; columns: 2; column-gap: 1rem; }
  figure { margin-bottom: .5rem; }
  details:not([open]) { display: none; }
}
"""

PERIOD_CSS = "\n".join(f"#period-{name.lower()}:checked ~ .period-panel.for-{name.lower()} {{ display: block; }}"
                       for name in PERIODS)

FRESHNESS_LABELS = {
    "current_new": "최신 관측 수집 완료",
    "current_persisted": "저장된 최신 관측 확인",
    "within_age_window": "최근 저장 관측",
    "stale": "오래된 관측",
    "missing": "예정된 관측 없음",
    "rejected": "관측 검증 실패",
    "ambiguous": "관측 시각 충돌",
    "superseded": "다른 관측이 선택됨",
    "collector_disabled": "예약 수집 꺼짐",
    "inputs_changed": "생성 중 입력 변경",
    "unchecked": "관측 확인 실패",
}
FRESHNESS_ACTIONS = {
    "current_new": "보고서 생성 로그를 확인한 뒤 보고서만 재시도하세요.",
    "current_persisted": "보고서 생성 로그를 확인한 뒤 보고서만 재시도하세요.",
    "stale": "예정된 수집이 완료되었는지 확인하세요.",
    "missing": "해당 날짜의 수집 및 저장 상태를 확인하세요.",
    "rejected": "비공개 원본에서 관측 형식과 금액을 확인하세요.",
    "ambiguous": "비공개 원본에서 수집 시각이 같은 관측을 확인하세요.",
    "superseded": "선택된 관측의 실행 ID와 수집 시각을 확인하세요.",
    "collector_disabled": "예약 수집 설정을 확인하세요.",
    "inputs_changed": "입력 저장이 끝나면 같은 관측으로 보고서만 재시도하세요.",
    "unchecked": "보고서 생성 로그와 입력 파일을 확인하세요.",
}
EVIDENCE_ACTIONS = {
    "flow_missing": "외부 입출금 기록과 구간 검토 범위를 확인하세요.",
    "flow_pending": "해당 구간의 미완료 또는 충돌 기록을 확인하세요.",
    "flow_timing": "외부 입출금과 관측의 선후 관계를 확인하세요.",
    "calendar_gap": "해당 KST 날짜의 수집 일정 검토 범위를 확인하세요.",
    "calendar_conflict": "실제 수집일과 검토된 휴무일을 대조하세요.",
    "scheduled_observation_missing": "예정된 날짜의 수집 결과를 확인하세요.",
    "snapshot_rejected": "비공개 원본에서 제외된 관측을 확인하세요.",
}
CHART_LABELS = {
    "raw_equity_krw.png": "관측별 총자산 (만원)",
    "cumulative_return.png": "원화 성과 지수 (시작값 100)",
    "drawdown.png": "고점 대비 낙폭 (%)",
    "excess_return.png": "벤치마크 대비 누적 초과수익 (%p)",
    "twr_volatility.png": "연환산 변동성 (%)",
}


def _text(value):
    return escape(str(value)) if value is not None else "N/A"


def _management_link():
    origin = os.getenv("KRW_FLOW_ORIGIN", "").strip()
    try:
        parsed = urlsplit(origin)
        if (origin == f"https://{parsed.netloc}" and parsed.hostname
                and parsed.username is None and parsed.password is None
                and parsed.netloc.isascii() and not any(char.isspace() or char == "\\" for char in origin)
                and (parsed.port is None or 0 < parsed.port <= 65535)):
            return f'<a href="{escape(origin)}/" rel="noreferrer">외부 입출금 관리</a>'
    except ValueError:
        pass
    return ""


def _page(body):
    return f'''<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer"><title>원화 포트폴리오 성과</title>
<style>{CSS}{PERIOD_CSS}</style></head>
<body><main><header><h1>원화 포트폴리오 성과</h1>{_management_link()}</header>{body}</main></body></html>'''


def _details(summary, content=""):
    identity = summary.get("scheduled_report") or summary.get("operator_report") or {}
    identifiers = "".join(
        f"<p>{label} <code>{_text(identity[key])}</code></p>"
        for key, label in (("report_id", "보고서 ID"), ("run_id", "관측 실행 ID"), ("ledger_revision", "입출금 원장 버전"))
        if identity.get(key) is not None
    )
    return ("<details><summary>보고서 세부 정보</summary>"
            f'{identifiers}{content}<p><a href="performance_summary.json">요약 JSON</a></p></details>')


def write_unavailable_dashboard(output, summary):
    """Render an unavailable bundle without exposing metrics from a previous report."""
    identity = summary.get("scheduled_report") or summary.get("operator_report") or {}
    status = summary["report_status"]
    freshness = identity.get("freshness", "unchecked")
    label, action = {
        "pending": ("재생성 대기", "입출금 변경을 반영하고 있습니다. 잠시 후 새로고침하세요."),
        "failed": ("오류 · 재생성 실패", "외부 입출금 관리에서 보고서 재생성을 다시 실행하세요."),
    }.get(status, (FRESHNESS_LABELS[freshness], FRESHNESS_ACTIONS[freshness]))
    if summary.get("generation_status") == "failed" and status != "failed":
        label = "오류 · 보고서 생성 실패"
    body = f'''<section><h2>{label}</h2>
<p>예정 관측일 (KST) {_text(identity.get("observation_date"))}</p>
<p>기간 수익률 (TWR) <strong>N/A</strong></p><p class="notice">{action}</p></section>
{_details(summary)}'''
    (output / "index.html").write_text(_page(body), encoding="utf-8")


def publication_pending(identity):
    """Render the compatibility root while the publisher replaces its individual files."""
    return _page(f'''<section><h2>게시 중</h2><p>기준 관측일 (KST) {_text(identity.get("observation_date"))}</p>
<p>기간 수익률 (TWR) <strong>N/A</strong></p><p class="notice">게시가 끝나면 새로고침하세요.</p></section>''')


def _percent(value, unit="%"):
    if value is None:
        return "N/A"
    return f"{value:+.2f}{unit}" if round(value, 2) else f"0.00{unit}"


def _won(value, signed=False):
    if value is None:
        return "N/A"
    decimal = Decimal(str(value))
    amount = f"{decimal:+,f}" if signed and decimal else f"{decimal:,f}"
    if "." in amount:
        amount = amount.rstrip("0").rstrip(".")
    return f"{amount} 원"


def _metrics(metrics):
    return '<dl class="metrics number">' + "".join(
        f"<div><dt>{label}</dt><dd>{_percent(metrics.get(key))}</dd></div>"
        for label, key in (("기간 수익률 (TWR)", "cumulative_return_pct"), ("최대 낙폭 (MDD)", "max_drawdown_pct"),
                           ("종료 시점 낙폭", "current_drawdown_pct"))
    ) + "</dl>"


def _performance(summary):
    period = "선택 기간에 유효 관측 없음"
    if summary["start_date"]:
        period = f'{_text(summary["start_date"])} ~ {_text(summary["end_date"])} KST · 실제 관측일 기준'
    requested = ""
    if summary.get("requested_start_date") or summary.get("requested_end_date"):
        start = summary.get("requested_start_date") or summary["start_date"]
        end = summary.get("requested_end_date") or summary["end_date"]
        if (start, end) == (summary["start_date"], summary["end_date"]):
            period = f'요청·실제 기간 {_text(start)} ~ {_text(end)} KST'
        else:
            requested = f'<p class="muted">요청 기간 {_text(start)} ~ {_text(end)} KST</p>'
    coverage = {"closed_start": "요청 시작일 이후 첫 수집일을 시작점으로 사용합니다.",
                "short_history": "요청 시작일부터 관측이 충분하지 않아 표시된 실제 구간만 계산합니다."}.get(
                    summary.get("period_coverage"), "")
    if summary["valid_snapshot_count"] == 1:
        coverage += " 수익률 계산에는 실제 관측이 최소 두 건 필요합니다."
    if coverage:
        requested += f'<p class="muted">{coverage.strip()}</p>'
    if summary.get("opening_observation_kst"):
        requested += (f'<p class="muted scope-times"><span>시작 {_text(summary["opening_observation_kst"])}</span>'
                      f'<span>종료 {_text(summary["latest_observation_kst"])}</span></p>')
    prefix = summary["continuous_prefix"]
    partial = ""
    if not summary["report_returns_available"] and prefix:
        basis = "운영자 가정 포함" if prefix["assumed_interval_count"] else "검증 완료"
        partial = f'''<div class="prefix"><h3>처음부터 계산 가능한 연속 구간</h3>
<p class="muted scope">{_text(prefix["start_date"])} ~ {_text(prefix["end_date"])} KST · {basis}</p>
{_metrics(prefix)}</div>'''
    return f'''<section><h2>선택 기간 성과</h2><p class="muted">{period}</p>{requested}
{_metrics(summary)}{partial}</section>'''


def _evidence_label(summary):
    counts = summary.get("interval_return_counts", {})
    if summary["returns_validated"]:
        return "검증 완료"
    if summary["report_returns_available"]:
        if counts.get("registered_assumed_complete"):
            return "정상 (등록된 입출금 기준 · 완전성 가정)"
        return "정상(입출금 미등록 0원 가정)"
    return "확인 필요"


def _state(summary, issue_codes):
    policy = summary.get("flow_policy")
    note = ""
    if policy:
        counts = summary["interval_return_counts"]
        if not policy["effective_observation_selected"]:
            note = "<p class=\"notice\">설정한 기준 관측을 찾을 수 없습니다. 기준 실행 ID와 수집 시각을 확인하세요.</p>"
        note += f'''<p class="scope muted">정책 기준 관측 {_text(policy["effective_from_kst"])} (KST)
· 적용 {policy["covered_interval_count"]}구간 · 미등록 0원 가정 {counts["assumed_zero"]}구간
· 등록 기록의 완전성 가정 {counts["registered_assumed_complete"]}구간</p>
<p class="muted">미등록 입출금이 있으면 수익률이 달라질 수 있습니다. 누락된 기록을 등록한 뒤 보고서를 재생성하세요.</p>'''
    freshness = summary["observation_freshness"]
    guidance = []
    if freshness == "stale":
        guidance.append("선택 기간의 마지막 관측이 오래되었습니다. 최근 수집 결과를 확인하세요.")
    if not summary["report_returns_available"]:
        guidance.extend(message for code, message in EVIDENCE_ACTIONS.items() if code in issue_codes)
        if not issue_codes:
            guidance.append("선택 기간의 시작·종료 관측과 상세 자료의 계산 제외 사유를 확인하세요.")
    notice = f'<p class="notice">{" ".join(guidance)}</p>' if guidance else ""
    availability = "선택 구간 계산 가능" if summary["report_returns_available"] else "선택 구간 N/A"
    return f'''<section aria-label="보고서 상태"><dl class="state">
<div><dt>관측 상태</dt><dd>{FRESHNESS_LABELS[freshness]}</dd></div>
<div><dt>계산 상태</dt><dd>{availability}</dd></div>
<div><dt>검증 상태</dt><dd>{_evidence_label(summary)}</dd></div>
</dl>{notice}{note}</section>'''


def _benchmarks(summary):
    symbols = sorted(summary["benchmarks"], key=lambda symbol: ({"IWM": 0, "SPY": 1}.get(symbol, 2), symbol))
    if not symbols:
        return ""
    rows = "".join(
        f'<tr><th scope="row">{_text(symbol)}</th><td>{_percent(summary.get(f"cumulative_return_{symbol}_pct"))}</td>'
        f'<td>{_percent(summary.get(f"excess_return_vs_{symbol}"), "%p")}</td></tr>'
        for symbol in symbols
    )
    notes = []
    if summary.get("benchmark_excess_evidence") == "operator_assumed":
        notes.append("초과수익에는 포트폴리오 입출금 가정이 적용됩니다.")
    if "unavailable" in summary["benchmark_status"].values():
        if summary.get("benchmark_data_source") == "unavailable":
            notes.append("오프라인 재생성에는 비교용 가격과 환율이 포함되지 않습니다.")
        elif summary["report_returns_available"]:
            notes.append("선택 구간에 필요한 종가·환율 또는 포트폴리오 검증 조건을 충족하지 못했습니다.")
        else:
            notes.append("선택 기간 전체의 포트폴리오 수익률을 계산할 수 있어야 비교합니다.")
    note = f'<p class="muted scope">{" ".join(notes)}</p>' if notes else ""
    return f'''<section><h2>벤치마크 비교</h2><p class="muted">
각 관측 시각 이전에 완료된 배당 조정 종가와 당시 환율로 환산한 원화 참고 평가입니다.</p>
<table><thead><tr><th scope="col">종목</th><th scope="col">원화 수익률</th>
<th scope="col">초과수익 (%p)</th></tr></thead><tbody>{rows}</tbody></table>{note}</section>'''


def _report_details(summary, has_original):
    resources = {
        "equity_curve.csv": "선택된 자산 관측 CSV",
        "twr_curve.csv": "구간 검증 및 수익률 CSV",
        "benchmark_curve.csv": "벤치마크·환율 기준일 CSV",
        "benchmark_comparison.csv": "벤치마크 비교 CSV",
        "performance_report.md": "상세 보고서",
    }
    if has_original:
        resources["broker_equity_observations.csv"] = "원본 관측 CSV (제외된 관측 포함)"
    links = "".join(f'<li><a href="{path}">{label}</a></li>' for path, label in resources.items())
    reasons = "".join(f"<li>{escape(reason)}</li>" for reason in summary["data_quality_warnings"])
    warnings = f"<ul>{reasons}</ul>" if reasons else ""
    detail = f'''<p>전체 보고서 (ALL) · 유효 관측 {summary["valid_snapshot_count"]}건 · 검증된 수익률
{summary["valid_interval_return_count"]} / {summary["expected_interval_return_count"]}구간</p>
<p>시간가중 수익률은 실제 관측 사이의 경계 입출금을 조정해 연결합니다.
최대 낙폭과 종료 시점 낙폭은 시간가중 수익률 지수를 기준으로 계산합니다.</p>
<p>벤치마크의 종가와 환율 일봉은 기준일 다음 날 00:00 UTC부터 사용합니다.
각 관측에는 그 시점까지 완료된 4일 이내 일봉을 적용합니다.</p>
<p>연환산 변동성 {_percent(summary["annualized_volatility_pct"])} · 연복리 수익률 N/A</p>
{warnings}<ul>{links}</ul>'''
    return _details(summary, detail)


def _chart_section(summary, charts):
    if not charts:
        return ""
    charts_html = "".join(
        f'<figure><figcaption>{CHART_LABELS[name]}</figcaption><img src="{source}"'
        f' alt="{CHART_LABELS[name]} 그래프"></figure>' for name, source in charts.items()
    )
    charts_note = ""
    if "cumulative_return.png" in charts and not summary["report_returns_available"]:
        prefix = summary["continuous_prefix"]
        charts_note = (f'<p class="muted">수익률과 낙폭 그래프는 연속 계산 구간 '
                       f'{_text(prefix["start_date"])} ~ {_text(prefix["end_date"])} KST를 표시합니다.</p>')
    return (f'<section class="chart-section"><h2>성과 추이</h2>{charts_note}'
            f'<div class="charts">{charts_html}</div></section>')


def _period_selector(periods):
    choices = []
    panels = []
    shared_charts = {}
    for name in PERIODS:
        key = name.lower()
        checked = ' checked' if name == 'ALL' else ''
        choices.append(f'<input class="period-choice" type="radio" name="period" id="period-{key}"{checked}>'
                       f'<label class="period-label" for="period-{key}">{name}</label>')
    for name, (summary, charts, issue_codes) in periods.items():
        key = f'for-{name.lower()}'
        panels.append(f'<div class="period-panel {key}">{_state(summary, issue_codes)}'
                      f'{_performance(summary)}{_benchmarks(summary)}</div>')
        if id(charts) not in shared_charts:
            shared_charts[id(charts)] = ([], _chart_section(summary, charts))
        keys, section = shared_charts[id(charts)]
        if section:
            keys.append(key)
    panels.extend(f'<div class="period-panel {" ".join(keys)}">{section}</div>'
                  for keys, section in shared_charts.values() if section)
    return f'<fieldset class="periods"><legend>성과 기간</legend>{"".join(choices + panels)}</fieldset>'


def write_dashboard(output, summary, periods, has_original):
    """Write the ALL view and explicitly selected windows from the same report inputs."""
    equity = _won(summary.get("latest_equity_krw"))
    change = _won(summary.get("equity_change_krw"), signed=True)
    observed = summary["latest_observation_kst"]
    timestamp = f'<time datetime="{_text(observed)}">{_text(observed)}</time>' if observed else "N/A"
    body = f'''<section class="hero"><h2>최근 총자산</h2><strong class="balance number">{equity}</strong>
<p class="muted">관측 시각 (KST) {timestamp}</p>
<p class="delta">직전 실제 관측 대비 자산 증감 <strong class="number">{change}</strong></p>
<p class="muted">직전 관측 (KST) {_text(summary["previous_observation_kst"])}</p>
<p class="muted">총자산과 증감은 표시된 관측 시각 기준입니다. 자산 증감에는 입출금도 반영될 수 있습니다.</p></section>
{_period_selector(periods)}
{_report_details(summary, has_original)}'''
    (output / "index.html").write_text(_page(body), encoding="utf-8")
