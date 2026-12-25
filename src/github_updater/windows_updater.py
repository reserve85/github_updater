"""Windows EXE self-replacement with a stage-first, atomic-swap design.

The previous implementation renamed the running exe to ``.exe.old`` before the
new file was in place and hid every batch error behind ``>nul 2>&1`` - a failed
copy then left the user with ``.exe.old`` and no executable. This module fixes
that by:

* validating the download (size + ``MZ`` header) before touching anything,
* auto-restoring a broken v0.x state (only ``.exe.old`` present),
* proving the app folder is writable, then staging the new exe as ``<exe>.new``
  on the same volume,
* launching a detached helper that waits for the process to exit and retries
  the atomic ``move`` until the file lock clears; the ORIGINAL exe is only
  ever overwritten by the finished new file,
* writing an exact-CRLF ``.bat`` (text mode produced ``\\r\\r\\n`` which broke
  the launcher) launched hidden via ``cmd /c`` - no VBScript, no ``wscript``
  - plus a real ``.update.log``,
* keeping that ``.bat`` **100% ASCII**: ``cmd.exe`` decodes batch files with the
  OEM codepage, so a UTF-8-written batch mangles any non-ASCII install path
  (e.g. ``Gaszähler``) and every path/redirect silently breaks (v1.2.0 bug). The
  swap paths travel through environment variables (UTF-16 end-to-end), never
  through the file's bytes,
* optionally starting the new version (``restart=True``). The helper then keeps
  the previous exe as ``<exe>.old`` until the new version reports that it runs
  (see :mod:`github_updater.attempts`), and puts it back if it does not.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from github_updater.attempts import pending_path
from github_updater.models import UpdateError

#: Windows-only creation flag (0 on other platforms so the module imports/tests).
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: env vars carrying the swap paths into the helper batch. The batch file itself
#: stays 100% ASCII: cmd.exe decodes .bat files with the OEM codepage (e.g.
#: chcp 437), so a batch containing a non-ASCII install path - as UTF-8 bytes -
#: is mis-decoded and every path/redirect in it silently breaks (the v1.2.0 bug).
#: Env vars are the exception: CreateProcess passes them as UTF-16 and cmd
#: expands them in memory, so any Unicode path works on any machine regardless
#: of console codepage.
ENV_EXE = "GU_EXE"
ENV_STAGED = "GU_STAGED"
ENV_LOG = "GU_LOG"
ENV_BACKUP = "GU_BACKUP"
ENV_PENDING = "GU_PENDING"
ENV_CWD = "GU_CWD"

#: a real packaged exe is many MB; anything near-zero is a failed download
MIN_EXE_SIZE = 1_000_000
#: retries for the atomic move after the process exits; the total backoff is
#: MOVE_RETRIES * MOVE_RETRY_WAIT_SECONDS (= 30 s worst case), so the helper
#: survives multi-second transient locks (anti-virus scans, Windows teardown).
MOVE_RETRIES = 30
#: gap between move retries. cmd.exe has no reliable sub-second sleep - the
#: ``waitfor /t`` timer accepts integer seconds only (0 and fractions exit
#: rc 1 without delaying) - so 1 s is the fastest safe backoff that still
#: copes with several-second locks. (Was 2 s; halved in the fast-reopen fix.)
MOVE_RETRY_WAIT_SECONDS = 1
#: how many probes the sleep-free wait-for-exit loop runs before giving up.
#: Each ``tasklist | find`` iteration already pays ~0.1-0.15 s to spawn the
#: two child processes, so 300 probes is a ~30-45 s wall-clock budget (parity
#: with the historic 30 s cap). Because the loop never sleeps, a normal
#: restart (``os._exit``) is detected within ~0.1 s - far faster than a human
#: can reopen the app, which is what made the old 1 s polling lose that race.
WAIT_FOR_EXIT_PROBES = 300
#: how long (seconds) the helper watches a restarted version. It only rolls back
#: while the exe is unlocked, i.e. when the new version is no longer running.
START_WATCH_SECONDS = 900
#: head start for the new process before the first rollback attempt
START_GRACE_SECONDS = 5


def _current_exe() -> Path | None:
    """The running ``.exe`` in a frozen build, else ``None``."""
    if not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable).resolve()
    if exe.suffix.lower() == ".exe" and exe.is_file():
        return exe
    return None


def validate_download(path: Path) -> None:
    """Raise :class:`UpdateError` for obviously broken downloads."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise UpdateError(f"Downloaded file not found: {path}") from exc
    if size < MIN_EXE_SIZE:
        raise UpdateError(
            f"Downloaded file is unexpectedly small ({size} bytes) - refusing to apply"
        )
    with path.open("rb") as fh:
        if fh.read(2) != b"MZ":
            raise UpdateError("Downloaded file is not a valid Windows executable")


