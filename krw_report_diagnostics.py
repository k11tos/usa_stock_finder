"""Private operational notifications for the scheduled KRW report."""

import asyncio
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from config import EnvironmentConfig
from krw_report_runner import CURRENT, AVAILABLE_KRW_REPORT_STATES, ReportOutcome
from performance_report_runner import _env_bool
from telegram_utils import send_private_telegram_message
from tools.reviewed_csv import read_locked, replace_csv, writer_lock

logger = logging.getLogger(__name__)
STATE_PATH = Path("data/live/krw_report_diagnostics.json")
STATE_VERSION = 1
MAX_STATE_BYTES = 128 * 1024
SEND_TIMEOUT = 8
PUBLICATION_TARGETS = {"root", "latest", "history"}
PUBLICATION_ISSUES = {"publication_mismatch", "publication_failed"}
OPERATIONAL_ISSUES = PUBLICATION_ISSUES | {
    "snapshot_missing", "snapshot_stale", "collector_failed", "inputs_changed",
    "generation_failed", "benchmark_unavailable",
}
ACTIONS = {
    "flow_missing": ("외부 현금흐름 원장 또는 검토 범위 누락", "해당 구간의 원장 상태와 누락된 증빙을 확인하세요."),
    "flow_pending": ("외부 현금흐름 검토 미완료", "외부 입출금 관리에서 미완료 구간의 증빙을 검토하세요."),
    "flow_timing": ("장중 또는 시점 불명 현금흐름", "경계 평가와 흐름 시점을 대사하세요. 불명확하면 N/A를 유지하세요."),
    "calendar_gap": ("수집 일정 검토 범위 누락", "캘린더 CLI로 해당 KST 날짜의 검토된 일정을 확인하세요."),
    "calendar_conflict": ("수집 일정과 관측 충돌", "휴무 예외와 해당 KST 관측을 대사하세요."),
    "scheduled_observation_missing": ("예정된 관측 누락", "해당일 스케줄러와 수집 결과를 확인하세요."),
    "snapshot_missing": ("예상 스냅샷 없음", "해당일 수집 및 저장 완료 여부를 확인하세요."),
    "snapshot_rejected": ("스냅샷 검증 실패", "비공개 사본에서 스냅샷 스키마와 관측을 대사하세요."),
    "snapshot_ambiguous": ("스냅샷 시각 충돌", "동일 수집 시각의 관측을 비공개 사본에서 대사하세요."),
    "snapshot_stale": ("오래되었거나 실행 전 스냅샷", "실행 시각과 KST 수집 시각을 대사하세요."),
    "collector_failed": ("브로커 스냅샷 수집 실패", "수집 상태와 브로커 응답 여부, 저장소를 확인하세요."),
    "inputs_changed": ("보고서 생성 중 입력 변경", "입력 기록 작업이 끝난 뒤 동일 예상 관측으로 보고서만 재시도하세요."),
    "generation_failed": ("보고서 생성 실패", "보고서 로그와 Matplotlib 캐시 쓰기 권한을 확인하세요."),
    "publication_failed": ("보고서 게시 실패", "출력 마운트와 권한을 확인하고 보고서만 재시도하세요."),
    "publication_mismatch": ("게시된 보고서 식별 불일치", "루트와 latest의 보고서 ID를 대조하세요."),
    "twr_unavailable": ("포트폴리오 TWR 검증 불가", "보고서의 관측 수와 구간 검증 결과를 확인하세요."),
    "benchmark_unavailable": ("벤치마크 비교 N/A", "가격 및 환율 기준 관측 범위를 확인하세요."),
}
FRESHNESS_CODES = {
    "missing": "snapshot_missing",
    "rejected": "snapshot_rejected",
    "ambiguous": "snapshot_ambiguous",
    "stale": "snapshot_stale",
    "inputs_changed": "inputs_changed",
}


