# -*- coding: utf-8 -*-
"""pytest 公共配置: 把部署工具包目录加入 sys.path."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG_DIR = os.path.join(ROOT, "prometheus_grafana", "windows_deploy")
if PKG_DIR not in sys.path:
    sys.path.insert(0, PKG_DIR)
