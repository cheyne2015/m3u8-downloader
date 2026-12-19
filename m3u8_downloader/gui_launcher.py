"""新版 GUI 专用启动入口。"""

from m3u8_downloader.gui_v2 import run_gui_v2
from m3u8_downloader.runtime_v2 import build_task_service

if __name__ == "__main__":
    import sys
    if getattr(sys, "frozen", False):
        if sys.argv[1:2] == ["--verify-release"]:
            from m3u8_downloader import __version__
            from PySide6.QtWidgets import QApplication, QWidget
            app = QApplication([])
            window = QWidget()
            raise SystemExit(0 if sys.argv[2] == __version__ else 2)
        if sys.argv[1:2] == ["--apply-release"]:
            from m3u8_downloader.install_update import apply_release
            raise SystemExit(apply_release(int(sys.argv[2]), sys.argv[3]))
    raise SystemExit(run_gui_v2(build_task_service()))
