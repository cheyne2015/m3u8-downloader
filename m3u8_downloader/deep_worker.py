#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""深度模式子进程 worker：用系统 Python 的 playwright 抓取页面中的 m3u8 链接.

背景
----
冻结 EXE（PyInstaller）内**无法** import 外部 site-packages（FrozenImporter 使
PathFinder 无法接管），因此 :func:`m3u8_downloader.extractor._deep_extract` 在
冻结环境下改为「调用系统 Python 执行本脚本」：本脚本用 playwright 打开页面、
收集 m3u8 链接，结果以 JSON 打印到 stdout，EXE 侧解析并构造候选。

用法::

    <python> deep_worker.py --url <页面URL> [--timeout 30] [--wait-ms 5000]
                            [--browsers-path <路径>]

协议
----
* 成功：stdout 输出单行 ``{"urls": [...], "title": "..."}``，退出码 ``0``；
* ``--stream``：发现链接时先输出 ``{"event": "candidate", "url": "..."}``，
  每行立即刷新，最后仍输出完整结果；默认协议不变。
* ``--server``：启动一次 Chromium，通过 stdin/stdout 的逐行 JSON 协议处理多个
  请求；每个请求使用独立浏览器环境，事件均带 ``request_id``。
* 失败：原因写到 stderr，退出码非 0：

  * ``2`` —— 缺少 playwright（``ModuleNotFoundError``）；
  * ``3`` —— 缺少浏览器内核（``Executable doesn't exist``）；
  * ``4`` —— 其他执行失败。

设计约束
--------
* 除 playwright 外**只依赖标准库**，且**不在模块级 import playwright**
  （否则无法区分「模块缺失」与「运行失败」）；
* 不依赖 ``m3u8_downloader`` 包：可用时复用 :mod:`m3u8_downloader.extractor`
  的判定函数（单一事实来源），不可用时（典型为冻结 EXE，包内只有本文件）
  回退到内联副本，见 :func:`_load_shared_matchers`；
* 所有诊断信息走 **stderr**，stdout 只允许出现 JSON，便于父进程解析。
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from http.cookies import SimpleCookie
from typing import Callable, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

try:
    from m3u8_downloader.douyin import video_id, find_video_record, find_rendered_video, playback_urls, is_share_link
except ImportError:
    from douyin import video_id, find_video_record, find_rendered_video, playback_urls, is_share_link

try:
    from m3u8_downloader.extraction_errors import LoginRequiredError, LoginGate, LOGIN_EVIDENCE_SCRIPT
except ImportError:
    from extraction_errors import LoginRequiredError, LoginGate, LOGIN_EVIDENCE_SCRIPT


_DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


def browser_context_options(headers=None):
    """只传递浏览器必需的请求设置，不把 Cookie 作为全局请求头。"""
    headers = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    options = {"user_agent": headers.get("user-agent") or _DESKTOP_USER_AGENT}
    if headers.get("referer"):
        options["extra_http_headers"] = {"Referer": headers["referer"]}
    return options


def browser_origin_cookies(url, headers=None):
    """请求头仅绑定原主机；JSON 导出保留其原有站点域名范围。"""
    exported = (headers or {}).get("_browser_cookies")
    if isinstance(exported, list):
        host = (urlsplit(url).hostname or "").lower()
        return [cookie for cookie in exported if isinstance(cookie, dict)
                and isinstance(cookie.get("domain"), str)
                and (host == cookie["domain"].lstrip(".").lower()
                     or (cookie["domain"].startswith(".")
                         and host.endswith(cookie["domain"].lower())))]
    raw = next((str(value) for key, value in (headers or {}).items()
                if str(key).lower() == "cookie"), "")
    if not raw:
        return []
    parsed = SimpleCookie()
    try:
        parsed.load(raw)
    except Exception:
        return []
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}/"
    return [{"name": name, "value": morsel.value, "url": origin}
            for name, morsel in parsed.items()]

# 只检查已完成的小型文本响应，不额外请求接口或读取媒体分片。
_PLAYLIST_MIMES = frozenset({"application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl", "application/m3u8", "video/mpegurl", "video/x-mpegurl"})
_SNIFF_MIMES = frozenset({"text/plain", "application/octet-stream"})
_MAX_SNIFF_BYTES = 256 * 1024
_MAX_SNIFF_RESPONSES = 32


class _VerifiedPlaylistURL(str):
    verified_playlist = True


def _verified_urls(urls):
    return [value for value in urls if getattr(value, "verified_playlist", False)]


def _playlist_response_kind(response) -> str:
    if not 200 <= response.status < 300:
        return ""
    headers = response.headers
    mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if mime in _PLAYLIST_MIMES:
        return "typed"
    is_json = mime in ("application/json", "text/json") or mime.endswith("+json")
    if (mime in _SNIFF_MIMES or is_json) and response.request.resource_type in ("xhr", "fetch"):
        try:
            size = int(headers.get("content-length", ""))
        except (ValueError, TypeError):
            return ""
        # 压缩后大小不能约束解压后的 body，因此不检查压缩响应。
        if 0 < size <= _MAX_SNIFF_BYTES and headers.get("content-encoding", "identity").lower() == "identity":
            return "json" if is_json else "sniff"
    return ""


