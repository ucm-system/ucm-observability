# -*- coding: utf-8 -*-
"""资源定位与模板加载.

源码模式: 资源位于 <repo>/prometheus_grafana/;
冻结模式(PyInstaller): 位于 sys._MEIPASS 根 (见 build 的 --add-data).
"""

from __future__ import annotations

import os
import sys
from typing import Dict

try:
    import yaml
except ImportError:  # pragma: no cover - 环境差异
    yaml = None


def resource_dir() -> str:
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    # .../prometheus_grafana/windows_deploy/ucmobs/resources.py -> prometheus_grafana/
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, os.pardir, os.pardir))


RESOURCE_DIR = resource_dir()

PROMETHEUS_YML = os.path.join(RESOURCE_DIR, "prometheus.yml")
COMPOSE_YML = os.path.join(RESOURCE_DIR, "docker-compose.yaml")
DATASOURCE_YML = os.path.join(RESOURCE_DIR, "grafana-datasource.yml")
PROVIDER_YML = os.path.join(RESOURCE_DIR, "grafana-dashboard-provider.yml")
DASHBOARDS_DIR = os.path.join(RESOURCE_DIR, "dashboards")


def _require_yaml():
    if yaml is None:
        raise RuntimeError("缺少依赖 PyYAML, 请先安装: pip install PyYAML")
    return yaml


def load_yaml_file(path: str) -> Dict:
    _require_yaml()
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_compose_template() -> Dict:
    return load_yaml_file(COMPOSE_YML)


def load_prometheus_template() -> Dict:
    return load_yaml_file(PROMETHEUS_YML)


def _host_port(ports) -> int:
    """从 compose ports 列表提取宿主机端口."""
    for item in ports or []:
        if isinstance(item, dict):
            published = item.get("published")
            if published is not None:
                try:
                    return int(published)
                except (TypeError, ValueError):
                    continue
        else:
            parts = str(item).split(":")
            host = parts[0] if len(parts) == 2 else (parts[1] if len(parts) >= 3 else None)
            if host:
                try:
                    return int(host)
                except ValueError:
                    continue
    return 0


def compose_defaults() -> Dict[str, str]:
    """读取 compose 模板中的镜像与端口默认值, 供 UI 回填."""
    data = load_compose_template()
    services = data.get("services") or {}
    prom = services.get("prometheus") or {}
    graf = services.get("grafana") or {}
    return {
        "prometheus_image": prom.get("image", "prom/prometheus:latest"),
        "prometheus_port": _host_port(prom.get("ports")) or 9090,
        "grafana_image": graf.get("image", "grafana/grafana:latest"),
        "grafana_port": _host_port(graf.get("ports")) or 3000,
    }
