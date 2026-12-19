"""Windows 离线安装器。随包附上本次发布的两个原始压缩包及其摘要。"""
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from m3u8_downloader import __version__
from m3u8_downloader.install_update import unpack, replace_files, probe_install


def install(root, progress):
    source = Path(sys._MEIPASS)
    manifest = json.loads((source / "hashes.json").read_text("utf8"))
    root.mkdir(parents=True, exist_ok=True)
    if root == root.parent or root.is_symlink() or root.is_junction():
        raise ValueError("请选择普通程序目录")
    if any(root.iterdir()) and not ((root / "m3u8-dl.exe").is_file() and (root / "_internal").is_dir()):
        raise ValueError("请选择包含 m3u8-dl.exe 的旧版目录或空目录")
    if shutil.disk_usage(root).free < 1200 * 1024**2:
        raise ValueError("请预留至少 1.2 GB 空间")
    work = Path(tempfile.mkdtemp(prefix=".m3u8-update-", dir=root))
    stage = work / "new"
    try:
        for name, digest in manifest.items():
            deep = "deep-runtime" in name
            progress("正在校验并解压深度组件" if deep else "正在校验并解压主程序")
            unpack(source / name, stage, digest, deep)
        progress("正在备份和替换程序，请勿关闭")
        def check():
            progress("正在验证主程序和深度组件")
            probe_install(root, __version__, True)
        replace_files(root, stage, check)
    finally:
        if not (work / "backup").exists() or not any((work / "backup").iterdir()):
            shutil.rmtree(work, ignore_errors=True)


def main():
    app = tk.Tk()
    app.title("M3U8 下载器 " + __version__)
    app.resizable(False, False)
    app.option_add("*Font", ("Microsoft YaHei UI", 10))
    frame = ttk.Frame(app, padding=22)
    frame.pack()
    folder = Path(sys.executable).parent
    if not (folder / "m3u8-dl.exe").is_file():
        folder = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "m3u8-downloader"
    destination = tk.StringVar(value=str(folder))
    ttk.Label(frame, text="安装或升级 M3U8 下载器", font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
    ttk.Label(frame, text="升级请从托盘退出旧版，选择原程序所在目录。任务数据将保留。").pack(pady=10)
    row = ttk.Frame(frame)
    row.pack(fill="x")
    entry = ttk.Entry(row, textvariable=destination, state="readonly", width=52)
    entry.pack(side="left", expand=True, fill="x")
    def choose():
        selected = filedialog.askdirectory(parent=app, title="选择旧版目录或空目录")
        if selected:
            destination.set(selected)
    browse = ttk.Button(row, text="浏览", command=choose)
    browse.pack(side="right", padx=(8, 0))
    status = tk.StringVar(value="已包含主程序和深度组件，无需联网下载。")
    ttk.Label(frame, textvariable=status).pack(pady=12, anchor="w")
    bar = ttk.Progressbar(frame, mode="indeterminate")
    bar.pack(fill="x")
    events = queue.Queue()
    def work(root):
        try:
            install(root, lambda label: events.put(("status", label)))
        except Exception as exc:
            events.put(("error", str(exc)))
        else:
            events.put(("done", root))
    def poll():
        while not events.empty():
            kind, value = events.get_nowait()
            if kind == "status":
                status.set(value)
                continue
            bar.stop()
            app.protocol("WM_DELETE_WINDOW", app.destroy)
            if kind == "error":
                status.set("未完成安装，请检查目录及旧版是否已退出。")
                messagebox.showerror("安装失败", value)
                start.configure(state="normal")
                browse.configure(state="normal")
            else:
                status.set("安装完成")
                try:
                    subprocess.Popen([str(value / "m3u8-dl.exe")], cwd=value,
                                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
                except OSError as exc:
                    messagebox.showwarning("已安装，请手动启动", str(exc))
                app.destroy()
            return
        app.after(100, poll)
    def begin():
        app.protocol("WM_DELETE_WINDOW", lambda: None)
        start.configure(state="disabled")
        browse.configure(state="disabled")
        bar.start()
        threading.Thread(target=work, args=(Path(destination.get()),)).start()
        poll()
    start = ttk.Button(frame, text="一键安装 / 升级", command=begin)
    start.pack(pady=(16, 0))
    app.mainloop()


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            install(target, lambda _: None)
            (target / "data").mkdir()
            marker = target / "data" / "sample"
            marker.write_bytes(b"existing")
            install(target, lambda _: None)
            if marker.read_bytes() != b"existing":
                raise RuntimeError("数据未保留")
    else:
        main()
