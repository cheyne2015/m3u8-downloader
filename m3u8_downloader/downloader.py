"""核心下载逻辑模块：多线程并发下载、断点续传、HTTP 重试、加密密钥下载."""

import copy
import errno
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

from m3u8_downloader.parser import M3U8Playlist, M3U8Segment, M3U8Key
from m3u8_downloader.douyin import is_playback_url
from .resource_control import network_budget, merge_slot
from .recovery import response_status, response_summary, invalid_playlist_kind, retry_delay as request_delay
from m3u8_downloader.utils import (
    ProgressBar,
    create_http_session,
    format_file_size,
    format_speed,
    format_duration,
)


# 默认重试配置
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_DELAY = 1.0  # 秒
DEFAULT_BACKOFF_FACTOR = 2.0
DOWNLOAD_CHUNK_SIZE = 64 * 1024
PROGRESS_REPORT_INTERVAL = 0.5
CANCEL_POLL_INTERVAL = 0.1
CACHE_MANIFEST_NAME = ".m3u8-download.json"


class _SegmentTransferMeter:
    """工作线程仅累加字节，协调线程定时取样并向界面上报。"""

    def __init__(self, tasks):
        self._lock = threading.Lock()
        self._sizes = {}
        for _segment, path in tasks:
            cached = path if os.path.isfile(path) else path + '.part'
            try:
                self._sizes[path] = os.path.getsize(cached)
            except FileNotFoundError:
                self._sizes[path] = 0
        self._received = 0
        self._last_receive = time.monotonic()
        self._samples = deque([(self._last_receive, 0)])

    def record(self, path, count, current_size):
        with self._lock:
            self._received += count
            self._sizes[path] = current_size
            self._last_receive = time.monotonic()

    def complete(self, path, size):
        with self._lock:
            self._sizes[path] = size

    def sample(self):
        now = time.monotonic()
        with self._lock:
            received = self._received
            size = sum(self._sizes.values())
            idle = now - self._last_receive
        self._samples.append((now, received))
        while len(self._samples) > 2 and self._samples[1][0] <= now - 1:
            self._samples.popleft()
        previous_time, previous_bytes = self._samples[0]
        speed = (received - previous_bytes) / max(0.001, now - previous_time)
        return size, speed if idle < 1 else 0.0


class _SpeedLimiter:
    """在一个父任务的所有分片线程之间共享总速度上限。"""

    def __init__(self, bytes_per_second, *, clock=time.monotonic) -> None:
        self._rate = max(0, int(bytes_per_second))
        self._clock = clock
        self._updated = clock()
        self._tokens = 0.0
        self._condition = threading.Condition()

    def consume(self, count: int, stop_event: Optional[threading.Event] = None) -> None:
        count = max(0, int(count))
        if count == 0:
            return
        with self._condition:
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise DownloadCancelled("用户停止")
                now = self._clock()
                rate = self._rate
                if rate <= 0:
                    return
                capacity = max(float(count), rate * 0.25)
                self._tokens = min(
                    capacity,
                    self._tokens + max(0.0, now - self._updated) * rate,
                )
                self._updated = now
                if self._tokens >= count:
                    self._tokens -= count
                    return
                delay = (count - self._tokens) / rate
                self._condition.wait(timeout=min(delay, CANCEL_POLL_INTERVAL))

    def current_rate(self) -> int:
        with self._condition:
            return self._rate

    def set_rate(self, bytes_per_second: int) -> None:
        """原子更新速度并唤醒等待线程，从当前时刻重新计量。"""
        with self._condition:
            self._rate = max(0, int(bytes_per_second))
            self._tokens = 0.0
            self._updated = self._clock()
            self._condition.notify_all()


class _CombinedSpeedLimiter:
    def __init__(self, *limiters) -> None:
        self._limiters = [limiter for limiter in limiters if limiter is not None]

    def consume(self, count: int, stop_event=None) -> None:
        for limiter in self._limiters:
            limiter.consume(count, stop_event)


class _CacheJobLock:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0


_CACHE_JOB_LOCKS: dict[str, _CacheJobLock] = {}
_CACHE_JOB_LOCKS_GUARD = threading.Lock()


def active_cache_job_paths() -> set[str]:
    """返回当前正在下载或仍在排空网络线程的缓存目录。"""
    with _CACHE_JOB_LOCKS_GUARD:
        return {
            path for path, entry in _CACHE_JOB_LOCKS.items()
            if entry.users > 0
        }


class DownloadCancelled(RuntimeError):
    """下载被调用方主动停止。"""


class IntegrityError(RuntimeError):
    """已尝试重新合并，避免把秒数误认为网络错误码。"""
    retryable = False


class SegmentDownloadError(RuntimeError):
    """保留分片失败的可恢复性，供父任务按现有重试设置处理。"""

    def __init__(self, count, *, retryable, message=None):
        self.failed_segments = count
        self.retryable = retryable
        super().__init__(message or f"有 {count} 个片段下载失败")


class PlaylistFetchError(RuntimeError):
    """获取媒体清单失败，并保留可供上层恢复的 HTTP 状态。"""

    def __init__(self, url: str, status_code=None, cause=None) -> None:
        self.url = url
        self.status_code = status_code
        self.cause = cause
        response = getattr(cause, "response", None)
        detail = response_summary(response) if response is not None else (
            f"HTTP {status_code}" if status_code else type(cause).__name__
        )
        super().__init__(f"获取 m3u8 文件失败：{detail}")


def _is_permanent_request_error(error: Exception) -> bool:
    response = getattr(error, "response", None)
    status_code = getattr(response, "status_code", None)
    if (
        status_code is not None
        and 400 <= status_code < 500
        and status_code not in {408, 429}
    ):
        return True
    return (
        isinstance(error, requests.exceptions.SSLError)
        and any(token in str(error).casefold() for token in (
            "certificate verify failed", "certificate has expired",
            "证书已过期", "证书验证失败",
        ))
    )


def _wait_before_retry(
    delay: float, stop_event: Optional[threading.Event],
) -> None:
    if stop_event is not None:
        if stop_event.wait(delay):
            raise DownloadCancelled("用户停止")
    else:
        time.sleep(delay)


