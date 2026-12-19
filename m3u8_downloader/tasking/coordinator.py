"""提取与任务状态之间的协调层。"""

from __future__ import annotations

import threading
import time
import zlib

from .models import Candidate
from .service import TaskService
from ..content_verifier import ContentDuplicateVerifier
from ..extraction_errors import LoginRequiredError, LOGIN_REQUIRED_MESSAGE


class TaskCoordinator:
    def __init__(
        self, service: TaskService, *, extractor, retry_wait=None,
        content_verifier=None,
    ) -> None:
        self._service = service
        self._extractor = extractor
        self._retry_wait = retry_wait or (lambda event, delay: event.wait(delay))
        self._content_verifier = content_verifier or ContentDuplicateVerifier()

    @staticmethod
    def _is_retryable(error: Exception) -> bool:
        message = str(error).casefold()
        permanent = (
            "缺少 playwright", "缺少浏览器", "浏览器内核", "浏览器不可用",
            "地址格式", "链接格式", "不支持的地址", "用户停止",
        )
        return not any(token in message for token in permanent)

    @staticmethod
    def _retry_delay(task_id: str, retry_number: int) -> float:
        base = (3.0, 8.0)[retry_number - 1]
        spread_ms = (3000, 6000)[retry_number - 1]
        jitter = zlib.crc32(f"{task_id}:{retry_number}".encode("utf-8")) % spread_ms
        return base + jitter / 1000.0

    def run_extraction(self, task_id: str, stop_event=None, *, failed_item_ids=None):
        """同步执行一次提取；图形界面负责把本方法放入工作线程。"""
        stop_event = stop_event or threading.Event()
        task = self._service.start_extraction(task_id)
        if failed_item_ids is None and task.settings.failed_recovery_ids:
            failed_item_ids = tuple(task.settings.failed_recovery_ids)
        started_at = time.monotonic()
        recorded = False
        observed_urls: set[str] = set()
        recovery_candidates = {}

        def record_result(success: bool, mode: str, error: str = "") -> None:
            nonlocal recorded
            if recorded or stop_event.is_set():
                return
            recorded = True
            candidate_count = sum(
                1 for item in self._service.list_items(task_id) if item.valid
            )
            self._service.record_site_extraction(
                task_id, success=success, effective_mode=mode,
                elapsed_seconds=time.monotonic() - started_at,
                candidate_count=candidate_count, error=error,
            )

        def on_candidate(candidate: Candidate) -> None:
            observed_urls.add(candidate.url)
            if failed_item_ids is not None:
                recovery_candidates[candidate.url] = candidate
            else:
                self._service.add_candidates(task_id, [candidate])

        def on_title(title: str) -> None:
            if failed_item_ids is None:
                self._service.apply_page_title(task_id, title)

        mode = task.settings.extraction_mode
        if mode == "smart":
            preferred = task.settings.preferred_extraction_mode
            attempts = [False, True] if preferred == "normal" else [True, False]
        else:
            attempts = [mode == "deep"]
        last_error = None
        for mode_index, deep in enumerate(attempts):
            attempt_name = "深度模式" if deep else "普通模式"
            self._service.add_log(
                task_id, "信息", "提取", f"正在使用{attempt_name}提取网页",
            )
            for attempt_index in range(3):
                observed_urls.clear()
                recovery_candidates.clear()
                attempt_started = time.monotonic()
                try:
                    try:
                        candidates = list(self._extractor.extract(
                            task,
                            deep=deep,
                            on_candidate=on_candidate,
                            on_title=on_title,
                            stop_event=stop_event,
                        ) or [])
                        observed_urls.update(candidate.url for candidate in candidates)
                        if failed_item_ids is not None:
                            recovery_candidates.update({candidate.url: candidate for candidate in candidates})
                        else:
                            self._service.add_candidates(task_id, candidates)
                    finally:
                        items = self._service.list_items(task_id)
                        self._service.add_log(
                            task_id, "信息", "提取",
                            f"{attempt_name}第 {attempt_index + 1} 次尝试："
                            f"回传地址 {len(observed_urls)} 个，"
                            f"任务记录 {len(items)} 个，标记有效 {sum(item.valid for item in items)} 个，"
                            f"耗时 {time.monotonic() - attempt_started:.1f} 秒",
                        )
                    if stop_event.is_set():
                        return self._service.get_task(task_id)
                    has_candidates = (any(candidate.valid for candidate in recovery_candidates.values())
                                      if failed_item_ids is not None
                                      else any(item.valid for item in self._service.list_items(task_id)))
                    if has_candidates:
                        if failed_item_ids is not None:
                            result = self._service.apply_failed_recovery(task_id, recovery_candidates.values(), failed_item_ids)
                            record_result(True, "deep" if deep else "normal")
                            return result
                        self._service.finish_extraction(task_id)
                        finalized_items = self._service.list_items(task_id)
                        self._service.add_log(
                            task_id, "信息", "提取",
                            f"候选处理完成：有效候选 {sum(item.valid for item in finalized_items)} 个，"
                            f"同等时长备用 {sum(item.duration_backup for item in finalized_items)} 个",
                        )
                        record_result(True, "deep" if deep else "normal")
                        self._service.record_content_identity(task_id)
                        if task.settings.allow_content_duplicate:
                            self._service.add_log(
                                task_id, "信息", "任务",
                                "重新下载任务已跳过重复内容拦截",
                            )
                            return self._service.finish_parent_if_handled(task_id)
                        duplicate = self._service.find_content_duplicate(task_id)
                        if duplicate is not None:
                            match = self._content_verifier.matches(
                                duplicate,
                                self._service.list_items(duplicate.id),
                                self._service.get_task(task_id),
                                self._service.list_items(task_id),
                            )
                            if match is False:
                                self._service.add_log(
                                    task_id, "信息", "任务",
                                    "媒体抽样不同，已排除疑似重复并继续下载",
                                )
                                return self._service.finish_parent_if_handled(task_id)
                            self._service.add_log(
                                task_id, "警告", "任务",
                                (
                                    f"媒体抽样一致，发现疑似重复内容，已转为待处理；"
                                    f"已有任务：{duplicate.name}"
                                    if match is True else
                                    f"媒体抽样不可用，按媒体结构发现疑似重复内容，已转为待处理；"
                                    f"已有任务：{duplicate.name}"
                                ),
                            )
                            return self._service.hold_for_content_duplicate(
                                task_id, duplicate.id,
                            )
                        return self._service.finish_parent_if_handled(task_id)
                    last_error = RuntimeError("未找到可下载的 m3u8 链接")
                except Exception as exc:
                    last_error = exc
                    if stop_event.is_set():
                        return self._service.get_task(task_id)
                    if isinstance(exc, LoginRequiredError):
                        task = self._service.fail_extraction(task_id, LOGIN_REQUIRED_MESSAGE)
                        self._service.add_log(task_id, "警告", "提取", LOGIN_REQUIRED_MESSAGE)
                        record_result(False, "deep" if deep else "normal", LOGIN_REQUIRED_MESSAGE)
                        return task

                # 已记忆的普通模式失效后直接切到深度，避免在同一静态页面重复等待。
                if mode == "smart" and not deep and mode_index == 0:
                    break
                retry_number = attempt_index + 1
                if attempt_index < 2 and self._is_retryable(last_error):
                    delay = self._retry_delay(task_id, retry_number)
                    self._service.add_log(
                        task_id, "警告", "提取",
                        f"{attempt_name}未完成：{last_error}；"
                        f"将在 {delay:.1f} 秒后进行第 {retry_number} 次自动重试",
                    )
                    if self._retry_wait(stop_event, delay) or stop_event.is_set():
                        return self._service.get_task(task_id)
                    continue
                break

            if mode == "smart" and mode_index < len(attempts) - 1:
                next_name = "深度模式" if attempts[mode_index + 1] else "普通模式"
                self._service.add_log(
                    task_id, "警告", "提取",
                    f"{attempt_name}未完成：{last_error}；自动尝试{next_name}",
                )
                continue
            message = str(last_error or "提取失败")
            if mode == "smart":
                order = "深度模式和普通模式" if attempts[0] else "普通模式和深度模式"
                message = (
                    f"智能模式提取失败（已依次尝试{order}）。"
                    "该网页可能不使用 m3u8，或需要登录、Referer、Cookie。"
                )
            self._service.fail_extraction(task_id, message)
            record_result(False, "deep" if mode == "deep" else "normal", message)
            raise RuntimeError(message) from last_error
        message = str(last_error or "提取失败")
        if mode == "smart":
            message = "智能模式提取失败（已依次尝试深度模式和普通模式）"
        self._service.fail_extraction(task_id, message)
        record_result(False, "deep" if mode == "deep" else "normal", message)
        raise RuntimeError(message)
