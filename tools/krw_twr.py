"""Explicit external-flow verification and boundary-valued KRW TWR.

See docs/krw_time_weighted_return.md for the accounting and timing contracts.
This module never imports, writes or reinterprets the legacy cash-flow ledger.
"""

from __future__ import annotations

import csv
import fcntl
import math
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import pandas as pd

if __package__:
    from .krw_evidence_paths import LEGACY, evidence_path
else:
    from krw_evidence_paths import LEGACY, evidence_path

DEFAULT_OBSERVATION_CALENDAR = str(LEGACY["calendar"])
CALENDAR_HEADERS = ["date", "collection", "verification_status", "source", "description"]

DEFAULT_KRW_FLOWS = str(LEGACY["ledger"])
FLOW_HEADERS = [
    "record_id", "interval_start", "interval_end", "effective_at", "amount_krw",
    "currency", "classification", "timing", "source", "description", "verification_status",
]
INBOUND = {"deposit", "domestic_to_overseas"}
OUTBOUND = {"withdrawal", "overseas_to_domestic"}
ATTESTATIONS = {"complete", "incomplete"}
CURVE_COLUMNS = [
    "run_date", "interval_start", "interval_end", "flow_status", "start_flow_krw",
    "end_flow_krw", "daily_return", "return_valid", "reason", "twr_index", "drawdown_pct",
    "interval_return", "interval_days", "calendar_days", "gap_warning",
]
OPERATOR_FLOW_POLICY = "operator_managed_v1"
OPERATOR_CURVE_COLUMNS = ["flow_policy_covered", "return_computable", "return_provenance"]
VERIFIED_FLOW_STATUSES = {"verified_zero", "verified_nonzero"}
ASSUMED_FLOW_STATUSES = {"assumed_zero", "registered_assumed_complete"}
TIMING_CONVENTION = "Verified start-after-opening / end-before-closing flows; intraday or unknown timing is N/A."
VOLATILITY_CONVENTION = (
    "Sample standard deviation of verified interval returns × sqrt(365.25 / elapsed interval days). "
    "Requires at least two valid returns and identical positive elapsed durations for all observed intervals; "
    "mixed or unknown durations are N/A. No daily interpolation or partial-duration filtering."
)
LONG_GAP_DAYS = 4


@dataclass
class ExternalFlowLedger:
    """Intervals contain explicit events and a separate completeness attestation."""

    intervals: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    initialized: bool = False


def _timestamp(value: str) -> pd.Timestamp:
    stamp = pd.to_datetime(value, format="ISO8601")
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("timezone-aware timestamp required")
    return stamp.tz_convert("Asia/Seoul")


@dataclass(frozen=True)
class OperatorFlowPolicy:
    """Opt in at a specific selected observation, including its run identity."""

    effective_from_run_id: str
    effective_from_kst: str

    def __post_init__(self):
        if not isinstance(self.effective_from_run_id, str) or not self.effective_from_run_id.strip():
            raise ValueError("The effective observation requires a run ID.")
        object.__setattr__(self, "effective_from_kst", _timestamp(self.effective_from_kst).isoformat())

    def matches(self, observation: dict) -> bool:
        """Compare the selected identity using the exact fetch instant."""
        if observation.get("run_id") != self.effective_from_run_id:
            return False
        try:
            return _timestamp(observation["fetched_at_kst"]).isoformat() == self.effective_from_kst
        except (ValueError, TypeError, OverflowError):
            return False


@dataclass
class ObservationCalendar:
    """Reviewed KST collection dates, independent of exchange trading sessions."""

    days: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def interval_reason(self, start: pd.Timestamp, end: pd.Timestamp) -> str:
        """Require complete date coverage and no skipped scheduled observation."""
        return next((reason for _, reason in self.interval_issues(start, end)), "")

    def interval_issues(self, start: pd.Timestamp, end: pd.Timestamp):
        """Yield stable evidence codes alongside the existing report wording."""
        if self.warnings:
            yield "calendar_gap", self.warnings[0]
            return
        for day in pd.date_range(start.date(), end.date()):
            key = day.strftime("%Y-%m-%d")
            state = self.days.get(key)
            if state is None:
                yield "calendar_gap", f"Observation calendar coverage unknown on {key}; interval TWR is N/A."
            elif day.date() in {start.date(), end.date()}:
                if state != "scheduled":
                    yield (
                        "calendar_conflict",
                        f"Unexpected observation on closed collection date {key}; reconcile calendar.",
                    )
            elif state == "scheduled":
                yield "scheduled_observation_missing", f"Missing scheduled observation on {key}; interval TWR is N/A."


