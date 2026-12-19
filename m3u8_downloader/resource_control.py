"""进程内共享的分片限流和合并调度。"""
import threading
import time
from contextlib import contextmanager


def _check(stop):
    if stop is not None and stop.is_set():
        from .downloader import DownloadCancelled
        raise DownloadCancelled("用户停止")


class NetworkBudget:
    def __init__(self):
        self._condition = threading.Condition()
        self._limits = {}
        self._active = {}

    def limit(self, host, maximum):
        with self._condition:
            row = self._limits.get(host)
            if row and time.monotonic() - row[2] > 120:
                self._limits.pop(host)
                row = None
            return min(maximum, row[0]) if row else maximum

    def feedback(self, host, maximum, status):
        with self._condition:
            current = self.limit(host, maximum)
            now = time.monotonic()
            if status in (408, 429, 502, 503, 504):
                if len(self._limits) >= 256 and host not in self._limits:
                    self._limits.pop(min(self._limits, key=lambda key: self._limits[key][2]))
                ceiling = max(maximum, self._limits[host][3]) if host in self._limits else maximum
                self._limits[host] = (max(1, current // 2), 0, now, ceiling)
            elif host in self._limits and status in (200, 206):
                cap, successes, _, ceiling = self._limits[host]
                successes += 1
                if successes >= 8:
                    cap, successes = cap + 1, 0
                if cap >= ceiling:
                    self._limits.pop(host)
                else:
                    self._limits[host] = (cap, successes, now, ceiling)
            self._condition.notify_all()

    @contextmanager
    def slot(self, host, maximum, stop):
        with self._condition:
            # 正常时由各自线程池限制，不把多个父任务的并发上限合并。
            while host in self._limits and self._active.get(host, 0) >= self.limit(host, maximum):
                _check(stop)
                self._condition.wait(0.1)
            _check(stop)
            self._active[host] = self._active.get(host, 0) + 1
        try:
            yield
        finally:
            with self._condition:
                self._active[host] -= 1
                if not self._active[host]:
                    del self._active[host]
                self._condition.notify_all()


network_budget = NetworkBudget()
_merge = threading.BoundedSemaphore(1)
_peak_bytes = 0


def observe_memory(memory):
    global _peak_bytes
    _peak_bytes = max(_peak_bytes, memory)


@contextmanager
def merge_slot(stop, log=None):
    _check(stop)
    if not _merge.acquire(blocking=False):
        if log:
            log("等待其他任务完成合并校验")
        while not _merge.acquire(timeout=0.1):
            _check(stop)
    started = time.monotonic()
    try:
        _check(stop)
        yield
    finally:
        _merge.release()
        if log:
            peak = f"{_peak_bytes / 1048576:.1f} MiB" if _peak_bytes else "未采样"
            log(f"合并校验耗时 {time.monotonic() - started:.2f} 秒，本次运行进程树内存采样峰值 {peak}")
