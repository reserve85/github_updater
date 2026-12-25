"""Public facade for github_updater.

Delegates to the focused modules underneath:

* ``github_updater.semantics`` - version comparison + app-name sanitizing
* ``github_updater.release_check`` - GitHub latest-release lookup
* ``github_updater.downloader`` - asset download + validation
* ``github_updater.windows_updater`` - the SAFE Windows EXE replacement

The public API (``check_for_update`` / ``download_update`` / ``apply_update`` /
``restart_app`` / ``clean_old_files`` / ``_is_newer``) is preserved; the
imperative ``apply_update`` raises :class:`~github_updater.models.UpdateError`
on any preventable failure instead of silently returning ``False``.

Desktop apps do not call these methods one by one: the complete unattended flow
(check, download, install, restart) is :class:`github_updater.qt.AutoUpdater`,
which uses ``find_update`` / ``fetch_update`` / ``install_update`` below.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from pathlib import Path

from github_updater import attempts
from github_updater.downloader import download_update as _download
from github_updater.downloader import temp_prefix
from github_updater.models import DownloadResult, UpdateCheckResult, UpdateError
from github_updater.release_check import GITHUB_API
from github_updater.release_check import check_for_update as _check
from github_updater.semantics import is_newer, sanitize_app_name
from github_updater.windows_updater import _current_exe, write_probe
from github_updater.windows_updater import apply_update as _apply
from github_updater.windows_updater import clean_old_files as _clean_old_files

__all__ = ["UpdateService", "GITHUB_API"]

logger = logging.getLogger(__name__)

_LEFTOVER_AGE_SECONDS = 24 * 60 * 60


def published_sha256(release_notes: str, asset_name: str) -> str:
    """Checksum published as ``sha256 of <asset>: <hex>`` in the release notes."""
    match = re.search(
        rf"(?i)sha[-_]?256\s+of\s+{re.escape(asset_name)}\s*[:=]\s*([0-9a-f]{{64}})\b",
        release_notes or "",
    )
    return match.group(1).lower() if match and asset_name else ""


class UpdateService:
    """Check for updates and download/apply new versions from GitHub."""

    def __init__(
        self,
        current_version: str,
        owner: str,
        repo: str,
        app_name: str,
        require_published_checksum: bool = False,
    ):
        """Configure the updater for one app.

        ``require_published_checksum`` refuses releases whose notes do not list
        the checksum of the exe. Without it the checksum GitHub computed for the
        asset is sufficient. A published checksum must always match.
        """
        self.current_version = current_version
        self.owner = owner
        self.repo = repo
        # Sanitize app_name for use in file names
        self._app_name = sanitize_app_name(app_name)
        self._require_published_checksum = require_published_checksum

    # ------------------------------------------------------------------
    # Check / download
    # ------------------------------------------------------------------

    def check_for_update(self, token: str = "") -> UpdateCheckResult:
        """Check GitHub for a newer release (typed result)."""
        return _check(
            current_version=self.current_version,
            owner=self.owner,
            repo=self.repo,
            app_name=self._app_name,
            token=token or "",
        )

    def download_update(
        self,
        download_url: str,
        token: str = "",
        progress_callback=None,
    ) -> DownloadResult:
        """Download the update asset to a validated temp file (typed result)."""
        return _download(
            download_url,
            token or "",
            self._app_name,
            progress_callback=progress_callback,
        )

    # ------------------------------------------------------------------
    # Apply / restart / cleanup
    # ------------------------------------------------------------------

    def apply_update(self, path: str, restart: bool = False) -> bool:
        """Validate, stage and launch a SAFE self-replacement.

        With ``restart`` the helper starts the app again after the swap.

        Returns ``True`` only once the detached helper is running. Raises
        :class:`UpdateError` on any preventable failure.
        """
        return _apply(path, restart=restart)

    def restart_app(self) -> None:
        """Exit the app; the detached helper will swap in the new version."""
        os._exit(0)

    @staticmethod
    def clean_old_files(exe_path: str | None = None) -> None:
        """Restore a broken v0.x state, then remove leftover stages."""
        _clean_old_files(exe_path)

    # ------------------------------------------------------------------
    # Unattended flow (used by github_updater.qt.AutoUpdater)
    # ------------------------------------------------------------------

    @staticmethod
    def can_self_update() -> bool:
        """True in a packaged Windows build; there is no exe to swap otherwise."""
        return _current_exe() is not None

    def finish_previous_update(self) -> attempts.UpdateOutcome | None:
        """Confirm a successful start and tidy up; call it once the app runs."""
        exe = _current_exe()
        if exe is None:
            return None
        outcome = attempts.finish(exe, self.current_version)
        if outcome is not None and not outcome.success:
            log = exe.with_name(exe.name + ".update.log")
            try:
                details = log.read_text(encoding="utf-8", errors="replace")
            except OSError:
                details = "no helper log"
            logger.warning("Update to %s failed: %s", outcome.version, details)
        _clean_old_files(exe)
        self._remove_leftover_downloads()
        return outcome

    def find_update(self, token: str = "") -> UpdateCheckResult:
        """Like ``check_for_update``, but only reports updates that can be installed."""
        result = _check(
            current_version=self.current_version,
            owner=self.owner,
            repo=self.repo,
            app_name=self._app_name,
            token=token or "",
        )
        if result.error or not result.has_update:
            return result
        if not result.asset_name.lower().endswith(".exe"):
            # the release exists, but its exe is still being uploaded
            return UpdateCheckResult(latest_version=result.latest_version)
        exe = _current_exe()
        if exe is None:
            return UpdateCheckResult(error="Updates need the packaged application")
        if not attempts.may_attempt(exe, result.latest_version):
            return UpdateCheckResult(
                latest_version=result.latest_version,
                error=f"Version {result.latest_version} could not be installed before",
            )
        try:
            write_probe(exe)
        except UpdateError as exc:
            return UpdateCheckResult(latest_version=result.latest_version, error=str(exc))
        return result

    def fetch_update(
        self, update: UpdateCheckResult, token: str = "", progress_callback=None
    ) -> DownloadResult:
        """Download an update and verify every checksum known for it."""
        published = published_sha256(update.release_notes, update.asset_name)
        if self._require_published_checksum and not published:
            return DownloadResult(error="The release notes do not publish a sha256 checksum")
        expected = {value for value in (update.sha256, published) if value}
        if not expected:
            return DownloadResult(error="The release has no sha256 checksum")
        if len(expected) > 1:
            return DownloadResult(error="The release lists contradicting sha256 checksums")
        return _download(
            update.download_url,
            token or "",
            self._app_name,
            progress_callback=progress_callback,
            sha256=expected.pop(),
        )

    def install_update(self, version: str, path: str, restart: bool) -> None:
        """Hand the verified download to the swap helper; the app must exit next.

        Raises :class:`UpdateError`; the current version is untouched then.
        """
        exe = _current_exe()
        if exe is None:
            raise UpdateError("Updates need the packaged application")
        try:
            attempts.begin(exe, version)
            self.apply_update(path, restart=restart)
        except (OSError, UpdateError) as exc:
            attempts.record_failure(exe, version)
            raise UpdateError(str(exc)) from exc
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _remove_leftover_downloads(self) -> None:
        """Delete downloads that were interrupted by closing the app."""
        limit = time.time() - _LEFTOVER_AGE_SECONDS
        for leftover in Path(tempfile.gettempdir()).glob(temp_prefix(self._app_name) + "*"):
            try:
                if leftover.stat().st_mtime < limit:
                    leftover.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # Pure helpers (kept for back-compat)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_newer(latest: str, current: str) -> bool:
        return is_newer(latest, current)
