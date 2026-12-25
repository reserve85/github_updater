"""Bookkeeping of update attempts next to the executable.

Two small files make unattended updates safe:

* ``<exe>.update.pending`` is written right before the swap. The next version
  removes it as soon as its event loop runs. The swap helper watches the file:
  if it stays, the new version did not start and the helper rolls back.
* ``<exe>.update.failed.json`` remembers a version that could not be installed,
  so a broken release can never cause an endless update/restart loop.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from github_updater.semantics import is_newer

MAX_ATTEMPTS = 3
RETRY_AFTER_SECONDS = 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class UpdateOutcome:
    """Result of the update that preceded this app start."""

    version: str
    success: bool


def pending_path(exe: Path) -> Path:
    return exe.with_name(exe.name + ".update.pending")


def failed_path(exe: Path) -> Path:
    return exe.with_name(exe.name + ".update.failed.json")


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass  # locked for a moment, e.g. by a virus scanner; the next start retries


def begin(exe: Path, version: str) -> None:
    """Record that ``version`` is about to be installed."""
    pending_path(exe).write_text(version, encoding="utf-8")


def _read_failed(exe: Path) -> dict:
    try:
        data = json.loads(failed_path(exe).read_text(encoding="utf-8"))
        return {
            "version": str(data["version"]),
            "attempts": int(data["attempts"]),
            "time": float(data["time"]),
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def record_failure(exe: Path, version: str) -> None:
    """Count a failed attempt and forget the pending one."""
    previous = _read_failed(exe)
    attempts = previous["attempts"] + 1 if previous.get("version") == version else 1
    data = {"version": version, "attempts": attempts, "time": time.time()}
    try:
        failed_path(exe).write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass
    _remove(pending_path(exe))


def finish(exe: Path, current_version: str) -> UpdateOutcome | None:
    """Evaluate a pending attempt at app start; ``None`` if there was none."""
    try:
        version = pending_path(exe).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if is_newer(version, current_version):
        record_failure(exe, version)
        return UpdateOutcome(version, success=False)
    _remove(pending_path(exe))
    _remove(failed_path(exe))
    return UpdateOutcome(version, success=True)


def may_attempt(exe: Path, version: str) -> bool:
    """False while ``version`` is blocked because it failed before."""
    failed = _read_failed(exe)
    if failed.get("version") != version:
        return True
    if failed["attempts"] >= MAX_ATTEMPTS:
        return False
    age = time.time() - failed["time"]
    return age < 0 or age >= RETRY_AFTER_SECONDS