@dataclass(frozen=True)
class Episode:
    """A reason and, for evidence gaps, one contiguous span of KST intervals."""

    code: str
    start: str | None = None
    end: str | None = None
    count: int = 0
    delivery: str = "pending"
    targets: tuple[str, ...] = ()

    def overlaps(self, other):
        if self.code != other.code:
            return False
        if self.start is None or other.start is None:
            return self.start is other.start
        return self.start < other.end and other.start < self.end


def diagnostics_enabled() -> bool:
    """Opt in independently from the validated metrics notification."""
    return _env_bool("PERFORMANCE_REPORT_KRW_DIAGNOSTICS_ENABLED", False)


def _report_output():
    return Path(os.getenv("PERFORMANCE_REPORT_OUTPUT_DIR", "outputs/performance"))


def _publication_matches(result: ReportOutcome) -> bool:
    output = _report_output()
    try:
        with writer_lock(output / "scheduled-report", "Scheduled report", blocking=False):
            folders = {"root": output, "latest": output / "latest",
                       "history": output / "history" / result.identity["report_id"]}
            for target in result.publication_targets:
                with (folders[target] / "performance_summary.json").open(encoding="utf-8") as stream:
                    summary = json.load(stream)
                if (summary["scheduled_report"] != result.identity
                        or summary["returns_validated"] is not (result.validation == "validated")
                        or any(summary.get(key) != result.summary.get(key) for key in (
                            "returns_computable", "flow_policy", "computable_flow_ranges", "report_status",
                            "benchmark_status",
                        ))):
                    return False
    except BlockingIOError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return bool(result.publication_targets)


def _evidence_episodes(evidence):
    by_code = {}
    for code, start, end in evidence:
        if code == "snapshot_rejected":
            by_code[code] = [Episode(code)]
            continue
        episodes = by_code.setdefault(code, [])
        if episodes and episodes[-1].end == start:
            prior = episodes[-1]
            episodes[-1] = replace(prior, end=end, count=prior.count + 1)
        else:
            episodes.append(Episode(code, start, end, 1))
    return [episode for episodes in by_code.values() for episode in episodes]


def _report_observation(result, collection):
    issues = []
    freshness = result.identity["freshness"]
    published = result.publication == "published" and _publication_matches(result)
    if result.publication == "failed":
        issues.append(Episode("publication_failed", targets=result.publication_targets))
    elif result.publication == "published" and not published:
        issues.append(Episode("publication_mismatch", targets=result.publication_targets))
    if collection == "failed":
        issues.append(Episode("collector_failed"))
    if freshness in FRESHNESS_CODES:
        if freshness != "missing" or collection != "failed":
            issues.append(Episode(FRESHNESS_CODES[freshness]))
    if result.generation == "failed":
        issues.append(Episode("generation_failed"))
    checked = result.generation == "generated" and freshness in CURRENT
    if checked and result.validation == "diagnostic":
        issues.extend(_evidence_episodes(result.evidence_issues or []))
        if not result.evidence_issues:
            issues.append(Episode("twr_unavailable"))
    benchmark_status = result.summary.get("benchmark_status", {}) if checked else {}
    current_published = checked and published and collection != "failed"
    verified = current_published and result.validation == "validated"
    operational_ready = current_published and result.validation in AVAILABLE_KRW_REPORT_STATES
    benchmark_checked = bool(benchmark_status) and all(status == "available" for status in benchmark_status.values())
    if checked and result.validation in AVAILABLE_KRW_REPORT_STATES and "unavailable" in benchmark_status.values():
        issues.append(Episode("benchmark_unavailable"))
    return issues, published, verified, operational_ready, benchmark_checked


def _parse_date(value):
    return date.fromisoformat(value).isoformat() == value


def _parse_run(value):
    return datetime.strptime(value, "%Y%m%d_%H%M%S").strftime("%Y%m%d_%H%M%S") == value


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate diagnostic field")
    return fields


