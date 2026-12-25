"""更新检查线程与关窗生命周期回归：worker 析构后 closeEvent 不得访问悬空引用。"""

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtCore import QEvent
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qapp():
    try:
        return QApplication.instance() or QApplication([])
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"Qt 离屏环境不可用: {exc}")


def test_update_worker_finished_then_close_event_has_no_runtime_error(qapp, monkeypatch):
    import ui.main_window as mw_module

    monkeypatch.setattr(mw_module.MainWindow, "_start_startup_update_check", lambda self: None)
    monkeypatch.setattr(mw_module.MainWindow, "_restore_pending_task", lambda self: None)
    monkeypatch.setattr(mw_module.FileService, "init_log_files",
                        staticmethod(lambda *_args, **_kwargs: None))

    class _ImmediateUpdateCheckWorker(mw_module.UpdateCheckWorker):
        def run(self):
            time.sleep(0.02)

    monkeypatch.setattr(mw_module, "UpdateCheckWorker", _ImmediateUpdateCheckWorker)
    window = mw_module.MainWindow()
    try:
        window._run_startup_update_check()  # pylint: disable=protected-access
        assert window._update_worker is not None  # pylint: disable=protected-access
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and window._update_worker is not None:
            qapp.processEvents()
            time.sleep(0.005)
        assert window._update_worker is None  # pylint: disable=protected-access
        # 让旧 worker 的 DeferredDelete 真正执行，C++ 对象被析构
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
        event = QCloseEvent()
        window.closeEvent(event)
        assert event.isAccepted()
    finally:
        window.hide()
        window.deleteLater()
        qapp.processEvents()
