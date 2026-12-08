"""Private write-ahead journal for the canonical reviewed KRW CSV."""

import hashlib
import json
import os
import stat
from pathlib import Path

if __package__:
    from .reviewed_csv import LOCK_TIMEOUT, read_locked, replace_bytes, sync_directory
else:  # Support the existing direct performance-report entry point.
    from reviewed_csv import LOCK_TIMEOUT, read_locked, replace_bytes, sync_directory


class FlowRecoveryRequired(ValueError):
    """The operator must resolve an interrupted change before publication."""


def journal_path(ledger: Path) -> Path:
    """Derive one private audit location from the canonical ledger path."""
    return ledger.with_name(ledger.name + ".operator-v1")


def require_settled(ledger: Path) -> None:
    """Other writers must wait for the operator to resolve a durable intent."""
    journal = FlowJournal(ledger)
    try:
        journal.pending.lstat()
    except FileNotFoundError:
        return
    raise FlowRecoveryRequired("Operator ledger recovery required. Run the operator retry command.")


def digest(content: bytes | None) -> str | None:
    return hashlib.sha256(content).hexdigest() if content is not None else None


def encode_json(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def ledger_revision(content, entries):
    """Identify the canonical CSV and committed audit sequence."""
    return digest(encode_json([len(entries), digest(content)]))


def evidence_revision(snapshots, calendar, revision, policy, bindings):
    """Correlate evidence across containers with different mount destinations."""
    return digest(encode_json([digest(snapshots or b""), digest(calendar or b""), revision, policy, bindings]))


class FlowJournal:
    """Serialize recovery and audit access under the stable ledger sidecar lock."""

    def __init__(self, ledger):
        self.path = journal_path(ledger)
        self.pending = self.path / "pending.json"
        if os.path.lexists(self.path):
            mode = self.path.lstat().st_mode
            if not stat.S_ISDIR(mode) or mode & 0o077:
                raise ValueError("Operator journal must be a private directory.")

    def _ensure_directory(self):
        if not self.path.exists():
            self.path.mkdir(mode=0o700)
            sync_directory(self.path.parent)

    def entries(self):
        """Read committed audit entries in revision order."""
        entries = []
        for sequence, path in enumerate(sorted(self.path.glob("revision-*.json")), start=1):
            entry = self._read(path)
            if entry["sequence"] != sequence or path.name != f"revision-{sequence:020d}.json":
                raise ValueError("Operator audit sequence is inconsistent. Verify the private backup.")
            entries.append(entry)
        return entries

    @staticmethod
    def _read(path):
        with read_locked(path, "Operator audit", timeout=LOCK_TIMEOUT) as (data, info):
            if info.st_mode & 0o077:
                raise ValueError("Operator audit files must be private.")
            entry = json.loads(data)
        if not isinstance(entry, dict) or entry.get("version") != 1:
            raise ValueError("Unsupported operator audit version.")
        for stage in ("before", "after"):
            text = entry.get(f"{stage}_csv")
            if (text is not None and not isinstance(text, str)) or (
                digest(None if text is None else text.encode("utf-8")) != entry.get(f"{stage}_sha256")
            ):
                raise ValueError("Operator audit backup digest is inconsistent.")
        return entry

    def _commit(self, entry):
        path = self.path / f"revision-{entry['sequence']:020d}.json"
        if path.exists():
            raise ValueError("Operator audit revision already exists.")
        self.pending.rename(path)
        sync_directory(self.path)

    def pending_entry(self):
        """Return the interrupted intent, if present."""
        return self._read(self.pending) if os.path.lexists(self.pending) else None

    def recover(self, current, entry):
        """Resolve an interrupted change using the current canonical CSV digest."""
        current_digest = digest(current)
        if current_digest == entry["after_sha256"]:
            # Recover even if the original CSV directory fsync failed.
            sync_directory(self.path.parent)
            self._commit(entry)
        elif current_digest == entry["before_sha256"]:
            self.pending.unlink()
            sync_directory(self.path)
        else:
            raise ValueError("Operator journal and ledger disagree. Restore the matching private backup.")

    def change(self, ledger, original, proposed, previous, audit):
        """Persist intent, replace the canonical CSV, and then commit its audit."""
        self._ensure_directory()
        entry = {
            "version": 1, **audit,
            "before_sha256": digest(original), "after_sha256": digest(proposed),
            "before_csv": None if original is None else original.decode("utf-8"),
            "after_csv": proposed.decode("utf-8"),
        }
        replace_bytes(self.pending, encode_json(entry), None, "Operator audit intent")
        replace_bytes(ledger, proposed, previous, "Operator ledger")
        self._commit(entry)