def load_observation_calendar(path: str | Path | None = None) -> ObservationCalendar:
    """No inferred weekends or holidays: every selected KST date needs reviewed evidence."""
    result = ObservationCalendar()
    try:
        with evidence_path("calendar", path).open(encoding="utf-8", newline="") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            reader = csv.DictReader(handle, strict=True)
            if reader.fieldnames != CALENDAR_HEADERS:
                raise ValueError("invalid calendar header")
            for row in reader:
                if None in row or any(not isinstance(row.get(key), str) or not row[key].strip()
                                      for key in CALENDAR_HEADERS):
                    raise ValueError("incomplete calendar row")
                day = pd.Timestamp(row["date"])
                if day.strftime("%Y-%m-%d") != row["date"] or row["date"] in result.days:
                    raise ValueError("invalid or duplicate date")
                if row["collection"] not in {"scheduled", "closed"} or row["verification_status"] != "verified":
                    raise ValueError("unknown collection schedule")
                result.days[row["date"]] = row["collection"]
        if not result.days:
            raise ValueError("empty calendar")
    except (OSError, UnicodeError, csv.Error, ValueError, TypeError, OverflowError):
        return ObservationCalendar(warnings=[
            "Observation calendar missing, unreadable or unverified; collection schedule/holiday coverage is unknown."
        ])
    return result


def _parse_row(raw: dict) -> dict:
    if None in raw or any(raw.get(key) is None for key in FLOW_HEADERS):
        raise ValueError("incomplete row")
    row = dict(raw)
    for key in ("record_id", "source", "description"):
        if not row[key].strip():
            raise ValueError("missing identity or evidence")
    if row["currency"] != "KRW" or row["verification_status"] not in {"verified", "pending"}:
        raise ValueError("invalid currency or verification")
    start, end = _timestamp(row["interval_start"]), _timestamp(row["interval_end"])
    if start >= end:
        raise ValueError("invalid interval")
    row["interval_start"], row["interval_end"] = start, end
    if not math.isfinite(float(row["amount_krw"])):
        raise ValueError("non-finite amount")
    amount = Fraction(row["amount_krw"])
    row["amount_krw"] = amount
    kind, timing = row["classification"], row["timing"]
    if kind in ATTESTATIONS:
        if amount != 0 or row["effective_at"] or timing != "none":
            raise ValueError("invalid completeness attestation")
        return row
    if kind not in INBOUND | OUTBOUND or (kind in INBOUND and amount <= 0) or (kind in OUTBOUND and amount >= 0):
        raise ValueError("invalid external classification or sign")
    if timing not in {"start", "end", "intraday", "unknown"}:
        raise ValueError("invalid timing")
    effective = row["effective_at"]
    if timing in {"start", "end", "intraday"}:
        effective = _timestamp(effective)
        if not start <= effective <= end:
            raise ValueError("effective time outside interval")
        if timing == "start" and effective != start or timing == "end" and effective != end:
            raise ValueError("flow does not match valuation boundary")
        if timing == "intraday" and not start < effective < end:
            raise ValueError("intraday flow must be inside interval")
    elif effective:
        if len(effective) == 10:
            effective_date = pd.Timestamp(effective)
            if (effective_date.strftime("%Y-%m-%d") != effective
                    or not start.date() <= effective_date.date() <= end.date()):
                raise ValueError("invalid effective date")
        elif not start <= _timestamp(effective) <= end:
            raise ValueError("effective time outside interval")
    return row


