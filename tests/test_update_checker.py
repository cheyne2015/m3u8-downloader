from datetime import datetime, timezone

import pytest

from m3u8_downloader.update_checker import (
    ReleaseInfo,
    UpdateCheckError,
    UpdateChecker,
    deep_update_available,
    installed_deep_version,
    is_newer_version,
    should_check_for_updates,
)


@pytest.mark.parametrize(("latest", "current", "expected"), [
    ("v2.0.3", "2.0.2", True),
    ("2.1.0", "2.0.9", True),
    ("v2.0.2", "2.0.2", False),
    ("v1.9.9", "2.0.2", False),
])
def test_version_comparison(latest, current, expected):
    assert is_newer_version(latest, current) is expected


def test_fetch_latest_release_uses_official_repository_and_parses_response():
    observed = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "tag_name": "v2.0.3",
                "html_url": "https://github.com/cheyne2015/m3u8-downloader/releases/tag/v2.0.3",
                "name": "2.0.3",
            }

    def request(url, **kwargs):
        observed.update(url=url, kwargs=kwargs)
        return Response()

    release = UpdateChecker(request=request).fetch_latest()

    assert release == ReleaseInfo(
        version="2.0.3",
        url="https://github.com/cheyne2015/m3u8-downloader/releases/tag/v2.0.3",
        name="2.0.3",
    )
    assert observed["url"].endswith("/repos/cheyne2015/m3u8-downloader/releases/latest")
    assert observed["kwargs"]["timeout"] == 8


def test_fetch_latest_release_reports_invalid_response():
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"tag_name": "", "html_url": ""}

    with pytest.raises(UpdateCheckError):
        UpdateChecker(request=lambda *_args, **_kwargs: Response()).fetch_latest()


def test_fetch_latest_release_falls_back_to_release_page_when_api_is_limited():
    calls = []

    class ApiResponse:
        def raise_for_status(self):
            raise RuntimeError("403 rate limit")

    class PageResponse:
        url = "https://github.com/cheyne2015/m3u8-downloader/releases/tag/v2.0.2"

        def raise_for_status(self):
            return None

    def request(url, **_kwargs):
        calls.append(url)
        return ApiResponse() if "api.github.com" in url else PageResponse()

    release = UpdateChecker(request=request).fetch_latest()

    assert release.version == "2.0.2"
    assert release.url.endswith("/releases/tag/v2.0.2")
    assert calls == [
        "https://api.github.com/repos/cheyne2015/m3u8-downloader/releases/latest",
        "https://github.com/cheyne2015/m3u8-downloader/releases/latest",
    ]


def test_automatic_check_waits_24_hours_but_manual_check_does_not():
    now = datetime(2026, 9, 14, 12, tzinfo=timezone.utc)
    assert should_check_for_updates("2026-09-13T11:59:59+00:00", now=now)
    assert not should_check_for_updates("2026-09-13T12:00:01+00:00", now=now)
    assert should_check_for_updates("", now=now)


def test_current_app_still_offers_new_deep_runtime(tmp_path):
    base = "https://github.com/cheyne2015/m3u8-downloader/releases"
    name = "m3u8-downloader-deep-runtime-1.1.7-windows-x64.zip"
    address = f"{base}/download/v2.2.5/{name}"

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"tag_name": "v2.2.5", "html_url": f"{base}/tag/v2.2.5",
                    "assets": [{"name": name, "browser_download_url": address}]}

    release = UpdateChecker(request=lambda *args, **kwargs: Response()).fetch_latest()
    assert release.deep_download == address
    assert not is_newer_version(release.version, "2.2.5")
    assert not deep_update_available(release, installed_deep_version(tmp_path))
    runtime = tmp_path / "deep-runtime"
    runtime.mkdir()
    assert deep_update_available(release, installed_deep_version(tmp_path))
    (runtime / "deep-worker.exe").touch()
    (runtime / "browsers").mkdir()
    manifest = runtime / "runtime.json"
    manifest.write_text('{"runtime_version":"1.1.6"}', encoding="utf-8")
    assert deep_update_available(release, installed_deep_version(tmp_path))
    manifest.write_text('{"runtime_version":"1.1.7"}', encoding="utf-8")
    assert not deep_update_available(release, installed_deep_version(tmp_path))


def test_failed_install_restores_files_and_preserves_user_data(tmp_path):
    from m3u8_downloader.install_update import replace_files
    root = tmp_path / "app"
    stage = root / "update" / "new"
    stage.mkdir(parents=True)
    (root / "data").mkdir()
    (root / "data/tasks.db").write_bytes(b'user')
    (root / "m3u8-dl.exe").write_bytes(b'old')
    (stage / "m3u8-dl.exe").write_bytes(b'new')
    def probe():
        assert (root / "m3u8-dl.exe").read_bytes() == b'new'
        raise RuntimeError("启动失败")
    with pytest.raises(RuntimeError, match="启动失败"):
        replace_files(root, stage, probe)
    assert (root / "m3u8-dl.exe").read_bytes() == b'old'
    assert (root / "data/tasks.db").read_bytes() == b'user'


def test_release_digest_is_bound_to_the_selected_asset():
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            name = "m3u8-downloader-3.0-windows-x64.zip"
            base = "https://github.com/cheyne2015/m3u8-downloader/releases/"
            return {"tag_name":"v3.0","html_url":base+"tag/v3.0","assets":[{
                "name":name, "browser_download_url":base+"download/v3.0/"+name,
                "digest":"sha256:"+"a"*64}]}
    release = UpdateChecker(request=lambda *a, **kw: Response()).fetch_latest()
    assert release.main_digest == "a"*64


def test_archive_is_checked_before_staging_and_rejects_traversal(tmp_path):
    import hashlib
    import zipfile
    from m3u8_downloader.install_update import unpack
    package = tmp_path / "archive.zip"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr("_internal/../../outside", "bad")
    with pytest.raises(ValueError, match="校验失败"):
        unpack(package, tmp_path / "stage", "0" * 64, False)
    with pytest.raises(ValueError, match="路径不合法"):
        unpack(package, tmp_path / "stage", hashlib.sha256(package.read_bytes()).hexdigest(), False)
    assert not (tmp_path / "outside").exists()


def test_deep_protocol_mismatch_blocks_install(tmp_path):
    from m3u8_downloader.install_update import validate_layout
    directory = tmp_path / "deep-runtime"
    directory.mkdir()
    (directory / "runtime.json").write_text('{"service_protocol_version":99}')
    with pytest.raises(ValueError, match="不兼容"):
        validate_layout(tmp_path, True)


def test_transient_install_file_lock_retries(tmp_path, monkeypatch):
    from pathlib import Path
    from m3u8_downloader.install_update import replace_files
    stage = tmp_path / "attempt" / "new"
    stage.mkdir(parents=True)
    (stage / "_internal").mkdir()
    real = Path.rename
    failures = [1]
    def rename(path, target):
        if failures:
            failures.pop()
            raise PermissionError("locked")
        return real(path, target)
    monkeypatch.setattr(Path, "rename", rename)
    replace_files(tmp_path, stage, lambda: None)
    assert (tmp_path / "_internal").is_dir()
