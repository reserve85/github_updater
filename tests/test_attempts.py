"""Tests for the bookkeeping that prevents update/restart loops."""

from __future__ import annotations

import pytest

from github_updater import attempts


@pytest.fixture
def exe(tmp_path):
    return tmp_path / "App.exe"


def test_no_previous_update(exe):
    assert attempts.finish(exe, "1.0.0") is None
    assert attempts.may_attempt(exe, "2.0.0")


def test_success_removes_all_traces(exe):
    attempts.record_failure(exe, "2.0.0")
    attempts.begin(exe, "2.0.0")
    assert attempts.finish(exe, "2.0.0") == attempts.UpdateOutcome("2.0.0", True)
    assert list(exe.parent.iterdir()) == []


def test_failure_blocks_only_this_version(exe):
    attempts.begin(exe, "2.0.0")
    assert attempts.finish(exe, "1.0.0") == attempts.UpdateOutcome("2.0.0", False)
    assert not attempts.pending_path(exe).exists()
    assert not attempts.may_attempt(exe, "2.0.0")
    assert attempts.may_attempt(exe, "2.0.1")


def test_retry_after_a_day_but_not_forever(exe, monkeypatch):
    now = attempts.time.time()
    for attempt in range(1, attempts.MAX_ATTEMPTS + 1):
        attempts.record_failure(exe, "2.0.0")
        monkeypatch.setattr(
            attempts.time, "time", lambda n=attempt: now + n * 2 * attempts.RETRY_AFTER_SECONDS
        )
        assert attempts.may_attempt(exe, "2.0.0") is (attempt < attempts.MAX_ATTEMPTS)


def test_damaged_record_does_not_block(exe):
    attempts.failed_path(exe).write_text("{broken", encoding="utf-8")
    assert attempts.may_attempt(exe, "2.0.0")
