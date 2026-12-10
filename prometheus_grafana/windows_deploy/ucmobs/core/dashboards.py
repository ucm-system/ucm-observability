# -*- coding: utf-8 -*-
"""Grafana 面板 JSON 的校验 / 归一化 / 收集 / 写出.

设计要点 (见 docs/design.md §4.3):
- 内置面板与用户自定义面板统一走 Grafana 文件式 provisioning (dashboards/ 目录);
- 兼容 Grafana 导出格式 {"dashboard": {...}, "meta": {...}} (自动解包);
- 同 uid 的自定义面板覆盖内置面板 (视为"更新"而非重复);
- 输出文件名唯一, 同名自动加序号.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple


class DashboardError(ValueError):
    """面板文件无效."""


@dataclass
class DashboardFile:
    filename: str          # 写出的唯一文件名
    title: str
    source: str            # "builtin" 或本地路径
    data: dict = field(default_factory=dict)

    @property
    def uid(self) -> Optional[str]:
        value = self.data.get("uid")
        return value if isinstance(value, str) and value else None


def _sanitize_stem(stem: str) -> str:
    stem = (stem or "dashboard").strip()
    # 保留中英字符/数字/连接符, 其余转下划线
    stem = re.sub(r"[^\w\-\.\u4e00-\u9fff]+", "_", stem, flags=re.UNICODE)
    return stem.strip("_") or "dashboard"


def load_dashboard_file(path: str) -> dict:
    """读取并归一化一个面板 JSON, 无效时抛出 DashboardError."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise DashboardError("不是有效的 JSON 文件: %s" % exc)
    except OSError as exc:
        raise DashboardError("无法读取文件: %s" % exc)

    # Grafana 导出包装: {"dashboard": {...}, "meta": {...}, "overwrite": ...}
    if isinstance(data, dict) and isinstance(data.get("dashboard"), dict):
        data = data["dashboard"]

    if not isinstance(data, dict):
        raise DashboardError("面板根节点应为 JSON 对象")
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        raise DashboardError("面板缺少非空的 title 字段")
    return data


def validate_dashboard_file(path: str) -> Tuple[bool, str, str]:
    """返回 (是否有效, 标题, 错误信息)."""
    try:
        data = load_dashboard_file(path)
        return True, data.get("title", ""), ""
    except DashboardError as exc:
        return False, "", str(exc)


def _unique_filename(used: Dict[str, str], stem: str) -> str:
    base = _sanitize_stem(stem)
    candidate = base + ".json"
    counter = 2
    while candidate.lower() in used:
        candidate = "%s-%d.json" % (base, counter)
        counter += 1
    used[candidate.lower()] = candidate
    return candidate


def collect_dashboards(builtin_dir: str, custom_paths: Optional[List[str]] = None,
                       log: Optional[Callable] = None) -> List[DashboardFile]:
    """收集内置 + 自定义面板, 返回待部署列表.

    - 内置面板目录下 *.json 按文件名排序;
    - 自定义面板在后, 同 uid 覆盖内置面板 (更新语义);
    - 文件名冲突自动加序号后缀.
    """
    emit = log or (lambda message, level="info": None)
    used: Dict[str, str] = {}
    by_uid: Dict[str, DashboardFile] = {}
    ordered: List[DashboardFile] = []

    def _add(path: str, source: str):
        data = load_dashboard_file(path)
        stem = os.path.splitext(os.path.basename(path))[0]
        item = DashboardFile(
            filename=_unique_filename(used, stem),
            title=data.get("title", stem),
            source=source,
            data=data,
        )
        if item.uid and item.uid in by_uid:
            previous = by_uid[item.uid]
            emit(
                "自定义面板 [%s] 与内置面板 [%s] 的 uid 相同 (%s), 将覆盖导入"
                % (item.title, previous.title, item.uid),
                "warn",
            )
            ordered.remove(previous)
        ordered.append(item)
        if item.uid:
            by_uid[item.uid] = item

    if builtin_dir is None:
        # 显式不收集内置面板 (增量更新场景: 只上传用户新增的面板)
        pass
    elif os.path.isdir(builtin_dir):
        for name in sorted(os.listdir(builtin_dir)):
            if name.lower().endswith(".json"):
                _add(os.path.join(builtin_dir, name), "builtin")
    else:
        emit("内置面板目录不存在: %s" % builtin_dir, "warn")

    for path in custom_paths or []:
        if not path:
            continue
        if not os.path.isfile(path):
            raise DashboardError("自定义面板文件不存在: %s" % path)
        _add(path, path)

    return ordered


def write_dashboards(items: List[DashboardFile], target_dir: str) -> List[str]:
    """把面板列表写出到目标目录, 返回写出的文件名列表."""
    os.makedirs(target_dir, exist_ok=True)
    written = []
    for item in items:
        target = os.path.join(target_dir, item.filename)
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(item.data, fh, ensure_ascii=False, indent=2)
        written.append(item.filename)
    return sorted(written)
