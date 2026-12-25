"""Tests for the unattended steps of UpdateService."""

from __future__ import annotations

from unittest import mock

import pytest

from github_updater import UpdateCheckResult, UpdateError, UpdateService, attempts
from github_updater.update_service import published_sha256

SHA_A, SHA_B = "a" * 64, "b" * 64
UPDATE = UpdateCheckResult(
    has_update=True, latest_version="2.0.0", download_url="u", asset_name="App.exe", sha256=SHA_A
)


def _service(**kwargs) -> UpdateService:
    return UpdateService("1.0.0", "o", "r", "App", **kwargs)


@pytest.fixture
def exe(tmp_path, monkeypatch):
    path = tmp_path / "App.exe"
    path.write_bytes(b"MZ")
    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr("sys.executable", str(path))
    return path


def _find(result):
    with mock.patch("github_updater.update_service._check", return_value=result):
        return _service().find_update()


class TestFindUpdate:
    def test_installable_update(self, exe):
        assert _find(UPDATE) is UPDATE

    def test_exe_still_uploading(self, exe):
        result = _find(UpdateCheckResult(has_update=True, latest_version="2.0.0"))
        assert not result.has_update and not result.error

    def test_failed_version_is_not_offered_again(self, exe):
        attempts.record_failure(exe, "2.0.0")
        result = _find(UPDATE)
        assert not result.has_update
        assert "could not be installed" in result.error

    def test_read_only_folder_is_reported_before_downloading(self, exe):
        with mock.patch(
            "github_updater.update_service.write_probe", side_effect=UpdateError("not writable")
        ):
            result = _find(UPDATE)
        assert not result.has_update
        assert result.error == "not writable"

    def test_source_checkout(self):
        assert not _service().can_self_update()
        assert not _find(UPDATE).has_update


class TestFetchUpdate:
    def _fetch(self, service, **changes):
        fields = {name: getattr(UPDATE, name) for name in UPDATE.__slots__} | changes
        with mock.patch("github_updater.update_service._download") as download:
            result = service.fetch_update(UpdateCheckResult(**fields))
        return result, download

    def test_uses_the_checksum_from_github(self):
        _, download = self._fetch(_service())
        assert download.call_args.kwargs["sha256"] == SHA_A

    def test_uses_the_published_checksum(self):
        notes = f"sha256 of App.exe: {SHA_B.upper()}"
        _, download = self._fetch(_service(), sha256="", release_notes=notes)
        assert download.call_args.kwargs["sha256"] == SHA_B

    @pytest.mark.parametrize(
        ("options", "changes", "error"),
        [
            ({}, {"sha256": ""}, "no sha256"),
            ({}, {"release_notes": f"sha256 of App.exe: {SHA_B}"}, "contradicting"),
            ({"require_published_checksum": True}, {}, "do not publish"),
        ],
    )
    def test_refused(self, options, changes, error):
        result, download = self._fetch(_service(**options), **changes)
        assert error in result.error
        download.assert_not_called()

    def test_checksum_of_another_file_is_ignored(self):
        assert published_sha256(f"sha256 of App.zip: {SHA_A}", "App.exe") == ""


class TestInstallUpdate:
    def test_success_marks_the_attempt_and_removes_the_download(self, exe, tmp_path):
        download = tmp_path / "dl.exe"
        download.write_bytes(b"MZ")
        with mock.patch("github_updater.update_service._apply") as apply:
            _service().install_update("2.0.0", str(download), restart=True)
        apply.assert_called_once_with(str(download), restart=True)
        assert attempts.pending_path(exe).read_text() == "2.0.0"
        assert not download.exists()

    def test_failure_is_recorded(self, exe, tmp_path):
        with (
            mock.patch("github_updater.update_service._apply", side_effect=UpdateError("no")),
            pytest.raises(UpdateError, match="no"),
        ):
            _service().install_update("2.0.0", str(tmp_path / "dl.exe"), restart=True)
        assert not attempts.pending_path(exe).exists()
        assert not attempts.may_attempt(exe, "2.0.0")


class TestFinishPreviousUpdate:
    def test_confirms_and_cleans_up(self, exe):
        attempts.begin(exe, "1.0.0")
        exe.with_name("App.exe.old").write_bytes(b"old")
        assert _service().finish_previous_update().success
        assert [path.name for path in exe.parent.iterdir()] == ["App.exe"]

    def test_nothing_to_do(self, exe):
        assert _service().finish_previous_update() is None
