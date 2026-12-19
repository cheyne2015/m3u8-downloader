"""父任务内部串行下载协调。"""

import threading
import time
import errno
import os
import uuid
from dataclasses import replace
from pathlib import Path

from m3u8_downloader.resource_control import merge_slot
from .models import ItemStatus
from . import media_review
from ..recovery import response_status
from .output import OutputPlanner
from .disk_space import DiskSpaceGuard
from ..merger import validate_media_file


class _MissingOutput(RuntimeError):
    retryable = True


class _InsufficientDiskSpace(RuntimeError):
    def __init__(self, free_bytes: int, required_bytes: int) -> None:
        self.free_bytes = free_bytes
        self.required_bytes = required_bytes
        super().__init__("磁盘空间不足")


class DownloadCoordinator:
    def __init__(self, service, *, downloader, output_planner=None, disk_guard=None) -> None:
        self._service = service
        self._downloader = downloader
        self._planner = output_planner or OutputPlanner()
        self._disk_guard = disk_guard or DiskSpaceGuard()

    def run_parent(self, task_id: str, stop_event=None, on_log=lambda _message: None):
        stop_event = stop_event or threading.Event()
        measured = {}
        self._service.prepare_output_paths(task_id, self._planner)
        task = self._service.get_task(task_id)
        waiting_items = [
            item for item in self._service.list_items(task_id)
            if item.status is ItemStatus.WAITING
        ]
        decision = self._disk_guard.check(task.save_directory, waiting_items)
        if not decision.can_start:
            return self._service.block_for_space(
                task_id, decision.free_bytes, decision.required_bytes
            )
        while not stop_event.is_set():
            self._service.prepare_output_paths(task_id, self._planner)
            waiting = [
                item for item in self._service.list_items(task_id)
                if item.status is ItemStatus.WAITING
            ]
            if not waiting:
                break
            item = self._service.start_item(task_id, waiting[0].id)
            task = self._service.get_task(task_id)
            try:
                pending = {}
                next_write = 0.0
                last_bytes = 0

                def report_progress(progress, item_id=item.id):
                    nonlocal next_write, last_bytes
                    pending.update(progress)
                    now = time.monotonic()
                    count = pending.get("downloaded", pending.get("total_bytes", 0))
                    if now < next_write and count - last_bytes < 32 * 1024 * 1024 and pending.get("percent", 0) < 100:
                        return
                    self._service.update_item_progress(task_id, item_id, pending)
                    pending.clear()
                    next_write, last_bytes = now + 0.25, count
                    remaining = [
                        replace(
                            candidate,
                            estimated_bytes=max(
                                0, candidate.estimated_bytes - candidate.downloaded_bytes
                            ) if candidate.estimated_bytes is not None else None,
                        ) for candidate in self._service.list_items(task_id)
                        if candidate.status in {ItemStatus.WAITING, ItemStatus.DOWNLOADING}
                    ]
                    live_decision = self._disk_guard.check(task.save_directory, remaining)
                    if not live_decision.can_start:
                        raise _InsufficientDiskSpace(
                            live_decision.free_bytes, live_decision.required_bytes
                        )

                try:
                    output = self._downloader.download(
                        task,
                        item,
                        Path(item.output_path),
                        stop_event=stop_event,
                        on_progress=report_progress,
                        on_log=on_log,
                    )
                finally:
                    if pending:
                        self._service.update_item_progress(task_id, item.id, pending)
                if not output or not Path(output).is_file() or not Path(output).stat().st_size:
                    raise _MissingOutput("下载未生成有效文件")
                seconds = media_review.duration(output)
                completed = self._service.complete_item(task_id, item.id, output, duration=seconds)
                if seconds:
                    measured[completed.id] = seconds
            except Exception as exc:
                if stop_event.is_set():
                    break
                if isinstance(exc, _InsufficientDiskSpace):
                    self._service.block_for_space(
                        task_id, exc.free_bytes, exc.required_bytes
                    )
                    on_log("磁盘空间不足，任务已自动暂停")
                    break
                if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
                    decision = self._disk_guard.check(task.save_directory, [])
                    self._service.block_for_space(
                        task_id, decision.free_bytes, decision.required_bytes
                    )
                    on_log("磁盘已写满，任务已自动暂停")
                    break
                status = response_status(exc)
                if status:
                    reason = {401: "需验证身份", 403: "访问被拒绝，请核对授权或链接",
                              404: "资源不存在", 410: "链接已失效", 429: "站点限流",
                              408: "请求超时"}.get(status, "请求失败")
                    on_log(f"下载项 {item.output_index} {reason}，HTTP {status}")
                elif "无效播放列表" in str(exc):
                    on_log("响应不是有效播放列表，请核对媒体地址及登录状态")
                if self._is_retryable(exc) and task.retry_count < task.settings.task_retries:
                    factor = 2 ** min(3, task.retry_count + int(status == 429))
                    delay = task.settings.retry_delay_seconds * factor
                    retrying = self._service.schedule_item_retry(task_id, item.id, str(exc), delay=delay)
                    if retrying.download_status.value == "retry_wait":
                        on_log(f"下载暂时失败，将在 {delay} 秒后自动重试"
                               f"（{retrying.retry_count}/{task.settings.task_retries}）")
                        break
                backup = self._service.activate_same_duration_backup(task_id, item.id)
                if backup is not None:
                    on_log(f"原候选未完成，已切换同时间备用下载项 {backup.output_index}")
                    continue
                self._service.fail_item(task_id, item.id, str(exc))
                on_log("当前下载项失败，已保留失败记录，继续处理后续下载项")
                continue
        if measured and not stop_event.is_set():
            self._review_durations(task_id, measured, stop_event, on_log)
        return self._service.finish_parent_if_handled(task_id)

    def _review_durations(self, task_id, measured, stop_event, on_log):
        groups = {}
        for item in self._service.list_items(task_id):
            if stop_event.is_set():
                return
            if item.status is not ItemStatus.COMPLETED or not item.output_path:
                continue
            # 重试前已完成的文件也必须实测，不能依靠网页估算值删除。
            seconds = measured.get(item.id) or media_review.duration(item.output_path)
            if media_review.duration_mismatch(item.player_duration, seconds):
                on_log(f"下载项 {item.output_index} 网页播放器 {item.player_duration:.2f} 秒，"
                       f"成品 {seconds:.2f} 秒，来源时长存在差异，已排除自动删除")
                continue
            if seconds and item.total_bytes > 0:
                groups.setdefault(seconds, []).append(item)
        for seconds, group in groups.items():
            if len(group) < 2 or seconds not in measured.values():
                continue
            keeper = max(group, key=lambda i: i.total_bytes)
            for item in group:
                if stop_event.is_set():
                    return
                if item.total_bytes < keeper.total_bytes:
                    try:
                        self._service.delete_smaller_output(task_id, keeper, item)
                    except OSError as exc:
                        on_log(f"同长文件未清理：{exc}")

    def validate_and_repair(
        self, task_id: str, item_id: str, *, stop_event=None,
        on_log=lambda _message: None,
    ) -> str:
        """校验已完成文件；损坏时在同目录重下并原子替换。"""
        stop_event = stop_event or threading.Event()
        task = self._service.get_task(task_id)
        item = self._service.get_item(task_id, item_id)
        output = Path(item.output_path)
        if not output.is_file():
            raise FileNotFoundError(f"找不到已完成文件：{output}")
        try:
            with merge_slot(stop_event, on_log):
                validate_media_file(output)
            on_log("媒体文件校验通过，无需修复")
            return "valid"
        except RuntimeError as exc:
            on_log(f"媒体文件校验失败：{exc}；正在重新下载到临时文件")

        temporary = output.with_name(
            f".{output.stem}.{uuid.uuid4().hex}.repair{output.suffix or '.mp4'}"
        )
        try:
            repaired = Path(self._downloader.download(
                task,
                item,
                temporary,
                stop_event=stop_event,
                on_progress=lambda _progress: None,
                on_log=on_log,
            ))
            with merge_slot(stop_event, on_log):
                validate_media_file(repaired)
            if stop_event.is_set():
                raise RuntimeError("用户取消修复")
            os.replace(repaired, output)
            self._service.complete_item(task_id, item_id, output)
            on_log("媒体文件已校验并修复")
            return "repaired"
        except Exception:
            for path in {temporary, Path(str(temporary) + ".part")}:
                try:
                    if path.is_file():
                        path.unlink()
                except OSError:
                    pass
            raise

    def inspect_partial(self, task_id, item_id, *, stop_event=None, on_log=lambda _message: None):
        task, item = self._partial_target(task_id, item_id)
        return self._downloader.inspect_partial(
            task, item, stop_event=stop_event or threading.Event(), on_log=on_log,
        )

    def export_partial(self, task_id, item_id, preview, *, stop_event=None, on_log=lambda _message: None):
        task, item = self._partial_target(task_id, item_id)
        # 导出不是 complete_item：原任务保持失败，可继续重试补齐。
        return self._downloader.export_partial(
            task, item, preview, stop_event=stop_event or threading.Event(), on_log=on_log,
        )

    def _partial_target(self, task_id, item_id):
        task = self._service.get_task(task_id)
        item = self._service.get_item(task_id, item_id)
        if item.status is not ItemStatus.FAILED or not item.output_path:
            raise RuntimeError('仅失败且保留保存路径的下载项可以合并已有片段')
        return task, item

    @staticmethod
    def _is_retryable(error: Exception) -> bool:
        retryable = getattr(error, "retryable", None)
        if retryable is not None:
            return bool(retryable)
        status = response_status(error)
        if status is not None:
            return status in {408, 429, 500, 502, 503, 504}
        if isinstance(error, (ConnectionError, TimeoutError)):
            return True
        message = str(error).casefold()
        return any(token in message for token in (
            "timeout", "timed out", "connection", "network", "断线", "网络",
            "500", "502", "503", "504",
        ))