def _fetch_small_with_retry(
    session: requests.Session,
    url: str,
    *,
    timeout: int,
    max_retries: int,
    stop_event: Optional[threading.Event] = None,
    request_headers: Optional[dict] = None,
    metadata=None,
) -> bytes:
    """下载播放列表或密钥等小资源，并对瞬时网络错误重试。"""
    attempts = max(0, int(max_retries)) + 1
    last_error: Optional[Exception] = None
    for attempt in range(attempts):
        if stop_event is not None and stop_event.is_set():
            raise DownloadCancelled("用户停止")
        response = None
        try:
            kwargs = {"timeout": timeout}
            if request_headers:
                kwargs["headers"] = request_headers
            response = session.get(url, **kwargs)
            response.raise_for_status()
            if metadata is not None:
                metadata["summary"] = response_summary(response)
            return response.content
        except requests.RequestException as exc:
            last_error = exc
            status_code = getattr(response, "status_code", None)
            if getattr(exc, "response", None) is None and response is not None:
                exc.response = response
            if stop_event is not None and stop_event.is_set():
                raise DownloadCancelled("用户停止") from exc
            # 403 等确定性客户端错误不会靠相同请求重试恢复；立即交给上层按来源页
            # 刷新访问上下文。408/429 仍属于可恢复的超时/限流响应。
            if (
                status_code is not None
                and 400 <= status_code < 500
                and status_code not in {408, 429}
            ):
                break
            if attempt < attempts - 1:
                _wait_before_retry(request_delay(exc, DEFAULT_RETRY_DELAY * (DEFAULT_BACKOFF_FACTOR ** attempt)),
                                   stop_event)
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
    assert last_error is not None
    raise last_error


def _download_with_retry(
    session: requests.Session,
    url: str,
    output_path: str,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
    timeout: int = 30,
    stop_event: Optional[threading.Event] = None,
    speed_limiter=None,
    on_bytes=None,
    byte_range=None,
) -> Tuple[bool, int]:
    """带重试机制的文件下载.

    Args:
        session: HTTP Session.
        url: 下载 URL.
        output_path: 输出文件路径.
        max_retries: 首次请求失败后的最大重试次数.
        retry_delay: 初始重试延迟（秒）.
        backoff_factor: 退避因子.
        timeout: 请求超时（秒）.

    Returns:
        (是否成功, 文件大小字节数).
    """
    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)
    part_path = output_path + ".part"
    attempts = max(0, int(max_retries)) + 1
    last_error: requests.RequestException | None = None

    for attempt in range(attempts):
        if stop_event is not None and stop_event.is_set():
            raise DownloadCancelled("用户停止")
        response = None
        try:
            offset = os.path.getsize(part_path) if os.path.exists(part_path) else 0
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            start, length = byte_range or (0, None)
            if byte_range:
                if offset >= length:
                    offset = 0
                headers = {"Range": f"bytes={start + offset}-{start + length - 1}",
                           "Accept-Encoding": "identity"}
            response = session.get(url, timeout=timeout, stream=True, headers=headers)
            if stop_event is not None and stop_event.is_set():
                raise DownloadCancelled("用户停止")

            if response.status_code == 416 and offset and not byte_range:
                unsatisfied = re.fullmatch(
                    r"bytes \*/(\d+)", response.headers.get("Content-Range", "").strip(),
                    re.IGNORECASE,
                )
                if unsatisfied and int(unsatisfied.group(1)) == offset:
                    os.replace(part_path, output_path)
                    return True, offset
                if unsatisfied:
                    try:
                        os.remove(part_path)
                    except FileNotFoundError:
                        pass
                    raise requests.ConnectionError(
                        f"本地续传大小 {offset} 与服务器总长度 {unsatisfied.group(1)} 不符"
                    )
            response.raise_for_status()

            content_range = response.headers.get("Content-Range", "")
            range_match = re.fullmatch(
                r"bytes (\d+)-(\d+)/(\d+|\*)", content_range.strip(), re.IGNORECASE,
            ) if response.status_code == 206 else None
            if response.status_code == 206:
                valid_start = int(range_match.group(1)) if range_match else -1
                if valid_start != start + offset or (
                    byte_range and int(range_match[2]) != start + length - 1
                ):
                    try:
                        os.remove(part_path)
                    except FileNotFoundError:
                        pass
                    raise requests.ConnectionError(
                        f"续传范围不匹配：请求从 {offset} 开始，响应为 {content_range or '空'}"
                    )
            slicing = byte_range and response.status_code == 200
            skip = start if slicing else 0
            append = bool(offset and response.status_code == 206)
            mode = "ab" if append else "wb"
            response_bytes = 0
            with open(part_path, mode) as f:
                for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
                    if stop_event is not None and stop_event.is_set():
                        raise DownloadCancelled("用户停止")
                    if chunk:
                        if speed_limiter is not None:
                            speed_limiter.consume(len(chunk), stop_event)
                        if slicing:
                            discard = min(skip, len(chunk))
                            skip -= discard
                            chunk = chunk[discard:discard + length - response_bytes]
                        f.write(chunk)
                        response_bytes += len(chunk)
                        if slicing and response_bytes == length:
                            break
                        if on_bytes is not None:
                            on_bytes(len(chunk), (offset if append else 0) + response_bytes)

            declared_length = response.headers.get("Content-Length")
            content_encoding = response.headers.get("Content-Encoding", "identity").lower()
            try:
                expected_bytes = int(declared_length) if declared_length else None
            except (TypeError, ValueError):
                expected_bytes = None
            if (
                not slicing and expected_bytes is not None
                and content_encoding in ("", "identity")
                and response_bytes != expected_bytes
            ):
                raise requests.ConnectionError(
                    f"响应体不完整：期望 {expected_bytes} 字节，实际 {response_bytes} 字节"
                )
            if byte_range:
                if os.path.getsize(part_path) != length:
                    raise requests.ConnectionError("分片字节范围不完整")
            elif range_match and range_match.group(3) != "*":
                total_size = int(range_match.group(3))
                actual_size = os.path.getsize(part_path)
                if actual_size != total_size:
                    raise requests.ConnectionError(
                        f"续传后文件不完整：期望 {total_size} 字节，实际 {actual_size} 字节"
                    )
            if stop_event is not None and stop_event.is_set():
                raise DownloadCancelled("用户停止")
            os.replace(part_path, output_path)
            file_size = os.path.getsize(output_path)
            return True, file_size
        except DownloadCancelled:
            raise
        except requests.RequestException as e:
            last_error = e
            if stop_event is not None and stop_event.is_set():
                raise DownloadCancelled("用户停止") from e
            if _is_permanent_request_error(e):
                raise
            if attempt < attempts - 1:
                delay = retry_delay * (backoff_factor ** attempt)
                _wait_before_retry(request_delay(e, delay), stop_event)
        except OSError:
            raise
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass

    # 所有重试都失败；保留具体网络原因供日志和备用候选判断使用。
    if last_error is not None:
        raise last_error
    return False, 0


