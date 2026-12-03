"""Run the offline Quantus baseline experiment and write private research reports."""

from __future__ import annotations

import argparse
import csv
from hashlib import sha256
from importlib.metadata import version
from io import StringIO
import json
import logging
import os
from pathlib import Path
import sys

from backtests.quantus_daily_inputs import InputError, load_market
from tools.audit_quantus_snapshots import AuditError, load_snapshots, read_external_bytes
from tools.run_quantus_daily import CHECKOUT, SOURCES, _Parser, _revision, _serialize

ENTRYPOINT = "python -B -m tools.run_quantus_baselines"
REVIEW_FIELDS = (
    "snapshot_provenance", "exchange_calendar_and_prices", "listing_and_delisting_coverage",
    "corporate_actions_and_dividends", "q1_parity_and_warmup", "data_license",
)
STAGE_SOURCES = (
    "backtests/quantus_baseline_portfolio.py", "backtests/quantus_baselines.py",
    "tools/run_quantus_baselines.py",
)


def _external(path: Path) -> Path:
    parent = path.parent.resolve()
    git_paths = (directory / ".git" for directory in (parent, *parent.parents))
    if any(path.is_file() or (path / "HEAD").is_file() for path in git_paths):
        raise InputError("external_directory_required")
    if parent.is_relative_to(CHECKOUT) or CHECKOUT.is_relative_to(parent):
        raise InputError("external_directory_required")
    return parent / path.name


def _json(value, *, canonical=False) -> str:
    return json.dumps(value, default=_serialize, allow_nan=False,
                      sort_keys=canonical, indent=None if canonical else 2)


def _review(path: Path | None, run_hash: str) -> tuple[bool, str | None]:
    if path is None:
        return False, None
    payload = read_external_bytes(_external(path))
    document = json.loads(payload.decode("utf-8-sig"))
    findings = document.get("findings", {})
    schema = document.get("schema_version")
    reviewed = (isinstance(schema, int) and not isinstance(schema, bool) and schema == 1
                and isinstance(findings, dict)
                and document.get("run_sha256") == run_hash
                and all(isinstance(findings.get(key), str) and findings[key].strip() for key in REVIEW_FIELDS))
    return reviewed, sha256(payload).hexdigest()


def _csv(rows: list[dict], fields: tuple) -> str:
    stream = StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue()


def _markdown(result: dict) -> str:
    comparable = result["comparable_window"]
    lines = [
        "# Quantus baseline experiment", "",
        f"Status **{result['status']}**", "",
        "All amounts are USD. The table shows returns and drawdowns as percentages.", "",
    ]
    if comparable:
        lines.append(f"Comparable sessions {comparable['start']} through {comparable['end']} "
                     f"({comparable['sessions']} observations).")
    else:
        lines.append("Comparable window unavailable. See the coverage section of report.json.")
    lines.extend(["", "| Baseline | Net cumulative return | Daily MDD | Fills |",
                  "| --- | ---: | ---: | ---: |"])
    for name, arm in result["arms"].items():
        summary = arm["summary"]
        rates = [f"{summary[key]:.2%}" if summary[key] is not None else "—"
                 for key in ("total_return", "max_drawdown")]
        fills = summary["trade_count"] if summary["trade_count"] is not None else "—"
        lines.append(f"| {name} | {rates[0]} | {rates[1]} | {fills} |")
    return "\n".join(lines) + "\n"


def _write_reports(result: dict, destination: Path) -> None:
    from backtests.quantus_baselines import METRICS

    target = _external(destination)
    summaries, daily = [], []
    peers = tuple(dict.fromkeys(
        peer for arm in result["arms"].values() for peer in arm["summary"]["benchmark_excess"]
    ))
    for name, arm in result["arms"].items():
        summary = arm["summary"]
        summaries.append({"baseline": name, **summary, **{
            f"excess_{peer}": value for peer, value in summary["benchmark_excess"].items()
        }})
        daily.extend({"baseline": name, **row} for row in arm["daily"])
    reports = {
        "report.json": _json(result) + "\n",
        "summary.csv": _csv(summaries, ("baseline", "sessions", "valuation_complete_sessions", *METRICS,
                                        *(f"excess_{peer}" for peer in peers))),
        "daily.csv": _csv(daily, ("baseline", "date", "equity", "cash_total", "settled_cash", "holdings_value",
                                 "exposure", "traded_notional", "turnover", "fees_total", "slippage_total")),
        "report.md": _markdown(result),
    }
    target.mkdir(mode=0o700)
    written = []
    try:
        for filename, content in reports.items():
            path = target / filename
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            written.append(path)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
                stream.write(content)
    except OSError:
        for path in written:
            path.unlink()
        target.rmdir()
        raise


