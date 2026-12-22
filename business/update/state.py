"""更新状态机 + single-flight（零 Qt，订阅者为普通 callable）。"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .errors import UpdateError


class UpdatePhase(str, Enum):
    IDLE = "idle"
    CHECKING = "checking"
    AVAILABLE = "available"
    DOWNLOADING = "downloading"
    APPLYING = "applying"
    READY = "ready"
    ERROR = "error"
    LATEST = "latest"


@dataclass
class UpdateStatus:
    phase: UpdatePhase = UpdatePhase.IDLE
    version: str = ""
    progress: float = 0.0
    message: str = ""
    error_code: str = ""


StatusListener = Callable[[UpdateStatus], None]


class UpdateStateMachine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._flight = threading.Lock()
        self._status = UpdateStatus()
        self._listeners: list[StatusListener] = []

    def subscribe(self, listener: StatusListener) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def set(self, phase: UpdatePhase, *, version: str = "", progress: float = 0.0, message: str = "", error_code: str = "") -> None:
        with self._lock:
            self._status = UpdateStatus(phase, version or self._status.version, progress, message, error_code)
            snapshot = self._status
            listeners = tuple(self._listeners)
        for listener in listeners:
            listener(snapshot)

    def fail(self, exc: UpdateError) -> None:
        self.set(UpdatePhase.ERROR, message=str(exc), error_code=exc.code)

    @property
    def status(self) -> UpdateStatus:
        with self._lock:
            return UpdateStatus(
                self._status.phase, self._status.version, self._status.progress,
                self._status.message, self._status.error_code,
            )

    def try_acquire(self) -> bool:
        return self._flight.acquire(blocking=False)

    def release(self) -> None:
        if self._flight.locked():
            self._flight.release()

    def __enter__(self) -> "UpdateStateMachine":
        if not self.try_acquire():
            raise RuntimeError("更新流程已在运行（single-flight）")
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()
