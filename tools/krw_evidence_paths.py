"""Resolve local KRW evidence at the point of use."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

OUTPUT_ENV = "PERFORMANCE_REPORT_OUTPUT_DIR"
DEFAULT_OUTPUT = "outputs/performance"
ENV_VARS = {
    "snapshots": "KRW_BROKER_SNAPSHOT_PATH",
    "calendar": "KRW_OBSERVATION_CALENDAR_PATH",
    "ledger": "KRW_EXTERNAL_FLOW_PATH",
}
FILENAMES = {
    "snapshots": "broker_equity_snapshots.csv",
    "calendar": "krw_observation_calendar.csv",
    "ledger": "krw_external_flows.csv",
}
DIRECTORIES = {"snapshots": "observations", "calendar": "calendar", "ledger": "ledger"}
LEGACY = {kind: Path("data/live") / name for kind, name in FILENAMES.items()}
DEDICATED = {kind: Path("data/krw") / DIRECTORIES[kind] / name for kind, name in FILENAMES.items()}


def absolute_path(value):
    """Reject traversal, symlinks, special path components and empty settings."""
    if not str(value).strip() or ".." in Path(value).parts:
        raise ValueError("Use an unambiguous KRW file or directory path.")
    path = Path("/" + str(Path(value).absolute()).lstrip("/"))
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            break
        if component == path:
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                raise ValueError("Use a real directory or regular single-link file for KRW paths.")
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("KRW path parents must be real directories.")
    return path


def lock_path(path):
    return path.with_name(path.name + ".lock")


def audit_path(ledger):
    return ledger.with_name(ledger.name + ".operator-v1")


def private_paths(paths, *outputs):
    """Require disjoint evidence resources outside both configured and specific report roots."""
    checked = [absolute_path(path) for path in paths]
    if any(left.is_relative_to(right) for i, left in enumerate(checked)
           for j, right in enumerate(checked) if i != j):
        raise ValueError("KRW inputs, locks and audit require distinct paths.")
    roots = [absolute_path(os.environ.get(OUTPUT_ENV, DEFAULT_OUTPUT)), *(absolute_path(p) for p in outputs)]
    if any(path.is_relative_to(root) or root.is_relative_to(path) for path in checked for root in roots):
        raise ValueError("Keep KRW evidence, locks and audit outside served report roots.")


def evidence_path(kind, explicit=None, *, fallback=None):
    """An explicit argument wins over environment and the legacy default."""
    value = explicit if explicit is not None else os.environ.get(ENV_VARS[kind])
    path = absolute_path((LEGACY[kind] if fallback is None else fallback) if value is None else value)
    resources = [path]
    if kind != "snapshots":
        resources.append(lock_path(path))
    if kind == "ledger":
        resources.append(audit_path(path))
    private_paths(resources)
    if path.is_dir():
        raise ValueError("KRW evidence paths must name CSV files.")
    return path


def is_dedicated(kind, path):
    """Recognize the reviewed tree from stock or an explicit host path."""
    return path.parts[-3:] == DEDICATED[kind].parts[-3:]


@dataclass(frozen=True)
class EvidencePaths:
    """One snapshot, calendar and ledger, plus their derived resources."""

    snapshots: Path
    calendar: Path
    ledger: Path

    @property
    def dedicated(self):
        return all(getattr(self, kind) == path.absolute() for kind, path in DEDICATED.items())

    def validate(self, *outputs):
        private_paths([self.snapshots, self.calendar, self.ledger, lock_path(self.calendar),
                       lock_path(self.ledger), audit_path(self.ledger)], *outputs)
        if any(path.is_dir() for path in (self.snapshots, self.calendar, self.ledger)):
            raise ValueError("KRW evidence paths must name CSV files.")


def resolve_evidence(snapshots=None, calendar=None, ledger=None, *, output=None):
    paths = EvidencePaths(evidence_path("snapshots", snapshots), evidence_path("calendar", calendar),
                          evidence_path("ledger", ledger))
    paths.validate(*(() if output is None else (output,)))
    return paths


def require_configured(parser, args, *kinds):
    """Keep explicit CLI inputs mandatory unless their canonical path is configured."""
    for kind in kinds:
        if getattr(args, kind) is None and ENV_VARS[kind] not in os.environ:
            parser.error(f"--{kind} or {ENV_VARS[kind]} is required")
