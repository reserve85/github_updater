"""Tests for the shared Qt flow; GU_TEST_QT selects PySide6 (default) or PyQt6."""

from __future__ import annotations

import importlib
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip(os.environ.get("GU_TEST_QT", "PySide6") + ".QtWidgets")

from github_updater import DownloadResult, UpdateCheckResult, UpdateError  # noqa: E402

qt = importlib.import_module("github_updater.qt")
UPDATE = UpdateCheckResult(has_update=True, latest_version="2.0.0", asset_name="App.exe")


class FakeService:
    current_version = "1.0.0"

    def __init__(self, update=UPDATE, download=None):
        self.update = update
        self.download = download or DownloadResult(path="dl.exe")
        self.installed = []
        self.install_error = None
        self.checks = 0
        self.gate = lambda: None  # lets a test hold the download

    def can_self_update(self):
        return True

    def finish_previous_update(self):
        return None

    def find_update(self, token):
        self.checks += 1
        if isinstance(self.update, Exception):
            raise self.update
        return self.update

    def fetch_update(self, update, token, progress):
        progress(1, 2)
        self.gate()
        return self.download

    def install_update(self, version, path, restart):
        if self.install_error:
            raise self.install_error
        self.installed.append((version, path, restart))


@pytest.fixture
def app():
    return qt._widgets.QApplication.instance() or qt._widgets.QApplication([])


@pytest.fixture
def make(app, monkeypatch):
    """Create a started updater together with everything it does to the outside."""
    monkeypatch.setattr(qt, "START_DELAY_MS", 0)
    monkeypatch.setattr(qt, "INSTALL_POLL_MS", 1)
    monkeypatch.setattr(qt, "seconds_since_user_input", lambda: 0)
    quits, boxes, updaters = [], [], []
    monkeypatch.setattr(qt._core.QCoreApplication, "quit", lambda *_: quits.append(True))
    monkeypatch.setattr(qt.AutoUpdater, "_force_exit_later", staticmethod(lambda: None))
    monkeypatch.setattr(qt.AutoUpdater, "_show_message", lambda self, text: boxes.append(text))

    def create(service, start=True, **options):
        updater = qt.AutoUpdater(service, **options)
        updater.quits, updater.boxes, updater.messages = quits, boxes, []
        updater.status_changed.connect(updater.messages.append)
        updaters.append(updater)
        if start:
            updater.start()
        return updater

    yield create
    for updater in updaters:
        updater._check_timer.stop()
        updater._install_timer.stop()
        updater._ready_path = ""
        updater._close_dialog()


def pump(app, condition, seconds=5):
    deadline = time.time() + seconds
    while not condition():
        assert time.time() < deadline, "condition not reached"
        app.processEvents()
        time.sleep(0.002)


def settle(app):
    end = time.time() + 0.1
    while time.time() < end:
        app.processEvents()


def test_update_is_installed_without_a_question(app, make):
    service = FakeService()
    updater = make(service)
    pump(app, lambda: updater.quits)
    assert service.installed == [("2.0.0", "dl.exe", True)]
    assert updater.boxes == []
    assert any("50%" in message for message in updater.messages)


def test_progress_window_is_shown_and_closed(app, make):
    service = FakeService()
    held = [True]
    service.gate = lambda: [time.sleep(0.005) for _ in iter(lambda: held[0], False)]
    updater = make(service)
    pump(app, lambda: updater._dialog is not None and updater._dialog.value() == 50)
    held[0] = False
    pump(app, lambda: updater.quits)
    assert updater._dialog is None


def test_continue_in_background_waits_until_idle(app, make, monkeypatch):
    service = FakeService()
    held = [True]
    service.gate = lambda: [time.sleep(0.005) for _ in iter(lambda: held[0], False)]
    updater = make(service)
    pump(app, lambda: updater._dialog is not None)
    updater._dialog.findChild(qt._widgets.QPushButton).click()
    held[0] = False
    pump(app, lambda: updater._ready_path)
    settle(app)
    assert service.installed == []
    monkeypatch.setattr(qt, "seconds_since_user_input", lambda: qt.USER_IDLE_SECONDS)
    pump(app, lambda: updater.quits)
    assert service.installed == [("2.0.0", "dl.exe", True)]


def test_busy_app_is_never_interrupted(app, make, monkeypatch):
    monkeypatch.setattr(qt, "seconds_since_user_input", lambda: float("inf"))
    busy = [True]
    service = FakeService()
    updater = make(service, is_busy=lambda: busy[0])
    pump(app, lambda: updater._ready_path)
    settle(app)
    assert updater._dialog is None
    assert service.installed == []
    busy[0] = False
    pump(app, lambda: updater.quits)


def test_waiting_update_is_installed_when_the_user_quits(app, make):
    service = FakeService()
    updater = make(service, is_busy=lambda: True)
    pump(app, lambda: updater._ready_path)
    updater._install_on_quit()
    updater._install_on_quit()
    assert service.installed == [("2.0.0", "dl.exe", False)]


def test_up_to_date_checks_again_later(app, make):
    service = FakeService(UpdateCheckResult())
    updater = make(service)
    pump(app, lambda: updater._check_timer.isActive() and service.checks)
    assert updater._check_timer.interval() == qt.CHECK_INTERVAL_MS
    assert updater.messages[-1] == "Up to date (v1.0.0)"
    assert updater.boxes == []


@pytest.mark.parametrize("failure", [UpdateCheckResult(error="offline"), OSError("offline")])
def test_failed_check_is_retried_soon(app, make, failure):
    service = FakeService(failure)
    updater = make(service)
    pump(app, lambda: updater._check_timer.isActive() and service.checks)
    assert updater._check_timer.interval() == qt.RETRY_AFTER_ERROR_MS
    assert "offline" in updater.messages[-1]
    assert updater.boxes == []


@pytest.mark.parametrize("install", [False, True])
def test_failures_keep_the_app_running(app, make, install):
    service = FakeService()
    if install:
        service.install_error = UpdateError("broken")
    else:
        service.download = DownloadResult(error="broken")
    updater = make(service)
    pump(app, lambda: updater.messages and "broken" in updater.messages[-1])
    assert updater.quits == []
    assert updater._dialog is None
    assert updater._check_timer.isActive()


def test_missing_token_skips_the_check(app, make):
    service = FakeService()
    updater = make(service, token_required=True)
    pump(app, lambda: updater.messages)
    assert service.checks == 0
    assert "token" in updater.messages[-1]


def test_manual_check_reports_the_result(app, make):
    updater = make(FakeService(UpdateCheckResult()), start=False)
    updater.check_now()
    pump(app, lambda: updater.boxes)
    assert updater.boxes == ["Up to date (v1.0.0)"]


def test_disabled_check_still_confirms_the_previous_update(app, make):
    service = FakeService()
    confirmed = []
    service.finish_previous_update = lambda: confirmed.append(True)
    updater = make(service, start=False)
    updater.start(check=False)
    pump(app, lambda: confirmed)
    settle(app)
    assert service.checks == 0


def test_texts_are_complete_in_every_language():
    english = qt._TEXTS["en"]
    for texts in qt._TEXTS.values():
        assert texts.keys() == english.keys()


def test_language_is_used(app, make):
    updater = make(FakeService(UpdateCheckResult()), language=lambda: "de")
    pump(app, lambda: any("Aktuell" in message for message in updater.messages))
