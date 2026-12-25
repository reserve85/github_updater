"""Asset downloader - network logic for ``UpdateService.download_update``.

Downloads the release asset to a named temp file and validates a Windows exe
by its ``MZ`` header, its size and - when known - its SHA-256. Returns a typed
:class:`~github_updater.models.DownloadResult`.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from urllib.request import Request

from github_updater.http import auth_headers, urlopen
from github_updater.models import DownloadResult

logger = logging.getLogger(__name__)

_CHUNK_SIZE = 256 * 1024
_TIMEOUT_SECONDS = 60


def download_update(
    download_url: str,
    token: str,
    app_name: str,
    progress_callback=None,
    sha256: str = "",
) -> DownloadResult:
    """Download an update asset to a temp file.

    Args:
        download_url: The asset URL to download.
        token: GitHub token for authenticated (non-anonymous) downloads.
        app_name: Used for the User-Agent header.
        progress_callback: Optional ``callable(downloaded_bytes, total_bytes)``.
        sha256: Expected checksum; a mismatch discards the download.

    Returns:
        ``DownloadResult`` with ``path`` set to the validated temp file on
        success, or ``error`` describing the failure (and empty ``path``).
    """
    headers = {
        "User-Agent": app_name,
        # Anonymous asset downloads from public repos need the binary Accept
        # header, otherwise GitHub responds with the release JSON instead.
        "Accept": "application/octet-stream",
        **auth_headers(token),
    }

    tmp_path = ""
    try:
        req = Request(download_url, headers=headers)
        with urlopen(req, timeout=_TIMEOUT_SECONDS) as response:
            total_size = int(response.headers.get("Content-Length", 0))
            suffix = ".zip" if ".zip" in download_url else ".exe"
            tmp_fd, tmp_path = tempfile.mkstemp(
                prefix=temp_prefix(app_name), suffix=suffix
            )
            os.close(tmp_fd)

            downloaded = 0
            digest = hashlib.sha256()
            with open(tmp_path, "wb") as fh:
                while True:
                    chunk = response.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    fh.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    if progress_callback and total_size > 0:
                        progress_callback(downloaded, total_size)

        # urllib does not report a connection that ends early
        if total_size > 0 and downloaded != total_size:
            raise OSError(f"Download incomplete ({downloaded} of {total_size} bytes)")
        if sha256 and digest.hexdigest() != sha256.lower():
            raise OSError("Checksum of the downloaded file does not match the release")

        if suffix in (".exe", ".bin"):
            header = _read_header(tmp_path, 2)
            if header != b"MZ":
                logger.warning("Downloaded file is not a valid exe (header: %s)", header)
                os.unlink(tmp_path)
                return DownloadResult(error="Downloaded file is not a valid executable")

        logger.info("Downloaded %d bytes to %s", downloaded, tmp_path)
        return DownloadResult(path=tmp_path)
    except Exception as exc:  # noqa: BLE001 - network robustness
        logger.exception("Download error: %s", exc)
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return DownloadResult(error=str(exc))


def temp_prefix(app_name: str) -> str:
    """Prefix of all temp downloads of an app (used to clean up leftovers)."""
    return f"{app_name}_update_"


def _read_header(path: str, nbytes: int) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(nbytes)
