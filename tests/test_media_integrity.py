"""真实本地 HLS 下载，覆盖可播放但时长不足的成品。"""
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from m3u8_downloader.downloader import M3U8Downloader
from m3u8_downloader.ffmpeg_v2 import resolve_ffmpeg_executable
from m3u8_downloader.tasking.media_review import duration


@pytest.mark.parametrize("expected", [2.1, 8])
def test_short_playable_output_never_replaces_original(tmp_path, expected):
    media = tmp_path / "web"
    media.mkdir()
    subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                    "-i", "color=blue:s=96x96:d=2", "-c:v", "mpeg2video",
                    "-f", "mpegts", str(media / "a.ts")], check=True)
    (media / "index.m3u8").write_text(
        f"#EXTM3U\n#EXT-X-TARGETDURATION:8\n#EXTINF:{expected},\na.ts\n#EXT-X-ENDLIST\n"
    )
    handler = partial(SimpleHTTPRequestHandler, directory=str(media))
    cache = tmp_path / "cache"
    output = tmp_path / "video.mp4"
    output.write_bytes(b"original")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            downloader = M3U8Downloader(
                f"http://127.0.0.1:{server.server_port}/index.m3u8",
                str(output), tmp_dir=str(cache),
            )
            if expected == 8:
                with pytest.raises(RuntimeError, match="完整性异常"):
                    downloader.download()
                assert output.read_bytes() == b"original"
                assert list(cache.rglob("seg_*.ts"))
                assert list(cache.rglob("*.mp4"))
            else:
                assert downloader.download() == str(output)
                assert duration(output) == pytest.approx(2, abs=0.15)
                assert not list(cache.rglob("seg_*.ts"))
        finally:
            server.shutdown()
            thread.join()


def test_duration_sources_survive_restart(tmp_path):
    from m3u8_downloader.tasking import TaskService, SQLiteTaskRepository, CreateTaskRequest
    from m3u8_downloader.extractor import Candidate
    from m3u8_downloader.extractor_adapter_v2 import _map_candidate

    db = tmp_path / "test.db"
    service = TaskService(SQLiteTaskRepository(db))
    task = service.create_tasks(CreateTaskRequest(
        addresses="https://example.test/watch", save_directory=str(tmp_path)))[0]
    candidate = Candidate("https://cdn.test/a.m3u8", duration=7100, player_duration=7102)
    item = service.add_candidates(task.id, [_map_candidate(candidate)])[0]
    service.finish_extraction(task.id)
    service.update_item_progress(task.id, item.id, {"playlist_duration": 7101})
    output = tmp_path / "done.mp4"
    output.write_bytes(b"file")
    service.complete_item(task.id, item.id, output, duration=7100.5)
    saved = TaskService(SQLiteTaskRepository(db)).get_item(task.id, item.id)
    assert (saved.player_duration, saved.playlist_duration, saved.file_duration) == (7102, 7101, 7100.5)


@pytest.mark.parametrize(("expected", "actual", "mismatch"), [
    (7102, 6600, True), (7102, 7101, False), (None, 90, False), (90, None, False),
])
def test_duration_policy(expected, actual, mismatch):
    from m3u8_downloader.tasking.media_review import duration_mismatch
    assert duration_mismatch(expected, actual) == mismatch


def test_empty_segment_is_not_merged(tmp_path, monkeypatch):
    from m3u8_downloader.parser import M3U8Parser
    playlist = M3U8Parser("#EXTM3U\n#EXTINF:5,\nhttps://cdn.test/1.ts").parse()
    segment = tmp_path / "empty.ts"
    segment.touch()
    downloader = M3U8Downloader("https://cdn.test/a.m3u8", str(tmp_path / "movie.mp4"),
                                tmp_dir=str(tmp_path / "cache"))
    monkeypatch.setattr(downloader, "_resolve_playlist", lambda: playlist)
    monkeypatch.setattr(downloader, "_download_segments", lambda _: [str(segment)])
    with pytest.raises(RuntimeError, match="分片 1"):
        downloader.download()


def test_retry_merge_recovers_missing_tail(tmp_path, monkeypatch):
    from m3u8_downloader import merger
    from m3u8_downloader.parser import M3U8Parser
    segments = []
    for idx in range(2):
        segment = tmp_path / f"part{idx}.ts"
        subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                        "-i", "color=blue:s=96x96:d=2", "-c:v", "mpeg2video",
                        "-f", "mpegts", str(segment)], check=True)
        segments.append(str(segment))
    playlist = M3U8Parser("#EXTM3U\n#EXTINF:2,\nhttps://cdn.test/1.ts\n"
                          "#EXTINF:2,\nhttps://cdn.test/2.ts").parse()
    downloader = M3U8Downloader("https://cdn.test/a.m3u8", str(tmp_path / "movie.mp4"),
                                tmp_dir=str(tmp_path / "cache"))
    monkeypatch.setattr(downloader, "_resolve_playlist", lambda: playlist)
    monkeypatch.setattr(downloader, "_download_segments", lambda _: segments)
    first_merge = merger.merge_segments_to_mp4
    monkeypatch.setattr(merger, "merge_segments_to_mp4",
                        lambda segment_paths, **kw: first_merge(segment_paths[:1], **kw))
    assert duration(downloader.download()) == pytest.approx(4, abs=0.15)


