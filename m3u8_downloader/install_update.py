"""只安装原项目提供校验摘要的正式压缩包，用户数据始终留在原处。"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

import requests

MAIN = ("_internal", "yt-dlp.exe", "README.md", "m3u8-dl.exe")
MANAGED = MAIN + ("deep-runtime",)


def _move(source, destination):
    for attempt in range(21):
        try:
            source.rename(destination)
            return
        except PermissionError:
            if attempt == 20:
                raise
            time.sleep(0.25)


def replace_files(root, stage, probe):
    backup = stage.parent / "backup"
    backup.mkdir()
    moved, installed = [], []
    try:
        for name in MANAGED:
            if not (stage / name).exists():
                continue
            if (root / name).exists():
                _move(root / name, backup / name)
                moved.append(name)
            _move(stage / name, root / name)
            installed.append(name)
        probe()
    except Exception:
        for name in reversed(installed):
            _move(root / name, stage / name)
        for name in reversed(moved):
            _move(backup / name, root / name)
        raise


def validate_layout(stage, deep):
    if deep:
        runtime = stage / "deep-runtime"
        data = json.loads((runtime / "runtime.json").read_text("utf-8-sig"))
        revision = str(data.get("chromium_revision", ""))
        if (data.get("service_protocol_version") != 2 or data.get("protocol_version") != 1
                or not revision.isdigit()
                or not (runtime / "deep-worker.exe").is_file()
                or not any((runtime / "browsers" / ("chromium_headless_shell-" + revision))
                           .rglob("chrome-headless-shell.exe"))):
            raise ValueError("深度组件缺失或协议不兼容")
    elif not all((stage / name).is_file() for name in
                 ("m3u8-dl.exe", "_internal/ffmpeg.exe", "yt-dlp.exe")):
        raise ValueError("主程序包缺少必要文件")


def unpack(archive, stage, digest, deep):
    with archive.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if not digest or actual != digest:
        raise ValueError("更新包校验失败")
    with zipfile.ZipFile(archive) as package:
        if sum(i.file_size for i in package.infolist()) > 2 * 1024**3:
            raise ValueError("更新包展开体积超限")
        for entry in package.infolist():
            if entry.is_dir():
                continue
            parts = entry.filename.replace(chr(92), "/").split("/")
            if parts[0] == "m3u8-downloader":
                parts.pop(0)
            if (not parts or parts[0] not in (("deep-runtime",) if deep else MAIN)
                    or any(not part or part.endswith((" ", ".")) or ":" in part
                           or Path(part).is_reserved() for part in parts)):
                raise ValueError("更新包路径不合法")
            target = stage.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(entry) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
    validate_layout(stage, deep)


def prepare(root, assets):
    work = Path(tempfile.mkdtemp(prefix=".m3u8-update-", dir=root))
    try:
        for url, digest, deep in assets:
            if not url.startswith("https://github.com/cheyne2015/m3u8-downloader/releases/download/"):
                raise ValueError("更新来源无效")
            archive = work / "package.zip"
            with requests.get(url, stream=True, timeout=(10, 40)) as response:
                response.raise_for_status()
                with archive.open("xb") as stream:
                    for chunk in response.iter_content(256 * 1024):
                        stream.write(chunk)
                        if stream.tell() > 1024**3:
                            raise ValueError("更新包体积超限")
            unpack(archive, work / "new", digest, deep)
            archive.unlink()
        shutil.copytree(root / "_internal", work / "_internal")
        shutil.copy2(root / "m3u8-dl.exe", work / "m3u8-dl.exe")
        return work
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


def launch(work, version):
    subprocess.Popen([str(work / "m3u8-dl.exe"), "--apply-release", str(os.getpid()), version],
                     cwd=work, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))


def probe_install(root, version, deep):
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    subprocess.run([str(root / "m3u8-dl.exe"), "--verify-release", version],
                            cwd=root, timeout=45, env=env, check=True)
    if deep:
        validate_layout(root, True)
        folder = root / "deep-runtime"
        result = subprocess.run([str(folder / "deep-worker.exe"), "--server", "--max-pages", "1",
                                 "--browsers-path", str(folder / "browsers")],
                                input=b"", capture_output=True, timeout=45, check=True, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if not any(b'"ready"' in line for line in result.stdout.splitlines()):
            raise RuntimeError("深度组件未就绪")


def apply_release(pid, version):
    import ctypes
    work = Path(sys.executable).resolve().parent
    root = work.parent
    if not re.fullmatch(r"\.m3u8-update-[a-z0-9_]{8}", work.name) or not (root / "m3u8-dl.exe").is_file():
        raise ValueError("更新目录不正确")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x100000, False, pid)
    if handle:
        try:
            if kernel.WaitForSingleObject(ctypes.c_void_p(handle), 120000) != 0:
                raise RuntimeError("原程序仍在运行，未执行安装")
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    elif ctypes.get_last_error() != 87:
        raise RuntimeError("无法确认原程序已退出")
    stage = work / "new"
    deep = (stage / "deep-runtime").is_dir()
    try:
        replace_files(root, stage, lambda: probe_install(root, version, deep))
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, f"更新失败，请检查备份目录 {work}：{exc}", "更新失败", 16)
        return 1
    subprocess.Popen([str(root / "m3u8-dl.exe")], cwd=root,
                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
    return 0