def load_external_flow_ledger(path: str | Path | None = None, *,
                              allow_empty: bool = False) -> ExternalFlowLedger:
    """Recognize initialization only after validating the header and all rows."""
    result = ExternalFlowLedger()
    try:
        with evidence_path("ledger", path).open(encoding="utf-8", newline="") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            reader = csv.DictReader(handle, strict=True)
            if reader.fieldnames != FLOW_HEADERS:
                raise ValueError("invalid ledger header")
            rows = list(reader)
        ids = set()
        for raw in rows:
            row = _parse_row(raw)
            if row["record_id"] in ids:
                raise ValueError("duplicate event or attestation ID")
            ids.add(row["record_id"])
            key = (row["interval_start"], row["interval_end"])
            result.intervals.setdefault(key, []).append(row)
        previous_end = None
        for (start, end), interval in sorted(result.intervals.items()):
            if previous_end is not None and start < previous_end:
                raise ValueError("overlapping declared intervals")
            previous_end = end
            if sum(row["classification"] in ATTESTATIONS for row in interval) > 1:
                raise ValueError("conflicting completeness attestations")
    except (OSError, UnicodeError, csv.Error, ValueError, TypeError, OverflowError, ZeroDivisionError):
        return ExternalFlowLedger(warnings=[
            "KRW external-flow ledger missing, unreadable or invalid; flow history is unknown. "
            "Verify schema, unique IDs, nonoverlapping intervals, KRW amounts, evidence and timing.",
        ])
    result.initialized = True
    if not result.intervals and not allow_empty:
        result.warnings.append("KRW external-flow ledger is empty; flow history is unknown.")
    return result


def _interval_flows(ledger: ExternalFlowLedger, start: pd.Timestamp, end: pd.Timestamp, *,
                    policy_covered: bool) -> tuple:
    rows = ledger.intervals.get((start, end), [])
    if policy_covered:
        if not ledger.initialized or ledger.warnings:
            return "unknown", None, None, "An initialized valid KRW flow register is required.", "flow_missing"
        if not rows and any(start < declared_end and declared_start < end
                            for declared_start, declared_end in ledger.intervals):
            return ("unknown", None, None, "Declared flow boundaries differ from selected observations.",
                    "flow_pending")
    coverage = [row for row in rows if row["classification"] in ATTESTATIONS]
    if ((coverage and (len(coverage) != 1 or coverage[0]["classification"] != "complete"))
            or (not coverage and not policy_covered)
            or any(row["verification_status"] != "verified" for row in rows)):
        return ("unknown", None, None, "External cash-flow completeness is unknown or incomplete.",
                "flow_pending" if rows else "flow_missing")
    flows = [row for row in rows if row["classification"] not in ATTESTATIONS]
    if coverage:
        status = "verified_nonzero" if flows else "verified_zero"
    else:
        status = "registered_assumed_complete" if flows else "assumed_zero"
    if any(row["timing"] not in {"start", "end"} for row in flows):
        return status, None, None, (
            "Intraday or unknown flow timing lacks boundary valuations; exact interval TWR is N/A."
        ), "flow_timing"
    start_flow = sum((row["amount_krw"] for row in flows if row["timing"] == "start"), Fraction(0))
    end_flow = sum((row["amount_krw"] for row in flows if row["timing"] == "end"), Fraction(0))
    return status, start_flow, end_flow, "", None


