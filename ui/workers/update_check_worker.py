"""在线更新后台线程：启动检查与手动检查/下载，避免阻塞 Qt 主线程。"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal


class UpdateCheckWorker(QThread):
    result_ready = Signal(object)
    failed = Signal(str)

    def __init__(self, mode: str = "startup", parent=None) -> None:
        super().__init__(parent)
        self.mode = mode

    def run(self) -> None:
        try:
            from pathlib import Path
            from config import PROJECT_ROOT, VERSION
            from business.update.orchestrator import UpdateManager
            from business.update.settings import load_settings
            from business.update.startup import startup_check

            root = Path(PROJECT_ROOT)
            settings = load_settings(root)
            if self.mode == "startup":
                self.result_ready.emit(startup_check(root, current_version=VERSION, settings=settings))
            else:
                manager = UpdateManager(root, settings, current_version=VERSION)
                self.result_ready.emit(manager.run())
        except Exception as exc:  # noqa: BLE001 - 更新线程异常绝不影响主程序
            self.failed.emit(str(exc))
