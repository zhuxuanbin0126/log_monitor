"""启动期只读检查 + 后台下载（失败静默降级，绝不影响主程序启动）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import UpdateError
from .orchestrator import UpdateManager
from .settings import UpdateSettings, load_settings


@dataclass(frozen=True)
class StartupCheckOutcome:
    available: bool
    current: str
    latest: str = ""
    message: str = ""
    skipped: bool = False


def startup_check(project_root: Path, *, current_version: str, settings: UpdateSettings | None = None) -> StartupCheckOutcome:
    try:
        config = settings if settings is not None else load_settings(Path(project_root))
    except UpdateError as exc:
        return StartupCheckOutcome(False, current_version, message=str(exc), skipped=True)
    if not config.enabled or not config.auto_check_on_start:
        return StartupCheckOutcome(False, current_version, message="更新已关闭", skipped=True)
    manager = UpdateManager(Path(project_root), config, current_version=current_version)
    try:
        check = manager.check()
    except UpdateError as exc:
        return StartupCheckOutcome(False, current_version, message=str(exc), skipped=True)
    except Exception as exc:  # noqa: BLE001
        return StartupCheckOutcome(False, current_version, message=str(exc), skipped=True)
    if not check.available:
        return StartupCheckOutcome(False, current_version, latest=check.latest, message="已是最新版本")
    if config.check_only:
        return StartupCheckOutcome(True, current_version, latest=check.latest,
                                   message=f"发现新版本 {check.latest}，请在菜单中手动更新")
    try:
        manager.run()
    except (UpdateError, Exception) as exc:  # noqa: BLE001 - 下载失败下次启动重试
        return StartupCheckOutcome(True, current_version, latest=check.latest,
                                   message=f"发现新版本 {check.latest}，下载失败将重试: {exc}")
    return StartupCheckOutcome(True, current_version, latest=check.latest,
                               message=f"新版本 {check.latest} 已下载完成，重启软件即生效")