def _download_key(
    session: requests.Session,
    key: M3U8Key,
    timeout: int = 30,
    max_retries: int = DEFAULT_MAX_RETRIES,
    stop_event: Optional[threading.Event] = None,
) -> None:
    """下载 AES-128 解密密钥.

    Args:
        session: HTTP Session.
        key: M3U8Key 对象（uri 字段将被下载并填充 key 字段）.
        timeout: 请求超时（秒）.
        max_retries: 首次请求失败后的最大重试次数.
        stop_event: 可选停止信号，可中断请求间的退避等待.

    Raises:
        RuntimeError: 如果密钥下载失败.
    """
    if key.method == "NONE" or not key.uri:
        return
    if key.method != "AES-128":
        raise RuntimeError(f"不支持的加密方式: {key.method}")

    try:
        key_data = _fetch_small_with_retry(
            session, key.uri, timeout=timeout, max_retries=max_retries,
            stop_event=stop_event,
        )
    except requests.RequestException as e:
        raise RuntimeError(f"请求解密密钥失败：{type(e).__name__}") from e
    if len(key_data) != 16:
        raise RuntimeError(
            f"AES-128 密钥长度无效：需要 16 字节，实际 {len(key_data)} 字节"
        )
    key.key = key_data


def _download_segment_task(
    session: requests.Session,
    segment: M3U8Segment,
    output_path: str,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout: int = 30,
    stop_event: Optional[threading.Event] = None,
    speed_limiter=None,
    on_bytes=None,
) -> Tuple[int, bool, int]:
    """下载单个 TS 片段（供线程池调用）.

    Args:
        session: HTTP Session.
        segment: M3U8Segment 对象.
        output_path: 输出文件路径.
        max_retries: 最大重试次数.
        timeout: 请求超时（秒）.

    Returns:
        (片段序号, 是否成功, 文件大小字节数).
    """
    # 断点续传：如果文件已存在且非空，跳过
    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        if not segment.byte_range or os.path.getsize(output_path) == segment.byte_range[1]:
            return segment.sequence, True, os.path.getsize(output_path)

    success, size = _download_with_retry(
        session=session,
        url=segment.url,
        **({"byte_range": segment.byte_range} if segment.byte_range else {}),
        output_path=output_path,
        max_retries=max_retries,
        timeout=timeout,
        stop_event=stop_event,
        speed_limiter=speed_limiter,
        on_bytes=on_bytes,
    )
    return segment.sequence, success, size