def restore_old_state(exe: Path) -> None:
    """If a legacy updater left ``<exe>.old`` and the exe is missing, restore it."""
    backup = exe.with_name(exe.name + ".old")
    if not exe.is_file() and backup.is_file():
        try:
            backup.replace(exe)
        except OSError:
            raise UpdateError(f"Could not restore previous executable {backup}")


def write_probe(exe: Path) -> None:
    """Fail early with a clear message when the app folder is not writable."""
    probe = exe.with_name(exe.name + ".write_probe")
    try:
        probe.write_bytes(b"")
    except OSError as exc:
        raise UpdateError(
            f"App folder is not writable ({exe.parent}). "
            "Run the app as administrator or install it into a writable folder."
        ) from exc
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def _swap_env(exe: Path, staged: Path, log_path: Path) -> dict[str, str]:
    """Environment variables the ASCII-only helper batch reads its paths from."""
    return {
        ENV_EXE: str(exe),
        ENV_STAGED: str(staged),
        ENV_LOG: str(log_path),
        ENV_BACKUP: str(exe.with_name(exe.name + ".old")),
        ENV_PENDING: str(pending_path(exe)),
        # apps may read files relative to the folder they were started in
        ENV_CWD: os.getcwd(),
    }


def _clean_child_env() -> dict[str, str]:
    """The environment without traces of this PyInstaller one-file process.

    The restarted exe would otherwise take itself for a child of the old one and
    load its libraries from the old, already deleted ``_MEI...`` folder.
    """
    bundle = getattr(sys, "_MEIPASS", "")
    env = {}
    for key, value in os.environ.items():
        if key.upper().startswith(("_PYI", "_MEI")):
            continue
        if bundle and bundle.lower() in value.lower():
            kept = [
                part for part in value.split(os.pathsep) if bundle.lower() not in part.lower()
            ]
            if not kept:
                continue
            value = os.pathsep.join(kept)
        env[key] = value
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _batch_bytes(content: str) -> bytes:
    """Encode the helper batch, refusing non-ASCII content.

    ``cmd.exe`` decodes ``.bat`` files with the OEM codepage, so any non-ASCII
    byte in the file is mis-interpreted and silently breaks every path and
    redirect. The batch is ASCII by construction (paths flow via env vars); a
    regression here must fail loudly instead of shipping a broken batch.
    """
    try:
        return content.encode("ascii")
    except UnicodeEncodeError as exc:
        raise UpdateError(
            "Update helper batch is not ASCII - this is a github_updater bug"
        ) from exc


def _sleep_line(seconds: int) -> str:
    """A batch line that waits ~``seconds`` (whole seconds; 0 = no delay).

    ``cmd.exe`` has no reliable sub-second sleep: the ``waitfor /t`` timer
    accepts integer seconds only - ``/t 0`` and fractions (e.g. ``/t 0.5``)
    exit rc 1 *without* delaying. Any value below 1 s therefore becomes a
    no-op ``rem``, keeping the batch valid under test speed-ups
    (``MOVE_RETRY_WAIT_SECONDS = 0``) instead of an invalid ``waitfor`` line.

    The signal name is unique per app process: a second ``waitfor`` for the same
    name fails at once, so helpers of two apps would cancel each other's waits.
    """
    if seconds < 1:
        return "rem no wait between retries"
    return f"waitfor /t {int(seconds)} GithubUpdater{os.getpid()} >nul 2>&1"


def _backup_lines(r: str) -> str:
    """Keep the previous version until the new one has proven that it runs."""
    return (
        'copy /y "%GU_EXE%" "%GU_BACKUP%" >nul 2>&1' + r
        + 'if errorlevel 1 call :logmsg No backup possible, continuing without rollback.' + r
    )