def _interval_result(previous: dict, current: dict, ledger: ExternalFlowLedger,
                     calendar: ObservationCalendar, issues: list[tuple[str, str, str]] | None, *,
                     policy_start: pd.Timestamp | None) -> dict:
    start, end = _timestamp(previous["fetched_at_kst"]), _timestamp(current["fetched_at_kst"])
    policy_covered = policy_start is not None and policy_start <= start < end
    status, start_flow, end_flow, reason, flow_issue = _interval_flows(ledger, start, end,
                                                                     policy_covered=policy_covered)
    result = {
        "run_date": current["run_date"], "interval_start": start.isoformat(), "interval_end": end.isoformat(),
        "flow_status": status, "start_flow_krw": None if start_flow is None else float(start_flow),
        "end_flow_krw": None if end_flow is None else float(end_flow), "daily_return": None,
        "return_valid": False, "reason": reason, "twr_index": None, "drawdown_pct": None,
        "interval_return": None, "interval_days": (end - start) / pd.Timedelta(days=1),
        "calendar_days": (end.date() - start.date()).days, "gap_warning": "",
        "flow_policy_covered": policy_covered,
    }
    if end <= start:
        result["reason"] = "Non-increasing observation timestamps; interval TWR is N/A."
        return result
    missing = pd.bdate_range(start.normalize() + pd.Timedelta(days=1), end.normalize() - pd.Timedelta(days=1))
    warnings = []
    if len(missing):
        warnings.append("Weekday dates without observations (subject to explicit calendar validation): " +
                        ", ".join(missing.strftime("%Y-%m-%d")) + ".")
    if result["calendar_days"] > LONG_GAP_DAYS:
        warnings.append(f"Unusually long observation gap: {result['calendar_days']} calendar days "
                        f"(threshold > {LONG_GAP_DAYS}).")
    if warnings:
        result["gap_warning"] = " ".join(warnings) + " No snapshots or flows inferred; verify the entire interval."
    if issues is None:
        calendar_reason = calendar.interval_reason(start, end)
    else:
        calendar_issues = list(calendar.interval_issues(start, end))
        calendar_reason = calendar_issues[0][1] if calendar_issues else ""
        # Count each interval once per code, including simultaneous evidence gaps.
        codes = list(dict.fromkeys(code for code, _ in calendar_issues))
        if flow_issue:
            codes.append(flow_issue)
        issues.extend((code, start.date().isoformat(), end.date().isoformat()) for code in codes)
    if calendar_reason:
        result["reason"] = calendar_reason + (" " + reason if reason else "")
        return result
    if reason:
        return result
    opening, closing = Fraction(str(previous["total_asset_krw"])), Fraction(str(current["total_asset_krw"]))
    if (previous["valuation_currency"] != "KRW" or current["valuation_currency"] != "KRW"
            or opening <= 0 or closing <= 0):
        result["reason"] = "Invalid positive KRW equity."
        return result
    capital, terminal = opening + start_flow, closing - end_flow
    if capital <= 0 or terminal <= 0:
        result["reason"] = "Nonpositive flow-adjusted equity; return denominator/subperiod is invalid."
        return result
    interval_return = float(terminal / capital - 1)
    if not math.isfinite(interval_return):
        result["reason"] = "Non-finite return."
        return result
    result.update(interval_return=interval_return, return_valid=status in VERIFIED_FLOW_STATUSES,
                  _growth=terminal / capital)
    if result["calendar_days"] == 1:
        result["daily_return"] = interval_return  # Compatibility: strictly one KST calendar day only.
    return result


def interval_volatility(curve: pd.DataFrame) -> tuple[pd.Series, dict]:
    """Use one elapsed sampling duration, or decline annualization for the whole sample.

    This is the usual equal-period arithmetic-return estimator (independent,
    stationary increments assumed), not a model for unobserved daily paths.
    Invalid returns may be excluded, but their interval durations may not be.
    """
    computable = curve.get("return_computable", curve["return_valid"])
    returns = pd.to_numeric(curve["interval_return"], errors="coerce").where(computable)
    durations = pd.to_numeric(curve["interval_days"].iloc[1:], errors="coerce")
    interval_days = None
    reason = ""
    if durations.isna().any() or (durations <= 0).any():
        reason = "Unknown or nonpositive interval durations; annualized volatility is N/A."
    elif durations.nunique() > 1:
        reason = "Mixed elapsed interval durations; reliable annualized volatility is N/A."
    elif not durations.empty:
        interval_days = float(durations.iloc[0])
    if not reason and returns.count() < 2:
        reason = "At least two valid interval returns are required for annualized volatility."
    values = pd.Series(float("nan"), index=curve.index, dtype=float)
    if not reason:
        values = returns.expanding(min_periods=2).std(ddof=1) * math.sqrt(365.25 / interval_days) * 100
        values = values.where(returns.notna() & values.map(math.isfinite))
        if pd.isna(values.loc[returns.notna()].iloc[-1]):
            reason = "Non-finite sample volatility; annualized volatility is N/A."
            values[:] = float("nan")
    available = values.dropna()
    return values, {
        "annualized_volatility_pct": None if available.empty else float(available.iloc[-1]),
        "volatility_valid_return_count": int(returns.count()),
        "volatility_annualization_days": 365.25,
        "volatility_interval_days": interval_days,
        "volatility_convention": (VOLATILITY_CONVENTION.replace("verified interval", "computable interval")
                                  if "return_computable" in curve else VOLATILITY_CONVENTION),
        "volatility_unavailable_reason": reason or None,
    }


