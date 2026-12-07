#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
UCM Observability 一键部署工具 (Windows 客户端) — 程序入口.

实际实现位于 ucmobs 包:
- ucmobs.ui.app    tkinter GUI (连接/配置/分步进度/日志/交互)
- ucmobs.core.*    SSH 远程执行 / Docker 操作 / 面板收集 / 部署流水线

双击运行 (pyw 无控制台弹出); 打包脚本与 GitHub Actions 构建流程
见 .github/workflows/build-exe.yml 与 windows_deploy/Readme.md.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from ucmobs.ui.app import main  # noqa: E402

if __name__ == "__main__":
    main()