def test_integrity_error_is_not_http_error_or_completion(tmp_path):
    from m3u8_downloader.tasking import TaskService, SQLiteTaskRepository, CreateTaskRequest, Candidate, DownloadStatus
    from m3u8_downloader.gui_v2 import _task_status

    service = TaskService(SQLiteTaskRepository(tmp_path / "tasks.db"))
    task = service.create_tasks(CreateTaskRequest(
        addresses="https://example.test/watch", save_directory=str(tmp_path)))[0]
    service.add_candidates(task.id, [Candidate("https://cdn.test/a.m3u8")])
    service.finish_extraction(task.id)
    retry = service.redownload_task(task.id)
    item = service.list_items(retry.id)[0]
    service.fail_item(retry.id, item.id, "完整性异常：播放列表 404.00 秒，成品 330.00 秒")
    result = service.finish_parent_if_handled(retry.id)
    assert result.download_status is DownloadStatus.PARTIAL_FAILURE
    assert _task_status(result) == "完整性异常"


def test_repairs_only_short_segment_after_successful_http_response(tmp_path):
    counts = {"/good.ts": 0, "/short.ts": 0}
    for length in (2, 5):
        subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                        "-i", f"color=red:s=96x96:d={length}", "-c:v", "mpeg2video",
                        "-f", "mpegts", str(tmp_path / f"{length}.ts")], check=True)

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/index.m3u8":
                data = b"#EXTM3U\n#EXTINF:5,\ngood.ts\n#EXTINF:5,\nshort.ts\n#EXT-X-ENDLIST\n"
            else:
                counts[self.path] += 1
                length = 2 if self.path == "/short.ts" and counts[self.path] == 1 else 5
                data = (tmp_path / f"{length}.ts").read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            downloader = M3U8Downloader(
                f"http://127.0.0.1:{server.server_port}/index.m3u8",
                str(tmp_path / "out.mp4"), tmp_dir=str(tmp_path / "cache"),
            )
            assert duration(downloader.download()) == pytest.approx(10, abs=0.15)
            assert counts == {"/good.ts": 1, "/short.ts": 2}
        finally:
            server.shutdown()
            thread.join()


def test_later_success_preserves_integrity_warning(tmp_path):
    from m3u8_downloader.tasking import TaskService, SQLiteTaskRepository, CreateTaskRequest, Candidate
    from m3u8_downloader.gui_v2 import _task_status
    db = tmp_path / "tasks.db"
    service = TaskService(SQLiteTaskRepository(db))
    task = service.create_tasks(CreateTaskRequest(
        addresses="https://example.test/watch", save_directory=str(tmp_path)))[0]
    one, two = service.add_candidates(task.id, [Candidate("https://cdn.test/1.m3u8"),
                                               Candidate("https://cdn.test/2.m3u8")])
    service.finish_extraction(task.id)
    service.fail_item(task.id, one.id, "完整性异常：相差 502 秒")
    service.start_item(task.id, two.id)
    out = tmp_path / "two.mp4"
    out.write_bytes(b"ok")
    service.complete_item(task.id, two.id, out)
    service.finish_parent_if_handled(task.id)
    service = TaskService(SQLiteTaskRepository(db))
    assert _task_status(service.get_task(task.id)) == "完整性异常"


def test_real_long_video_missing_502_seconds_does_not_replace_old_output(tmp_path):
    media = tmp_path / "long.ts"
    subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                    "-i", "color=blue:s=64x64:r=1:d=6600", "-c:v", "mpeg2video",
                    "-f", "mpegts", str(media)], check=True)
    (tmp_path / "long.m3u8").write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:7102\n#EXTINF:7102,\nlong.ts\n#EXT-X-ENDLIST\n")
    output = tmp_path / "old.mp4"
    output.write_bytes(b"original")
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            downloader = M3U8Downloader(
                f"http://127.0.0.1:{server.server_port}/long.m3u8", str(output), no_proxy=True)
            with pytest.raises(RuntimeError, match=r"完整性异常.*相差 502"):
                downloader.download()
            assert output.read_bytes() == b"original"
            assert duration(next(tmp_path.glob(".tmp/job-*/incomplete.mp4"))) == pytest.approx(6600, abs=0.2)
        finally:
            server.shutdown()


def test_repeated_uri_on_both_sides_of_discontinuity_keeps_both_segments(tmp_path):
    subprocess.run([resolve_ffmpeg_executable(), "-v", "error", "-f", "lavfi",
                    "-i", "color=red:s=96x96:d=3", "-c:v", "mpeg2video",
                    "-f", "mpegts", str(tmp_path / "repeat.ts")], check=True)
    (tmp_path / "repeat.m3u8").write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXTINF:3,\nrepeat.ts\n"
        "#EXT-X-DISCONTINUITY\n#EXTINF:3,\nrepeat.ts\n#EXT-X-ENDLIST\n")
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            path = M3U8Downloader(f"http://127.0.0.1:{server.server_port}/repeat.m3u8",
                                  str(tmp_path / "both.mp4"), no_proxy=True).download()
            assert duration(path) == pytest.approx(6, abs=0.2)
        finally:
            server.shutdown()