def calculate_twr(daily: pd.DataFrame, ledger: ExternalFlowLedger, *, start_date: str | None = None,
                  end_date: str | None = None, rejected_records: bool = False,
                  calendar: ObservationCalendar | None = None,
                  issues: list[tuple[str, str, str]] | None = None,
                  flow_policy: OperatorFlowPolicy | None = None,
                  observation_start: int = 0) -> tuple[pd.DataFrame, dict]:
    """Rebase at the selected opening while resolving the policy against the original selection."""
    calendar = calendar if calendar is not None else load_observation_calendar()
    rows = []
    reasons = list(ledger.warnings) + list(calendar.warnings)
    observations = daily.iloc[observation_start:].to_dict("records")
    anchor = None
    policy_start = None
    if flow_policy is not None:
        anchor = next((i - observation_start for i, observation in enumerate(daily.to_dict("records"))
                       if flow_policy.matches(observation)), None)
        if anchor is not None:
            policy_start = pd.Timestamp(flow_policy.effective_from_kst)
        else:
            reasons.append("The effective KRW flow policy observation is absent or superseded in this selection.")
    if len(observations) < 2:
        reasons.append("At least two validated broker observations are required.")
    opening_valid = closing_valid = bool(observations)
    if observations:
        if start_date:
            opening = pd.Timestamp(observations[0]["run_date"]).normalize()
            opening_valid = pd.Timestamp(start_date).normalize() == opening
        if end_date:
            closing = pd.Timestamp(observations[-1]["run_date"]).normalize()
            closing_valid = pd.Timestamp(end_date).normalize() == closing
        if not (opening_valid and closing_valid):
            reasons.append("Requested period endpoint has no validated equity; full-period TWR is N/A.")
        rows.append({
            "run_date": observations[0]["run_date"], "interval_start": None,
            "interval_end": observations[0]["fetched_at_kst"], "flow_status": "baseline",
            "start_flow_krw": None, "end_flow_krw": None, "daily_return": None, "return_valid": False,
            "reason": "Opening valuation; no return interval.", "twr_index": 100.0, "drawdown_pct": 0.0,
            "interval_return": None, "interval_days": None, "calendar_days": None, "gap_warning": "",
            "flow_policy_covered": False, "return_computable": False, "return_provenance": "baseline",
        })
    index, peak = Fraction(100), Fraction(100)
    prefix_index = None
    chain_valid = opening_valid and not rejected_records
    if not chain_valid and rows:
        rows[0].update(twr_index=None, drawdown_pct=None)
    for i, (previous, current) in enumerate(zip(observations, observations[1:])):
        try:
            row = _interval_result(previous, current, ledger, calendar, issues,
                                   policy_start=policy_start if anchor is not None and i >= anchor else None)
        except (ValueError, TypeError, OverflowError, ZeroDivisionError):
            row = dict.fromkeys(CURVE_COLUMNS)
            row.update(run_date=current["run_date"], flow_status="unknown", return_valid=False,
                       reason="Invalid equity or timestamp; interval TWR is N/A.")
        growth = row.pop("_growth", None)
        if rejected_records:
            row.update(daily_return=None, interval_return=None, return_valid=False,
                       reason="Rejected broker records require reconciliation before TWR validation.")
            growth = None
        computable = growth is not None
        if flow_policy is not None:
            row.update(flow_policy_covered=row.get("flow_policy_covered", False), return_computable=computable,
                       return_provenance=row["flow_status"] if computable else "unavailable")
        if not computable:
            chain_valid = False
            reasons.append(f"{pd.Timestamp(current['run_date']):%Y-%m-%d}: {row['reason']}")
        if chain_valid:
            # Fractions preserve decimal inputs and deterministic chaining order.
            index *= growth
            peak = max(peak, index)
            try:
                row["twr_index"] = float(index)
                if not math.isfinite(row["twr_index"]):
                    raise OverflowError
                row["drawdown_pct"] = float((index / peak - 1) * 100)
                prefix_index = index
            except OverflowError:
                chain_valid = False
                row.update(twr_index=None, drawdown_pct=None)
                reasons.append("TWR index exceeds finite numeric range; full-period TWR is N/A.")
        rows.append(row)
    columns = CURVE_COLUMNS if flow_policy is None else CURVE_COLUMNS + OPERATOR_CURVE_COLUMNS
    curve = pd.DataFrame(rows, columns=columns)
    complete = bool(chain_valid and closing_valid and len(observations) >= 2)
    statuses = curve["flow_status"].iloc[1:].tolist()
    flow_status = "unknown"
    if (statuses and VERIFIED_FLOW_STATUSES.issuperset(statuses)
            and opening_valid and closing_valid and not rejected_records):
        flow_status = "verified_nonzero" if "verified_nonzero" in statuses else "verified_zero"
    _, volatility_metrics = interval_volatility(curve)
    prefix = None
    if prefix_index is not None:
        chained = curve.loc[curve["twr_index"].notna()]
        prefix = {
            "start_date": pd.Timestamp(chained["run_date"].iloc[0]).date().isoformat(),
            "end_date": pd.Timestamp(chained["run_date"].iloc[-1]).date().isoformat(),
            "cumulative_return_pct": float((prefix_index / 100 - 1) * 100),
            "current_drawdown_pct": float(chained["drawdown_pct"].iloc[-1]),
            "max_drawdown_pct": float(chained["drawdown_pct"].min()),
            "assumed_interval_count": int(chained["flow_status"].isin(ASSUMED_FLOW_STATUSES).sum()),
        }
    summary = {
        "continuous_prefix": prefix,
        "current_drawdown_pct": prefix["current_drawdown_pct"] if complete else None,
        "report_kind": "krw_time_weighted_return",
        "observation_calendar_policy": "explicit_verified_kst_dates_v1",
        "returns_validated": complete and all(curve["return_valid"].iloc[1:]),
        "external_cash_flow_completeness": flow_status, "timing_convention": TIMING_CONVENTION,
        "cumulative_return_pct": prefix["cumulative_return_pct"] if complete else None,
        "max_drawdown_pct": prefix["max_drawdown_pct"] if complete else None,
        **volatility_metrics,
        "volatility_scope": "full_period" if complete else "valid_returns_only_incomplete_period",
        "valid_interval_return_count": int(curve["return_valid"].sum()),
        "expected_interval_return_count": max(len(observations) - 1, 0),
        "valid_daily_return_count": int(curve["daily_return"].where(curve["return_valid"]).notna().sum()),
        "expected_daily_return_count": int((curve["calendar_days"] == 1).sum()),
        "observation_gap_warnings": curve["gap_warning"].dropna().loc[lambda values: values != ""].tolist(),
        "twr_unavailable_reasons": list(dict.fromkeys(reasons)),
    }
    if flow_policy is not None:
        summary.update(_operator_summary(curve, flow_policy, anchor is not None, ledger.initialized, complete))
    summary["cash_flow_adjusted_return_pct"] = summary["cumulative_return_pct"]
    return curve, summary


