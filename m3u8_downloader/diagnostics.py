"""以固定字段生成诊断摘要，禁止拼入原始消息、配置、地址或任务名称。"""
import re
from datetime import datetime

from . import __version__

_STATUS = {
    "not_ready": "未就绪", "pending_selection": "待选择", "pending_review": "待处理",
    "waiting": "等待", "running": "运行中", "downloading": "下载中", "merging": "合并中",
    "paused": "暂停", "retry_wait": "等待重试", "partial_failure": "部分失败",
    "failed": "失败", "completed": "已完成", "skipped": "已跳过", "unselected": "未选择",
    "not_required": "无需提取",
}


def _seconds(value):
    return f"{value:.2f}秒" if value else "未知"


def _event(entry):
    level = entry.level if entry.level in {"信息", "警告", "错误"} else "其他"
    tags = [name for name in ("提取", "下载", "合并", "校验", "时间线", "重试", "完整性异常",
                              "限流", "解密", "缓存", "备用", "HTML", "JSON", "XML", "空响应")
            if name in entry.message or name == entry.category]
    code = re.search(r"\bHTTP\s+([1-5]\d{2})\b", entry.message)
    segment = re.match(r"分片序号 ([0-9]{1,10}) 下载异常", entry.message)
    for prefix, action in (
        ("时长异常，正在按分片时间线", "动作：重新合并"),
        ("加密媒体处理失败，重新请求", "动作：刷新密钥"),
        ("完整性修复成功", "结果：修复成功"),
        ("完整性异常", "结果：校验未通过"),
    ):
        if entry.message.startswith(prefix):
            tags.append(action)
            break
    if segment:
        tags.append(f"分片序号 {int(segment[1])}")
    if code:
        tags.append("HTTP " + code[1])
    return f"{entry.created_at:%H:%M:%S} [{level}] " + ("、".join(tags) or "其他事件")


def report(service, task_id, level, after_id):
    tasks = [service.get_task(task_id)] if task_id else service.list_tasks()
    names = {task.id: f"任务 {i}" for i, task in enumerate(tasks, 1)}
    items = {task_id: service.list_items(task_id)} if task_id else service.list_all_items()
    settings = service.load_app_settings()
    lines = [f"M3U8 下载器 {__version__} 诊断摘要  {datetime.now():%Y-%m-%d %H:%M:%S}",
             f"提取上限 {settings.extraction_task_limit}，下载上限 {settings.download_task_limit}",
             "仅包含匿名任务状态与已记录事件，未推断根因。未知时长表示未取得可靠数据。"]
    for task in tasks:
        lines.append(f"\n{names[task.id]}  提取 {_STATUS.get(task.extraction_status.value, '未知')}  "
                     f"下载 {_STATUS[task.download_status.value]}  分片线程 {task.settings.segment_threads}  "
                     f"任务重试 {task.retry_count}/{task.settings.task_retries}")
        for item in items.get(task.id, ()):
            state = "完整性异常" if item.integrity_error and item.status.value == "failed" else _STATUS[item.status.value]
            delta = ""
            if item.playlist_duration and item.file_duration:
                delta = f"  时长差 {abs(item.playlist_duration - item.file_duration):.2f}秒"
            lines.append(f"下载项 {item.output_index}  {state}  进度 {item.progress_percent:.1f}%  "
                         f"网页 {_seconds(item.player_duration)}  清单 {_seconds(item.playlist_duration)}  "
                         f"成品 {_seconds(item.file_duration)}{delta}  已下载 {item.downloaded_bytes} 字节")
    lines.append("\n本次运行事件（按日志筛选，最近 300 条）")
    for entry in service.list_logs(task_id=task_id, level=level, after_id=after_id, latest=300):
        lines.append(f"{names.get(entry.task_id, '系统')}  {_event(entry)}")
    return "\n".join(lines) + "\n"
