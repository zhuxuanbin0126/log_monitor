"""发布工具与版本文档一致性测试。"""

import importlib.util
import io
import os
import subprocess
import sys
from pathlib import Path

import config

ROOT = Path(__file__).resolve().parent.parent


def _load_build_release():
    spec = importlib.util.spec_from_file_location(
        "build_release", ROOT / "tools" / "build_release.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_versions_are_consistent():
    module = _load_build_release()
    assert module.check_versions() == config.VERSION


def test_version_format_is_four_segments():
    parts = config.VERSION.split('.')
    assert len(parts) == 4
    assert all(part.isdigit() for part in parts)


def test_changelog_contains_current_version():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"v{config.VERSION}" in changelog


def test_readme_mentions_current_version():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"v{config.VERSION}" in readme


def test_release_notes_document_exists():
    """当前版本必须有发布说明文档（文件名随版本号变化）。"""
    notes = ROOT / f"发布说明_V{config.VERSION}.md"
    assert notes.is_file(), f"缺少发布说明文档：{notes.name}"
    text = notes.read_text(encoding="utf-8")
    assert config.VERSION in text
    assert "已知限制" in text and "修复" in text


def test_check_only_does_not_crash_on_non_utf8_console():
    """Windows CI 默认 cp1252 控制台下打印中文不得抛 UnicodeEncodeError。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "0"
    env["PYTHONIOENCODING"] = "cp1252"
    completed = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "build_release.py"), "--check-only"],
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    assert "版本一致" in completed.stdout.decode("utf-8")
    assert b"UnicodeEncodeError" not in completed.stderr


def test_ensure_utf8_stdio_reconfigures_and_falls_back(monkeypatch):
    module = _load_build_release()

    reconfigurable = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", reconfigurable)
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp1252",
                                                       errors="strict"))
    module.ensure_utf8_stdio()
    print("[ok] 版本一致: 1.0.7.5")
    sys.stdout.flush()
    assert "版本一致" in reconfigurable.buffer.getvalue().decode("utf-8")

    class _NoReconfigure:
        def __init__(self):
            self.buffer = io.BytesIO()

    fallback = _NoReconfigure()
    monkeypatch.setattr(sys, "stdout", fallback)
    module.ensure_utf8_stdio()
    print("[ok] 版本一致: 1.0.7.5")
    sys.stdout.flush()
    assert "版本一致" in fallback.buffer.getvalue().decode("utf-8")
