"""下载恢复判断。签名变化可匹配，业务参数必须保留。"""
import re
from urllib.parse import urlsplit, parse_qsl


def response_status(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        status = getattr(error, "status_code", None) or getattr(
            getattr(error, "response", None), "status_code", None)
        if status is not None:
            return status
        error = error.__cause__ or error.__context__
    return None


def source_identity(url):
    parts = urlsplit(url)
    transient = {"signature", "expires", "token", "sign", "auth_key", "x-amz-signature",
                 "x-amz-date", "x-amz-expires", "x-amz-security-token"}
    query = tuple((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                  if k.lower() not in transient)
    return parts.scheme, parts.netloc, parts.path, query


def refreshed_url(original, candidates):
    urls = list(dict.fromkeys(c.url for c in candidates if getattr(c, "url", "")))
    matches = [url for url in urls if source_identity(url) == source_identity(original)]
    if len(matches) == 1:
        return matches[0]
    return None


def same_media_layout(previous, current):
    """仅允许分片签名变化，序号、时长、业务参数、初始化段及密钥必须一致。"""
    if not previous.segments or len(previous.segments) != len(current.segments):
        return False
    for old, new in zip(previous.segments, current.segments):
        if (old.sequence != new.sequence or not old.duration or old.duration != new.duration
                or old.byte_range != new.byte_range or old.init_section != new.init_section
                or source_identity(old.url) != source_identity(new.url)):
            return False
        if old.key or new.key:
            if not old.key or not old.key.key or old.key != new.key:
                return False
    return True


def retry_delay(error, default):
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime

    response = getattr(error, "response", None)
    if response is None or response.status_code not in {429, 503}:
        return default
    value = response.headers.get("Retry-After", "")
    try:
        seconds = int(value) if value.isdigit() else (
            parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        return max(default, min(seconds, 60))
    except (ValueError, TypeError, OverflowError):
        return default


def response_summary(response):
    mime = response.headers.get("Content-Type", "").split(";")[0].strip()
    if not re.fullmatch(r"[a-zA-Z0-9.+_-]{1,64}/[a-zA-Z0-9.+_-]{1,64}", mime):
        mime = "未知"
    return f"HTTP {response.status_code}，类型 {mime}"


def invalid_playlist_kind(text):
    prefix = text.lstrip()[:80].lower()
    if not prefix:
        return "空响应"
    if prefix.startswith(("<!doctype html", "<html", "<body", "<head")):
        return "HTML 网页"
    if prefix.startswith(("{", "[")):
        return "JSON 数据"
    if prefix.startswith("<"):
        return "XML 或标记文本"
    return "无法识别的内容"


def record_cache_state(directory):
    """仅在保留缓存时记录每段大小和修改时间，避免重读全部视频。"""
    import json
    import os
    from pathlib import Path
    from tempfile import NamedTemporaryFile
    root = Path(directory)
    if not root.is_dir():
        return
    records = {}
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name.startswith("seg_") and entry.name.endswith(".ts") and entry.is_file(follow_symlinks=False):
                stat = entry.stat()
                records[entry.name] = [stat.st_size, stat.st_mtime_ns]
    with NamedTemporaryFile(mode="w", dir=root, delete=False, encoding="utf8") as f:
        json.dump(records, f)
    os.replace(f.name, root / ".segment-state.json")


def cache_state(directory):
    import json
    from pathlib import Path
    try:
        state = json.loads((Path(directory) / ".segment-state.json").read_text(encoding="utf8"))
        return state if isinstance(state, dict) else {}
    except FileNotFoundError:
        return None  # 兼容尚未生成状态文件的旧缓存
    except (OSError, ValueError):
        return {}  # 已有索引损坏，禁止盲目复用


def unchanged_segment(path, state):
    if path.is_symlink() or not path.is_file():
        return False
    stat = path.stat()
    return stat.st_size > 0 and (state is None or
                                state.get(path.name) == [stat.st_size, stat.st_mtime_ns])
