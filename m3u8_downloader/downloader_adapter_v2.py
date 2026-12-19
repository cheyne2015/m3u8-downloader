"""把现有下载核心接入新版父任务协调器。"""

from pathlib import Path

from m3u8_downloader.resource_control import merge_slot
from .downloader import M3U8Downloader, PlaylistFetchError, _SpeedLimiter
from .recovery import refreshed_url, response_status
from .secrets_v2 import unprotect_secret
from .cookie_input import apply_cookie_input
from .youtube import supported_video_url, run_youtube


class _SharedGlobalSpeedPool:
    def __init__(self, limit: int) -> None:
        self._limiter = _SpeedLimiter(limit)

    def acquire(self):
        return self._limiter

    def release(self) -> None:
        return None

    def current_limit(self) -> int:
        return self._limiter.current_rate()

    def set_limit(self, limit: int) -> None:
        self._limiter.set_rate(limit)


class ExistingDownloaderAdapter:
    def __init__(
        self,
        *,
        downloader_factory=M3U8Downloader,
        global_speed_limit=0,
        access_refresher=None,
    ) -> None:
        self._factory = downloader_factory
        self._global_pool = _SharedGlobalSpeedPool(global_speed_limit)
        self._access_refresher = access_refresher or self._refresh_page_access

    def set_global_speed_limit(self, limit: int) -> None:
        self._global_pool.set_limit(limit)

    def inspect_partial(self, task, item, *, stop_event, on_log):
        downloader = self._recovery_downloader(task, item, stop_event, on_log)
        return downloader.inspect_partial()

    def export_partial(self, task, item, preview, *, stop_event, on_log):
        downloader = self._recovery_downloader(task, item, stop_event, on_log)
        return downloader.export_partial(preview)

    def _recovery_downloader(self, task, item, stop_event, on_log):
        downloader = self._factory(
            url=item.source_url, output=item.output_path,
            timeout=task.settings.timeout_seconds, max_retries=0,
            proxy=task.settings.proxy or None, stop_event=stop_event, log_callback=on_log,
        )
        self._configure_session(downloader, task.settings, task.source_url)
        return downloader

    @staticmethod
    def _refresh_page_access(task, stop_event) -> list:
        """重新访问来源页，为按来源页临时放行的媒体站刷新访问窗口。"""
        from .extractor import extract_m3u8_from_page_with_title
        from .utils import create_http_session

        settings = task.settings
        session = create_http_session(settings.timeout_seconds, proxy=settings.proxy or None)
        try:
            if settings.referer:
                session.headers["Referer"] = settings.referer
            if settings.user_agent:
                session.headers["User-Agent"] = settings.user_agent
            if settings.protected_cookie:
                apply_cookie_input(session, unprotect_secret(settings.protected_cookie), task.source_url)
            candidates, _title = extract_m3u8_from_page_with_title(
                task.source_url, session=session,
                deep=True, timeout=settings.timeout_seconds, estimate=False,
                max_workers=1, proxy=settings.proxy or None, stop_event=stop_event,
            )
            return candidates
        finally:
            session.close()

    @staticmethod
    def _is_web_task(task) -> bool:
        return getattr(task.source_kind, "value", task.source_kind) == "web_page"

    @staticmethod
    def _configure_session(downloader, settings, page_url="") -> None:
        session = getattr(downloader, "_session", None)
        if session is None:
            return
        if settings.referer:
            session.headers["Referer"] = settings.referer
        if settings.user_agent:
            session.headers["User-Agent"] = settings.user_agent
        if settings.protected_cookie:
            apply_cookie_input(session, unprotect_secret(settings.protected_cookie), page_url)

    @staticmethod
    def _run_and_wait(downloader):
        try:
            return downloader.download()
        finally:
            wait_for_cleanup = getattr(downloader, "wait_for_cleanup", None)
            if wait_for_cleanup is not None:
                wait_for_cleanup()

    def download(self, task, item, output_path, *, stop_event, on_progress, on_log):
        settings = task.settings
        if supported_video_url(item.source_url):
            from .ffmpeg_v2 import resolve_ffmpeg_executable
            from .merger import validate_media_file
            from .downloader import DownloadCancelled

            output = Path(output_path).resolve()
            output.parent.mkdir(parents=True, exist_ok=True)
            staged = output.with_name(output.stem + ".youtube.mp4")
            on_log("正在下载视频并合并音视频")
            arguments = [
                "--ffmpeg-location", resolve_ffmpeg_executable(),
                "-f", "bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]",
                "--merge-output-format", "mp4",
                "--socket-timeout", str(settings.timeout_seconds),
                "--retries", str(settings.request_retries),
                "-o", str(staged).replace("%", "%%"),
            ]
            if settings.speed_limit:
                arguments.extend(["--limit-rate", str(settings.speed_limit)])
            run_youtube(item.source_url, arguments, stop_event=stop_event, proxy=settings.proxy)
            try:
                with merge_slot(stop_event, on_log):
                    validate_media_file(str(staged))
            except Exception:
                staged.unlink(missing_ok=True)
                raise
            if stop_event.is_set():
                raise DownloadCancelled("用户停止")
            staged.replace(output)
            return output
        global_limiter = self._global_pool.acquire()
        download_url = item.source_url
        try:
            for attempt in range(2):
                downloader = self._factory(
                    url=download_url,
                    cache_source_url=item.source_url,
                    output=str(output_path),
                    workers=settings.segment_threads,
                    max_retries=settings.request_retries,
                    timeout=settings.timeout_seconds,
                    speed_limit=settings.speed_limit,
                    speed_limiter=global_limiter,
                    proxy=settings.proxy or None,
                    stop_event=stop_event,
                    progress_callback=on_progress,
                    log_callback=on_log,
                )
                self._configure_session(downloader, settings, task.source_url)
                try:
                    return Path(self._run_and_wait(downloader))
                except Exception as exc:
                    status = response_status(exc)
                    if (attempt or status not in {401, 403, 404, 410} or not self._is_web_task(task)
                            or (stop_event is not None and stop_event.is_set())):
                        raise
                    on_log(f"媒体请求返回 HTTP {status}，重新提取来源页一次")
                    refreshed = self._access_refresher(task, stop_event) or []
                    matched = refreshed_url(item.source_url, refreshed)
                    if matched is None:
                        on_log("刷新后未能唯一匹配原下载项，保留原地址及分片")
                        raise
                    download_url = matched
                    on_log("已匹配原下载项，重新请求媒体清单")
        finally:
            self._global_pool.release()