def _restart_lines(r: str) -> str:
    """Start the new version, watch it and roll back if it never comes up."""
    return (
        'cd /d "%GU_CWD%" >nul 2>&1' + r
        + "call :logmsg Starting the new version..." + r
        + 'start "" "%GU_EXE%"' + r
        + 'if not exist "%GU_BACKUP%" goto end' + r
        + _sleep_line(START_GRACE_SECONDS) + r
        + "set seconds=0" + r
        + ":watch" + r
        + 'if not exist "%GU_PENDING%" goto end' + r
        + 'if not exist "%GU_BACKUP%" goto end' + r
        # succeeds only when no process runs from the exe any more
        + 'move /y "%GU_BACKUP%" "%GU_EXE%" >nul 2>&1' + r
        + "if not errorlevel 1 goto rolledback" + r
        + "set /a seconds+=1" + r
        + f"if %seconds% geq {START_WATCH_SECONDS} goto end" + r
        + _sleep_line(1) + r
        + "goto watch" + r
        + ":rolledback" + r
        + "call :logmsg ROLLED BACK - the new version did not start." + r
        + 'start "" "%GU_EXE%"' + r
        + "goto end" + r
    )


def _restart_old_lines(pid: int, r: str) -> str:
    """After a failed swap: bring the old version back, unless it still runs."""
    return (
        f'tasklist /fi "PID eq {pid}" | find "{pid}" >nul 2>&1' + r
        + "if not errorlevel 1 goto end" + r
        + 'cd /d "%GU_CWD%" >nul 2>&1' + r
        + 'if exist "%GU_EXE%" start "" "%GU_EXE%"' + r
    )


def swap_bat_content(
    exe: Path, staged: Path, pid: int, log_path: Path, restart: bool = False
) -> str:
    """The helper batch: wait for the process to exit, then swap ``.new`` -> exe.

    The generated text is **pure ASCII**. The swap paths are never embedded in
    the file - ``cmd.exe`` decodes ``.bat`` files with the OEM codepage (e.g.
    ``chcp 437``), so a UTF-8-written batch mangles non-ASCII install paths
    (like ``Gaszähler``) and every path/redirect silently breaks. Instead the
    batch reads ``%GU_EXE%``, ``%GU_STAGED%`` and ``%GU_LOG%`` from the
    environment, which Python hands the child as UTF-16 (see
    :func:`launch_helper`).

    The original is never removed before the swap succeeds. A failure is logged
    to ``.update.log``; the helper has no window, so it never waits for a key.

    With ``restart`` the helper also starts the app again: the new version after
    a successful swap, otherwise the old one.

    The wait-for-exit loop is **sleep-free**: each ``tasklist | find``
    iteration already pays ~0.1 s to spawn the two child processes, which
    paces the loop while keeping detection latency near zero. The swap thus
    completes within ~0.1-0.2 s of the old process exiting - faster than a
    human can reopen the app, which was the "update not done yet" failure
    (the old batch polled every full second and lost the race to an immediate
    restart, which then deleted the still-staged ``.new`` at startup).
    """
    r = "\r\n"
    return (
        "@echo off" + r
        + "setlocal EnableExtensions" + r
        # fail fast if the batch is ever run without the env vars Python supplies
        + "if not defined GU_EXE exit /b 1" + r
        + 'set "LOG=%GU_LOG%"' + r
        + 'echo [%date% %time%] Update helper started. > "%LOG%"' + r
        + "goto begin" + r
        + ":logmsg" + r
        + '>> "%LOG%" echo [%date% %time%] %*' + r
        + "echo %*" + r
        + "exit /b" + r
        + ":begin" + r
        + "" + r
        + f"call :logmsg Waiting for process {pid} to exit..." + r
        # sleep-free probe loop: the tasklist|find spawn cost (~0.1 s) paces it;
        # a restart is detected ~0.1 s after the process exits (fast-reopen fix)
        + "set probes=0" + r
        + ":waitloop" + r
        + "set /a probes+=1" + r
        + f"if %probes% gtr {WAIT_FOR_EXIT_PROBES} goto postwait" + r
        + f'tasklist /fi "PID eq {pid}" | find "{pid}" >nul 2>&1' + r
        + "if not errorlevel 1 goto waitloop" + r
        + ":postwait" + r
        + (_backup_lines(r) if restart else "")
        + 'call :logmsg Replacing "%GU_EXE%" with "%GU_STAGED%" ...' + r
        + "set tries=0" + r
        + ":trymove" + r
        + "set /a tries+=1" + r
        + f"if %tries% gtr {MOVE_RETRIES} goto failed" + r
        + 'move /y "%GU_STAGED%" "%GU_EXE%" >nul 2>&1' + r
        + "if errorlevel 1 (" + r
        + "  call :logmsg   File still locked, retrying..." + r
        + f"  {_sleep_line(MOVE_RETRY_WAIT_SECONDS)}" + r
        + "  goto trymove" + r
        + ")" + r
        + 'if not exist "%GU_EXE%" goto failed' + r
        + "call :logmsg Update complete." + r
        + 'del /q "%GU_STAGED%" >nul 2>&1' + r
        + (_restart_lines(r) if restart else "goto end" + r)
        + ":failed" + r
        + "call :logmsg UPDATE FAILED - your current version is still in place." + r
        + 'call :logmsg Log written to "%GU_LOG%".' + r
        + (_restart_old_lines(pid, r) if restart else "")
        + ":end" + r
        # self-delete via a detached process: deleting "%~f0" inline makes cmd
        # exit nonzero with "The batch file cannot be found."
        + 'start "" /b cmd /c "del /q ""%~f0"" >nul 2>&1"' + r
        + "exit /b 0" + r
    )