class M3U8Downloader:
    """m3u8 下载器核心类.

    支持：
    - 多线程并发下载 TS 片段
    - 断点续传（已下载片段跳过）
    - HTTP 重试机制（指数退避）
    - AES-128 加密流下载与解密
    - 实时进度显示
    """

    def __init__(
        self,
        url: str,
        output: str = "output.mp4",
        workers: int = 8,
        tmp_dir: str = "",
        use_ffmpeg: bool = True,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: int = 30,
        no_proxy: bool = False,
        proxy: Optional[str] = None,
        stop_event: Optional[threading.Event] = None,
        progress_callback: Optional[Callable[[dict], None]] = None,
        log_callback: Optional[Callable[[str], None]] = None,
        speed_limit: int = 0,
        speed_limiter=None,
        cache_source_url: Optional[str] = None,
    ) -> None:
        """初始化下载器.

        Args:
            url: m3u8 URL.
            output: 输出文件路径.
            workers: 并发下载线程数.
            tmp_dir: 临时文件目录，默认为输出文件同目录下的 .tmp 子目录.
            use_ffmpeg: 是否使用 ffmpeg 合并转码.
            max_retries: 下载最大重试次数.
            timeout: HTTP 请求超时时间（秒）.
            no_proxy: 为 True 时所有请求直连、跳过系统代理环境变量.
            proxy: 手动指定代理地址（如 ``127.0.0.1:7897``）；与 no_proxy 互斥，
                同时传入时 no_proxy 优先（直连）。
            cache_source_url: 下载项原始媒体地址；刷新签名后仍可关联其分片缓存。
        """
        self._url = url
        self._cache_source_url = cache_source_url or url
        self._output = output
        self._workers = workers
        self._max_retries = max_retries
        self._timeout = timeout
        self._use_ffmpeg = use_ffmpeg
        self._stop_event = stop_event or threading.Event()
        self._progress_callback = progress_callback
        self._transfer_meter = None
        self._log_callback = log_callback
        local_limiter = _SpeedLimiter(speed_limit) if speed_limit > 0 else None
        self._speed_limiter = (
            _CombinedSpeedLimiter(local_limiter, speed_limiter)
            if local_limiter is not None and speed_limiter is not None
            else local_limiter or speed_limiter
        )
        self._worker_local = threading.local()
        self._worker_sessions: set = set()
        self._worker_sessions_lock = threading.Lock()
        self._cache_job_key: Optional[str] = None
        self._cache_job_lock: Optional[_CacheJobLock] = None
        self._cache_lock_draining = False
        self._record_resume_state = False
        self._reused_links = []
        self._cleanup_complete = threading.Event()
        self._cleanup_complete.set()
        self._session = create_http_session(
            timeout=timeout, no_proxy=no_proxy, proxy=proxy, pool_maxsize=max(1, workers)
        )

        # 设置临时目录
        if tmp_dir:
            self._tmp_root = os.path.abspath(tmp_dir)
        else:
            output_dir = os.path.dirname(os.path.abspath(output))
            self._tmp_root = os.path.join(output_dir, ".tmp")
        self._tmp_dir = self._tmp_root

    def _log(self, message: str) -> None:
        if self._log_callback is not None:
            self._log_callback(message)
        else:
            print(message)

    def _check_stopped(self) -> None:
        if self._stop_event.is_set():
            raise DownloadCancelled("用户停止")

    def _new_worker_session(self) -> requests.Session:
        """为线程池中的每个线程创建独立 Session，并复制认证请求状态。"""
        session = requests.Session()
        session.headers.update(self._session.headers)
        session.cookies.update(self._session.cookies)
        session.auth = self._session.auth
        session.proxies.update(self._session.proxies)
        session.verify = self._session.verify
        session.cert = self._session.cert
        session.trust_env = self._session.trust_env
        session.max_redirects = self._session.max_redirects
        session.params.update(self._session.params)
        session.hooks = copy.deepcopy(self._session.hooks)
        for prefix in ("http://", "https://"):
            session.mount(prefix, requests.adapters.HTTPAdapter(
                pool_connections=1, pool_maxsize=1, pool_block=True, max_retries=0,
            ))
        with self._worker_sessions_lock:
            self._worker_sessions.add(session)
        return session

    def _get_worker_session(self) -> requests.Session:
        session = getattr(self._worker_local, "session", None)
        if session is None:
            session = self._new_worker_session()
            self._worker_local.session = session
        return session

    def _close_worker_sessions(self) -> None:
        with self._worker_sessions_lock:
            sessions = list(self._worker_sessions)
            self._worker_sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass

    def _drain_cancelled_executor(self, executor: ThreadPoolExecutor) -> None:
        """在后台等待已开始的网络读取结束，再释放 Session 和缓存锁。"""
        try:
            executor.shutdown(wait=True, cancel_futures=True)
            self._close_worker_sessions()
        finally:
            self._release_cache_job_lock()
            self._cache_lock_draining = False
            self._cleanup_complete.set()

    def wait_for_cleanup(self) -> None:
        """等待取消后的分片线程彻底退出并释放缓存文件。"""
        self._cleanup_complete.wait()

    def cancel(self) -> None:
        """请求停止；协调线程会轮询该状态。"""
        self._stop_event.set()

    def _acquire_cache_job_lock(self, job_key: str) -> None:
        if self._cache_job_key == job_key and self._cache_job_lock is not None:
            return
        self._release_cache_job_lock()
        with _CACHE_JOB_LOCKS_GUARD:
            entry = _CACHE_JOB_LOCKS.get(job_key)
            if entry is None:
                entry = _CacheJobLock()
                _CACHE_JOB_LOCKS[job_key] = entry
            entry.users += 1
        waiting_logged = False
        try:
            while not entry.lock.acquire(timeout=CANCEL_POLL_INTERVAL):
                self._check_stopped()
                if not waiting_logged:
                    self._log("正在等待上一次相同下载任务清理缓存...")
                    waiting_logged = True
        except Exception:
            with _CACHE_JOB_LOCKS_GUARD:
                entry.users -= 1
                if entry.users == 0 and _CACHE_JOB_LOCKS.get(job_key) is entry:
                    del _CACHE_JOB_LOCKS[job_key]
            raise
        self._cache_job_key = job_key
        self._cache_job_lock = entry

    def _release_cache_job_lock(self) -> None:
        entry = self._cache_job_lock
        job_key = self._cache_job_key
        if entry is None or job_key is None:
            return
        try:
            if self._record_resume_state:
                from .recovery import record_cache_state
                record_cache_state(self._tmp_dir)
        except OSError:
            pass
        finally:
            self._record_resume_state = False
            self._cache_job_lock = None
            self._cache_job_key = None
            entry.lock.release()
        with _CACHE_JOB_LOCKS_GUARD:
            entry.users -= 1
            if entry.users == 0 and _CACHE_JOB_LOCKS.get(job_key) is entry:
                del _CACHE_JOB_LOCKS[job_key]

    @staticmethod
    def _playlist_identity(playlist: M3U8Playlist) -> dict:
        segments = []
        for segment in playlist.segments:
            key = segment.key
            segments.append({
                "url": segment.url,
                "sequence": segment.sequence,
                **({"range": segment.byte_range} if segment.byte_range else {}),
                "key_method": key.method if key else "NONE",
                "key_uri": key.uri if key else None,
                "key_iv": key.iv.hex() if key and key.iv is not None else None,
                "init_url": segment.init_section.url if segment.init_section else None,
                "init_range": segment.init_section.byte_range if segment.init_section else None,
            })
        return {"version": 2, "segments": segments}

    def _reuse_signed_segments(self, playlist):
        from pathlib import Path
        from .partial_download import load_partial_preview
        from .recovery import same_media_layout, source_identity

        if self._url == self._cache_source_url or source_identity(self._url) != source_identity(self._cache_source_url):
            return
        try:
            previous = load_partial_preview(self._tmp_root, self._output, self._cache_source_url)
        except (OSError, RuntimeError, ValueError):
            return
        if previous is None or Path(self._tmp_dir) == previous.cache_directory:
            return
        if not same_media_layout(previous.playlist, playlist):
            self._log("刷新前后清单不一致，不混用历史分片")
            return
        count = 0
        for index in previous.available_indices:
            self._check_stopped()
            source = previous.cache_directory / f"seg_{index:05d}.ts"
            target = Path(self._tmp_dir) / source.name
            try:
                if source.is_symlink() or not source.is_file() or target.exists():
                    continue
                os.link(source, target)
                self._reused_links.append((source, target))
                count += 1
            except OSError:
                continue
        if count:
            self._log(f"刷新后已核对清单，复用 {count} 个完整分片")

    def _prepare_segment_cache(self, playlist: M3U8Playlist) -> None:
        """只复用与当前播放列表完全匹配的已完成片段。"""
        identity = self._playlist_identity(playlist)
        encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fingerprint = hashlib.sha256(encoded).hexdigest()
        output_fingerprint = hashlib.sha256(
            os.path.abspath(self._output).lower().encode("utf-8")
        ).hexdigest()[:8]
        job_dir = os.path.join(
            self._tmp_root, f"job-{fingerprint[:16]}-{output_fingerprint}",
        )
        self._acquire_cache_job_lock(os.path.normcase(os.path.abspath(job_dir)))
        self._tmp_dir = job_dir
        os.makedirs(self._tmp_dir, exist_ok=True)
        manifest_path = os.path.join(self._tmp_dir, CACHE_MANIFEST_NAME)
        expected = {"version": 2, "fingerprint": fingerprint}
        current = None
        try:
            with open(manifest_path, "r", encoding="utf-8") as stream:
                current = json.load(stream)
        except (OSError, ValueError, TypeError):
            pass

        if current != expected:
            for name in os.listdir(self._tmp_dir):
                if name.startswith("seg_") and (
                    name.endswith(".ts")
                    or name.endswith(".ts.part")
                    or name.endswith(".ts.dec")
                ):
                    try:
                        os.remove(os.path.join(self._tmp_dir, name))
                    except FileNotFoundError:
                        pass
                elif name.startswith("init_"):
                    try:
                        os.remove(os.path.join(self._tmp_dir, name))
                    except FileNotFoundError:
                        pass
            temp_manifest = manifest_path + ".tmp"
            with open(temp_manifest, "w", encoding="utf-8") as stream:
                json.dump(expected, stream, ensure_ascii=False, separators=(",", ":"))
            os.replace(temp_manifest, manifest_path)

        from .partial_download import save_recovery_snapshot
        from pathlib import Path
        from .recovery import cache_state, unchanged_segment
        state = cache_state(self._tmp_dir)
        if state is not None:
            for index in range(len(playlist.segments)):
                path = Path(self._tmp_dir) / f"seg_{index:05d}.ts"
                if path.exists() and not unchanged_segment(path, state):
                    path.replace(path.with_suffix(".ts.invalid"))
                    self._log(f"分片 {index + 1} 缓存已变化，将单独补下")
        self._reuse_signed_segments(playlist)
        self._record_resume_state = True
        try:
            save_recovery_snapshot(self._tmp_dir, playlist, self._cache_source_url)
        except Exception as exc:
            self._log(f'恢复信息保存失败（{type(exc).__name__}）；分片续传仍可使用，但离线合并可能需要重新读取清单')

    def inspect_partial(self):
        """预览已有分片；新缓存离线读取，旧缓存只重新获取播放列表。"""
        from pathlib import Path
        from .partial_download import (
            load_partial_preview, output_cache_suffix, playlist_fingerprint,
            read_partial_preview, save_recovery_snapshot,
        )
        try:
            self._check_stopped()
            preview = load_partial_preview(self._tmp_root, self._output, self._cache_source_url)
            if preview is not None:
                return preview
            suffix = output_cache_suffix(self._output)
            if not any(Path(self._tmp_root).glob(f'job-*-{suffix}')):
                raise RuntimeError('没有找到该下载项的分片缓存')
            self._log('旧缓存缺少恢复信息，正在重新读取播放列表；不会重下视频分片')
            try:
                playlist = self._resolve_playlist()
                fingerprint = playlist_fingerprint(playlist)
                directory = Path(self._tmp_root) / f'job-{fingerprint[:16]}-{suffix}'
                preview = read_partial_preview(directory, playlist, fingerprint)
            except DownloadCancelled:
                raise
            except (OSError, RuntimeError) as exc:
                raise RuntimeError('旧缓存的播放列表无法读取或已变化，不能安全合并；缓存保留，请先重试失败项') from exc
            save_recovery_snapshot(directory, playlist, self._cache_source_url)
            return preview
        finally:
            self._session.close()

    def export_partial(self, preview=None) -> str:
        """手动导出可用片段；不覆盖完整文件，不清理续传缓存。"""
        from pathlib import Path
        import shutil
        import uuid
        from .partial_download import read_partial_preview, output_cache_suffix, merge_partial_media
        from .merger import decrypt_segments

        target = temporary = None
        succeeded = False
        try:
            preview = preview or self.inspect_partial()
            directory = preview.cache_directory.resolve()
            if (
                directory.parent != Path(self._tmp_root).resolve()
                or directory.name != f'job-{preview.fingerprint[:16]}-{output_cache_suffix(self._output)}'
            ):
                raise RuntimeError('分片缓存路径不属于该下载项')
            self._acquire_cache_job_lock(os.path.normcase(str(directory)))
            self._tmp_dir = str(directory)
            current = read_partial_preview(directory, preview.playlist, preview.fingerprint)
            if current.available_indices != preview.available_indices:
                raise RuntimeError('分片缓存已变化，请重新预览后确认')
            self._check_stopped()
            segments = [preview.playlist.segments[index] for index in preview.available_indices]
            paths = [str(directory / f'seg_{index:05d}.ts') for index in preview.available_indices]
            selected = M3U8Playlist(segments=segments, has_encryption=preview.playlist.has_encryption)
            self._download_keys(selected)
            paths = decrypt_segments(segments, paths)
            if any(segment.init_section is not None for segment in segments):
                init_paths = self._download_initialization_sections(
                    preview.playlist, only_sections={segment.init_section for segment in segments},
                )
                paths = self._insert_initialization_sections(selected, paths, init_paths)
            original = Path(self._output).absolute()
            original.parent.mkdir(parents=True, exist_ok=True)
            needed = sum(Path(path).stat().st_size for path in paths) * 2 + 64 * 1024 * 1024
            if shutil.disk_usage(original.parent).free < needed:
                raise RuntimeError('磁盘空间不足，无法导出；原始分片已保留')
            for number in range(1, 10000):
                suffix = '' if number == 1 else f'_{number:02d}'
                candidate = original.with_name(f'{original.stem}_内容不完整{suffix}.mp4')
                try:
                    with candidate.open('xb'):
                        pass
                except FileExistsError:
                    continue
                target = candidate
                break
            if target is None:
                raise RuntimeError('同名不完整文件过多，请先整理保存目录')
            temporary = original.with_name(f'.partial-{uuid.uuid4().hex}.mp4')
            self._log(f'正在合并已有分片：{preview.available_segments}/{preview.total_segments}；原缓存保留')
            with merge_slot(self._stop_event, self._log):
                merge_partial_media(paths, temporary, self._stop_event)
            self._check_stopped()
            os.replace(temporary, target)
            succeeded = True
            self._log(f'已导出内容不完整文件：{target}；任务仍可重试补齐')
            return str(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            if target is not None and not succeeded and target.is_file() and target.stat().st_size == 0:
                target.unlink()
            self._session.close()
            self._release_cache_job_lock()

    def _fetch_m3u8_content(self, url: str) -> str:
        """获取 m3u8 文件内容.

        Args:
            url: m3u8 URL.

        Returns:
            m3u8 文件内容字符串.

        Raises:
            RuntimeError: 如果获取失败.
        """
        try:
            metadata = {}
            content = _fetch_small_with_retry(
                self._session, url, metadata=metadata, timeout=self._timeout,
                max_retries=self._max_retries, stop_event=self._stop_event,
            )
            text = content.decode("utf-8-sig", errors="replace")
            if text.lstrip().partition("\n")[0].strip() != "#EXTM3U":
                detail = (f"无效播放列表：{metadata['summary']}，{len(content)} 字节，"
                          f"{invalid_playlist_kind(text)}，缺少 #EXTM3U 文件头")
                self._log(detail)
                raise RuntimeError(detail)
            return text
        except requests.RequestException as e:
            response = getattr(e, "response", None)
            status_code = getattr(response, "status_code", None)
            raise PlaylistFetchError(url, status_code, e) from e

    def _resolve_playlist(self) -> M3U8Playlist:
        """解析 m3u8 播放列表，如果是 master playlist 则选择最高码率流.

        Returns:
            解析后的 M3U8Playlist（media playlist）.

        Raises:
            RuntimeError: 如果解析或选择流失败.
        """
        from m3u8_downloader.parser import M3U8Parser, select_best_stream

        # 第一次解析
        content = self._fetch_m3u8_content(self._url)
        parser = M3U8Parser(content, self._url)
        playlist = parser.parse()

        if playlist.is_master:
            # 选择最高码率流
            best_stream = select_best_stream(playlist)
            self._log(f"检测到多码率列表，选择最高码率: "
                      f"{best_stream.bandwidth} bps"
                      f"{f' ({best_stream.resolution})' if best_stream.resolution else ''}")

            # 获取选中流的 m3u8 内容并再次解析
            content = self._fetch_m3u8_content(best_stream.url)
            parser = M3U8Parser(content, best_stream.url)
            playlist = parser.parse()

        if not playlist.segments:
            raise RuntimeError("m3u8 播放列表中没有找到任何 TS 片段")

        return playlist

    def _download_keys(self, playlist: M3U8Playlist) -> None:
        """下载所有需要的解密密钥.

        Args:
            playlist: M3U8Playlist 对象.
        """
        seen_keys: dict = {}
        for segment in playlist.segments:
            self._check_stopped()
            if segment.key and segment.key.uri and segment.key.key is None:
                key_uri = segment.key.uri
                if key_uri in seen_keys:
                    # 复用已下载的密钥
                    segment.key.key = seen_keys[key_uri]
                else:
                    self._log("正在请求播放列表指定的解密密钥")
                    _download_key(
                        self._session, segment.key, self._timeout,
                        self._max_retries, self._stop_event,
                    )
                    seen_keys[key_uri] = segment.key.key

    def _download_initialization_sections(self, playlist: M3U8Playlist, only_sections=None) -> dict:
        """下载分段 MP4 的初始化数据，并按清单中的对象返回本地路径。"""
        sections = list(dict.fromkeys(
            segment.init_section for segment in playlist.segments
            if segment.init_section is not None
        ))
        paths = {}
        for index, section in enumerate(sections):
            if only_sections is not None and section not in only_sections:
                continue
            self._check_stopped()
            path = os.path.join(self._tmp_dir, f"init_{index:04d}.mp4")
            if os.path.isfile(path) and not os.path.islink(path) and os.path.getsize(path) > 0:
                paths[section] = path
                continue
            headers = None
            if section.byte_range:
                length_text, _, offset_text = section.byte_range.partition("@")
                length = int(length_text)
                offset = int(offset_text or 0)
                headers = {"Range": f"bytes={offset}-{offset + length - 1}"}
            data = _fetch_small_with_retry(
                self._session,
                section.url,
                timeout=self._timeout,
                max_retries=self._max_retries,
                stop_event=self._stop_event,
                request_headers=headers,
            )
            if section.byte_range:
                if len(data) == length:
                    pass
                elif len(data) >= offset + length:
                    # 部分站点忽略 Range 并返回整个资源，只保留清单指定区间。
                    data = data[offset:offset + length]
                else:
                    raise RuntimeError(
                        f"初始化片段字节范围不完整: {section.url}"
                    )
            if not data:
                raise RuntimeError(f"初始化片段为空: {section.url}")
            part_path = path + ".part"
            with open(part_path, "wb") as stream:
                stream.write(data)
            os.replace(part_path, path)
            paths[section] = path
        return paths

    @staticmethod
    def _insert_initialization_sections(playlist, segment_paths, init_paths):
        ordered = []
        previous = None
        for segment, path in zip(playlist.segments, segment_paths):
            section = segment.init_section
            if section is not None and section != previous:
                ordered.append(init_paths[section])
            ordered.append(path)
            previous = section
        return ordered

    def _download_one_segment(
        self, segment: M3U8Segment, seg_path: str,
    ) -> Tuple[int, bool, int]:
        meter = self._transfer_meter
        host = urlsplit(segment.url).hostname or ""
        with network_budget.slot(host, self._workers, self._stop_event):
            try:
                result = _download_segment_task(
                    self._get_worker_session(), segment, seg_path,
                    self._max_retries, self._timeout, self._stop_event,
                    self._speed_limiter,
                    on_bytes=(lambda count, size: meter.record(seg_path, count, size)) if meter else None,
                )
            except Exception as exc:
                status = response_status(exc)
                if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
                    status = 408
                network_budget.feedback(host, self._workers, status)
                raise
            if result[1]:
                network_budget.feedback(host, self._workers, 200)
            return result

    def _download_segments(self, playlist: M3U8Playlist) -> List[str]:
        """并发下载所有 TS 片段.

        Args:
            playlist: M3U8Playlist 对象.

        Returns:
            下载成功的文件路径列表（按片段顺序排列）.

        Raises:
            RuntimeError: 如果有片段下载失败.
        """
        self._check_stopped()
        self._prepare_segment_cache(playlist)

        total = len(playlist.segments)
        self._log(f"共 {total} 个 TS 片段，使用 {self._workers} 线程并发下载")

        # 构建下载任务
        tasks: List[Tuple[M3U8Segment, str]] = []
        for i, segment in enumerate(playlist.segments):
            seg_filename = f"seg_{i:05d}.ts"
            seg_path = os.path.join(self._tmp_dir, seg_filename)
            tasks.append((segment, seg_path))

        # 统计变量
        success_count = 0
        fail_count = 0
        retryable_failure = False
        last_failure = None
        total_bytes = 0
        start_time = time.time()
        self._transfer_meter = meter = _SegmentTransferMeter(tasks)
        last_report = time.monotonic()

        progress = ProgressBar(
            total=total, desc="下载进度", unit="个",
            disable=self._progress_callback is not None,
        )

        executor = ThreadPoolExecutor(max_workers=self._workers)
        futures = {}
        received = {}
        try:
            for segment, seg_path in tasks:
                future = executor.submit(self._download_one_segment, segment, seg_path)
                futures[future] = (segment, seg_path)

            pending_futures = set(futures)
            while pending_futures:
                self._check_stopped()
                completed_futures, pending_futures = wait(
                    pending_futures,
                    timeout=CANCEL_POLL_INTERVAL,
                    return_when=FIRST_COMPLETED,
                )
                for future in completed_futures:
                    _segment, seg_path = futures[future]
                    try:
                        _seq, success, size = future.result()
                        if success:
                            received[seg_path] = (_seq, size)
                            success_count += 1
                            total_bytes += size
                            meter.complete(seg_path, size)
                        else:
                            fail_count += 1
                            retryable_failure = True
                            self._log(f"片段 {seg_path} 下载失败")
                    except DownloadCancelled:
                        raise
                    except Exception as e:
                        fail_count += 1
                        last_failure = e
                        status = response_status(e)
                        diagnostic = f"HTTP {status}" if status else type(e).__name__
                        if isinstance(e, requests.exceptions.SSLError):
                            diagnostic = ("证书已过期 (certificate has expired)"
                                          if "expired" in str(e).lower() else "TLS 证书或连接异常")
                        self._log(f"分片序号 {_segment.sequence} 下载异常：{diagnostic}")
                        if isinstance(e, OSError) and getattr(e, "errno", None) == errno.ENOSPC:
                            raise
                        if _is_permanent_request_error(e):
                            for pending in pending_futures:
                                pending.cancel()
                            raise SegmentDownloadError(1, retryable=False,
                                message=f"媒体片段无法访问：{diagnostic}") from e
                        retryable_failure |= isinstance(e, requests.RequestException)

                    progress.update(1)
                completed = success_count + fail_count
                now = time.monotonic()
                if now - last_report >= PROGRESS_REPORT_INTERVAL or not pending_futures:
                    last_report = now
                    elapsed_now = time.time() - start_time
                    downloaded_bytes, speed_now = meter.sample()
                    eta = (
                        elapsed_now / completed * (total - completed)
                        if completed > 0 else 0
                    )
                    if self._progress_callback is not None:
                        self._progress_callback({
                            "playlist_duration": playlist.total_duration or None,
                            "percent": completed / total * 100 if total else 100,
                            "completed": completed,
                            "total": total,
                            "speed": speed_now,
                            "eta": eta,
                            "total_bytes": downloaded_bytes,
                        })
        except DownloadCancelled:
            for pending in futures:
                pending.cancel()
            self.cancel()
            if getattr(self._stop_event, "delete_requested", False):
                self._drain_cancelled_executor(executor)
            else:
                self._cache_lock_draining = True
                self._cleanup_complete.clear()
                cleanup_thread = threading.Thread(
                    target=self._drain_cancelled_executor,
                    args=(executor,),
                    daemon=True,
                    name="m3u8-download-cleanup",
                )
                try:
                    cleanup_thread.start()
                except RuntimeError:
                    self._drain_cancelled_executor(executor)
            raise
        except Exception:
            executor.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)
        finally:
            progress.close()
            if not self._stop_event.is_set():
                self._close_worker_sessions()

        elapsed = time.time() - start_time
        avg_speed = total_bytes / elapsed if elapsed > 0 else 0

        self._log(f"下载完成: 成功 {success_count}/{total}, "
                  f"总大小 {format_file_size(total_bytes)}, "
                  f"平均速度 {format_speed(avg_speed)}, "
                  f"耗时 {format_duration(elapsed)}")

        if fail_count > 0:
            raise SegmentDownloadError(fail_count, retryable=retryable_failure) from last_failure

        # 清单顺序与线程完成顺序无关。复核回执，不重复读取正常分片内容。
        paths = []
        try:
            for index, (segment, path) in enumerate(tasks, 1):
                self._check_stopped()
                seq, size = received[path]
                if seq != segment.sequence or not self._matches_receipt(path, size):
                    self._log(f"分片 {index} 合并前核对失败，仅补下该分片")
                    if os.path.lexists(path):
                        os.replace(path, path + ".invalid")
                    seq, success, size = self._download_one_segment(segment, path)
                    if not success or seq != segment.sequence or not self._matches_receipt(path, size):
                        raise SegmentDownloadError(1, retryable=True,
                            message=f"完整性异常：分片 {index} 补下后仍不匹配")
                paths.append(path)
        finally:
            self._close_worker_sessions()
        return paths

    @staticmethod
    def _matches_receipt(path, size):
        try:
            return size > 0 and not os.path.islink(path) and os.path.getsize(path) == size
        except OSError:
            return False

    def _cleanup_tmp(self) -> None:
        """清理临时目录."""
        if os.path.exists(self._tmp_dir):
            try:
                import shutil
                shutil.rmtree(self._tmp_dir)
                try:
                    os.rmdir(self._tmp_root)
                except OSError:
                    pass
                self._log("临时文件已清理")
            except OSError as e:
                self._log(f"清理临时文件失败: {e}")

    def _download_mp4(self) -> str:
        from m3u8_downloader.merger import validate_media_file

        output = os.path.abspath(self._output)
        os.makedirs(os.path.dirname(output), exist_ok=True)
        staged = output + ".download.mp4"
        if is_playback_url(self._url):
            self._session.headers.setdefault("Referer", "https://www.douyin.com/")
        self._log("正在下载 MP4 文件…")
        if not os.path.isfile(staged):
            success, _ = _download_with_retry(
                self._session, self._url, staged, max_retries=self._max_retries,
                timeout=self._timeout, stop_event=self._stop_event,
                speed_limiter=self._speed_limiter,
            )
            if not success:
                raise RuntimeError("MP4 下载失败")
        self._check_stopped()
        try:
            with merge_slot(self._stop_event, self._log):
                validate_media_file(staged)
        except Exception:
            os.remove(staged)
            raise
        self._check_stopped()
        os.replace(staged, output)
        return output

    def _repair_short_segments(self, playlist, paths, folder):
        """只在成品明显偏短时，检查单位时长体积最小的部分分片。"""
        from m3u8_downloader.tasking.media_review import segment_duration, duration_mismatch
        from m3u8_downloader.merger import decrypt_segments

        candidates = sorted(
            (os.path.getsize(path) / seg.duration, index)
            for index, (seg, path) in enumerate(zip(playlist.segments, paths))
            if seg.duration > 0
        )
        fixed = list(paths)
        for _, index in candidates[:12]:
            self._check_stopped()
            segment = playlist.segments[index]
            actual = segment_duration(paths[index])
            if not actual or actual >= segment.duration or not duration_mismatch(segment.duration, actual):
                continue
            self._log(f"分片 {index + 1} 只有 {actual:.2f} 秒，预期 {segment.duration:.2f} 秒，单独补下")
            fresh = os.path.join(folder, f"retry-{index}.ts")
            try:
                _, ok, _ = _download_segment_task(
                    self._session, segment, fresh, self._max_retries, self._timeout,
                    self._stop_event, self._speed_limiter,
                )
                if not ok:
                    continue
                decoded = decrypt_segments([segment], [fresh])[0]
                measured = segment_duration(decoded)
                if measured and not duration_mismatch(segment.duration, measured):
                    fixed[index] = decoded
            except DownloadCancelled:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                self._log(f"分片 {index + 1} 补下失败：{type(exc).__name__}")
        return fixed

    def _try_timeline_merge(self, paths, destination, expected):
        from m3u8_downloader.merger import merge_with_ffmpeg_concat, validate_media_file
        from m3u8_downloader.tasking.media_review import duration, duration_mismatch, timeline_gap

        self._check_stopped()
        try:
            merge_with_ffmpeg_concat([os.path.abspath(p) for p in paths], destination)
            self._check_stopped()
            validate_media_file(destination)
            seconds = duration(destination)
            if seconds and not duration_mismatch(expected, seconds) and not timeline_gap(destination):
                self._log(f"重新合并通过校验：{seconds:.2f} 秒")
                return seconds
        except DownloadCancelled:
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            self._log(f"重新合并失败：{exc}")
        return None

    def _merge_verified(self, playlist, paths, has_init):
        from m3u8_downloader.merger import merge_segments_to_mp4
        from m3u8_downloader.tasking.media_review import duration, duration_mismatch, timeline_gap

        if not self._output.endswith(".mp4"):
            return merge_segments_to_mp4(paths, self._output, self._use_ffmpeg)
        parent = os.path.dirname(os.path.abspath(self._output))
        os.makedirs(parent, exist_ok=True)
        expected = playlist.total_duration
        # 在目标卷暂存，防止覆盖旧成品，也避免多个任务共用合并文件。
        with tempfile.TemporaryDirectory(dir=parent, prefix=".m3u8-merge-") as folder:
            staged = os.path.join(folder, "result.mp4")
            merge_segments_to_mp4(segment_paths=paths, output_path=staged,
                                  use_ffmpeg=self._use_ffmpeg)
            self._check_stopped()
            actual = duration(staged)
            if expected and actual:
                self._log(f"时长校验：播放列表 {expected:.2f} 秒，成品 {actual:.2f} 秒")
            gap = timeline_gap(staged)
            if gap:
                self._log(f"时间线发现约 {gap:.2f} 秒的异常间隔")
            needed_repair = gap or duration_mismatch(expected, actual)
            if needed_repair:
                # 单独读取每段的时间线，尝试修复时间戳重置导致的异常。
                if not has_init and len(paths) > 1:
                    self._log("时长异常，正在按分片时间线重新合并")
                    alternative = os.path.join(folder, "repaired.mp4")
                    repaired = self._try_timeline_merge(paths, alternative, expected)
                    if repaired:
                        actual, staged, gap = repaired, alternative, None
                if not has_init and duration_mismatch(expected, actual) and actual < expected:
                    fixed = self._repair_short_segments(playlist, paths, folder)
                    if fixed != paths:
                        patched = os.path.join(folder, "patched.mp4")
                        repaired = self._try_timeline_merge(fixed, patched, expected)
                        if repaired:
                            actual, staged, gap = repaired, patched, None
                if gap or duration_mismatch(expected, actual):
                    import shutil
                    retained = os.path.join(self._tmp_dir, "incomplete.mp4")
                    os.makedirs(self._tmp_dir, exist_ok=True)
                    shutil.move(staged, retained)
                    reason = (f"音视频时间线存在 {gap:.2f} 秒异常间隔" if gap else
                              f"播放列表 {expected:.2f} 秒，成品 {actual:.2f} 秒，"
                              f"相差 {abs(expected - actual):.2f} 秒")
                    error = f"完整性异常：{reason}，已保留分片和异常文件 {retained}"
                    self._log(error)
                    raise IntegrityError(error)
            self._check_stopped()
            os.replace(staged, self._output)
            if needed_repair:
                self._log("完整性修复成功：重新合并并通过校验")
        return self._output

    def download(self) -> str:
        """执行完整的下载流程.

        Returns:
            最终输出文件路径.

        Raises:
            RuntimeError: 如果下载过程中出现不可恢复的错误.
        """
        start_time = time.time()
        try:
            self._check_stopped()
            path = urlsplit(self._url).path.lower()
            if path.endswith(".mp4") or (not path.endswith(".m3u8") and is_playback_url(self._url)):
                return self._download_mp4()
            self._log("正在解析 m3u8 播放列表")
            playlist = self._resolve_playlist()
            self._log(f"解析完成: {len(playlist.segments)} 个片段, "
                      f"总时长 {format_duration(playlist.total_duration)}"
                      f"{', 加密流' if playlist.has_encryption else ''}")

            self._check_stopped()
            if playlist.has_encryption:
                self._download_keys(playlist)

            segment_paths = self._download_segments(playlist)
            if not segment_paths or len(segment_paths) != len(playlist.segments):
                raise SegmentDownloadError(1, retryable=True, message="完整性异常：分片数量与清单不符")
            for index, path in enumerate(segment_paths, 1):
                self._check_stopped()
                if not os.path.isfile(path) or not os.path.getsize(path):
                    raise SegmentDownloadError(1, retryable=True,
                                               message=f"完整性异常：分片 {index} 缺失或为空")
            init_paths = self._download_initialization_sections(playlist)

            for attempt in range(2):
                self._check_stopped()
                try:
                    ready = segment_paths
                    if playlist.has_encryption:
                        from m3u8_downloader.merger import decrypt_segments
                        self._log("正在解密 TS 片段...")
                        ready = decrypt_segments(playlist.segments, segment_paths)
                    if init_paths:
                        ready = self._insert_initialization_sections(playlist, ready, init_paths)
                    self._check_stopped()
                    self._log("正在合并并校验视频...")
                    with merge_slot(self._stop_event, self._log):
                        output_path = self._merge_verified(playlist, ready, bool(init_paths))
                    break
                except (DownloadCancelled, IntegrityError):
                    raise
                except RuntimeError as exc:
                    if attempt or not playlist.has_encryption or not any(
                        text in str(exc) for text in ("解密失败", "转码失败", "媒体文件校验失败")
                    ):
                        raise
                    self._check_stopped()
                    self._log("加密媒体处理失败，重新请求清单指定的密钥并复用原分片，仅重试一次")
                    for segment in playlist.segments:
                        if segment.key and segment.key.uri:
                            segment.key.key = None
                    self._download_keys(playlist)
                    from .partial_download import save_recovery_snapshot
                    try:
                        save_recovery_snapshot(self._tmp_dir, playlist, self._cache_source_url)
                    except OSError:
                        self._log("未能更新离线恢复记录")
            # 仅在新成品提交后释放旧缓存中的同一文件，失败仍可按旧记录恢复。
            for source, target in self._reused_links:
                try:
                    if not source.is_symlink() and source.samefile(target):
                        source.unlink()
                except OSError:
                    pass
            self._cleanup_tmp()

            elapsed = time.time() - start_time
            output_size = os.path.getsize(output_path) if os.path.exists(output_path) else 0
            self._log("")
            self._log("下载完成！")
            self._log(f"输出文件: {os.path.abspath(output_path)}")
            self._log(f"文件大小: {format_file_size(output_size)}")
            self._log(f"总耗时: {format_duration(elapsed)}")
            return output_path
        finally:
            if not self._stop_event.is_set():
                self._close_worker_sessions()
            self._session.close()
            if not self._cache_lock_draining:
                self._release_cache_job_lock()