def _operator_summary(curve, policy, anchor_selected, ledger_initialized, complete):
    counts = curve["return_provenance"].iloc[1:].value_counts()
    covered = curve.loc[curve["flow_policy_covered"].eq(True)]
    evidence_ranges = []
    for row in curve.iloc[1:].itertuples(index=False):
        if not row.return_computable:
            continue
        evidence = "assumed" if row.return_provenance in ASSUMED_FLOW_STATUSES else "verified"
        start, end = row.interval_start[:10], row.interval_end[:10]
        if start >= end:
            continue
        if evidence_ranges and evidence_ranges[-1][0] == evidence and evidence_ranges[-1][2] == start:
            evidence_ranges[-1][2] = end
        else:
            evidence_ranges.append([evidence, start, end])
    return {
        "computable_flow_ranges": evidence_ranges,
        "flow_policy": {
            "version": OPERATOR_FLOW_POLICY,
            "effective_from_run_id": policy.effective_from_run_id,
            "effective_from_kst": policy.effective_from_kst,
            "effective_observation_selected": anchor_selected,
            "ledger_initialized": ledger_initialized,
            "first_covered_interval_start": None if covered.empty else covered["interval_start"].iloc[0],
            "last_covered_interval_end": None if covered.empty else covered["interval_end"].iloc[-1],
            "covered_interval_count": len(covered),
        },
        "returns_computable": complete,
        "interval_return_counts": {
            status: int(counts.get(status, 0))
            for status in sorted(VERIFIED_FLOW_STATUSES | ASSUMED_FLOW_STATUSES | {"unavailable"})
        },
    }
