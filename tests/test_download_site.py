"""下载主页生成脚本测试（纯标准库，无 SSH / nginx / 网络依赖）。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "publish_download_site.py"
PUBLIC_BASE = "http://192.168.1.23:8082"


def _load_module():
    spec = importlib.util.spec_from_file_location("publish_download_site_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def mod():
    return _load_module()


def _sha(tag: str) -> str:
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def _fake_remote() -> dict:
    return {
        "current": "1.0.7.5",
        "previous": "1.0.7.4",
        "releases": ["1.0.7.0", "1.0.7.4", "1.0.7.5"],
        "installers": {
            "log_monitor_1.0.7.0_win64.zip": {"size": 100, "sha256": _sha("zip1070"), "mtime": 1700000000},
            "log_monitor-1.0.7.4-setup.exe": {"size": 200, "sha256": _sha("setup1074"), "mtime": 1700000001},
            "log_monitor_1.0.7.4_win64.zip": {"size": 110, "sha256": _sha("zip1074"), "mtime": 1700000001},
            "log_monitor-1.0.7.5-setup.exe": {"size": 210, "sha256": _sha("setup1075"), "mtime": 1700000002},
            "log_monitor_1.0.7.5_win64.zip": {"size": 120, "sha256": _sha("zip1075"), "mtime": 1700000002},
        },
        "patches": {
            "1.0.7.4__1.0.7.5.zip": {"size": 50, "sha256": _sha("patch1075"), "mtime": 1700000002},
            "1.0.7.1__1.0.7.5.zip": {"size": 55, "sha256": _sha("patch1071_1075"), "mtime": 1700000002},
        },
        "manifest_patch": {
            "path": "patches/1.0.7.4__1.0.7.5.zip",
            "size": 50,
            "sha256": _sha("patch1075"),
        },
    }


def _nested_remote() -> dict:
    remote = _fake_remote()
    remote["releases"] = ["1.0.6.0", "1.0.6.2", "1.0.7.0", "1.0.7.1", "1.0.7.2", "1.0.7.4", "1.0.7.5"]
    remote["installers"].update({
        "log_monitor-1.0.7.1-setup.exe": {"size": 190, "sha256": _sha("setup1071"), "mtime": 1700000000},
        "log_monitor_1.0.7.1_win64.zip": {"size": 105, "sha256": _sha("zip1071"), "mtime": 1700000000},
        "1.0.6.0/log_monitor_v1.0.6.0.zip": {"size": 90, "sha256": _sha("zip1060"), "mtime": 1700000000},
        "1.0.6.2/log_monitor_v1.0.6.2.zip": {"size": 91, "sha256": _sha("zip1062"), "mtime": 1700000000},
        "1.0.7.2/log_monitor-1.0.7.2-setup.exe": {"size": 195, "sha256": _sha("setup1072"), "mtime": 1700000000},
        "1.0.7.2/log_monitor_1.0.7.2_win64.zip": {"size": 108, "sha256": _sha("zip1072"), "mtime": 1700000000},
    })
    return remote


def _fake_sources() -> dict:
    missing = {"installer": "该版本无安装版（Inno Setup 安装版自 1.0.7.1 引入）"}
    return {
        "1.0.6.0": {
            "tag": "stable-2026-10-19",
            "source": "按 tag 重编，非原始发布产物",
            "note": "按同版本 stable 标签重编",
            "files": {"log_monitor_v1.0.6.0.zip": "按 tag stable-2026-10-19 重编，非原始发布产物"},
            "missing": missing,
        },
        "1.0.6.2": {
            "tag": "v1.0.6.2",
            "source": "按 tag 重编，非原始发布产物",
            "note": "",
            "files": {"log_monitor_v1.0.6.2.zip": "按 tag v1.0.6.2 重编，非原始发布产物"},
            "missing": missing,
        },
        "1.0.7.0": {
            "tag": "",
            "source": "原始产物（服务器已有）",
            "note": "",
            "files": {"log_monitor_1.0.7.0_win64.zip": "原始产物（服务器已有）"},
            "missing": missing,
        },
        "1.0.7.1": {
            "tag": "v1.0.7.1",
            "source": "原始产物（服务器已有）",
            "note": "",
            "files": {
                "log_monitor-1.0.7.1-setup.exe": "原始产物（服务器已有）",
                "log_monitor_1.0.7.1_win64.zip": "原始产物（服务器已有）",
            },
            "missing": {},
        },
        "1.0.7.2": {
            "tag": "v1.0.7.2",
            "source": "混合：安装包为原始产物（本地留存）；绿色包按 tag 重编，非原始发布产物",
            "note": "setup 为本地留存原始产物；绿色包按 tag 重编",
            "files": {
                "log_monitor-1.0.7.2-setup.exe": "原始产物（本地留存）",
                "log_monitor_1.0.7.2_win64.zip": "按 tag v1.0.7.2 重编，非原始发布产物",
            },
            "missing": {},
        },
        "1.0.7.4": {
            "tag": "v1.0.7.4",
            "source": "原始产物（服务器已有）",
            "note": "",
            "files": {
                "log_monitor-1.0.7.4-setup.exe": "原始产物（服务器已有）",
                "log_monitor_1.0.7.4_win64.zip": "原始产物（服务器已有）",
            },
            "missing": {},
        },
    }


def test_parse_patch_pair_and_collect_versions(mod):
    assert mod.parse_patch_pair("1.0.7.4__1.0.7.5.zip") == ("1.0.7.4", "1.0.7.5")
    assert mod.parse_patch_pair("README.zip") is None
    assert mod.parse_patch_pair("a__b.zip") is None
    assert mod.artifact_version_kind("log_monitor-1.0.7.2-setup.exe") == ("1.0.7.2", "installer")
    assert mod.artifact_version_kind("log_monitor_1.0.7.2_win64.zip") == ("1.0.7.2", "portable_zip")
    assert mod.artifact_version_kind("log_monitor_v1.0.6.0.zip") == ("1.0.6.0", "portable_zip")
    assert mod.artifact_version_kind("README.md") is None
    remote = _fake_remote()
    assert mod.collect_versions(remote) == ["1.0.7.5", "1.0.7.4", "1.0.7.0"]
    nested = _nested_remote()
    assert mod.collect_versions(nested) == [
        "1.0.7.5", "1.0.7.4", "1.0.7.2", "1.0.7.1", "1.0.7.0", "1.0.6.2", "1.0.6.0",
    ]


def test_local_artifacts_recompute_and_verify_against_remote(mod, tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    zip_path = tmp_path / "release" / "log_monitor_9.9.9.9_win64.zip"
    setup_path = tmp_path / "temp_work" / "_installer_out" / "log_monitor-9.9.9.9-setup.exe"
    patch_path = tmp_path / "temp_work" / "release_work_9999" / "patches_out" / "9.9.9.8__9.9.9.9.zip"
    for path, data in ((zip_path, b"zip-bytes"), (setup_path, b"setup-bytes"), (patch_path, b"patch-bytes")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    local = mod.local_artifacts("9.9.9.9")
    assert local["portable_zip"]["size"] == len(b"zip-bytes")
    assert local["portable_zip"]["sha256"] == hashlib.sha256(b"zip-bytes").hexdigest()
    assert local["installer"]["sha256"] == hashlib.sha256(b"setup-bytes").hexdigest()
    assert "9.9.9.8__9.9.9.9.zip" in local["patches"]

    remote = {
        "current": "9.9.9.9",
        "previous": "9.9.9.8",
        "installers": {
            "log_monitor_9.9.9.9_win64.zip": {
                "size": local["portable_zip"]["size"], "sha256": local["portable_zip"]["sha256"]},
            "log_monitor-9.9.9.9-setup.exe": {
                "size": local["installer"]["size"], "sha256": local["installer"]["sha256"]},
        },
        "patches": {
            "9.9.9.8__9.9.9.9.zip": {
                "size": local["patches"]["9.9.9.8__9.9.9.9.zip"]["size"],
                "sha256": local["patches"]["9.9.9.8__9.9.9.9.zip"]["sha256"],
            },
        },
        "manifest_patch": {
            "path": "patches/9.9.9.8__9.9.9.9.zip",
            "size": local["patches"]["9.9.9.8__9.9.9.9.zip"]["size"],
            "sha256": local["patches"]["9.9.9.8__9.9.9.9.zip"]["sha256"],
        },
    }
    mod.verify_against_remote("9.9.9.9", "9.9.9.8", local, remote)

    bad = json.loads(json.dumps(remote))
    bad["installers"]["log_monitor-9.9.9.9-setup.exe"]["sha256"] = "0" * 64
    with pytest.raises(mod.DownloadSiteError, match="SHA256 不一致"):
        mod.verify_against_remote("9.9.9.9", "9.9.9.8", local, bad)

    wrong_current = json.loads(json.dumps(remote))
    wrong_current["current"] = "9.9.9.8"
    with pytest.raises(mod.DownloadSiteError, match="state/current"):
        mod.verify_against_remote("9.9.9.9", "9.9.9.8", local, wrong_current)


def test_local_history_artifacts_and_verify_against_remote(mod, tmp_path):
    remote = _nested_remote()
    history_dir = tmp_path / "history"
    local_history = {}
    for key, meta in remote["installers"].items():
        name = key.rsplit("/", 1)[-1]
        parsed = mod.artifact_version_kind(name)
        if not parsed or parsed[0] == remote["current"]:
            continue
        rel = f"installers/{key}"
        path = history_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode("utf-8"))
        meta["size"] = path.stat().st_size
        meta["sha256"] = hashlib.sha256(rel.encode("utf-8")).hexdigest()
    local_history = mod.local_history_artifacts(history_dir)
    mod.verify_history_against_remote(remote["current"], remote, local_history, _fake_sources())

    bad_remote = json.loads(json.dumps(remote))
    bad_remote["installers"]["1.0.7.2/log_monitor_1.0.7.2_win64.zip"]["sha256"] = "0" * 64
    with pytest.raises(mod.DownloadSiteError, match="SHA256 不一致"):
        mod.verify_history_against_remote(remote["current"], bad_remote, local_history, _fake_sources())

    empty_local = {}
    with pytest.raises(mod.DownloadSiteError, match="缺少本地副本"):
        mod.verify_history_against_remote(remote["current"], remote, empty_local, _fake_sources())

    extra_local = dict(local_history)
    extra_local["installers/1.0.6.0/log_monitor-1.0.6.0-setup.exe"] = {
        "size": 1, "sha256": _sha("extra"), "name": "log_monitor-1.0.6.0-setup.exe"}
    with pytest.raises(mod.DownloadSiteError, match="未上传到服务器"):
        mod.verify_history_against_remote(remote["current"], remote, extra_local, _fake_sources())

    sources = _fake_sources()
    sources["1.0.7.2"]["files"].pop("log_monitor_1.0.7.2_win64.zip")
    with pytest.raises(mod.DownloadSiteError, match="未标注来源"):
        mod.verify_history_against_remote(remote["current"], remote, local_history, sources)


def test_build_model_latest_json_matches_reference_structure(mod):
    changelog = mod.parse_changelog(
        "## v1.0.7.5 (2026-12-25)\n\n### 修复\n\n- **标题**：`code` 说明\n  续行内容\n\n"
        "## v1.0.7.4 (2026-12-24)\n\n### 变更\n\n- 普通条目\n"
    )
    assert changelog["1.0.7.5"]["date"] == "2026-12-25"
    assert "续行内容" in changelog["1.0.7.5"]["groups"][0]["items"][0]

    model = mod.build_model(
        "1.0.7.5", "1.0.7.4", _fake_remote(), changelog,
        "2026-12-29T00:00:00+00:00", PUBLIC_BASE, PUBLIC_BASE,
    )
    latest = model["latest"]
    assert list(latest.keys()) == [
        "schema", "version", "previous", "generated_at", "public_base",
        "feed_base_url", "installer", "portable_zip", "patch", "history",
    ]
    assert latest["schema"] == 1
    assert latest["version"] == "1.0.7.5" and latest["previous"] == "1.0.7.4"
    assert latest["installer"]["name"] == "log_monitor-1.0.7.5-setup.exe"
    assert latest["installer"]["rel"] == "installers/log_monitor-1.0.7.5-setup.exe"
    assert latest["installer"]["url"] == f"{PUBLIC_BASE}/installers/log_monitor-1.0.7.5-setup.exe"
    assert list(latest["installer"].keys()) == ["name", "rel", "url", "size", "size_mb", "sha256"]
    assert latest["portable_zip"]["rel"] == "installers/log_monitor_1.0.7.5_win64.zip"
    assert latest["patch"]["rel"] == "patches/1.0.7.4__1.0.7.5.zip"
    assert [rel["version"] for rel in model["releases"]] == ["1.0.7.5", "1.0.7.4", "1.0.7.0"]
    assert [item["version"] for item in latest["history"]] == ["1.0.7.4", "1.0.7.0"]
    assert latest["history"][0]["installer"]["rel"] == "installers/log_monitor-1.0.7.4-setup.exe"
    assert latest["history"][0]["portable_zip"]["sha256"] == _sha("zip1074")
    assert latest["history"][1]["installer"] is None
    assert len(model["all_files"]) == 7


def test_history_array_uses_nested_layout_and_explicit_sources(mod):
    changelog = mod.parse_changelog(
        "## v1.0.7.5 (2026-12-25)\n\n## v1.0.7.4 (2026-12-25)\n\n## v1.0.7.2 (2026-12-25)\n\n"
        "## v1.0.7.1 (2026-12-22)\n\n## v1.0.7.0 (2026-11-13)\n\n## v1.0.6.2 (2026-10-24)\n\n## v1.0.6.0 (2026-10-20)\n"
    )
    remote = _nested_remote()
    model = mod.build_model(
        "1.0.7.5", "1.0.7.4", remote, changelog,
        "2026-12-29T00:00:00+00:00", PUBLIC_BASE, PUBLIC_BASE, history_sources=_fake_sources(),
    )
    history = {item["version"]: item for item in model["latest"]["history"]}
    assert list(history) == ["1.0.7.4", "1.0.7.2", "1.0.7.1", "1.0.7.0", "1.0.6.2", "1.0.6.0"]
    h1072 = history["1.0.7.2"]
    assert h1072["installer"]["rel"] == "installers/1.0.7.2/log_monitor-1.0.7.2-setup.exe"
    assert h1072["portable_zip"]["rel"] == "installers/1.0.7.2/log_monitor_1.0.7.2_win64.zip"
    assert h1072["installer"]["url"] == f"{PUBLIC_BASE}/installers/1.0.7.2/log_monitor-1.0.7.2-setup.exe"
    assert h1072["sources"]["installer"] == "原始产物（本地留存）"
    assert h1072["sources"]["portable_zip"] == "按 tag v1.0.7.2 重编，非原始发布产物"
    h1060 = history["1.0.6.0"]
    assert h1060["portable_zip"]["rel"] == "installers/1.0.6.0/log_monitor_v1.0.6.0.zip"
    assert h1060["installer"] is None
    assert "无安装版" in h1060["missing"]["installer"]
    h1070 = history["1.0.7.0"]
    assert h1070["portable_zip"]["sha256"] == _sha("zip1070")
    rels = {item["rel"] for item in model["all_files"]}
    assert "installers/1.0.6.0/log_monitor_v1.0.6.0.zip" in rels
    assert "installers/1.0.7.2/log_monitor-1.0.7.2-setup.exe" in rels


def test_real_history_sources_cover_backfilled_versions(mod):
    sources = mod.load_history_sources()
    for ver in ("1.0.6.0", "1.0.6.2", "1.0.6.3", "1.0.7.0", "1.0.7.1", "1.0.7.2", "1.0.7.4"):
        assert ver in sources
        assert sources[ver]["source"]
        assert sources[ver]["files"]
    for ver in ("1.0.6.0", "1.0.6.2", "1.0.6.3"):
        labels = " ".join(sources[ver]["files"].values())
        assert "非原始发布产物" in labels
        assert sources[ver]["missing"]["installer"]
    assert "原始产物（本地留存）" in sources["1.0.7.2"]["files"]["log_monitor-1.0.7.2-setup.exe"]
    assert "非原始发布产物" in sources["1.0.7.2"]["files"]["log_monitor_1.0.7.2_win64.zip"]


def test_rendered_pages_have_unique_ids_working_anchors_and_purple_theme(mod):
    changelog = mod.parse_changelog(
        "## v1.0.7.5 (2026-12-25)\n\n### 修复\n\n- **标题**：<script>alert(1)</script> 说明\n"
    )
    model = mod.build_model(
        "1.0.7.5", "1.0.7.4", _fake_remote(), changelog,
        "2026-12-29T00:00:00+00:00", PUBLIC_BASE, PUBLIC_BASE,
    )
    outputs = mod.render_outputs(model)
    page = outputs["index.html"]
    installers_page = outputs["installers_index.html"]
    assert outputs["installers_site/index.html"] == installers_page
    assert 'data-default-view="overview"' in page
    assert 'data-default-view="files"' in installers_page
    for view_id in ("overview", "files", "history", "patches", "guide",
                    "v-1.0.7.5", "v-1.0.7.4", "v-1.0.7.0"):
        assert f'id="{view_id}"' in page
    for link in ("/latest.json", "/installers/", "/patches/", "/feed/manifest.json",
                 "/installers/log_monitor-1.0.7.5-setup.exe",
                 "/installers/log_monitor_1.0.7.5_win64.zip",
                 "/patches/1.0.7.4__1.0.7.5.zip"):
        assert f'href="{link}"' in page
    for entry in (model["latest"]["installer"], model["latest"]["portable_zip"], model["latest"]["patch"]):
        assert f'data-copy="{entry["sha256"]}"' in page
        assert entry["size_mb"] in page
    ids = re.findall(r'id="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    for anchor in re.findall(r'href="#([^"]+)"', page):
        assert anchor in ids, f"死锚点 #{anchor}"
    assert "#7c5cc4" in page and "#306998" not in page
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert json.loads(outputs["latest.json"]) == model["latest"]
    assert outputs["latest.json"].endswith("\n")


def test_rendered_history_view_lists_sizes_hashes_sources_and_links(mod):
    changelog = mod.parse_changelog(
        "## v1.0.7.5 (2026-12-25)\n\n## v1.0.7.4 (2026-12-25)\n\n## v1.0.7.2 (2026-12-25)\n\n"
        "## v1.0.7.1 (2026-12-22)\n\n## v1.0.7.0 (2026-11-13)\n\n## v1.0.6.2 (2026-10-24)\n\n## v1.0.6.0 (2026-10-20)\n"
    )
    model = mod.build_model(
        "1.0.7.5", "1.0.7.4", _nested_remote(), changelog,
        "2026-12-29T00:00:00+00:00", PUBLIC_BASE, PUBLIC_BASE, history_sources=_fake_sources(),
    )
    page = mod.render_outputs(model)["index.html"]
    history_panel = page.split('<section class="view-panel" id="history"', 1)[1].split("</section>", 1)[0]
    assert "历史版本归档" in history_panel
    for version in ("1.0.7.4", "1.0.7.2", "1.0.7.1", "1.0.7.0", "1.0.6.2", "1.0.6.0"):
        assert f'data-history-ver="{version}"' in history_panel
    assert "/installers/1.0.7.2/log_monitor_1.0.7.2_win64.zip" in history_panel
    assert "/installers/1.0.6.0/log_monitor_v1.0.6.0.zip" in history_panel
    assert "按 tag v1.0.7.2 重编，非原始发布产物" in history_panel
    assert "原始产物（本地留存）" in history_panel
    assert "该版本无安装版" in history_panel
    for item in model["latest"]["history"]:
        for key in ("installer", "portable_zip"):
            entry = item.get(key)
            if isinstance(entry, dict):
                assert f'data-copy="{entry["sha256"]}"' in history_panel
                assert entry["size_mb"] in history_panel
