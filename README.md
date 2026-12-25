# github-updater

Shared GitHub release updater for Python desktop applications (**Windows EXE
self-replace**).

> **2026-08:** The repository was renamed from `Python_Units` to `github_updater`;
> the old URL redirects, so existing installs keep working.

Used by **MusicSceneReleaser**, **Movies_Series_Autosort**, **Gasmeter-Downloader**
and **Bitwarden2KeePass**. All of them use the same unattended flow; an app only
says which repository it belongs to and when it must not be interrupted.

## Why the safe swap matters

The pre-1.2.0 updater renamed the running exe to `<exe>.old` **before** the new
file was in place, hid batch errors behind `>nul 2>&1`, and could leave a machine
with only `.old` and no executable. v1.2.0 fixes that:

1. **validate** the download (size + `MZ` header) before touching anything,
2. **restore** a broken `v0.x` state (`.old` present, exe missing) automatically,
3. **probe** the app folder for write access, then **stage** the new exe as
   `<exe>.new` on the same volume,
4. a detached helper **waits** for the process to exit, then retries the atomic
   `move` until the file lock clears - the original exe is *never* removed before
   the new one is in place; the helper is a `.bat` written with exact CRLF bytes
   and spawned hidden & detached via `cmd /c` (no VBScript/`wscript.exe`),
5. every step is logged to `<exe>.update.log`,
6. the `.bat` stays **100% ASCII** - `cmd.exe` decodes batch files with the OEM
   codepage, so a UTF-8-written batch mangles non-ASCII install paths (e.g.
   `C:\...\Gaszähler\...`). The swap paths ride environment variables
   (`GU_EXE`/`GU_STAGED`/`GU_LOG`), which Windows passes to the child as UTF-16,
   so unicode paths work on every machine regardless of console codepage.

## Installation

```bash
pip install git+https://github.com/reserve85/github_updater.git
```

Or pin to a tag:

```bash
pip install git+https://github.com/reserve85/github_updater.git@v1.3.0
```

## Usage

```python
from PySide6.QtWidgets import QMainWindow   # or PyQt6 - import Qt first
from github_updater import UpdateService
from github_updater.qt import AutoUpdater

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        service = UpdateService(
            current_version="1.2.0", owner="reserve85", repo="MyApp", app_name="MyApp"
        )
        self.updater = AutoUpdater(service, self, is_busy=self._is_busy)
        self.updater.status_changed.connect(self.statusBar().showMessage)
        self.updater.start()
```

That is all. `start()` does nothing when the app runs from source.

| `AutoUpdater` option | Meaning |
|---|---|
| `is_busy` | returns `True` while a restart would interrupt or discard work |
| `token`, `token_required` | supplies the GitHub token; private repositories need one |
| `language` | returns `"en"` or `"de"` |

`start(check=False)` only confirms the previous update (for apps with an opt-out),
`check_now()` is meant for a "Check for updates" menu entry. `status_changed`
delivers every status text, `logged` only finished steps and errors.

### When an update is installed

| Situation | Behaviour |
|---|---|
| right after the start | a window shows the progress, then the app restarts |
| "Continue in background", or the app is busy | waits until the app is idle, no dialog is open and the computer was not used for 5 minutes |
| the user closes the app first | installed on exit, without a restart |
| new version does not start | the helper restores the previous version |
| version failed before | next try after 24 hours, at most 3 times |

The new version **must** call `AutoUpdater.start()`: this confirms to the helper
that it runs. The apps' release workflow has to upload exactly one `.exe`.

## API

### `UpdateService(current_version, owner, repo, app_name, require_published_checksum=False)`

| Parameter | Type | Description |
|---|---|---|
| `current_version` | `str` | Current app version (e.g. `"1.2.0"`) |
| `owner` | `str` | GitHub repository owner |
| `repo` | `str` | GitHub repository name |
| `app_name` | `str` | App name used for User-Agent header and temp file names |
| `require_published_checksum` | `bool` | Refuse releases without `sha256 of <exe>: <hex>` in their notes |

### Methods

- **`check_for_update(token="") -> UpdateCheckResult`** — latest GitHub release;
  fields `has_update`, `latest_version`, `download_url`, `release_notes`, `error`;
  `.as_dict()` gives the legacy dict shape.
- **`download_update(url, token="", progress_callback=None) -> DownloadResult`** —
  downloads to a validated temp file; fields `path`, `error`.
- **`apply_update(path, restart=False) -> bool`** — stage + atomic swap, optionally
  followed by a restart; **raises `UpdateError`** on failure (your current version is
  always left intact).
- **`find_update` / `fetch_update` / `install_update` / `finish_previous_update`** — the
  steps behind `AutoUpdater`, usable without Qt.
- **`restart_app()`** — exit the app so the new version takes over.
- **`clean_old_files(exe_path=None)`** *(static)* — restore a broken state, then remove
  `<exe>.old`, `<exe>.new`, `<exe>.update.log`.

### Exceptions

- `UpdateError` — user-presentable failure from `apply_update` (and future API).
  The provided message is safe to show in a dialog.

## Architecture

The package stays **stdlib-only**; `qt.py` uses the Qt binding the app already has. Internally it is split into focused modules with
`UpdateService` as a thin facade:

```
github_updater/
  qt.py                # unattended flow for PySide6/PyQt6 apps
  update_service.py    # public facade (keeps the API stable)
  attempts.py          # pending/failed update records (rollback, loop protection)
  http.py              # requests that never leak the token on redirects
  semantics.py         # version comparison + app-name sanitizing (pure)
  release_check.py     # GitHub latest-release lookup (urllib)
  downloader.py        # asset download + exe validation
  windows_updater.py   # the safe EXE replacement (stage-first)
  models.py            # UpdateCheckResult / DownloadResult / UpdateError
```

## Testing

```bash
pip install -e . ruff pytest PySide6
ruff check src/ tests/
python -m pytest tests/ -q
GU_TEST_QT=PyQt6 python -m pytest tests/test_qt.py -q   # second Qt binding
```

The tests cover version semantics, the GitHub check/download flows, every
validation and failure path, the Qt flow, and - on Windows - real `cmd /c` swaps
including restart and rollback.

## License

MIT - see [LICENSE](LICENSE).