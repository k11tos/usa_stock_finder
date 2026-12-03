"""Run the offline Quantus daily Core-only research mode on private inputs."""

from __future__ import annotations

import argparse
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from importlib.metadata import version
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile

from backtests.quantus_daily_inputs import InputError, load_market
from tools.audit_quantus_snapshots import AuditError, load_snapshots

CHECKOUT = Path(__file__).resolve().parents[1]
SOURCES = (
    "backtests/metrics.py", "backtests/quantus_daily.py", "backtests/quantus_daily_inputs.py",
    "backtests/quantus_daily_rules.py", "config.py", "main.py", "original_avsl.py", "sell_signals.py",
    "stock_analysis.py", "stop_loss_cooldown.py", "tools/audit_quantus_snapshots.py",
    "tools/build_quantus_union.py", "tools/run_quantus_daily.py",
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        del message
        self.exit(2, "INVALID_INPUT: invalid_arguments\n")


def _serialize(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError("unsupported_output_value")


def _write_report(result: dict, destination: Path) -> None:
    # Link a complete 0600 file into place without overwriting any pre-existing path.
    destination = destination.absolute()
    parent = destination.parent.resolve()
    if parent.is_relative_to(CHECKOUT) or CHECKOUT.is_relative_to(parent):
        raise InputError("output_must_be_external")
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent) as temporary:
        json.dump(result, temporary, default=_serialize, indent=2, allow_nan=False)
        temporary.write("\n")
        temporary.flush()
        os.link(temporary.name, parent / destination.name)


def _revision() -> str | None:
    # Only query Git when this is the repo root, never a parent workspace repo.
    if not (CHECKOUT / ".git").exists():
        return None
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=CHECKOUT, text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return output if re.fullmatch(r"[0-9a-f]{40,64}", output) else None


def _run(args: argparse.Namespace) -> None:
    from backtests.quantus_daily import DailyOptions, simulate_daily  # pylint: disable=import-outside-toplevel

    market = load_market(args.market)
    snapshots, snapshot_digest = load_snapshots(args.snapshots)
    options = DailyOptions(args.initial_cash, args.reserve, args.fee, args.slippage_bps, args.settlement_sessions)
    result = simulate_daily(market, snapshots, options)
    result["manifest"] = {
        "schema_version": 1,
        "entrypoint": "python -B -m tools.run_quantus_daily",
        "currency": "USD",
        "start_date": market.start,
        "end_date": market.end,
        "snapshot_manifest_sha256": snapshot_digest,
        "eligible_snapshot_sha256": sorted({item.digest for item in snapshots}),
        "market_sha256": market.market_digest,
        "git_head": _revision(),
        "source_sha256": {path: sha256((CHECKOUT / path).read_bytes()).hexdigest() for path in SOURCES},
        "python_version": sys.version.split()[0],
        "dependencies": {package: version(package) for package in ("numpy", "pandas", "python-dotenv")},
        "command": (
            "python -B -m tools.run_quantus_daily --snapshots <manifest> --market <market> --output <report>"
            f" --initial-cash {options.initial_cash} --reserve {options.reserve_ratio} --fee {options.fee}"
            f" --slippage-bps {options.slippage_bps} --settlement-sessions {options.settlement_sessions}"
        ),
    }
    _write_report(result, args.output)


def main(argv: list[str] | None = None) -> int:
    """Validate the input, run the simulation and write a new private report."""
    parser = _Parser(description=__doc__)
    parser.add_argument("--snapshots", type=Path, required=True, help="External Stage A manifest")
    parser.add_argument("--market", type=Path, required=True, help="External USD session and market data")
    parser.add_argument("--output", type=Path, required=True, help="New private report outside the checkout")
    parser.add_argument("--initial-cash", required=True)
    parser.add_argument("--reserve", default="0.10")
    parser.add_argument("--fee", default="0")
    parser.add_argument("--slippage-bps", default="0")
    parser.add_argument("--settlement-sessions", type=int, default=1)
    args = parser.parse_args(argv)
    previous_logging = logging.root.manager.disable
    previous_dotenv = os.environ.get("PYTHON_DOTENV_DISABLED")
    # Set before importing the live helpers to keep live .env files out of research.
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    logging.disable(logging.CRITICAL)
    try:
        _run(args)
    except (InputError, AuditError) as exc:
        print(f"INVALID_INPUT: {exc}", file=sys.stderr)
        return 2
    except FileExistsError:
        print("INVALID_INPUT: output_exists", file=sys.stderr)
        return 2
    except (OSError, TypeError, ValueError, KeyError, RuntimeError, ArithmeticError, AttributeError):
        print("INVALID_INPUT: run_failed", file=sys.stderr)
        return 2
    finally:
        logging.disable(previous_logging)
        if previous_dotenv is None:
            os.environ.pop("PYTHON_DOTENV_DISABLED", None)
        else:
            os.environ["PYTHON_DOTENV_DISABLED"] = previous_dotenv
    return 0


if __name__ == "__main__":
    sys.exit(main())
