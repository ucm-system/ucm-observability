# -*- coding: utf-8 -*-
"""DT 测试: ucmobs.core.dashboards (校验/归一化/收集/写出)."""

import json
import os

import pytest

from ucmobs.core.dashboards import (DashboardError, collect_dashboards,
                                    load_dashboard_file, validate_dashboard_file,
                                    write_dashboards)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILTIN_DIR = os.path.join(ROOT, "prometheus_grafana", "dashboards")


def _write_json(path, payload, indent=None):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=indent)
    return str(path)


VALID_DASHBOARD = {
    "title": "My Custom Board",
    "uid": "my-custom-board",
    "panels": [{"id": 1, "title": "qps", "type": "timeseries"}],
}


# ------------------------------------------------------------ 加载与归一化


@pytest.mark.parametrize("name", [
    "grafana_connector.json",
    "grafana_numeric_summary.json",
    "grafana_request_status.json",
    "grafana_store.json",
    "grafana_vllm.json",
])
def test_builtin_dashboards_load_and_have_title(name):
    data = load_dashboard_file(os.path.join(BUILTIN_DIR, name))
    assert isinstance(data["title"], str) and data["title"].strip()
    assert isinstance(data.get("panels"), list)


def test_load_unwraps_grafana_export_wrapper(tmp_path):
    payload = {
        "dashboard": VALID_DASHBOARD,
        "meta": {"type": "db", "url": "/d/x"},
        "overwrite": True,
    }
    path = _write_json(tmp_path / "export.json", payload)
    data = load_dashboard_file(path)
    assert data["title"] == "My Custom Board"
    assert "meta" not in data


def test_load_tolerates_bom(tmp_path):
    path = tmp_path / "bom.json"
    with open(path, "wb") as fh:
        fh.write(b"\xef\xbb\xbf" + json.dumps(VALID_DASHBOARD).encode("utf-8"))
    data = load_dashboard_file(str(path))
    assert data["uid"] == "my-custom-board"


def test_load_rejects_invalid_json(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{ not json !!!", encoding="utf-8")
    with pytest.raises(DashboardError, match="不是有效的 JSON"):
        load_dashboard_file(str(path))


def test_load_rejects_missing_title(tmp_path):
    payload = {"panels": [], "uid": "x"}
    path = _write_json(tmp_path / "no-title.json", payload)
    with pytest.raises(DashboardError, match="title"):
        load_dashboard_file(str(path))


def test_load_rejects_non_object_root(tmp_path):
    path = tmp_path / "list.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(DashboardError, match="JSON 对象"):
        load_dashboard_file(str(path))


def test_load_reports_unreadable_file(tmp_path):
    with pytest.raises(DashboardError, match="无法读取"):
        load_dashboard_file(str(tmp_path / "missing.json"))


def test_validate_dashboard_file_ok(tmp_path):
    path = _write_json(tmp_path / "ok.json", VALID_DASHBOARD)
    ok, title, error = validate_dashboard_file(path)
    assert ok and title == "My Custom Board" and error == ""


def test_validate_dashboard_file_error(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("garbage", encoding="utf-8")
    ok, title, error = validate_dashboard_file(path)
    assert not ok and title == "" and "JSON" in error


# ------------------------------------------------------------ 收集


def test_collect_builtin_only():
    items = collect_dashboards(BUILTIN_DIR)
    assert len(items) == 5
    assert all(item.source == "builtin" for item in items)
    filenames = [item.filename for item in items]
    assert len(set(filenames)) == 5


def test_collect_missing_builtin_dir_warns(tmp_path):
    logs = []
    items = collect_dashboards(str(tmp_path / "no-such-dir"), log=lambda m, l="info": logs.append((m, l)))
    assert items == []
    assert any("内置面板目录不存在" in m for m, _l in logs)


def test_collect_custom_only_when_builtin_dir_is_none(tmp_path):
    """builtin_dir=None (增量更新场景): 只收集自定义面板, 不告警缺目录."""
    custom = _write_json(tmp_path / "my.json", VALID_DASHBOARD)
    logs = []
    items = collect_dashboards(None, [custom],
                               log=lambda m, l="info": logs.append((m, l)))
    assert [item.filename for item in items] == ["my.json"]
    assert items[0].source == custom
    assert not any("内置面板目录不存在" in m for m, _l in logs)


def test_collect_custom_appended(tmp_path):
    custom = _write_json(tmp_path / "my.json", VALID_DASHBOARD)
    items = collect_dashboards(BUILTIN_DIR, [custom])
    assert len(items) == 6
    assert items[-1].source == custom
    assert items[-1].title == "My Custom Board"


def test_collect_custom_same_uid_overrides_builtin(tmp_path):
    # 内置 vllm 面板的 uid: 读取一个内置面板拿其 uid
    builtin = load_dashboard_file(os.path.join(BUILTIN_DIR, "grafana_vllm.json"))
    payload = dict(builtin)
    payload["title"] = "vLLM (自定义版)"
    custom = _write_json(tmp_path / "custom-vllm.json", payload)
    logs = []
    items = collect_dashboards(BUILTIN_DIR, [custom], log=lambda m, l="info": logs.append((m, l)))
    # 覆盖: 总数仍为 5, 且标题为自定义版
    assert len(items) == 5
    titles = [item.title for item in items]
    assert "vLLM (自定义版)" in titles
    assert builtin["title"] not in titles
    assert any("覆盖导入" in m for m, _l in logs)


def test_collect_filename_conflict_gets_suffix(tmp_path):
    custom = _write_json(tmp_path / "grafana_vllm.json", VALID_DASHBOARD)
    items = collect_dashboards(BUILTIN_DIR, [custom])
    filenames = [item.filename for item in items]
    assert "grafana_vllm.json" in filenames
    assert "grafana_vllm-2.json" in filenames


def test_collect_custom_missing_file_raises(tmp_path):
    with pytest.raises(DashboardError, match="自定义面板文件不存在"):
        collect_dashboards(BUILTIN_DIR, [str(tmp_path / "ghost.json")])


def test_collect_sanitizes_weird_filenames(tmp_path):
    path = tmp_path / "我的 面板!@#.json"
    path.write_text(json.dumps(VALID_DASHBOARD), encoding="utf-8")
    items = collect_dashboards(None, [str(path)])
    assert items[0].filename.endswith(".json")
    assert "!" not in items[0].filename and "#" not in items[0].filename
    assert items[0].filename.startswith("我的_面板") or "我的" in items[0].filename


# ------------------------------------------------------------ 写出


def test_write_dashboards_roundtrip(tmp_path):
    custom = _write_json(tmp_path / "src.json", VALID_DASHBOARD)
    items = collect_dashboards(BUILTIN_DIR, [custom])
    target = tmp_path / "out" / "dashboards"
    written = write_dashboards(items, str(target))
    assert len(written) == 6
    assert sorted(os.listdir(target)) == written
    for name in written:
        with open(os.path.join(target, name), encoding="utf-8") as fh:
            data = json.load(fh)
        assert data.get("title")
    with open(os.path.join(target, "src.json"), encoding="utf-8") as fh:
        assert json.load(fh)["uid"] == "my-custom-board"
