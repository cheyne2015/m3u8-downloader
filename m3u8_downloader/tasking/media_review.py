"""读取本地 MP4 实际时长。"""
import re
import subprocess
from pathlib import Path

from ..ffmpeg_v2 import resolve_ffmpeg_executable


def _inspect(path, container="mov"):
    return subprocess.run(
        [resolve_ffmpeg_executable(), "-nostdin", "-hide_banner", "-protocol_whitelist",
         "file", "-f", container, "-i", str(path)],
        capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def duration(path):
    try:
        with Path(path).open("rb") as stream:
            if stream.read(8)[4:] != b"ftyp":
                return None
        return _read_duration(path, "mov")
    except OSError:
        return None


def segment_duration(path):
    return _read_duration(path, "mpegts")


def _read_duration(path, container):
    try:
        match = re.search(rb"Duration: (\d+):(\d+):([\d.]+)", _inspect(path, container).stderr)
        if match:
            h, m, s = map(float, match.groups())
            return h * 3600 + m * 60 + s
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        pass
    return None


def duration_mismatch(expected, actual):
    """仅在两端时长已知时检查，容忍封装舍入，长视频容差最多十秒。"""
    if not expected or not actual or expected <= 0 or actual <= 0:
        return False
    tolerance = min(10.0, max(1.0, expected * 0.005))
    return abs(expected - actual) > tolerance


def _boxes(stream, start, end):
    """按边界跳过媒体数据，不加载整个视频或按样本总数分配内存。"""
    for _ in range(4096):
        if start + 8 > end:
            return
        stream.seek(start)
        header = stream.read(8)
        size = int.from_bytes(header[:4], "big")
        payload = start + 8
        if size == 1:
            size = int.from_bytes(stream.read(8), "big")
            payload += 8
        elif size == 0:
            size = end - start
        if start + size < payload or start + size > end:
            return
        yield header[4:], (payload, start + size)
        start += size


def _child(stream, parent, name):
    return next(bounds for kind, bounds in _boxes(stream, *parent) if kind == name)


def _track_gap(stream, track):
    import struct
    media = _child(stream, track, b"mdia")
    handler, end = _child(stream, media, b"hdlr")
    if handler + 12 > end:
        return None
    stream.seek(handler + 8)
    if stream.read(4) not in (b"vide", b"soun"):
        return None
    header, end = _child(stream, media, b"mdhd")
    stream.seek(header)
    offset = header + (20 if stream.read(1) == b"\x01" else 12)
    if offset + 4 > end:
        return None
    stream.seek(offset)
    scale = int.from_bytes(stream.read(4), "big")
    info = _child(stream, media, b"minf")
    table = _child(stream, info, b"stbl")
    start, end = _child(stream, table, b"stts")
    stream.seek(start + 4)
    count = int.from_bytes(stream.read(4), "big")
    if not scale or not 2 <= count <= 500000 or start + 8 + count * 8 > end:
        return None
    normal = total = largest = 0
    for samples, ticks in struct.iter_unpack(">II", stream.read(count * 8)):
        total += samples
        if ticks * 5 <= scale:
            normal += samples
        if samples == 1:
            largest = max(largest, ticks)
    # 仅识别常规音视频中孤立的长间隔，避免将低帧率幻灯片当成缺段。
    if normal >= 50 and normal >= total * 0.95 and largest >= 3 * scale:
        return largest / scale
    return None


def timeline_gap(path):
    """读取普通 MP4 时间表。缺表或分段封装时无法据此判断。"""
    import struct
    try:
        with Path(path).open("rb") as stream:
            movie = _child(stream, (0, stream.seek(0, 2)), b"moov")
            for kind, bounds in _boxes(stream, *movie):
                if kind == b"trak":
                    try:
                        gap = _track_gap(stream, bounds)
                    except StopIteration:
                        continue
                    if gap:
                        return gap
    except (OSError, StopIteration, struct.error):
        pass
    return None