def launch_helper(batch: Path, env: dict[str, str] | None = None) -> bool:
    """Launch the swap batch hidden & detached via ``cmd /c``.

    No VBScript/``wscript.exe``: a plain ``cmd /c <batch>`` process is
    created without a console window and fully detached, so it survives the
    app exiting and performs the swap once the PID is gone.

    ``env`` carries the swap paths (``GU_EXE``/``GU_STAGED``/``GU_LOG``) into
    the ASCII-only batch and is merged over the parent environment, so the
    non-ASCII install paths never have to be encoded into the ``.bat`` bytes.
    """
    child_env = _clean_child_env()
    if env:
        child_env.update(env)
    try:
        subprocess.Popen(
            ["cmd", "/c", str(batch)],
            close_fds=True,
            cwd=str(Path(tempfile.gettempdir())),
            env=child_env,
            creationflags=CREATE_NO_WINDOW,
        )
        return True
    except OSError as exc:
        raise UpdateError(f"Could not launch update helper: {exc}") from exc


def apply_update(downloaded_path: str, restart: bool = False) -> bool:
    """Validate, stage and launch a safe self-replacement.

    With ``restart`` the helper starts the app again after the swap.

    Returns ``True`` once the detached helper is running. Raises
    :class:`UpdateError` on any preventable failure so the caller can inform
    the user.
    """
    exe = _current_exe()
    if exe is None:
        raise UpdateError("Apply is only supported in the packaged build")

    downloaded = Path(downloaded_path)
    validate_download(downloaded)
    restore_old_state(exe)
    write_probe(exe)

    staged = exe.with_name(exe.name + ".new")
    try:
        shutil.copy2(downloaded, staged)
    except OSError as exc:
        raise UpdateError(f"Could not stage the new version: {exc}") from exc

    log_path = exe.with_name(exe.name + ".update.log")
    batch_path = Path(tempfile.gettempdir()) / f"{exe.stem.lower()}_update_{os.getpid()}.bat"
    # write_bytes keeps the CRLF exact; text mode would emit \r\r\n. The content
    # is ASCII by construction - paths flow through env vars (see launch_helper),
    # never through the file bytes - so cmd's OEM-codepage decoding cannot mangle
    # a non-ASCII install path on any machine.
    batch_path.write_bytes(
        _batch_bytes(swap_bat_content(exe, staged, os.getpid(), log_path, restart))
    )

    if not launch_helper(batch_path, env=_swap_env(exe, staged, log_path)):
        try:
            staged.unlink()
        except OSError:
            pass
        raise UpdateError("Could not launch the update helper")
    return True


def clean_old_files(exe_path: str | Path | None = None) -> None:
    """Restore a broken v0.x state, then remove leftover stages.

    ``exe_path`` mirrors the historical static ``UpdateService.clean_old_files``
    signature; when omitted (or empty) the running frozen exe is used.
    """
    if exe_path in (None, ""):
        exe = _current_exe()
    else:
        exe = Path(exe_path)
    if exe is None:
        return
    try:
        restore_old_state(exe)
    except UpdateError:
        pass  # best-effort at startup; do not block the app launch
    for leftover in (
        exe.with_name(exe.name + ".old"),
        exe.with_name(exe.name + ".new"),
        exe.with_name(exe.name + ".update.log"),
    ):
        try:
            leftover.unlink(missing_ok=True)
        except OSError:
            pass