def _has_playlist_header(body: bytes) -> bool:
    if len(body) > _MAX_SNIFF_BYTES:
        return False
    body = body.removeprefix(b"\xef\xbb\xbf").lstrip()
    return body.startswith(b"#EXTM3U") and (len(body) == 7 or body[7:8] in (b"\r", b"\n"))


def _inspect_small_body(kind, address, body, add):
    if kind == "sniff":
        if _has_playlist_header(body):
            add(address, verified=True)
        return
    if len(body) > _MAX_SNIFF_BYTES or b"m3u8" not in body.lower():
        return
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return

    def walk(value, field="", depth=0):
        if depth > 10:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                key = key.lower().replace("_", "").replace("-", "")
                if key in {"ad", "ads", "advert", "advertisement", "preroll", "recommend",
                           "recommended", "recommendations", "related", "comments", "playlistads"}:
                    continue
                walk(child, key, depth + 1)
        elif isinstance(value, list):
            for child in value:
                walk(child, field, depth + 1)
        elif isinstance(value, str) and field in {
                "url", "src", "hls", "hlsurl", "m3u8", "m3u8url", "playurl",
                "videourl", "streamurl", "file", "sources", "streams", "playurls"}:
            if (len(value) <= 4096 and value.startswith(("https://", "http://", "/"))
                    and "m3u8" in value.lower() and not any(c.isspace() for c in value)):
                add(urljoin(address, value))
    walk(payload)


def _reserve_inspection(kind, address, sniffed):
    if kind not in ("sniff", "json") or (kind, address) in sniffed:
        return False
    # 独立预算，普通接口不能挤占无扩展名清单的检查机会。
    limit = 16 if kind == "json" else _MAX_SNIFF_RESPONSES
    if sum(k == kind for k, _ in sniffed) >= limit:
        return False
    sniffed.add((kind, address))
    return True


def _inspect_finished_playlist(request, add, sniffed: set) -> None:
    try:
        response = request.response()
        if response is None:
            return
        kind = _playlist_response_kind(response)
        if kind == "typed":
            add(response.url, verified=True)
        elif _reserve_inspection(kind, response.url, sniffed):
            _inspect_small_body(kind, response.url, response.body(), add)
    except Exception:
        pass


def _observe_playlist_response(response, add) -> None:
    """明确的播放列表类型在响应头到达时就回传，不等待正文。"""
    try:
        if _playlist_response_kind(response) == "typed":
            add(response.url, verified=True)
        else:
            add(response.url)
    except Exception:
        add(getattr(response, "url", ""))

EXIT_OK = 0
EXIT_NO_PLAYWRIGHT = 2
EXIT_NO_BROWSER = 3
EXIT_RUNTIME_ERROR = 4

# DOM 就绪后轮询等待的间隔（毫秒）。总预算仍是 --wait-ms，收集到 m3u8 即提前返回。
_POLL_INTERVAL_MS = 500

# 深度模式请求拦截：仅当 media 类型 URL 以这些分片扩展名结尾时才 abort
_SEGMENT_EXTS = frozenset({".ts", ".mp4", ".m4s", ".m4a", ".aac", ".webm"})
# 收集到 m3u8 后，再静默等待的毫秒数（确认没有新的 m3u8 才收工）
_SETTLE_MS = 2500
# 至少收集的毫秒数（避免页面刚打开时的瞬间早期请求造成过早停等）
_MIN_COLLECT_MS = 800
_PAGES_PER_BROWSER = 3

# 每个视频元素只尝试一次静音播放，不点击网页按钮。
PLAYER_METADATA_SCRIPT = """(() => {
    const samples = new Map();
    const excluded = video => video.closest(
        '.ad-player,.video-ads,.vjs-ad-playing,[data-ad],[data-live="true"],.live-player');
    window[Symbol.for('m3u8-downloader.exclude')] = excluded;
    window[Symbol.for('m3u8-downloader.metadata')] = samples;
    const record = ({target: video}) => {
        if (!(video instanceof HTMLVideoElement) || excluded(video)) return;
        const {currentSrc, duration} = video;
        if (Number.isFinite(duration) && duration > 0 && /^https?:/.test(currentSrc)
                && (samples.size < 128 || samples.has(currentSrc))) {
            samples.set(currentSrc, duration);
        }
    };
    document.addEventListener('loadedmetadata', record, true);
    document.addEventListener('durationchange', record, true);
})()"""


