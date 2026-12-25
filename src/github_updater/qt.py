"""Unattended updates for Qt apps (PySide6 or PyQt6) - the same in every app.

``AutoUpdater`` runs the whole flow without asking: it checks shortly after the
start and then every few hours, downloads in the background, installs, closes the
app and lets the swap helper start the new version.

Work is never interrupted:

* Right after the start a small window shows the download, so nobody begins work
  that the restart would discard. "Continue in background" dismisses it.
* Otherwise the update waits until the app is not busy, no dialog is open and
  nobody has used the computer for a few minutes.
* An update that is still waiting is installed when the user closes the app.

Usage::

    self._updater = AutoUpdater(service, self, is_busy=self._is_busy)
    self._updater.status_changed.connect(self.statusBar().showMessage)
    self._updater.start()

The Qt binding is the one the app has already imported. It is loaded dynamically
so PyInstaller never bundles a second binding.
"""

from __future__ import annotations

import ctypes
import importlib
import logging
import os
import sys
import threading
from collections.abc import Callable

from github_updater.models import DownloadResult, UpdateCheckResult, UpdateError
from github_updater.update_service import UpdateService

__all__ = ["AutoUpdater"]

logger = logging.getLogger(__name__)


def _load_binding():
    names = ("PySide6", "PyQt6")
    loaded = [name for name in names if f"{name}.QtCore" in sys.modules]
    for name in loaded or names:
        try:
            core = importlib.import_module(f"{name}.QtCore")
            widgets = importlib.import_module(f"{name}.QtWidgets")
        except ImportError:
            continue
        return core, widgets, getattr(core, "Signal", None) or core.pyqtSignal
    raise ImportError("github_updater.qt needs PySide6 or PyQt6")


_core, _widgets, _Signal = _load_binding()

START_DELAY_MS = 1_000
CHECK_INTERVAL_MS = 4 * 60 * 60 * 1_000
RETRY_AFTER_ERROR_MS = 5 * 60 * 1_000
INSTALL_POLL_MS = 15_000
USER_IDLE_SECONDS = 5 * 60
#: the app gets this long to shut down before the process is ended
FORCE_EXIT_SECONDS = 15

_TEXTS = {
    "en": {
        "title": "Update",
        "checking": "Checking for updates...",
        "up_to_date": "Up to date (v{current})",
        "check_failed": "Update check failed: {error}",
        "no_token": "No GitHub token configured - update check skipped",
        "downloading": "Downloading update v{version}... {percent}%",
        "dialog": "Version {version} is being installed.\n"
        "The application restarts automatically.\n\nDownloading... {percent}%",
        "background": "Continue in background",
        "download_failed": "Update download failed: {error}",
        "waiting": "Update v{version} is ready and will be installed when the application is idle",
        "restarting": "Installing update v{version}, restarting...",
        "install_failed": "Update could not be installed: {error}",
        "updated": "Updated to v{version}",
        "update_failed": "Update to v{version} failed, the previous version was kept",
        "busy": "Another task is still running. The update will be installed afterwards.",
    },
    "de": {
        "title": "Update",
        "checking": "Suche nach Updates...",
        "up_to_date": "Aktuell (v{current})",
        "check_failed": "Update-Prüfung fehlgeschlagen: {error}",
        "no_token": "Kein GitHub-Token hinterlegt - Update-Prüfung übersprungen",
        "downloading": "Update v{version} wird geladen... {percent}%",
        "dialog": "Version {version} wird installiert.\n"
        "Die Anwendung startet danach automatisch neu.\n\nDownload... {percent}%",
        "background": "Im Hintergrund fortsetzen",
        "download_failed": "Update-Download fehlgeschlagen: {error}",
        "waiting": "Update v{version} ist bereit und wird installiert, "
        "sobald die Anwendung nicht benutzt wird",
        "restarting": "Update v{version} wird installiert, Neustart...",
        "install_failed": "Update konnte nicht installiert werden: {error}",
        "updated": "Auf v{version} aktualisiert",
        "update_failed": "Update auf v{version} fehlgeschlagen, die bisherige Version bleibt",
        "busy": "Es läuft noch ein Vorgang. Das Update wird danach installiert.",
    },
}


