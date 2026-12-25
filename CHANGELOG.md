# Changelog

## v1.3.0 (2026-12-25)

### New: unattended updates, identical in every app

`github_updater.qt.AutoUpdater` (PySide6 and PyQt6) runs the whole flow without a
question: check at startup and every 4 hours, download, verify, install, close
the app and start the new version.

- running work is never interrupted: the app reports when it is busy, and an open
  dialog or recent user input postpones the restart; an update that is still
  waiting is installed when the app is closed,
- the download no longer blocks the user interface,
- `apply_update(path, restart=True)` lets the helper start the app again, with
  the working directory of the old process and without its PyInstaller
  environment,
- **rollback**: the helper keeps the previous exe until the new version reports
  that it runs, and restores it if the new version does not start,
- a version that could not be installed is retried after 24 hours and at most
  three times, so a broken release cannot cause an update/restart loop,
- a release whose exe is still being uploaded is ignored until it is complete.

### Fixes

- truncated downloads are detected, and the SHA-256 reported by GitHub (and the
  one published in the release notes, if any) is verified,
- the GitHub token is no longer forwarded to the storage host on redirects,
- a failed swap no longer leaves an invisible helper process waiting for a key,
- helpers of two apps running at the same time no longer cancel each other's
  waiting times (`waitfor` signal names are unique now),
- downloaded files are removed from the temp folder.

## v1.2.2 (2026-09-14)

### Fix: immediately reopening the app no longer beats the update swap

The detached helper polled for the old process to exit once per second and
waited 2 s between move retries, so the swap could lag *seconds* behind the app
closing. Reopening the app immediately started the OLD exe, whose startup
cleanup (`clean_old_files()`) deleted the still-staged `.new` before the helper
could move it - the update then "was not done yet" and failed.

- the wait-for-exit loop is now **sleep-free**: each `tasklist | find` probe
  already pays its own ~0.1-0.15 s process-spawn cost, which paces the loop
  while keeping detection latency near zero. A normal restart (`os._exit`) is
  detected and swapped within ~0.1-0.2 s - far faster than any human reopen,
- the move-retry backoff drops from 2 s to 1 s (the fastest *reliable* `cmd`
  sleep; `waitfor /t` rejects fractions); the worst-case backoff is halved from
  60 s to 30 s,
- the batch sleep line is factored into one ASCII `_sleep_line()` helper so a
  future 0/fractional value can never silently produce a broken `waitfor`.

## v1.2.1 (2026-09-06)

### Fix: non-ASCII install paths broke the update swap (silent, invisible helper)

`apply_update()` wrote the swap helper `.bat` as UTF-8, but `cmd.exe` decodes
batch files with the OEM console codepage (e.g. `chcp 437`). With a non-ASCII
install path like `C:\...\Gaszähler\...` every path in the batch was
mis-decoded (`Gaszähler` -> `GaszÃ¤hler`), so the final `move` silently failed -
no `.update.log` was ever written and the hidden helper hung forever behind
`pause >nul`, healing itself only when the next app start deleted the staged
`.new`.

- the generated batch is now **pure ASCII by construction**; the three paths
  (`GU_EXE`, `GU_STAGED`, `GU_LOG`) are passed via environment variables, which
  Windows hands to the child as UTF-16 and `cmd` expands in memory - completely
  codepage-independent, so any Unicode path (umlauts, CJK, ...) works on any
  machine,
- `launch_helper()` merges those vars over the parent environment; it still
  spawns hidden & detached via `cmd /c` (unchanged), 
- the batch fails fast (`exit /b 1`) if it is ever run without its env vars,
- writing a batch with non-ASCII bytes is refused with a clear `UpdateError`
  (regression net, so a future change cannot silently ship a broken batch),
- new test suite proves an ASCII batch performs a REAL `cmd /c` swap inside a
  non-ASCII `Gaszähler` folder, plus ASCII-invariance checks for unicode paths.

## v1.2.0 (2026-08-31)

### Safety (the reason for this release)

The previous `apply_update` renamed the running exe to `<exe>.old` **before** the
new file was in place and hid every batch error behind `>nul 2>&1`. If the copy
failed, the machine was left with only `.old` and no executable. v1.2.0 replaces
that with a stage-first, atomic-swap design:

- the downloaded file is validated (size + `MZ` header) **before** anything is touched,
- a leftover `v0.x` broken state (only `<exe>.old`, no exe) is restored automatically,
- the app folder is probed for write access and the new exe is staged as `<exe>.new`
  on the same volume,
- a detached helper waits for the process to exit, then retries the atomic `move`
  until the file lock clears; the original exe is never removed before the new one
  is in place,
- every step is logged to `<exe>.update.log`; failure keeps the window open with a
  readable message,
- the generated `.bat` is written with exact CRLF bytes (the text-mode `\r\r\n`
  broke the launcher) and is spawned hidden & detached via `cmd /c` - no
  VBScript/`wscript.exe` involved,
- startup `clean_old_files()` now restores a broken state before removing leftovers.

### API

- `check_for_update()` now returns a typed `UpdateCheckResult` (with `.as_dict()`
  matching the v1.x dict shape for back-compat).
- `download_update()` returns a typed `DownloadResult`.
- New `UpdateError` exception is raised on any preventable apply failure, instead of
  a silent `False`.

### Internals / maintainability

- Architecture split into focused modules: `semantics`, `release_check`, `downloader`,
  `windows_updater`, with `UpdateService` as a thin facade.
- Still **stdlib-only** (no runtime dependencies).
- Test suite expanded from 46 to **101 tests**, including a real `cmd /c` swap test
  and a batch-failure test that proves the original exe stays intact.
- Added GitHub Actions CI (Ubuntu + Windows, Python 3.11 + 3.12, ruff + pytest).

## v1.1.1 (2026-08-31)

- Update helper window closes immediately on success, stays open and states the
  error on failure.

## v1.1.0 (2026-08-31)

- Repository renamed from `Python_Units` to `github_updater`; URLs updated.
- Anonymous public-repo checks and downloads supported (no token required).

## v1.0.0 (2026-08-19)

- Initial shared `github_updater` package for cross-project auto-update support.