VIDEO_DISCOVERY_SCRIPT = """() => {
    const history = window[Symbol.for('m3u8-downloader.metadata')];
    const samples = history ? Array.from(history) : [];
    if (history) history.clear();
    const key = Symbol.for('m3u8-downloader.discovery.videos');
    const attempted = window[key] || (window[key] = new WeakSet());
    for (const video of document.querySelectorAll('video')) {
        const exclude = window[Symbol.for('m3u8-downloader.exclude')];
        if ((!exclude || !exclude(video)) && Number.isFinite(video.duration) && video.duration > 0 &&
            /^https?:/.test(video.currentSrc)) samples.push([video.currentSrc, video.duration]);
        if (attempted.has(video)) continue;
        attempted.add(video);
        try {
            video.muted = true;
            const result = video.play();
            if (result && typeof result.catch === 'function') result.catch(() => {});
        } catch (_) {}
    }
    return samples;
}"""


def required_browser_count(active_pages: int) -> int:
    """按每三个活动网页一套 Chromium 计算所需浏览器数量。"""
    pages = max(0, int(active_pages or 0))
    return 0 if pages == 0 else (pages + _PAGES_PER_BROWSER - 1) // _PAGES_PER_BROWSER


# ===== 判定逻辑（优先复用 extractor，回退内联副本） =====
# ⚠ 以下三处与 m3u8_downloader/extractor.py 中的同名实现保持同步，
#   tests/test_deep_worker.py 有「两份实现一致性」的断言，改动需同步两处。
_FALLBACK_M3U8_ABS_RE = re.compile(
    r'https?://[^\s"\'()\[\]<>\\]+?\.m3u8[^\s"\'()\[\]<>\\]*', re.I
)
_FALLBACK_M3U8_QUOTED_RE = re.compile(
    r'["\']([^"\'\s()\[\]<>\\]+?\.m3u8[^"\'\s()\[\]<>\\]*)["\']', re.I
)

# URL 长度上限，与 extractor._is_m3u8_like 保持一致
_MAX_URL_LEN = 512


def _fallback_is_m3u8_like(raw: str) -> Optional[str]:
    """判定并清洗「疑似 m3u8 URL」（内联副本，仅在无法 import extractor 时使用）.

    Args:
        raw: 原始命中串（可能带反斜杠/句点/逗号等尾部垃圾）.

    Returns:
        清洗后的原始串；不是疑似 m3u8 URL 时返回 None.
    """
    if not raw:
        return None
    cleaned = raw.strip().rstrip("\\.,;:!")
    if ".m3u8" not in cleaned.lower():
        return None
    if len(cleaned) > _MAX_URL_LEN:
        return None
    return cleaned


def _load_shared_matchers() -> Tuple[re.Pattern, re.Pattern, Callable[[str], Optional[str]]]:
    """尽量复用 extractor 的判定逻辑，拿不到时回退到内联副本.

    冻结 EXE 场景下 ``sys._MEIPASS/m3u8_downloader/`` 下只有本脚本一个文件，
    ``m3u8_downloader.extractor`` 不可导入，此时使用内联副本。

    Returns:
        ``(M3U8_ABS_RE, M3U8_QUOTED_RE, _is_m3u8_like)`` 三元组.
    """
    package_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if package_parent and package_parent not in sys.path:
        # append 而非 insert：避免包目录内的 cli/utils 等模块遮蔽同名的标准库/依赖
        sys.path.append(package_parent)
    try:
        from m3u8_downloader.extractor import (  # type: ignore[import-not-found]
            M3U8_ABS_RE,
            M3U8_QUOTED_RE,
            _is_m3u8_like,
        )

        return M3U8_ABS_RE, M3U8_QUOTED_RE, _is_m3u8_like
    except Exception:
        return _FALLBACK_M3U8_ABS_RE, _FALLBACK_M3U8_QUOTED_RE, _fallback_is_m3u8_like


# 模块级解析一次即可（本次进程内恒定）
M3U8_ABS_RE, M3U8_QUOTED_RE, _is_m3u8_like = _load_shared_matchers()


def _log(message: str) -> None:
    """诊断信息统一走 stderr，保证 stdout 只有 JSON."""
    print(message, file=sys.stderr, flush=True)


def _normalize_proxy(proxy: str) -> str:
    """把用户输入的代理地址规范化为带协议头的完整 URL（与父进程一致）.

    Args:
        proxy: 用户输入的代理字符串（可能缺协议头）.

    Returns:
        带协议头的代理 URL；空输入返回空字符串.
    """
    proxy = (proxy or "").strip()
    if not proxy:
        return ""
    if proxy.startswith(("http://", "https://", "socks5://", "socks5h://", "socks4://")):
        return proxy
    return "http://" + proxy


