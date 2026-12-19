from pathlib import Path
from datetime import datetime, timedelta
import threading

import pytest
from m3u8_downloader.downloader import PlaylistFetchError
from m3u8_downloader.downloader_adapter_v2 import ExistingDownloaderAdapter
from m3u8_downloader.tasking import (
    Candidate, TaskService, SQLiteTaskRepository, CreateTaskRequest,
    TaskSettings, DownloadCoordinator, DownloadStatus,
)


def make_task(tmp_path):
    now = [datetime(2026, 12, 18)]
    service = TaskService(SQLiteTaskRepository(tmp_path / "tasks.db"), clock=lambda: now[0])
    task = service.create_tasks(CreateTaskRequest(
        addresses="https://example.test/page", save_directory=str(tmp_path),
        settings=TaskSettings(task_retries=1, retry_delay_seconds=1),
    ))[0]
    service.add_candidates(task.id, [
        Candidate("https://cdn.test/play?id=7&token=old", estimated_bytes=200, duration_seconds=10),
        Candidate("https://cdn.test/backup", estimated_bytes=100, duration_seconds=10),
    ])
    return service, service.finish_extraction(task.id), now


@pytest.mark.parametrize("code", [408, 429, 503])
def test_transient_status_before_backup(tmp_path, code):
    service, task, now = make_task(tmp_path)
    calls = []
    class Source:
        def download(self, task, item, output_path, **kwargs):
            calls.append(item.source_url)
            if len(calls) == 1:
                raise PlaylistFetchError(item.source_url, code)
            output_path.write_bytes(b"ok")
            return output_path
    runner = DownloadCoordinator(service, downloader=Source())
    assert runner.run_parent(task.id).download_status is DownloadStatus.RETRY_WAIT
    now[0] += timedelta(minutes=5)
    service.promote_due_retries()
    assert runner.run_parent(task.id).download_status is DownloadStatus.COMPLETED
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("code", [401, 403, 410])
def test_refreshed_episode_keeps_identity(tmp_path, code):
    service, task, _ = make_task(tmp_path)
    item = service.list_items(task.id)[0]
    attempts = []
    class Source:
        def __init__(self, **kwargs):
            self.url = kwargs["url"]
        def download(self):
            attempts.append(self.url)
            if len(attempts) == 1:
                raise PlaylistFetchError(self.url, code)
            return str(tmp_path / "file.mp4")
    fresh = "https://cdn.test/play?id=7&token=new"
    adapter = ExistingDownloaderAdapter(downloader_factory=Source, access_refresher=lambda *_: [
        Candidate("https://cdn.test/play?id=6&token=new"), Candidate(fresh)])
    adapter.download(task, item, tmp_path/"file.mp4", stop_event=threading.Event(),
                     on_progress=lambda *_: None, on_log=lambda *_: None)
    assert attempts == [item.source_url, fresh]


@pytest.mark.parametrize("changed", [False, True])
def test_signed_segment_refresh_resumes_matching_episode_only(tmp_path, changed):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from dataclasses import replace
    import subprocess
    from m3u8_downloader.ffmpeg_v2 import resolve_ffmpeg_executable
    from m3u8_downloader.tasking.media_review import duration

    clip = tmp_path / "sample.ts"
    subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                    "-i", "color=blue:s=96x96:d=2", "-c:v", "mpeg2video", "-f", "mpegts",
                    str(clip)], check=True)
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            token = "old" if "token=old" in self.path else "new"
            episode = 8 if changed and token == "new" else 7
            if self.path.startswith("/index"):
                body = ("#EXTM3U\n" + "".join(
                    f"#EXTINF:2,\n/{i}.ts?id={episode}&token={token}\n" for i in range(2)
                ) + "#EXT-X-ENDLIST\n").encode()
            elif self.path.startswith("/1.ts") and token == "old":
                self.send_error(403)
                return
            else:
                body = clip.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            service, task, _ = make_task(tmp_path)
            task = replace(task, settings=replace(task.settings, segment_threads=1))
            url = f"http://127.0.0.1:{server.server_port}/index.m3u8?token="
            item = replace(service.list_items(task.id)[0], source_url=url+"old")
            adapter = ExistingDownloaderAdapter(access_refresher=lambda *_: [Candidate(url+"new")])
            path = adapter.download(task, item, tmp_path / "out.mp4", stop_event=threading.Event(),
                                    on_progress=lambda *_: None, on_log=lambda *_: None)
            assert duration(path) == pytest.approx(4, abs=0.15)
            assert sum(path.startswith("/0.ts") for path in seen) == (2 if changed else 1)
        finally:
            server.shutdown()
            thread.join()