def _manifest(args, options, market, snapshot_hash, snapshots) -> dict:
    from backtests.quantus_baselines import configuration

    manifest = {
        "entrypoint": ENTRYPOINT,
        "currency": "USD",
        "git_head": _revision(),
        "source_sha256": {path: sha256((CHECKOUT / path).read_bytes()).hexdigest()
                          for path in (*SOURCES, *STAGE_SOURCES)},
        "python_version": sys.version.split()[0],
        "dependencies": {package: version(package) for package in ("numpy", "pandas", "python-dotenv")},
        "snapshot_manifest_sha256": snapshot_hash,
        "eligible_snapshot_sha256": sorted({item.digest for item in snapshots}),
        "market_sha256": market.market_digest if market else None,
        "config": configuration(options),
    }
    # Identical source bytes remain reviewable even if the commit is rebased.
    binding = {key: value for key, value in manifest.items() if key != "git_head"}
    manifest["run_sha256"] = sha256(_json(binding, canonical=True).encode("utf-8")).hexdigest()
    manifest["command"] = (
        ENTRYPOINT + (" --snapshots <manifest> --market <market>" if args.snapshots and args.market else "")
        + (" --review <review>" if args.review else "")
        + f" --output <new-directory> --initial-cash {options.initial_cash} --reserve {options.reserve_ratio}"
        + f" --fee {options.fee} --slippage-bps {options.slippage_bps}"
        + f" --settlement-sessions {options.settlement_sessions}"
    )
    return manifest


def _run(args: argparse.Namespace) -> None:
    from backtests.quantus_baselines import missing_inputs, run_baselines
    from backtests.quantus_daily import DailyOptions

    options = DailyOptions(args.initial_cash, args.reserve, args.fee, args.slippage_bps, args.settlement_sessions)
    missing = []
    snapshots, snapshot_hash, market = (), None, None
    try:
        if args.snapshots:
            snapshots, snapshot_hash = load_snapshots(_external(args.snapshots))
    except FileNotFoundError:
        pass
    try:
        if args.market:
            market = load_market(_external(args.market))
    except FileNotFoundError:
        pass
    if snapshot_hash is None:
        missing.append("snapshots")
    if market is None:
        missing.append("market")
    manifest = _manifest(args, options, market, snapshot_hash, snapshots)
    if missing:
        result = missing_inputs(missing)
    else:
        reviewed, review_sha = _review(args.review, manifest["run_sha256"])
        manifest["review_sha256"] = review_sha
        result = run_baselines(market, snapshots, options, reviewed=reviewed)
    result["manifest"] = manifest
    _write_reports(result, args.output)


def main(argv: list[str] | None = None) -> int:
    """Validate external paths and emit a new private report directory."""
    parser = _Parser(description=__doc__)
    parser.add_argument("--snapshots", type=Path, help="External Stage A snapshot manifest")
    parser.add_argument("--market", type=Path, help="External Stage B USD market JSON")
    parser.add_argument("--review", type=Path, help="External evidence review bound to a run SHA")
    parser.add_argument("--output", type=Path, required=True, help="New external private report directory")
    parser.add_argument("--initial-cash", required=True)
    parser.add_argument("--reserve", default="0.10")
    parser.add_argument("--fee", default="0")
    parser.add_argument("--slippage-bps", default="0")
    parser.add_argument("--settlement-sessions", type=int, default=1)
    args = parser.parse_args(argv)
    previous_logging = logging.root.manager.disable
    previous_dotenv = os.environ.get("PYTHON_DOTENV_DISABLED")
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
