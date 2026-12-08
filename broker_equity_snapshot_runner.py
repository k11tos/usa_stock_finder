"""Optional, isolated collection of fresh broker equity after daily execution."""

import logging
import os
from enum import StrEnum

from tools.krw_evidence_paths import ENV_VARS, evidence_path

from live_performance_logger import append_broker_equity_snapshot, broker_equity_snapshot_exists
from stock_operations import fetch_overseas_portfolio_equity

logger = logging.getLogger(__name__)


def broker_equity_collection_enabled() -> bool:
    return os.getenv("PERFORMANCE_KRW_SNAPSHOT_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


class CollectionOutcome(StrEnum):
    """Describe what the collector actually observed or attempted."""

    NEW = "new"
    UNCHANGED = "unchanged"
    DISABLED = "disabled"
    FAILED = "failed"


def collect_broker_equity_snapshot(
    run_id: str, run_date: str, output_dir: str | None = None,
) -> CollectionOutcome:
    """Collect once and distinguish an existing row from a failed attempt."""
    if not broker_equity_collection_enabled():
        return CollectionOutcome.DISABLED
    try:
        if output_dir is None and ENV_VARS["snapshots"] in os.environ:
            if not evidence_path("snapshots").is_file():
                raise ValueError("Configured snapshot must be staged before collection.")
        if broker_equity_snapshot_exists(run_id, output_dir):
            return CollectionOutcome.UNCHANGED
        # Stage 1 owns bounded API retries. Never reuse the sizing balance here.
        equity = fetch_overseas_portfolio_equity()
        persisted = append_broker_equity_snapshot(run_id, run_date, equity, output_dir)
        return CollectionOutcome.NEW if persisted else CollectionOutcome.UNCHANGED
    except Exception as exc:
        # Exception payloads may contain broker data or credentials.
        logger.warning("Broker equity snapshot skipped (continuing daily flow): %s", type(exc).__name__)
        return CollectionOutcome.FAILED


def collect_broker_equity_snapshot_safely(
    run_id: str, run_date: str, output_dir: str | None = None,
) -> bool:
    """Preserve the existing Boolean contract for callers outside diagnostics."""
    return collect_broker_equity_snapshot(run_id, run_date, output_dir) is CollectionOutcome.NEW