def test_refreshes_stale_key_once_without_redownloading_media(tmp_path):
    import subprocess
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad
    from m3u8_downloader.ffmpeg_v2 import resolve_ffmpeg_executable
    from m3u8_downloader.downloader import M3U8Downloader
    from m3u8_downloader.tasking.media_review import duration
    clip = tmp_path / "original.ts"
    subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                    "-i", "color=blue:s=96x96:d=2", "-c:v", "mpeg2video", "-f", "mpegts",
                    str(clip)], check=True)
    key = bytes(range(16))
    encrypted = AES.new(key, AES.MODE_CBC, bytes(16)).encrypt(pad(clip.read_bytes(), 16))
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/index.m3u8":
                body = b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF:2,\nclip.ts\n#EXT-X-ENDLIST\n'
            elif self.path == "/key":
                body = bytes(16) if seen.count("/key") == 1 else key
            else:
                body = encrypted
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            downloader = M3U8Downloader(f"http://127.0.0.1:{server.server_port}/index.m3u8",
                                        str(tmp_path/"out.mp4"))
            assert duration(downloader.download()) == pytest.approx(2, abs=0.1)
            assert seen.count("/key") == 2
            assert seen.count("/clip.ts") == 1
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("gap", [False, True])
def test_middle_gap_detected_with_correct_container_duration(tmp_path, gap, monkeypatch):
    import subprocess
    from m3u8_downloader.ffmpeg_v2 import resolve_ffmpeg_executable
    from m3u8_downloader.tasking.media_review import duration, timeline_gap
    path = tmp_path / "video.mp4"
    options = ["-vf", "select='not(between(t,2,6))'", "-fps_mode", "vfr"] if gap else []
    subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                    "-i", "color=red:s=96x96:d=8:r=25", *options, "-c:v", "mpeg4",
                    str(path)], check=True)
    assert duration(path) == pytest.approx(8, abs=0.1)
    if gap:
        assert timeline_gap(path) == pytest.approx(4, abs=0.1)
    else:
        assert timeline_gap(path) is None

    from m3u8_downloader.downloader import M3U8Downloader, IntegrityError
    from m3u8_downloader.parser import M3U8Parser
    import shutil
    playlist = M3U8Parser("#EXTM3U\n#EXTINF:8,\nhttps://cdn.test/a.ts").parse()
    output = tmp_path / "final.mp4"
    dl = M3U8Downloader("https://cdn.test/a.m3u8", str(output), tmp_dir=str(tmp_path/"cache"))
    monkeypatch.setattr(dl, "_resolve_playlist", lambda: playlist)
    monkeypatch.setattr(dl, "_download_segments", lambda _: [str(path)])
    monkeypatch.setattr("m3u8_downloader.merger.merge_segments_to_mp4",
                        lambda output_path, **kw: shutil.copyfile(path, output_path))
    if gap:
        with pytest.raises(IntegrityError, match="时间线"):
            dl.download()
        assert not output.exists()
    else:
        assert dl.download() == str(output)


def test_switch_to_backup_only_after_retry_budget(tmp_path):
    service, task, now = make_task(tmp_path)
    calls = []
    class Source:
        def download(self, task, item, output_path, **kwargs):
            calls.append(item.source_url)
            if "backup" not in item.source_url:
                raise TimeoutError("timeout")
            output_path.write_bytes(b"ok")
            return output_path
    runner = DownloadCoordinator(service, downloader=Source())
    runner.run_parent(task.id)
    now[0] += timedelta(minutes=5)
    service.promote_due_retries()
    assert runner.run_parent(task.id).download_status is DownloadStatus.COMPLETED
    assert len(calls) == 3 and calls[0] == calls[1] and calls[2].endswith("backup")


@pytest.mark.parametrize("candidates", [
    ["https://cdn.test/play?id=6&token=new"],
    ["https://cdn.test/play?id=7&token=one", "https://cdn.test/play?id=7&token=two"],
])
def test_no_guess_for_wrong_episode_or_ambiguous_refresh(tmp_path, candidates):
    service, task, _ = make_task(tmp_path)
    item = service.list_items(task.id)[0]
    attempts = []
    class Source:
        def __init__(self, **kwargs):
            self.url = kwargs["url"]
        def download(self):
            attempts.append(self.url)
            raise PlaylistFetchError(self.url, 403)
    adapter = ExistingDownloaderAdapter(downloader_factory=Source,
                access_refresher=lambda *_: [Candidate(u) for u in candidates])
    with pytest.raises(PlaylistFetchError):
        adapter.download(task, item, tmp_path/"out.mp4", stop_event=threading.Event(),
                         on_progress=lambda *_: None, on_log=lambda *_: None)
    assert attempts == [item.source_url]


def test_rate_limit_delay_respects_retry_after():
    from requests import HTTPError, Response
    from m3u8_downloader.recovery import retry_delay
    response = Response()
    response.status_code = 429
    response.headers["Retry-After"] = "12"
    assert retry_delay(HTTPError(response=response), 1) == 12


def test_different_episode_number_cannot_use_single_result_fallback():
    from m3u8_downloader.recovery import refreshed_url
    assert refreshed_url("https://cdn.test/lesson7.m3u8", [
        Candidate("https://cdn.test/lesson8.m3u8")]) is None


def test_single_unrelated_slug_is_not_a_refresh():
    from m3u8_downloader.recovery import refreshed_url
    assert refreshed_url("https://cdn.test/start.m3u8", [
        Candidate("https://cdn.test/next.m3u8")]) is None


def test_task_rate_limit_delays_retry_without_holding_slot(tmp_path):
    service, task, now = make_task(tmp_path)
    class Source:
        def download(self, *args, **kwargs):
            raise PlaylistFetchError("https://cdn.test/master", 429)
    logs = []
    result = DownloadCoordinator(service, downloader=Source()).run_parent(task.id, on_log=logs.append)
    assert result.download_status is DownloadStatus.RETRY_WAIT
    assert result.retry_at == now[0] + timedelta(seconds=task.settings.retry_delay_seconds * 2)
    assert any("限流" in line for line in logs)