def _read_state(path):
    with read_locked(path, "KRW diagnostic state", optional=True, max_bytes=MAX_STATE_BYTES,
                     blocking=False) as (raw, info):
        if raw is None:
            return "", [], None
        if info.st_mode & 0o077:
            raise ValueError("invalid diagnostic state permissions")
        state = json.loads(raw, object_pairs_hook=_unique_fields)
    if (not isinstance(state, dict) or set(state) != {"version", "run", "episodes"}
            or not isinstance(state["version"], int) or isinstance(state["version"], bool)
            or state["version"] != STATE_VERSION
            or not _parse_run(state["run"]) or not isinstance(state["episodes"], list)):
        raise ValueError("invalid diagnostic state")
    episodes = []
    for entry in state["episodes"]:
        if not isinstance(entry, dict) or set(entry) != {"code", "start", "end", "count", "delivery", "targets"}:
            raise ValueError("invalid diagnostic episode")
        targets = entry["targets"]
        if (not isinstance(targets, list) or len(targets) != len(set(targets))
                or not PUBLICATION_TARGETS.issuperset(targets)
                or (targets and entry["code"] not in PUBLICATION_ISSUES)):
            raise ValueError("invalid diagnostic targets")
        episode = Episode(**{**entry, "targets": tuple(targets)})
        if (episode.code not in ACTIONS or episode.delivery not in {"pending", "sent", "recovery"}
                or not isinstance(episode.count, int) or isinstance(episode.count, bool)):
            raise ValueError("invalid diagnostic episode")
        if episode.start is None:
            if episode.end is not None or episode.count != 0:
                raise ValueError("invalid diagnostic span")
        elif not (_parse_date(episode.start) and _parse_date(episode.end)
                  and episode.start < episode.end and episode.count > 0):
            raise ValueError("invalid diagnostic span")
        if any(episode.overlaps(other) for other in episodes):
            raise ValueError("overlapping diagnostic episodes")
        episodes.append(episode)
    return state["run"], episodes, info


def _persist(path, previous, run, episodes):
    raw = json.dumps({"version": STATE_VERSION, "run": run, "episodes": [asdict(ep) for ep in episodes]})
    if len(raw) > MAX_STATE_BYTES:
        raise ValueError("diagnostic state exceeds limit")
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as staged:
        try:
            staged.write(raw)
            staged.flush()
            replace_csv(staged, path, previous, "KRW diagnostic state")
        finally:
            Path(staged.name).unlink(missing_ok=True)


def _retired_by_policy(episode, ranges):
    """A missing-flow episode is obsolete only with coverage and actual assumption use."""
    if episode.code != "flow_missing" or episode.start is None:
        return False
    cursor = episode.start
    assumed = False
    for evidence, start, end in ranges:
        if end <= cursor:
            continue
        if start > cursor:
            break
        assumed |= evidence == "assumed"
        cursor = end
        if cursor >= episode.end:
            return assumed
    return False


def _reconcile(previous, current, verified, benchmark_checked, targets, *, operational_ready=False, flow_ranges=()):
    active = []
    for observed in current:
        overlaps = [ep for ep in previous if ep.overlaps(observed)]
        already_sent = any(ep.delivery == "sent" and set(observed.targets).issubset(ep.targets) for ep in overlaps)
        all_targets = tuple(sorted(set(observed.targets).union(*(ep.targets for ep in overlaps))))
        active.append(replace(observed, targets=all_targets, delivery="sent" if already_sent else "pending"))
    notices = [ep for ep in active if ep.delivery == "pending"]
    for old in previous:
        if any(old.overlaps(ep) for ep in current) or _retired_by_policy(old, flow_ranges):
            continue
        recovered = verified or (operational_ready and old.code in OPERATIONAL_ISSUES)
        if (not recovered or not set(old.targets).issubset(targets)
                or (old.code == "benchmark_unavailable" and not benchmark_checked)):
            active.append(old)
        elif old.delivery != "pending":
            recovery = replace(old, delivery="recovery")
            active.append(recovery)
            notices.append(recovery)
    return active, notices


def _safe_report_url():
    value = os.getenv("PERFORMANCE_REPORT_URL", "").strip()
    if not re.fullmatch(r"https?://[A-Za-z0-9.:-]+(?:/[A-Za-z0-9._~/-]*)?", value) or len(value) > 256:
        return ""
    try:
        parsed = urlsplit(value)
        return value if parsed.hostname and (parsed.port is None or 0 < parsed.port < 65536) else ""
    except ValueError:
        return ""