def _safe_abort(route) -> None:
    """「安全」请求拦截：只拦无助于 m3u8 发现的静态资源与分片，其余放行.

    仅 abort ``image`` / ``font``；对 ``media`` 类型只在 URL 以常见
    分片扩展名（.ts/.mp4/.m4s/.m4a/.aac/.webm）结尾时才拦截，避免误杀没有 ``.m3u8``
    后缀的播放列表（有些站点用 /playlist/xxxx 这种地址提供 m3u8）。
    """
    try:
        resource_type = (route.request.resource_type or "").lower()
    except Exception:
        resource_type = ""
    if resource_type in ("image", "font"):
        try:
            route.abort()
        except Exception:
            pass
        return
    if resource_type == "media":
        try:
            url_lower = (route.request.url or "").lower()
        except Exception:
            url_lower = ""
        if any(url_lower.endswith(ext) for ext in _SEGMENT_EXTS):
            try:
                route.abort()
            except Exception:
                pass
            return
    try:
        route.continue_()
    except Exception:
        pass


def _collect_urls(url: str, timeout: int, wait_ms: int, proxy: str = "",
                  on_candidate: Optional[Callable[[str], None]] = None,
                  on_title: Optional[Callable[[str], None]] = None,
                  browser_headers=None) -> Tuple[List[str], str]:
    """用 playwright 打开页面并收集 m3u8 链接.

    收集两条路：网络响应中的 URL + 最终 DOM 文本扫描（兼容脚本拼接但
    未真正发起请求的情形）。

    Args:
        url: 页面绝对 URL.
        timeout: 导航超时秒数.
        wait_ms: 网络静默后额外等待毫秒数.
        proxy: 手动代理地址（如 ``127.0.0.1:7897``）；非空时浏览器走代理.
        on_candidate: 每发现一条候选时回调（流式）。
        on_title: 标题一旦可用即回调（在导航 commit 后立即触发，早于候选链接）.

    Returns:
        ``(found, title)`` 元组：去重后的原始 URL 字符串列表（可能含相对路径，
        交给父进程 urljoin 归一化）+ 页面标题（``page.title()``，可能为空）。

    Raises:
        ImportError: 缺少 playwright.
        Exception: playwright / 浏览器执行失败（含浏览器内核缺失）.
    """
    # 延迟导入：让「模块缺失」与「运行失败」可区分
    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    gate = LoginGate()
    found: List[str] = []
    seen: set = set()
    title = ""
    # 最近一次「新发现 m3u8」的时间戳（静默窗口判定用），用列表包一层便于闭包改写。
    _last_new: List[float] = [time.time()]

    def _add(raw: str, verified: bool = False) -> None:
        """加入一条命中（清洗 + 去重），回调里抛异常会被 playwright 吞掉."""
        try:
            cleaned = raw if verified and len(raw) <= 4096 and raw.startswith(("http://", "https://")) else _is_m3u8_like(raw or "")
            if cleaned:
                cleaned = urljoin(url, cleaned)
        except Exception:
            return
        if cleaned and cleaned not in seen:
            if verified:
                cleaned = _VerifiedPlaylistURL(cleaned)
            seen.add(cleaned)
            found.append(cleaned)
            _last_new[0] = time.time()
            if on_candidate:
                on_candidate(cleaned)

    content = ""
    with sync_playwright() as p:
        # 精简的启动参数：禁用 GPU / dev-shm / 扩展 / 首次运行提示；
        # 刻意不加 --no-sandbox：用户在 GUI 里粘贴的是不可信网页，沙箱是必要的
        # 安全边界，且 Windows 下以当前用户启动 chromium 本就无需 --no-sandbox。
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-gpu", "--disable-dev-shm-usage", "--disable-extensions", "--no-first-run"],
        )
        try:
            proxy_cfg: dict = browser_context_options(browser_headers)
            if proxy:
                proxy_cfg["proxy"] = {"server": _normalize_proxy(proxy)}
            page = browser.new_page(**proxy_cfg)
            page.on("pageerror", gate.observe)
            cookies = browser_origin_cookies(url, browser_headers)
            if cookies:
                page.context.add_cookies(cookies)

            # 「安全」请求拦截：只拦无助于 m3u8 发现的静态资源与分片，
            # 其余一律放行，避免误杀无扩展名的 m3u8 播放列表。
            try:
                page.route("**/*", _safe_abort)
            except Exception:
                pass

            def _on_response(resp) -> None:
                try:
                    _observe_playlist_response(resp, _add)
                except Exception:
                    pass

            page.on("response", _on_response)
            sniffed = set()
            page.on("requestfinished", lambda request: _inspect_finished_playlist(request, _add, sniffed))
            pending_requests = []
            page.on("request", lambda request: pending_requests.append(request.url)
                    if _is_m3u8_like(request.url) else None)
            # 用 commit 而非 domcontentloaded：只要浏览器开始加载页面即着手收集，
            # 更早拿到首屏发起的 m3u8 请求；导航失败（404/超时/无网）也不直接抛
            # 异常，而是带着已收集到的候选返回，尽可能多给结果。
            try:
                navigation = page.goto(url, wait_until="commit", timeout=int(timeout) * 1000)
                if getattr(navigation, "status", None) == 401:
                    gate.required = True
            except Exception as goto_exc:
                _log(f"[deep_worker] 导航未完成，仍返回已收集的候选：{goto_exc}")
            # 标题尽早回传：导航 commit 后立即取一次；若为空，在静默收集循环里
            # 持续重试，一旦拿到非空标题就立即回传，保证标题不晚于候选链接到达。
            # （commit 时 <title> 可能尚未解析完成，page.title() 会短暂返回空。）
            def _try_emit_title() -> None:
                nonlocal title
                if title or not on_title:
                    return
                try:
                    t = page.title() or ""
                except Exception:
                    t = ""
                if t:
                    title = t
                    on_title(t)

            _try_emit_title()
            # 静默窗口收集：首次收集到 m3u8 后，再静默 _SETTLE_MS 毫秒确认没有
            # 新的 m3u8 才收工；同时保证至少收集 _MIN_COLLECT_MS 毫秒，避免页面刚
            # 打开时瞬间的早期请求造成过早停等。wait_ms 作为总预算上限。
            deadline = time.time() + int(wait_ms) / 1000.0
            start = time.time()
            while time.time() < deadline:
                _try_emit_title()
                while pending_requests:
                    _add(pending_requests.pop(0))
                for frame in getattr(page, "frames", []):
                    try:
                        frame.evaluate(VIDEO_DISCOVERY_SCRIPT)
                    except Exception:
                        continue
                quiet_ms = (time.time() - _last_new[0]) * 1000
                if (
                    found
                    and quiet_ms >= _SETTLE_MS
                    and (time.time() - start) * 1000 >= _MIN_COLLECT_MS
                ):
                    break
                try:
                    page.wait_for_timeout(_POLL_INTERVAL_MS)
                except Exception:
                    pass
            try:
                content = page.content() or ""
            except Exception:
                content = ""
            for frame in getattr(page, "frames", []):
                try:
                    frame_content = frame.content() or ""
                    for matcher in (M3U8_ABS_RE, M3U8_QUOTED_RE):
                        for match in matcher.finditer(frame_content):
                            raw = match.group(1) if matcher is M3U8_QUOTED_RE else match.group(0)
                            _add(urljoin(frame.url, raw))
                except Exception:
                    continue
            _try_emit_title()
            try:
                title = page.title() or title
            except Exception:
                pass
            if not found:
                gate.observe_title(title)
                for frame in getattr(page, "frames", []):
                    try:
                        gate.observe(frame.evaluate(LOGIN_EVIDENCE_SCRIPT) or "")
                    except Exception:
                        pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    # 最终 DOM 文本再扫一遍（兼容脚本里拼接、但未走网络请求的情形）
    for match in M3U8_ABS_RE.finditer(content):
        _add(match.group(0))
    for match in M3U8_QUOTED_RE.finditer(content):
        _add(match.group(1))
    if not found and gate.required:
        raise LoginRequiredError()
    return found, title