def seconds_since_user_input() -> float:
    """Time since the last keyboard or mouse input on this computer."""
    if sys.platform != "win32":
        return float("inf")

    class LastInputInfo(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LastInputInfo(ctypes.sizeof(LastInputInfo), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    # both values are 32 bit milliseconds since boot and wrap around together
    elapsed = (ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    return elapsed / 1000


class AutoUpdater(_core.QObject):
    """Checks, downloads, installs and restarts without user interaction."""

    #: every status text including the download progress, for the status bar
    status_changed = _Signal(str)
    #: completed steps and errors only, for the app's own log
    logged = _Signal(str)

    _check_done = _Signal(object)
    _download_progress = _Signal(int)
    _download_done = _Signal(object)

    def __init__(
        self,
        service: UpdateService,
        window=None,
        *,
        is_busy: Callable[[], bool] = lambda: False,
        token: Callable[[], str] = lambda: "",
        token_required: bool = False,
        language: Callable[[], str] = lambda: "en",
    ):
        """Create the updater; nothing happens before :meth:`start`.

        Args:
            service: The app's configured update service.
            window: Main window, parent of the progress window.
            is_busy: True while a restart would interrupt or discard work.
            token: Supplies the current GitHub token.
            token_required: Skip the check without a token (private repository).
            language: Supplies the current language, ``"en"`` or ``"de"``.
        """
        super().__init__(window)
        self._service = service
        self._window = window
        self._is_busy = is_busy
        self._token = token
        self._token_required = token_required
        self._language = language

        self._running = False  # a check or download is in progress
        self._foreground = False  # the user is watching the progress window
        self._manual = False  # the user asked for this check
        self._update: UpdateCheckResult | None = None
        self._ready_path = ""  # verified download that waits for installation
        self._dialog = None

        self._check_timer = self._single_shot_timer(self._scheduled_check)
        self._install_timer = self._single_shot_timer(self._install_when_idle)

        queued = _core.Qt.ConnectionType.QueuedConnection
        self._check_done.connect(self._on_check_done, queued)
        self._download_progress.connect(self._on_download_progress, queued)
        self._download_done.connect(self._on_download_done, queued)

    # -- public API ----------------------------------------------------------

    def start(self, check: bool = True) -> None:
        """Confirm the previous update and - with ``check`` - look for new ones."""
        if not self._service.can_self_update():
            return
        _core.QCoreApplication.instance().aboutToQuit.connect(self._install_on_quit)
        _core.QTimer.singleShot(0, self._finish_previous_update)
        if check:
            self._foreground = True
            self._check_timer.start(START_DELAY_MS)

    def check_now(self) -> None:
        """Check because the user asked for it; always reports the result."""
        if not self._service.can_self_update():
            self._show_message(self._text("check_failed", error="packaged application only"))
        elif self._ready_path:
            self._manual = self._foreground = True
            self._install_or_wait()
        elif not self._running:
            self._manual = self._foreground = True
            self._check()
        elif self._update is not None and self._dialog is None:
            self._foreground = True
            self._show_dialog()

    # -- check ---------------------------------------------------------------

    def _finish_previous_update(self) -> None:
        outcome = self._service.finish_previous_update()
        if outcome is not None:
            key = "updated" if outcome.success else "update_failed"
            self._report(self._text(key, version=outcome.version))

    def _scheduled_check(self) -> None:
        if not self._running and not self._ready_path:
            self._check()

    def _check(self) -> None:
        self._check_timer.stop()
        token = self._token() or ""
        if self._token_required and not token:
            self._finish_check(self._text("no_token"), CHECK_INTERVAL_MS)
            return
        self._running = True
        if self._foreground:
            self._report(self._text("checking"))
        self._in_thread(
            lambda: self._service.find_update(token), self._check_done, UpdateCheckResult
        )

    def _on_check_done(self, result: UpdateCheckResult) -> None:
        if result.error:
            self._finish_check(
                self._text("check_failed", error=result.error), RETRY_AFTER_ERROR_MS
            )
            return
        if not result.has_update:
            current = self._service.current_version
            self._finish_check(self._text("up_to_date", current=current), CHECK_INTERVAL_MS)
            return

        self._update = result
        if self._foreground and self._may_interrupt():
            self._show_dialog()
        else:
            self._foreground = False
        self._on_download_progress(0)
        token = self._token() or ""
        self._in_thread(
            lambda: self._service.fetch_update(result, token, self._report_download()),
            self._download_done,
            DownloadResult,
        )

    def _finish_check(self, message: str, next_check_ms: int) -> None:
        """End the current run without an update."""
        manual = self._manual
        # silent background checks do not overwrite what the app shows
        if self._foreground or self._update is not None:
            self._report(message)
        else:
            self._log(message)
        self._running = self._manual = self._foreground = False
        self._update = None
        self._close_dialog()
        self._check_timer.start(next_check_ms)
        if manual:
            self._show_message(message)

    # -- download ------------------------------------------------------------

    def _report_download(self) -> Callable[[int, int], None]:
        """Progress callback for the worker thread; emits each percent once."""
        last = -1

        def on_progress(done: int, total: int) -> None:
            nonlocal last
            percent = done * 100 // total
            if percent != last:
                last = percent
                self._download_progress.emit(percent)

        return on_progress

    def _on_download_progress(self, percent: int) -> None:
        if self._update is None:
            return
        version = self._update.latest_version
        self.status_changed.emit(self._text("downloading", version=version, percent=percent))
        if self._dialog is not None:
            self._dialog.setLabelText(self._text("dialog", version=version, percent=percent))
            self._dialog.setValue(percent)

    def _on_download_done(self, result: DownloadResult) -> None:
        if result.error or not result.path:
            self._finish_check(
                self._text("download_failed", error=result.error), RETRY_AFTER_ERROR_MS
            )
            return
        self._running = False
        self._ready_path = result.path
        self._install_or_wait()

    # -- install -------------------------------------------------------------

    def _install_or_wait(self) -> None:
        manual, self._manual = self._manual, False
        foreground, self._foreground = self._foreground, False
        self._close_dialog()
        if foreground and self._may_interrupt():
            self._install(restart=True)
            return
        self._report(self._text("waiting", version=self._update.latest_version))
        self._install_timer.start(INSTALL_POLL_MS)
        if manual:
            self._show_message(self._text("busy"))

    def _install_when_idle(self) -> None:
        if self._may_interrupt() and seconds_since_user_input() >= USER_IDLE_SECONDS:
            self._install(restart=True)
        else:
            self._install_timer.start(INSTALL_POLL_MS)

    def _may_interrupt(self) -> bool:
        app = _widgets.QApplication
        return (
            app.activeModalWidget() is None and app.activePopupWidget() is None
        ) and not self._is_busy()

    def _install_on_quit(self) -> None:
        if self._ready_path:
            self._install(restart=False)

    def _install(self, restart: bool) -> None:
        version, path = self._update.latest_version, self._ready_path
        self._install_timer.stop()
        self._ready_path = ""
        try:
            self._service.install_update(version, path, restart)
        except UpdateError as exc:
            self._finish_check(self._text("install_failed", error=exc), CHECK_INTERVAL_MS)
            return
        if restart:
            self._report(self._text("restarting", version=version))
            self._force_exit_later()
            _core.QCoreApplication.quit()

    @staticmethod
    def _force_exit_later() -> None:
        """The helper waits for this process, so it must not hang on shutdown."""
        timer = threading.Timer(FORCE_EXIT_SECONDS, os._exit, args=(0,))
        timer.daemon = True
        timer.start()

    # -- helpers -------------------------------------------------------------

    def _single_shot_timer(self, slot):
        timer = _core.QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(slot)
        return timer

    @staticmethod
    def _in_thread(work: Callable[[], object], done, result_type: type) -> None:
        def run() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - never leave the updater stuck
                logger.exception("Update step failed")
                result = result_type(error=str(exc) or type(exc).__name__)
            try:
                done.emit(result)
            except RuntimeError:
                pass  # the app was closed meanwhile

        threading.Thread(target=run, name="github-updater", daemon=True).start()

    def _text(self, key: str, **values: object) -> str:
        texts = _TEXTS.get(self._language(), _TEXTS["en"])
        return texts[key].format(**values)

    def _log(self, message: str) -> None:
        logger.info(message)
        self.logged.emit(message)

    def _report(self, message: str) -> None:
        self._log(message)
        self.status_changed.emit(message)

    def _show_message(self, message: str) -> None:
        _widgets.QMessageBox.information(self._window, self._text("title"), message)

    def _show_dialog(self) -> None:
        version = self._update.latest_version
        dialog = _widgets.QProgressDialog(
            self._text("dialog", version=version, percent=0),
            self._text("background"),
            0,
            100,
            self._window,
        )
        dialog.setWindowTitle(self._text("title"))
        dialog.setWindowModality(_core.Qt.WindowModality.WindowModal)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setMinimumDuration(0)
        dialog.canceled.connect(self._continue_in_background)
        self._dialog = dialog
        dialog.show()

    def _continue_in_background(self) -> None:
        self._foreground = False
        self._close_dialog()

    def _close_dialog(self) -> None:
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.canceled.disconnect(self._continue_in_background)
            dialog.close()
            dialog.deleteLater()
