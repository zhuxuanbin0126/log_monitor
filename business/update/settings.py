"""更新器运行配置：默认值 < .update_state/update-settings.json < LOG_MONITOR_UPDATE_* 环境变量。"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .contract import DEFAULT_FEED_BASE_URL, LOCAL_SETTINGS_REL
from .errors import ManifestError

ENV_PREFIX = "LOG_MONITOR_UPDATE_"


@dataclass(frozen=True)
class UpdateSettings:
    feed_base_url: str = DEFAULT_FEED_BASE_URL
    enabled: bool = True
    auto_check_on_start: bool = True
    auto_check_delay_seconds: float = 10.0
    check_only: bool = False
    connect_timeout: float = 10.0
    read_timeout: float = 60.0
    max_retries: int = 3
    retry_backoff_seconds: float = 1.0
    chunk_size: int = 256 * 1024
    min_free_bytes: int = 128 * 1024 * 1024
    public_key_path: str = ""
    feed_token: str = ""
    allow_downgrade: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "UpdateSettings":
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in raw.items() if k in known})

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_settings(project_root: Path, *, env: dict[str, str] | None = None) -> UpdateSettings:
    environ = os.environ if env is None else env
    settings = UpdateSettings()
    path = Path(project_root) / LOCAL_SETTINGS_REL
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                settings = settings.from_dict(raw)
        except (ValueError, OSError) as exc:
            raise ManifestError(f"cannot read update settings: {path}", detail=str(exc)) from exc
    overrides: dict[str, Any] = {}
    for name in UpdateSettings.__dataclass_fields__:
        key = ENV_PREFIX + name.upper()
        if key not in environ:
            continue
        current = getattr(settings, name)
        text = environ[key]
        if isinstance(current, bool):
            overrides[name] = text.strip().lower() in {"1", "true", "yes", "on"}
        elif isinstance(current, int):
            overrides[name] = int(text)
        elif isinstance(current, float):
            overrides[name] = float(text)
        else:
            overrides[name] = text
    return settings.from_dict({**settings.as_dict(), **overrides})
