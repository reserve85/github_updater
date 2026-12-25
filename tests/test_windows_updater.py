"""Tests for github_updater.windows_updater - the SAFE EXE replacement.

Covers validation, staging, exact-CRLF helper files, recovery of a broken
v0.x state, and - on Windows - a REAL ``cmd /c`` swap that proves the batch
actually replaces the exe atomically without leaving only ``.old``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from github_updater import windows_updater as mod
from github_updater.models import UpdateError

on_windows = pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows only")


def _fake_exe(tmp_path: Path, name: str = "GasmeterDownloader.exe") -> Path:
    # > MIN_EXE_SIZE so validate_download passes
    exe = tmp_path / name
    exe.write_bytes(b"MZ" + b"\x00" * (mod.MIN_EXE_SIZE + 100))
    return exe


def _fake_download(tmp_path: Path) -> Path:
    # > MIN_EXE_SIZE so validate_download passes
    download = tmp_path / "update_download.exe"
    download.write_bytes(b"MZ" + b"NEW" * (mod.MIN_EXE_SIZE // 3 + 100))
    return download


class TestValidateDownload:
    def test_missing_raises(self, tmp_path):
        with pytest.raises(UpdateError, match="not found"):
            mod.validate_download(tmp_path / "nope.exe")

    def test_small_raises(self, tmp_path):
        t = tmp_path / "small.exe"
        t.write_bytes(b"MZ")
        with pytest.raises(UpdateError, match="unexpectedly small"):
            mod.validate_download(t)

    def test_not_pe_raises(self, tmp_path):
        t = tmp_path / "bad.exe"
        t.write_bytes(b"\x00" * (mod.MIN_EXE_SIZE + 1))
        with pytest.raises(UpdateError, match="not a valid Windows executable"):
            mod.validate_download(t)

    def test_valid_passes(self, tmp_path):
        t = tmp_path / "ok.exe"
        t.write_bytes(b"MZ" + b"\x00" * mod.MIN_EXE_SIZE)
        mod.validate_download(t)  # no raise


class TestRestoreOldState:
    def test_restores_when_exe_missing(self, tmp_path):
        exe = tmp_path / "app.exe"
        backup = tmp_path / "app.exe.old"
        backup.write_bytes(b"MZ-old-backup")
        mod.restore_old_state(exe)
        assert exe.is_file()
        assert exe.read_bytes() == b"MZ-old-backup"
        assert not backup.exists()

    def test_does_nothing_when_exe_present(self, tmp_path):
        exe = _fake_exe(tmp_path)
        original = exe.read_bytes()
        (tmp_path / "app.exe.old").write_bytes(b"stale")
        mod.restore_old_state(exe)
        assert exe.read_bytes() == original  # untouched

    def test_no_old_no_exe_no_error(self, tmp_path):
        mod.restore_old_state(tmp_path / "missing.exe")


class TestWriteProbe:
    def test_writable_creates_then_removes_probe(self, tmp_path):
        exe = _fake_exe(tmp_path)
        mod.write_probe(exe)
        assert not (tmp_path / "app.exe.write_probe").exists()

    def test_not_writable_raises(self, tmp_path, monkeypatch):
        exe = _fake_exe(tmp_path)

        def deny(_path, _data, **_kw):
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "write_bytes", deny)
        with pytest.raises(UpdateError, match="not writable"):
            mod.write_probe(exe)
class TestSwapBatContent:
    def test_waits_for_pid_and_uses_find(self, tmp_path):
        exe = _fake_exe(tmp_path)
        log = exe.with_name("app.exe.update.log")
        content = mod.swap_bat_content(exe, tmp_path / "app.exe.new", 12345, log)
        assert "PID eq 12345" in content
        assert '| find "12345"' in content
        assert "tasklist" in content

    def test_wait_loop_is_sleep_free_to_beat_fast_reopen(self, tmp_path):
        """The wait loop must NOT sleep between probes.

        Sleep-free probing detects the process exit within ~0.1 s (the
        tasklist|find spawn cost) instead of one full second later, so the
        swap beats an immediately reopened app - the old ``waitfor /t 1``
        between probes is exactly what lost the fast-reopen race.
        """
        exe = _fake_exe(tmp_path)
        log = exe.with_name("app.exe.update.log")
        content = mod.swap_bat_content(exe, tmp_path / "app.exe.new", 12345, log)
        wait_loop = content.split(":postwait")[0]
        assert "waitfor" not in wait_loop
        assert f"gtr {mod.WAIT_FOR_EXIT_PROBES} goto postwait" in wait_loop

    def test_move_retry_uses_fastest_reliable_sleep(self, tmp_path):
        """cmd's smallest reliable sleep is ``waitfor /t 1`` (integer seconds
        only) - the retry backoff must use that value, never 0 or fractions
        which fail rc 1 without delaying.
        """
        exe = _fake_exe(tmp_path, "MeterApp.exe")
        log = tmp_path / "MeterApp.exe.update.log"
        content = mod.swap_bat_content(exe, tmp_path / "MeterApp.exe.new", 1, log)
        assert (
            f"waitfor /t {mod.MOVE_RETRY_WAIT_SECONDS} GithubUpdater{os.getpid()}"
            in content
        )
        assert "waitfor /t 0" not in content

    def test_moves_staged_to_exe(self, tmp_path):
        exe = _fake_exe(tmp_path, "MeterApp.exe")
        staged = tmp_path / "MeterApp.exe.new"
        log = tmp_path / "MeterApp.exe.update.log"
        content = mod.swap_bat_content(exe, staged, 1, log)
        assert 'move /y "%GU_STAGED%" "%GU_EXE%"' in content

    def test_success_marks_complete_and_deletes_staged(self, tmp_path):
        exe = _fake_exe(tmp_path)
        log = exe.with_name("app.exe.update.log")
        content = mod.swap_bat_content(exe, tmp_path / "app.exe.new", 1, log)
        assert "Update complete." in content
        assert 'del /q "%GU_STAGED%" >nul 2>&1' in content

    def test_failure_is_logged_and_never_waits_for_a_key(self, tmp_path):
        exe = _fake_exe(tmp_path)
        log = exe.with_name("app.exe.update.log")
        content = mod.swap_bat_content(exe, tmp_path / "app.exe.new", 1, log)
        assert "UPDATE FAILED" in content
        assert "your current version is still in place" in content
        assert 'set "LOG=%GU_LOG%"' in content
        assert "pause" not in content  # the helper is invisible, nobody could press a key

    def test_no_five_second_close_and_detached_self_delete(self, tmp_path):
        exe = _fake_exe(tmp_path)
        log = exe.with_name("app.exe.update.log")
        content = mod.swap_bat_content(exe, tmp_path / "app.exe.new", 1, log)
        assert "waitfor /t 5" not in content
        # the batch must NOT delay the success-path close...
        assert "Update complete" in content
        # ...and self-deleting "%~f0" must run detached so cmd exits 0 cleanly
        assert 'start "" /b cmd /c "del /q ""%~f0""' in content

    def test_exact_crlf_no_double_cr(self, tmp_path):
        exe = _fake_exe(tmp_path)
        log = exe.with_name("app.exe.update.log")
        content = mod.swap_bat_content(exe, tmp_path / "app.exe.new", 1, log)
        raw = content.encode("utf-8")
        assert b"\r\r\n" not in raw, "strict CRLF - \\r\\r\\n breaks cmd/VBScript"
        body = raw.replace(b"\r\n", b"")
        assert b"\r" not in body and b"\n" not in body


class TestSleepLine:
    def test_positive_seconds_emits_waitfor(self):
        assert (
            mod._sleep_line(1)
            == f"waitfor /t 1 GithubUpdater{os.getpid()} >nul 2>&1"
        )

    def test_zero_emits_noop_rem(self):
        assert mod._sleep_line(0) == "rem no wait between retries"
        assert "waitfor" not in mod._sleep_line(0)

    def test_fractional_emits_noop_rem(self):
        # cmd rejects `waitfor /t 0.5` (rc 1, no delay) - the helper must
        # never emit that silently-broken line for a sub-second value.
        assert mod._sleep_line(0.5) == "rem no wait between retries"
        assert "waitfor" not in mod._sleep_line(0.5)

    def test_line_is_pure_ascii(self):
        assert mod._sleep_line(5).isascii()


class TestUnicodeInstallPath:
    """Regression for the v1.2.0 bug: a non-ASCII install path (the real
    'C:\\...\\Gaszähler\\...') must never be embedded in the .bat. cmd.exe
    decodes batch files with the OEM codepage, so the UTF-8 bytes were read as
    mojibake and every path/redirect broke silently. Paths ride env vars now,
    so the batch stays pure ASCII on every machine.
    """

    def test_batch_is_pure_ascii_for_unicode_paths(self, tmp_path):
        app_dir = tmp_path / "Gaszähler"
        app_dir.mkdir()
        exe = app_dir / "GasmeterDownloader.exe"
        log = exe.with_name(exe.name + ".update.log")
        content = mod.swap_bat_content(exe, exe.with_name(exe.name + ".new"), 1, log)
        assert content.isascii(), "the .bat must never contain non-ASCII bytes"
        assert "Gaszähler" not in content
        for token in ("%GU_EXE%", "%GU_STAGED%", "%GU_LOG%"):
            assert token in content

    def test_batch_bytes_refuses_non_ascii(self):
        with pytest.raises(UpdateError, match="not ASCII"):
            mod._batch_bytes('set "X=Gaszähler"\r\n')


class TestLauncherBatch:
    def test_launch_uses_cmd_c_and_no_window(self, tmp_path):
        batch = tmp_path / "app_update.bat"
        batch.write_bytes(b"@echo off\r\n")
        with mock.patch("github_updater.windows_updater.subprocess.Popen") as popen:
            ok = mod.launch_helper(batch)
        assert ok is True
        popen.assert_called_once()
        args = popen.call_args[0][0]
        assert args[0].lower() == "cmd.exe" or args[0] == "cmd"
        assert args[1] == "/c"
        assert args[2].endswith("app_update.bat")
        kw = popen.call_args.kwargs
        assert kw.get("creationflags") == mod.CREATE_NO_WINDOW

    def test_launch_passes_swap_env_vars(self, tmp_path):
        batch = tmp_path / "app_update.bat"
        batch.write_bytes(b"@echo off\r\n")
        env = {
            mod.ENV_EXE: str(tmp_path / "MeterApp.exe"),
            mod.ENV_STAGED: str(tmp_path / "MeterApp.exe.new"),
            mod.ENV_LOG: str(tmp_path / "MeterApp.exe.update.log"),
        }
        with mock.patch("github_updater.windows_updater.subprocess.Popen") as popen:
            ok = mod.launch_helper(batch, env=env)
        assert ok is True
        passed = popen.call_args.kwargs["env"]
        for key, value in env.items():
            assert passed[key] == value

    def test_launch_failure_raises(self, tmp_path):
        batch = tmp_path / "app_update.bat"
        with mock.patch(
            "github_updater.windows_updater.subprocess.Popen",
            side_effect=OSError("boom"),
        ):
            with pytest.raises(UpdateError, match="Could not launch"):
                mod.launch_helper(batch)
class TestApplyUpdate:
    def test_not_frozen_raises(self, tmp_path):
        with mock.patch.object(mod, "_current_exe", return_value=None):
            with pytest.raises(UpdateError, match="packaged"):
                mod.apply_update(str(_fake_download(tmp_path)))

    def test_missing_download_raises(self, tmp_path):
        exe = _fake_exe(tmp_path)
        with mock.patch.object(mod, "_current_exe", return_value=exe):
            with pytest.raises(UpdateError, match="not found"):
                mod.apply_update(str(tmp_path / "missing.exe"))

    def test_validation_failure_leaves_exe_and_no_stage(self, tmp_path):
        exe = _fake_exe(tmp_path)
        tiny = tmp_path / "tiny.exe"
        tiny.write_bytes(b"MZ")
        with mock.patch.object(mod, "_current_exe", return_value=exe):
            with pytest.raises(UpdateError, match="unexpectedly small"):
                mod.apply_update(str(tiny))
        assert exe.is_file()
        assert not (tmp_path / "GasmeterDownloader.exe.new").exists()

    def test_stages_new_and_launches_without_touching_exe(self, tmp_path):
        exe = _fake_exe(tmp_path)
        original = exe.read_bytes()
        download = _fake_download(tmp_path)
        with (
            mock.patch.object(mod, "_current_exe", return_value=exe),
            mock.patch.object(mod, "launch_helper", return_value=True) as launch,
        ):
            ok = mod.apply_update(str(download))
        assert ok is True
        launch.assert_called_once()
        env = launch.call_args.kwargs.get("env")
        assert env[mod.ENV_EXE] == str(exe)
        assert env[mod.ENV_STAGED] == str(tmp_path / "GasmeterDownloader.exe.new")
        assert env[mod.ENV_LOG] == str(tmp_path / "GasmeterDownloader.exe.update.log")
        staged = tmp_path / "GasmeterDownloader.exe.new"
        assert staged.is_file()
        assert exe.read_bytes() == original  # original never renamed/removed
        assert not (tmp_path / "GasmeterDownloader.exe.old").exists()
        assert staged.parent == exe.parent  # same volume

    def test_write_probe_failure_aborts_before_staging(self, tmp_path):
        exe = _fake_exe(tmp_path)
        download = _fake_download(tmp_path)
        with (
            mock.patch.object(mod, "_current_exe", return_value=exe),
            mock.patch.object(mod, "write_probe", side_effect=UpdateError("not writable")),
        ):
            with pytest.raises(UpdateError, match="not writable"):
                mod.apply_update(str(download))
        assert not (tmp_path / "GasmeterDownloader.exe.new").exists()

    def test_launch_failure_cleans_staged_and_raises(self, tmp_path):
        exe = _fake_exe(tmp_path)
        download = _fake_download(tmp_path)
        with (
            mock.patch.object(mod, "_current_exe", return_value=exe),
            mock.patch.object(mod, "launch_helper", return_value=False),
        ):
            with pytest.raises(UpdateError, match="Could not launch"):
                mod.apply_update(str(download))
        assert not (tmp_path / "GasmeterDownloader.exe.new").exists()
        assert exe.is_file()


class TestCleanOldFiles:
    def test_removes_old_new_and_log(self, tmp_path):
        exe = _fake_exe(tmp_path)  # GasmeterDownloader.exe
        (tmp_path / "GasmeterDownloader.exe.old").write_bytes(b"x")
        (tmp_path / "GasmeterDownloader.exe.new").write_bytes(b"y")
        (tmp_path / "GasmeterDownloader.exe.update.log").write_bytes(b"log")
        mod.clean_old_files(str(exe))
        assert not (tmp_path / "GasmeterDownloader.exe.old").exists()
        assert not (tmp_path / "GasmeterDownloader.exe.new").exists()
        assert not (tmp_path / "GasmeterDownloader.exe.update.log").exists()
        assert exe.is_file()

    def test_restores_when_exe_missing(self, tmp_path):
        exe = tmp_path / "app.exe"
        (tmp_path / "app.exe.old").write_bytes(b"MZ-old")
        mod.clean_old_files(str(exe))
        assert exe.is_file()
        assert exe.read_bytes() == b"MZ-old"

    def test_no_frozen_uses_current_exe(self, monkeypatch, tmp_path):
        exe = _fake_exe(tmp_path)  # GasmeterDownloader.exe
        (tmp_path / "GasmeterDownloader.exe.old").write_bytes(b"x")
        monkeypatch.setattr("sys.frozen", True, raising=False)
        monkeypatch.setattr("sys.executable", str(exe))
        mod.clean_old_files()
        assert not (tmp_path / "GasmeterDownloader.exe.old").exists()

    def test_empty_path_no_error(self):
        mod.clean_old_files("")


@on_windows
class TestRealCmdSwap:
    def test_batch_replaces_exe_via_cmd(self, tmp_path):
        """The generated batch actually swaps staged .new over the exe via cmd."""
        exe = _fake_exe(tmp_path, "RealApp.exe")
        original = exe.read_bytes()
        staged = tmp_path / "RealApp.exe.new"
        staged.write_bytes(b"MZ" + b"NEWDATA" * 2000)
        log = tmp_path / "RealApp.exe.update.log"

        DEAD_PID = 999_999_999  # no such process -> wait loop exits immediately
        content = mod.swap_bat_content(exe, staged, DEAD_PID, log)
        assert content.isascii()  # the v1.2.1 guarantee: batch stays ASCII
        batch = tmp_path / "swap_test.bat"
        batch.write_bytes(content.encode("ascii"))
        env = {**os.environ, **mod._swap_env(exe, staged, log)}

        proc = subprocess.run(
            ["cmd", "/c", str(batch)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert proc.returncode == 0, f"batch failed: {proc.stdout} {proc.stderr}"
        assert exe.read_bytes() != original
        assert exe.read_bytes()[:2] == b"MZ"
        assert not staged.exists()  # staged cleanup
        assert log.is_file()
        assert "Update complete" in log.read_text()

    def test_failure_leaves_original_intact(self, tmp_path, monkeypatch):
        """If the staged file is missing, the ORIGINAL exe stays in place."""
        # speed up the retry loop for the test (no backoff between retries)
        monkeypatch.setattr(mod, "MOVE_RETRIES", 2)
        monkeypatch.setattr(mod, "MOVE_RETRY_WAIT_SECONDS", 0)
        exe = _fake_exe(tmp_path, "KeepApp.exe")
        original = exe.read_bytes()
        staged = tmp_path / "KeepApp.exe.new"  # deliberately not created
        log = tmp_path / "KeepApp.exe.update.log"
        DEAD_PID = 999_999_999
        content = mod.swap_bat_content(exe, staged, DEAD_PID, log)
        batch = tmp_path / "keep_fail.bat"
        batch.write_bytes(content.encode("ascii"))
        env = {**os.environ, **mod._swap_env(exe, staged, log)}

        subprocess.run(
            ["cmd", "/c", str(batch)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert exe.read_bytes() == original  # never renamed/removed
        assert log.is_file()
        assert "UPDATE FAILED" in log.read_text()

    def test_batch_swaps_inside_non_ascii_folder(self, tmp_path):
        """Exact Gasmeter-Downloader scenario: the install folder is 'Gaszähler'.

        A UTF-8-written batch with the literal path used to be mis-decoded by
        cmd's OEM codepage and the move silently failed. With the ASCII batch +
        env vars, the real ``cmd /c`` must swap ``.new`` over the exe.
        """
        app_dir = tmp_path / "Gaszähler"
        app_dir.mkdir()
        exe = _fake_exe(app_dir)
        original = exe.read_bytes()
        staged = app_dir / "GasmeterDownloader.exe.new"
        staged.write_bytes(b"MZ" + b"NEWDATA" * 2000)
        log = app_dir / "GasmeterDownloader.exe.update.log"

        DEAD_PID = 999_999_999
        content = mod.swap_bat_content(exe, staged, DEAD_PID, log)
        assert content.isascii(), "the fix: no non-ASCII bytes in the batch"
        batch = tmp_path / "swap_unicode.bat"
        batch.write_bytes(content.encode("ascii"))
        env = {**os.environ, **mod._swap_env(exe, staged, log)}

        proc = subprocess.run(
            ["cmd", "/c", str(batch)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert proc.returncode == 0, f"batch failed: {proc.stdout} {proc.stderr}"
        assert exe.read_bytes() != original  # replaced by the staged content
        assert exe.read_bytes()[:2] == b"MZ"
        assert not staged.exists()
        assert log.is_file()
        assert "Update complete" in log.read_text()


class TestApplyRecovery:
    def test_apply_restores_broken_old_state_first(self, tmp_path):
        """A leftover .old with no exe (v0.x crash) must be restored up front."""
        exe = tmp_path / "app.exe"  # not present yet
        (tmp_path / "app.exe.old").write_bytes(b"MZ-old-backup")
        download = _fake_download(tmp_path)
        with (
            mock.patch.object(mod, "_current_exe", return_value=exe),
            mock.patch.object(mod, "launch_helper", return_value=True),
        ):
            ok = mod.apply_update(str(download))
        assert ok is True
        assert exe.is_file()  # restored backup present again
        assert not (tmp_path / "app.exe.old").exists()


@on_windows
class TestCleanChildEnv:
    def test_removes_traces_of_the_running_bundle(self, monkeypatch):
        bundle = r"C:\Temp\_MEI123"
        monkeypatch.setattr("sys._MEIPASS", bundle, raising=False)
        monkeypatch.setenv("_PYI_ARCHIVE_FILE", "x")
        monkeypatch.setenv("_MEIPASS2", bundle)
        monkeypatch.setenv("QT_PLUGIN_PATH", bundle + r"\PySide6\plugins")
        monkeypatch.setenv("PATH", os.pathsep.join([bundle, r"C:\Windows"]))
        env = mod._clean_child_env()
        assert "_PYI_ARCHIVE_FILE" not in env
        assert "_MEIPASS2" not in env
        assert "QT_PLUGIN_PATH" not in env
        assert env["PATH"] == r"C:\Windows"
        assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


@on_windows
class TestRealRestart:
    """The helper restarts the app and rolls back a version that does not run."""

    SYSTEM = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"

    def _run(self, tmp_path, monkeypatch, *, staged_exists=True, confirm=False):
        monkeypatch.setattr(mod, "START_GRACE_SECONDS", 1)
        monkeypatch.setattr(mod, "MOVE_RETRIES", 2)
        monkeypatch.setattr(mod, "MOVE_RETRY_WAIT_SECONDS", 0)
        folder = tmp_path / "Gaszähler (x86) & Co"
        folder.mkdir()
        exe = folder / "App.exe"
        old = (self.SYSTEM / "hostname.exe").read_bytes()
        new = (self.SYSTEM / "whoami.exe").read_bytes()
        exe.write_bytes(old)
        staged = folder / "App.exe.new"
        if staged_exists:
            staged.write_bytes(new)
        log = folder / "App.exe.update.log"
        pending = folder / "App.exe.update.pending"
        if not confirm:  # a running new version would delete it
            pending.write_text("2.0.0")
        batch = tmp_path / "restart.bat"
        content = mod.swap_bat_content(exe, staged, 999_999_999, log, restart=True)
        batch.write_bytes(mod._batch_bytes(content))
        subprocess.run(
            ["cmd", "/c", str(batch)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            env={**os.environ, **mod._swap_env(exe, staged, log)},
        )
        return exe.read_bytes(), old, new, log.read_text(errors="replace")

    def test_confirmed_version_stays(self, tmp_path, monkeypatch):
        current, _, new, log = self._run(tmp_path, monkeypatch, confirm=True)
        assert current == new
        assert "ROLLED BACK" not in log

    def test_version_that_never_reports_is_rolled_back(self, tmp_path, monkeypatch):
        current, old, _, log = self._run(tmp_path, monkeypatch)
        assert current == old
        assert "ROLLED BACK" in log

    def test_failed_swap_keeps_the_old_version(self, tmp_path, monkeypatch):
        current, old, _, log = self._run(tmp_path, monkeypatch, staged_exists=False)
        assert current == old
        assert "UPDATE FAILED" in log


@on_windows
def test_parallel_helpers_do_not_shorten_each_others_waits(monkeypatch):
    """Two apps may update at the same time; every wait must last its second."""
    import time

    lines = []
    for pid in (111, 222):
        monkeypatch.setattr(mod.os, "getpid", lambda value=pid: value)
        lines.append(mod._sleep_line(1).split(" >nul")[0])
    started = time.time()
    first = subprocess.Popen(lines[0], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    second = subprocess.Popen(lines[1], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    second.wait()
    assert time.time() - started > 0.8
    first.wait()