def _message(result, notices, published):
    report_day = result.identity["observation_date"]
    if not published:
        status = "현재 게시 미확인 (이전 latest가 남아 있을 수 있음)"
    else:
        status = {
            "validated": "포트폴리오 TWR 검증 완료",
            "computed_under_assumptions": "포트폴리오 TWR 계산 완료 (운영자 입출금 가정 적용)",
        }.get(result.validation, "진단 보고서 (TWR N/A)")
        if not result.latest_published:
            status += " (루트 게시 확인)"
    lines = [f"KRW 성과 보고 운영 진단 | {report_day} KST", f"보고 상태: {status}"]
    groups = {}
    for episode in notices:
        groups.setdefault((episode.code, episode.delivery), []).append(episode)
    for (code, delivery), episodes in groups.items():
        reason, action = ACTIONS[code]
        dates = [ep for ep in episodes if ep.count]
        span = ""
        if dates:
            start = min(ep.start for ep in dates)
            end = max(ep.end for ep in dates)
            count = sum(ep.count for ep in dates)
            span = f" | {start} ~ {end} KST, {count}구간"
        if delivery == "recovery":
            lines.append(f"복구 확인 [{code}] {reason}{span}")
        else:
            lines.append(f"[{code}] {reason}{span}\n조치: {action}")
    if published and result.latest_published and (url := _safe_report_url()):
        lines.append(f"보고서: {url}")
    return "\n".join(lines)


async def _deliver(message, token, chat_id):
    await asyncio.wait_for(send_private_telegram_message(token, chat_id, message), timeout=SEND_TIMEOUT)


def _send(message):
    token = EnvironmentConfig.get("TELEGRAM_BOT_TOKEN")
    chat_id = EnvironmentConfig.get("TELEGRAM_CHAT_ID")
    if not token or not token.strip() or not chat_id or not chat_id.strip():
        logger.warning("KRW diagnostic delivery pending: configure Telegram credentials.")
        return False
    try:
        asyncio.run(_deliver(message, token, chat_id))
    except Exception:  # Transport errors can include tokens, destination IDs, and response text.
        logger.warning("KRW diagnostic delivery failed; pending transitions remain retryable.")
        return False
    return True


def notify_krw_report(result: ReportOutcome, collection: str, *, path: Path = STATE_PATH):
    """Observe the report and process pending notifications under one private lock."""
    run = result.identity["run_id"]
    if (not run or result.error in {"report_disabled", "invalid_expected_run"} or collection == "disabled"
            or result.identity["freshness"] in {"collector_disabled", "superseded"}
            or result.publication == "superseded"):
        return
    try:
        with writer_lock(path, "KRW diagnostic state", blocking=False, private=True):
            last_run, previous, info = _read_state(path)
            if run < last_run:
                return
            issues, published, verified, operational_ready, benchmark_checked = _report_observation(result, collection)
            flow_ranges = ()
            if (published and result.generation == "generated" and result.identity["freshness"] in CURRENT
                    and collection != "failed"):
                flow_ranges = result.summary.get("computable_flow_ranges", ())
            active, notices = _reconcile(previous, issues, verified, benchmark_checked, result.publication_targets,
                                         operational_ready=operational_ready, flow_ranges=flow_ranges)
            if run != last_run or active != previous:
                _persist(path, info, run, active)
            if notices and _send(_message(result, notices, published)):
                delivered = [replace(ep, delivery="sent") if ep in notices else ep for ep in active
                             if ep.delivery != "recovery" or ep not in notices]
                _persist(path, info, run, delivered)
    except BlockingIOError:
        logger.warning("KRW diagnostic state or report publication busy; retry on the next eligible scheduled report.")
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        logger.warning("KRW diagnostic state unavailable; inspect its permissions and restore a verified backup "
                       "per the KRW reporting runbook. Pending delivery may need retry.")