def _build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器."""
    parser = argparse.ArgumentParser(
        prog="deep_worker.py",
        description="深度模式子进程：用 playwright 抓取页面中的 m3u8 链接（JSON 输出）",
    )
    parser.add_argument("--url", help="待抓取的页面 URL；常驻服务模式不需要")
    parser.add_argument("--server", action="store_true", help="以常驻深度提取服务运行")
    parser.add_argument(
        "--max-pages", type=int, default=6,
        help="常驻服务最多同时打开的页面数（默认 6）",
    )
    parser.add_argument("--stream", action="store_true", help="逐行输出候选事件，最后输出完整结果")
    parser.add_argument("--timeout", type=int, default=30, help="导航超时秒数（默认 30）")
    parser.add_argument(
        "--wait-ms", type=int, default=5000, help="网络静默后额外等待毫秒数（默认 5000）"
    )
    parser.add_argument(
        "--browsers-path",
        default="",
        help="playwright 浏览器目录（缺省时使用环境变量或 Playwright 官方缓存目录）",
    )
    parser.add_argument(
        "--proxy",
        default="",
        help="手动代理地址（如 127.0.0.1:7897），浏览器走代理访问页面",
    )
    return parser


async def _safe_abort_async(route) -> None:
    """异步服务版资源拦截，规则与单次提取保持一致。"""
    try:
        resource_type = (route.request.resource_type or "").lower()
        url_lower = (route.request.url or "").lower()
    except Exception:
        resource_type, url_lower = "", ""
    should_abort = resource_type in ("image", "font") or (
        resource_type == "media" and any(url_lower.endswith(ext) for ext in _SEGMENT_EXTS)
    )
    try:
        if should_abort:
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass


async def _collect_urls_async(
    browser, url: str, timeout: int, wait_ms: int, proxy: str,
    on_candidate: Callable[[str], None], on_title: Callable[[str], None],
    browser_headers=None, player_times=None,
) -> Tuple[List[str], str]:
    """在共享浏览器的独立 context 中提取一个网页。"""
    gate = LoginGate()
    target_id = video_id(url)
    share_link = is_share_link(url)
    found: List[str] = []
    seen: set = set()
    title = ""
    last_new = [time.monotonic()]

    def add(raw: str, verified: bool = False) -> None:
        try:
            cleaned = raw if verified and len(raw) <= 4096 and raw.startswith(("http://", "https://")) else _is_m3u8_like(raw or "")
            if cleaned:
                cleaned = urljoin(url, cleaned)
        except Exception:
            return
        if cleaned and cleaned not in seen:
            if verified:
                cleaned = _VerifiedPlaylistURL(cleaned)
            seen.add(cleaned)
            found.append(cleaned)
            last_new[0] = time.monotonic()
            on_candidate(cleaned)

    context_args = browser_context_options(browser_headers)
    if proxy:
        context_args["proxy"] = {"server": _normalize_proxy(proxy)}
    context = await browser.new_context(**context_args)
    content = ""
    inspections = set()
    sniffed = set()
    matched_douyin = False

    def add_douyin_record(record) -> None:
        nonlocal matched_douyin
        if not matched_douyin and record and (urls := playback_urls(record)):
            add(urls[0], verified=True)
            matched_douyin = urls[0] in seen

    async def inspect_finished(request):
        try:
            response = await request.response()
            if response is None:
                return
            if target_id and request.resource_type in {"xhr", "fetch"}:
                headers = response.headers
                host = urlsplit(response.url).hostname or ""
                if (host == "douyin.com" or host.endswith(".douyin.com")) and "json" in headers.get("content-type", ""):
                    length = int(headers.get("content-length", "0") or "0")
                    if length <= 4 * 1024 * 1024:
                        body = await response.body()
                        if len(body) <= 4 * 1024 * 1024:
                            add_douyin_record(find_video_record(json.loads(body), target_id))
            kind = _playlist_response_kind(response)
            if kind == "typed":
                add(response.url, verified=True)
            elif _reserve_inspection(kind, response.url, sniffed):
                _inspect_small_body(kind, response.url, await response.body(), add)
        except Exception:
            pass

    def schedule_inspection(request):
        task = asyncio.create_task(inspect_finished(request))
        inspections.add(task)
        task.add_done_callback(inspections.discard)

    try:
        cookies = browser_origin_cookies(url, browser_headers)
        if cookies:
            await context.add_cookies(cookies)
        if player_times is not None:
            await context.add_init_script(PLAYER_METADATA_SCRIPT)
        page = await context.new_page()
        page.on("pageerror", gate.observe)
        try:
            await page.route("**/*", _safe_abort_async)
        except Exception:
            pass
        context.on("response", lambda response: _observe_playlist_response(response, add))
        context.on("requestfinished", schedule_inspection)
        pending_requests = []
        context.on("request", lambda request: pending_requests.append(request.url)
                   if _is_m3u8_like(request.url) else None)
        try:
            navigation = await page.goto(url, wait_until="commit", timeout=int(timeout) * 1000)
            if getattr(navigation, "status", None) == 401:
                gate.required = True
        except Exception as goto_exc:
            _log(f"[deep_worker] 导航未完成，仍返回已收集的候选：{goto_exc}")

        async def try_title() -> None:
            nonlocal title
            if title:
                return
            try:
                value = (await page.title()) or ""
            except Exception:
                value = ""
            if value:
                title = value
                on_title(value)

        await try_title()
        deadline = time.monotonic() + int(wait_ms) / 1000.0
        started = time.monotonic()
        previous_render_data = None
        while time.monotonic() < deadline:
            if share_link and target_id is None:
                target_id = video_id(page.url)
            await try_title()
            if target_id and not matched_douyin:
                try:
                    render_data = await page.evaluate("document.querySelector('#RENDER_DATA')?.textContent")
                except Exception:
                    render_data = None
                if render_data and render_data != previous_render_data:
                    previous_render_data = render_data
                    add_douyin_record(find_rendered_video(render_data, target_id))
            while pending_requests:
                add(pending_requests.pop(0))
            for frame in page.frames:
                try:
                    samples = await frame.evaluate(VIDEO_DISCOVERY_SCRIPT)
                    if player_times is not None:
                        for source, seconds in samples or ():
                            if isinstance(seconds, (int, float)) and 0 < seconds < 1e8:
                                player_times[source] = seconds
                except Exception:
                    continue
            if (
                found
                and (time.monotonic() - last_new[0]) * 1000 >= _SETTLE_MS
                and (time.monotonic() - started) * 1000 >= _MIN_COLLECT_MS
            ):
                break
            await page.wait_for_timeout(_POLL_INTERVAL_MS)
        try:
            content = (await page.content()) or ""
        except Exception:
            content = ""
        for frame in page.frames:
            try:
                frame_content = (await frame.content()) or ""
                for matcher in (M3U8_ABS_RE, M3U8_QUOTED_RE):
                    for match in matcher.finditer(frame_content):
                        raw = match.group(1) if matcher is M3U8_QUOTED_RE else match.group(0)
                        add(urljoin(frame.url, raw))
            except Exception:
                continue
        await try_title()
        try:
            title = (await page.title()) or title
        except Exception:
            pass
        if not found:
            gate.observe_title(title)
            for frame in page.frames:
                try:
                    gate.observe((await frame.evaluate(LOGIN_EVIDENCE_SCRIPT)) or "")
                except Exception:
                    pass
    finally:
        context.remove_listener("requestfinished", schedule_inspection)
        for task in inspections:
            task.cancel()
        if inspections:
            await asyncio.gather(*inspections, return_exceptions=True)
        await context.close()

    for match in M3U8_ABS_RE.finditer(content):
        add(match.group(0))
    for match in M3U8_QUOTED_RE.finditer(content):
        add(match.group(1))
    if not found and gate.required:
        raise LoginRequiredError()
    return found, title


def _emit_service(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


class _BrowserPool:
    """按需启动 Chromium，每个实例最多承载三个独立网页环境。"""

    def __init__(self, chromium, max_pages: int) -> None:
        self._chromium = chromium
        self._max_browsers = required_browser_count(max_pages)
        self._browsers = []
        self._active = []
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        await self._launch_browser()

    async def _launch_browser(self):
        browser = await self._chromium.launch(
            headless=True,
            args=["--disable-gpu", "--disable-dev-shm-usage", "--disable-extensions", "--no-first-run"],
        )
        self._browsers.append(browser)
        self._active.append(0)
        return browser

    async def acquire(self):
        async with self._lock:
            # 有第二套 Chromium 可用时，优先把并发页面分散开，避免三个页面
            # 全挤在首个浏览器中。后续页面再分配给当前负载最低的实例。
            if (
                len(self._browsers) < self._max_browsers
                and self._active
                and min(self._active) >= 1
            ):
                browser = await self._launch_browser()
                index = len(self._browsers) - 1
                self._active[index] = 1
                return index, browser
            available = [
                (count, index) for index, count in enumerate(self._active)
                if count < _PAGES_PER_BROWSER
            ]
            if available:
                _count, index = min(available)
                self._active[index] += 1
                return index, self._browsers[index]
        raise RuntimeError("深度提取浏览器池没有可用位置")

    async def release(self, index: int) -> None:
        async with self._lock:
            if 0 <= index < len(self._active):
                self._active[index] = max(0, self._active[index] - 1)

    async def close(self) -> None:
        for browser in reversed(self._browsers):
            try:
                await browser.close()
            except Exception:
                pass
        self._browsers.clear()
        self._active.clear()


async def _run_server(args) -> int:
    """启动一次 Chromium，通过逐行 JSON 协议并发处理多个提取请求。"""
    from playwright.async_api import async_playwright  # type: ignore[import-not-found]

    limit = max(1, min(int(args.max_pages or 1), 6))
    semaphore = asyncio.Semaphore(limit)
    tasks = {}

    async with async_playwright() as playwright:
        pool = _BrowserPool(playwright.chromium, limit)
        await pool.start()
        _emit_service({"event": "ready", "protocol_version": 2, "max_pages": limit})

        async def extract(request: dict) -> None:
            request_id = str(request.get("request_id") or "")
            try:
                async with semaphore:
                    browser_index, browser = await pool.acquire()
                    try:
                        player_times = {}
                        urls, title = await _collect_urls_async(
                            browser,
                            str(request["url"]),
                            int(request.get("timeout", 30)),
                            int(request.get("wait_ms", 5000)),
                            str(request.get("proxy") or ""),
                            lambda value: _emit_service({
                                "event": "candidate", "request_id": request_id, "url": value,
                                **({"verified_playlist": True} if getattr(value, "verified_playlist", False) else {}),
                            }),
                            lambda value: _emit_service({
                                "event": "title", "request_id": request_id, "title": value,
                            }),
                            player_times=player_times,
                            **({"browser_headers": request["browser_headers"]}
                               if request.get("browser_headers") else {}),
                        )
                    finally:
                        await pool.release(browser_index)
                    _emit_service({
                        "event": "result", "request_id": request_id,
                        "player_times": {u: player_times[u] for u in urls if u in player_times},
                        "urls": urls, "title": title, "verified_urls": _verified_urls(urls),
                    })
            except asyncio.CancelledError:
                _emit_service({"event": "cancelled", "request_id": request_id})
                raise
            except Exception as exc:
                _emit_service({
                    "event": "error", "request_id": request_id, "message": str(exc),
                    **({"code": "login_required"} if isinstance(exc, LoginRequiredError) else {}),
                })
            finally:
                tasks.pop(request_id, None)

        try:
            while True:
                line = await asyncio.to_thread(sys.stdin.readline)
                if not line:
                    break
                try:
                    request = json.loads(line)
                except (ValueError, TypeError):
                    continue
                command = request.get("command")
                request_id = str(request.get("request_id") or "")
                if command == "extract" and request_id and request_id not in tasks:
                    tasks[request_id] = asyncio.create_task(extract(request))
                elif command == "cancel":
                    task = tasks.get(request_id)
                    if task is not None:
                        task.cancel()
                elif command == "shutdown":
                    break
        finally:
            for task in list(tasks.values()):
                task.cancel()
            if tasks:
                await asyncio.gather(*list(tasks.values()), return_exceptions=True)
            await pool.close()
    return EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    """进程入口.

    Args:
        argv: 命令行参数（默认取 ``sys.argv[1:]``）.

    Returns:
        进程退出码（0 成功 / 2 缺 playwright / 3 缺浏览器内核 / 4 其他失败）.
    """
    args = _build_parser().parse_args(argv if argv is not None else sys.argv[1:])

    if not args.server and not args.url:
        _build_parser().error("单次提取必须提供 --url")

    # 显式 UTF-8：中文 Windows 下 stderr 默认按 GBK 编码，父进程按 UTF-8 解码
    # 会产生乱码（如「执行失败」变成「ִʧܣ」）。放在 main 内而非模块级，
    # 确保任何早期失败路径也已生效。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    # 命令行参数优先；都未设置时由 Playwright 使用官方默认缓存目录。
    if args.browsers_path:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = args.browsers_path

    # 代理地址：命令行 --proxy > 环境变量 M3U8_DEEP_PROXY（父进程透传）；
    # 父进程在 no_proxy 时已不会设置该环境变量，故此处无需再判 no_proxy。
    proxy = (args.proxy or os.environ.get("M3U8_DEEP_PROXY", "")).strip()

    if args.server:
        try:
            return asyncio.run(_run_server(args))
        except ImportError as exc:
            _log(f"[deep_worker] 缺少 playwright：{exc}")
            return EXIT_NO_PLAYWRIGHT
        except Exception as exc:
            message = str(exc)
            if "executable doesn't exist" in message.lower():
                _log(f"[deep_worker] 缺少浏览器内核：{message}")
                return EXIT_NO_BROWSER
            _log(f"[deep_worker] 常驻服务执行失败：{exc}")
            return EXIT_RUNTIME_ERROR

    try:
        def emit_candidate(raw: str) -> None:
            print(json.dumps({"event": "candidate", "url": raw,
                              **({"verified_playlist": True} if getattr(raw, "verified_playlist", False) else {})}, ensure_ascii=False), flush=True)

        def emit_title(t: str) -> None:
            print(json.dumps({"event": "title", "title": t}, ensure_ascii=False), flush=True)

        headers = json.loads(os.environ["M3U8_DEEP_BROWSER_HEADERS"]) if os.environ.get("M3U8_DEEP_BROWSER_HEADERS") else None
        if video_id(args.url) or is_share_link(args.url):
            from playwright.async_api import async_playwright

            async def collect_douyin():
                async with async_playwright() as playwright:
                    async with await playwright.chromium.launch() as browser:
                        return await _collect_urls_async(
                            browser, args.url, args.timeout, args.wait_ms, proxy,
                            emit_candidate if args.stream else lambda _: None,
                            emit_title if args.stream else lambda _: None,
                            browser_headers=headers,
                        )

            urls, title = asyncio.run(collect_douyin())
        else:
            urls, title = _collect_urls(
                args.url, args.timeout, args.wait_ms, proxy=proxy,
                **({"browser_headers": headers} if headers else {}),
                **({"on_candidate": emit_candidate, "on_title": emit_title} if args.stream else {}),
            )
    except LoginRequiredError:
        _log("需要登录：请填写或更新网站登录信息后重试")
        return 5
    except ImportError as exc:
        _log(f"[deep_worker] 缺少 playwright：{exc}")
        _log("[deep_worker] 请在系统 Python 中执行：pip install playwright")
        return EXIT_NO_PLAYWRIGHT
    except Exception as exc:  # noqa: BLE001 - 需要把任意失败转成可读退出码
        message = str(exc)
        if "Executable doesn't exist" in message or "playwright install" in message:
            _log(f"[deep_worker] 缺少浏览器内核：{message}")
            _log("[deep_worker] 请在系统 Python 中执行：playwright install chromium")
            return EXIT_NO_BROWSER
        _log(f"[deep_worker] 执行失败：{exc}")
        return EXIT_RUNTIME_ERROR

    # 默认保持单个 JSON 的旧协议；--stream 时前面可以有逐行候选事件。
    print(json.dumps({"urls": urls, "title": title, "verified_urls": _verified_urls(urls)}, ensure_ascii=False), flush=True)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
