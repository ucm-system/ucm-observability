# -*- coding: utf-8 -*-
"""UCM Observability 一键部署 GUI (tkinter).

界面结构 (见 docs/design.md §6):
- SSH 连接 / 部署配置 / 部署进度(步骤面板) / 操作 / 日志 / 状态栏;
- 部署在工作线程执行, 通过 UiEvents 更新步骤面板与日志;
- 工作线程弹窗经 UiInteraction (事件同步到主线程);
- 部署成功后 "打开 Grafana 面板" 按钮可用并自动打开浏览器.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import threading
import traceback
import webbrowser
from tkinter import filedialog, messagebox, scrolledtext, ttk
import tkinter as tk

from ..core.dashboards import validate_dashboard_file
from ..core.containerd import detect_container_runtime
from ..core.deploy import (DeployConfig, DeployEvents, DeployPipeline,
                           Interaction, UninstallFlow, UpdateFlow,
                           format_free_mb, normalize_target,
                           resolve_deploy_dir)
from ..core.docker import DockerError, DockerOps, peek_tar
from ..core.remote import RemoteHost
from ..resources import compose_defaults
from .browse import DeploymentsDialog, HostImagePicker, RemoteDirBrowser

try:
    import paramiko  # noqa: F401
except ImportError:
    paramiko = None

try:
    import yaml  # noqa: F401
except ImportError:
    yaml = None

CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".ucmobs_deploy.json")

# 离线镜像包统一发布页 (Grafana/Prometheus 各版本、amd64/arm64 tar 见 Releases)
IMAGE_DOWNLOAD_URLS = {
    "grafana": "https://github.com/ucm-system/grafana-prom-images",
    "prometheus": "https://github.com/ucm-system/grafana-prom-images",
}

_TARBALL_FILETYPES = [("镜像包", "*.tar *.tar.gz *.tgz"), ("所有文件", "*.*")]
_DASHBOARD_FILETYPES = [("Grafana 面板", "*.json"), ("所有文件", "*.*")]

LOG_TAGS = {
    "info": {"foreground": "#222222"},
    "ok": {"foreground": "#1d8a3e"},
    "warn": {"foreground": "#b26a00"},
    "error": {"foreground": "#c62828"},
}


# ============================================================ 事件适配


class UiEvents(DeployEvents):
    """把流水线事件投递到 UI (线程安全: 全部经 post/set_status 的单层 after).

    注意状态栏只能经单层 after 写入: 若这里 post(app.set_status) 双层排队,
    步骤文案的二级入队会晚于 worker 收尾 set_status("部署成功"/"卸载完成")
    的一级入队, 把最终状态盖回步骤文案 (FIFO 按入队而非发起时间).
    """

    def __init__(self, app: "DeployApp"):
        self.app = app

    def on_step_start(self, step):
        self.app.post(self.app.step_panel.set_step_status, step.key, "running")
        self.app.set_status(
            "第 %d/%d 步: %s" % (step.index, step.total, step.title))

    def on_step_end(self, step, status, message):
        self.app.post(self.app.step_panel.set_step_status, step.key, status, message)
        if status == "ok":
            self.app.set_status(
                "第 %d/%d 步完成: %s" % (step.index, step.total, step.title))
        elif status == "error":
            self.app.set_status("步骤失败: %s" % step.title)

    def on_progress(self, step, message):
        self.app.post(self.app.step_panel.set_step_detail, step.key, message)

    def on_log(self, message, level="info"):
        self.app.post(self.app.log, message, level)


class UiInteraction(Interaction):
    """工作线程的交互钩子: 弹窗经主线程执行并等待结果."""

    def __init__(self, app: "DeployApp"):
        self.app = app

    def _dialog(self, build):
        event = threading.Event()
        box = {"value": "abort"}

        def _show():
            try:
                box["value"] = build()
            finally:
                event.set()

        self.app.post(_show)
        event.wait()
        return box["value"]

    def confirm(self, title, message):
        return self._dialog(lambda: messagebox.askyesno(title, message))

    def choose_image_source(self, svc, image, reason):
        names = {"prometheus": "Prometheus", "grafana": "Grafana"}

        def _build():
            dialog = tk.Toplevel(self.app)
            dialog.title("镜像获取失败")
            dialog.transient(self.app)
            dialog.grab_set()
            dialog.resizable(False, False)
            frame = ttk.Frame(dialog, padding=16)
            frame.pack(fill="both", expand=True)

            text = (
                "服务 [%s] 需要的镜像 %s 自动拉取失败:\n\n%s\n\n"
                "服务器无法连接外网时, 请选择本地镜像包上传导入.\n"
                "离线镜像包下载地址:\n  Grafana: %s\n  Prometheus: %s\n\n"
                "请选择处理方式:"
                % (names.get(svc, svc), image, reason,
                   IMAGE_DOWNLOAD_URLS["grafana"], IMAGE_DOWNLOAD_URLS["prometheus"])
            )
            ttk.Label(frame, text=text, wraplength=460, justify="left").pack(anchor="w")

            choice = {"value": "abort"}

            def _pick(value):
                choice["value"] = value
                dialog.destroy()

            buttons = ttk.Frame(frame)
            buttons.pack(fill="x", pady=(12, 0))
            ttk.Button(buttons, text="重试拉取镜像",
                       command=lambda: _pick("pull")).pack(side="left")
            ttk.Button(buttons, text="选择本地镜像包…",
                       command=lambda: _pick("tar")).pack(side="left", padx=8)
            ttk.Button(buttons, text="终止部署",
                       command=lambda: _pick("abort")).pack(side="right")
            dialog.protocol("WM_DELETE_WINDOW", lambda: _pick("abort"))
            dialog.bind("<Escape>", lambda _e: _pick("abort"))
            self.app.wait_window(dialog)
            return choice["value"]

        return self._dialog(_build)

    def pick_tar_file(self, svc):
        names = {"prometheus": "Prometheus", "grafana": "Grafana"}

        def _build():
            path = filedialog.askopenfilename(
                title="选择 %s 离线镜像包 (.tar)" % names.get(svc, svc),
                filetypes=_TARBALL_FILETYPES,
            )
            return path or None

        return self._dialog(_build)


# ============================================================ 主窗口


class DeployApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.remote = RemoteHost()
        self.busy = False
        self.cancel_event = threading.Event()
        self.grafana_url = ""

        self._build_ui()
        self._load_defaults()
        self._load_saved_config()

        self.title("UCM Observability 一键部署")
        # 左列承载全部配置输入 (镜像包路径/执行机镜像名等), 需要足够宽度:
        # 980 最小宽度保证左列 >= 560 (低于此路径输入框被挤得过短);
        # 760 默认高度保证联网模式下配置区 (~630px) 无需滚动即可看全
        self.geometry("1080x760")
        self.minsize(980, 620)

        self.log("欢迎使用 UCM Observability 部署工具")
        self.log("流程: 连接执行机 -> 检查环境 -> 准备镜像 -> 生成配置 -> 上传 -> 启动 -> 健康检查")
        if not getattr(sys, "frozen", False) and (paramiko is None or yaml is None):
            self.log("检测到缺少依赖 (paramiko/PyYAML), 连接或部署时会尝试自动安装", "warn")

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------ UI 构建

    def _build_ui(self):
        # 两列布局: 左列 (SSH + 部署配置, 可滚动), 右列 (部署进度 + 日志)
        main = ttk.Frame(self, padding=10)
        main.pack(fill="both", expand=True)
        # 左列给更大权重与下限: 配置输入行 (模式单选/路径输入) 在 430px 下会横向溢出被裁
        main.columnconfigure(0, weight=6, minsize=560)
        main.columnconfigure(1, weight=5, minsize=380)
        main.rowconfigure(0, weight=1)
        self._main = main

        # -- 左列: 滚动容器 (小屏幕下配置区放不下时滚轮滑动)
        left = ttk.Frame(main)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(left, highlightthickness=0)
        self.vsb_left = ttk.Scrollbar(left, orient="vertical",
                                      command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb_left.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vsb_left.grid(row=0, column=1, sticky="ns")
        try:
            self.canvas.configure(bg=ttk.Style().lookup("TFrame", "background")
                                  or "SystemButtonFace")
        except Exception:
            pass
        inner = ttk.Frame(self.canvas)
        self._left_inner = inner
        self._canvas_win = self.canvas.create_window((0, 0), window=inner,
                                                     anchor="nw")
        inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.bind_all("<MouseWheel>", self._on_mousewheel)

        # -- SSH 连接区
        conn = ttk.LabelFrame(inner, text="SSH 连接 (执行机)", padding=8)
        conn.pack(fill="x")
        conn.columnconfigure(1, weight=1)
        conn.columnconfigure(3, weight=1)

        self.var_host = tk.StringVar()
        self.var_port = tk.StringVar(value="22")
        self.var_user = tk.StringVar(value="root")
        self.var_password = tk.StringVar()

        ttk.Label(conn, text="主机:").grid(row=0, column=0, sticky="w")
        ttk.Entry(conn, textvariable=self.var_host, width=28).grid(
            row=0, column=1, sticky="ew", padx=6, pady=3)
        ttk.Label(conn, text="端口:").grid(row=0, column=2, sticky="e")
        ttk.Entry(conn, textvariable=self.var_port, width=7).grid(
            row=0, column=3, sticky="w", padx=6, pady=3)
        ttk.Label(conn, text="用户名:").grid(row=1, column=0, sticky="w")
        ttk.Entry(conn, textvariable=self.var_user, width=28).grid(
            row=1, column=1, sticky="ew", padx=6, pady=3)
        ttk.Label(conn, text="密码:").grid(row=1, column=2, sticky="e")
        self.ent_password = ttk.Entry(conn, textvariable=self.var_password, width=18, show="*")
        self.ent_password.grid(row=1, column=3, sticky="w", padx=6, pady=3)
        self.ent_password.bind("<Return>", lambda _e: self._on_test_connect())

        buttons = ttk.Frame(conn)
        buttons.grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.btn_connect = ttk.Button(buttons, text="连接测试", command=self._on_test_connect)
        self.btn_connect.pack(side="left")
        self.btn_disconnect = ttk.Button(buttons, text="断开", command=self._on_disconnect)
        self.btn_disconnect.pack(side="left", padx=(8, 0))
        self.var_show_password = tk.BooleanVar(value=False)
        ttk.Checkbutton(buttons, text="显示密码",
                        variable=self.var_show_password,
                        command=self._toggle_password).pack(side="left", padx=(16, 0))
        self.var_conn_state = tk.StringVar(value="未连接")
        ttk.Label(conn, textvariable=self.var_conn_state, foreground="#666666").grid(
            row=2, column=3, sticky="e")

        # -- 部署配置区
        # 网格四列: 0=字段标签 (常驻, 不随模式消失), 1=输入框 (伸展, 三种镜像
        # 模式的输入区互斥共用), 2/3=端口标签与输入 (常显) — 服务行/容器名/
        # 部署目录共用同一套列, 输入框全部左对齐
        cfg = ttk.LabelFrame(inner, text="部署配置", padding=8)
        cfg.pack(fill="x", pady=(8, 0))
        cfg.columnconfigure(1, weight=1)
        # 标签列宽度锁定为最宽文案 (离线模式的 "镜像包" 比联网的 "镜像" 宽):
        # 切换模式时标签列不伸缩, 输入列起点不左右跳动
        _label_probe = ttk.Label(cfg, text="Prometheus 镜像包:")
        cfg.columnconfigure(0, minsize=_label_probe.winfo_reqwidth())
        _label_probe.destroy()

        self.var_img_prom = tk.StringVar()
        self.var_img_graf = tk.StringVar()
        self.var_port_prom = tk.StringVar()
        self.var_port_graf = tk.StringVar()
        self.var_container_prom = tk.StringVar()
        self.var_container_graf = tk.StringVar()
        self.var_deploy_dir = tk.StringVar(value="~/ucm-observability")
        # 镜像获取方式三选一: online=联网 pull / offline=离线导入镜像包 / host=执行机已有镜像
        self.var_image_mode = tk.StringVar(value="online")

        # 镜像获取方式 (显式三选一, 避免混填镜像名与镜像包)
        mode_frame = ttk.Frame(cfg)
        mode_frame.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 2))
        self.mode_frame = mode_frame
        ttk.Label(mode_frame, text="镜像获取方式:").pack(anchor="w")
        # 三个单选钮独占一行 (标签 + 三钮同行的自然宽度 ~520px, 会超出左列可视宽)
        radios = ttk.Frame(mode_frame)
        radios.pack(anchor="w")
        self.frm_mode_radios = radios
        for value, text in (
                ("online", "联网: 自动拉取镜像"),
                ("offline", "离线: 导入本地镜像包"),
                ("host", "执行机: 使用已有镜像")):
            ttk.Radiobutton(radios, text=text, value=value,
                            variable=self.var_image_mode,
                            command=self._apply_image_mode).pack(
                                side="left", padx=(6, 0))

        # 镜像行: 服务名标签常驻标签列 (离线模式提示填 "镜像包", 其余提示填
        # "镜像"), 三种模式的输入区互斥共用输入列, 端口常显在右列
        self.var_tar_prom = tk.StringVar(value="")
        self.var_tar_graf = tk.StringVar(value="")
        self.var_tar_hint_prom = tk.StringVar(value="")
        self.var_tar_hint_graf = tk.StringVar(value="")
        self.frm_img_online = {}
        self.frm_img_offline = {}
        self.frm_img_host = {}
        self.ent_tar = {}
        self.lbl_img = {}
        image_rows = [
            (1, "prometheus", "Prometheus", self.var_img_prom,
             self.var_tar_prom, self.var_tar_hint_prom, self.var_port_prom),
            (2, "grafana", "Grafana", self.var_img_graf,
             self.var_tar_graf, self.var_tar_hint_graf, self.var_port_graf),
        ]
        for row, svc, name, img_var, tar_var, tar_hint_var, port_var in image_rows:
            label = ttk.Label(cfg, text="%s 镜像:" % name)
            label.grid(row=row, column=0, sticky="wn")
            self.lbl_img[svc] = label

            # 联网模式: 镜像名输入框占满输入列
            online = ttk.Frame(cfg)
            online.grid(row=row, column=1, sticky="ew", padx=(6, 0))
            ttk.Entry(online, textvariable=img_var).pack(fill="x")
            self.frm_img_online[svc] = online

            # 执行机模式与联网模式共用镜像名变量 (同一来源, 不会互相覆盖错乱);
            # 镜像名输入框与 "选择执行机镜像…" 按钮同行, 输入框吃掉剩余宽度
            host = ttk.Frame(cfg)
            host.grid(row=row, column=1, sticky="ew", padx=(6, 0))
            host.columnconfigure(0, weight=1)
            ttk.Entry(host, textvariable=img_var).grid(
                row=0, column=0, sticky="ew")
            ttk.Button(host, text="选择执行机镜像…",
                       command=lambda s=svc: self._on_pick_host_image(s)).grid(
                           row=0, column=1, padx=(6, 0))
            self.frm_img_host[svc] = host

            # 离线模式两行布局: 镜像包路径输入框独占一整行 (完整显示本地包
            # 路径), "浏览…"按钮与摘要 (大小/包内镜像/架构) 放下一行,
            # 不挤压路径输入框; 服务名由标签列的常驻标签指明
            offline = ttk.Frame(cfg)
            offline.grid(row=row, column=1, sticky="ew", padx=(6, 0))
            tar_entry = ttk.Entry(offline, textvariable=tar_var)
            tar_entry.pack(fill="x")
            tar_entry.bind("<FocusOut>",
                           lambda _e, s=svc: self._on_tar_entry_changed(s))
            self.ent_tar[svc] = tar_entry
            meta_row = ttk.Frame(offline)
            meta_row.pack(fill="x", pady=(2, 0))
            ttk.Button(meta_row, text="浏览…",
                       command=lambda s=svc: self._on_pick_tar(s)).pack(
                           side="left")
            hint_label = ttk.Label(meta_row, textvariable=tar_hint_var,
                                   foreground="#666666", wraplength=200,
                                   justify="left")
            hint_label.pack(side="left", padx=(6, 0))
            if svc == "prometheus":
                self.lbl_tar_hint_prom = hint_label
            else:
                self.lbl_tar_hint_graf = hint_label
            self.frm_img_offline[svc] = offline

            # 端口 (与镜像获取方式无关, 常显; 顶对齐到输入框首行)
            ttk.Label(cfg, text="端口:").grid(row=row, column=2, sticky="en")
            ttk.Entry(cfg, textvariable=port_var, width=7).grid(
                row=row, column=3, sticky="wn", padx=6)

        # 容器名 (高级选项): 默认沿用模板内置名; 同机部署第二套监控栈时
        # 必须改容器名 (docker 容器名全主机唯一), 并配不同的端口.
        # 两个输入框各挂服务名标签 (哪个填 Prometheus / 哪个填 Grafana 一眼
        # 可辨), 默认值提示独占下一行
        ttk.Label(cfg, text="容器名 (高级):").grid(
            row=3, column=0, sticky="w", pady=(6, 0))
        container_inputs = ttk.Frame(cfg)
        container_inputs.grid(row=3, column=1, columnspan=3, sticky="ew",
                              padx=(6, 0), pady=(6, 0))
        container_inputs.columnconfigure(1, weight=1)
        container_inputs.columnconfigure(3, weight=1)
        ttk.Label(container_inputs, text="Prometheus:").grid(
            row=0, column=0, sticky="w")
        ttk.Entry(container_inputs, textvariable=self.var_container_prom,
                  width=14).grid(row=0, column=1, sticky="ew", padx=(4, 0))
        ttk.Label(container_inputs, text="Grafana:").grid(
            row=0, column=2, sticky="w", padx=(12, 0))
        ttk.Entry(container_inputs, textvariable=self.var_container_graf,
                  width=14).grid(row=0, column=3, sticky="ew", padx=(4, 0))
        self.frm_container_inputs = container_inputs
        self.lbl_container_hint = ttk.Label(
            cfg,
            text="默认 prometheus_server / grafana_server; "
                 "同一台执行机部署第二套时, 改容器名并换端口即可避免冲突",
            foreground="#666666", wraplength=500, justify="left")
        self.lbl_container_hint.grid(row=4, column=0, columnspan=4,
                                     sticky="w", padx=6)

        # 离线镜像包下载链接 (可直接点击打开; 仅离线模式显示)
        # 每个链接独占一行: 两个 URL 同一行的自然宽度超过 1200px, 左列放不下
        tar_hint = ttk.Frame(cfg)
        tar_hint.grid(row=5, column=0, columnspan=4, sticky="w", padx=6)
        ttk.Label(tar_hint, text="离线镜像包下载地址 (点击打开):",
                  foreground="#666666").pack(anchor="w")
        self.tar_hint_links = []
        for name, url in (("Prometheus", IMAGE_DOWNLOAD_URLS["prometheus"]),
                          ("Grafana", IMAGE_DOWNLOAD_URLS["grafana"])):
            line = ttk.Frame(tar_hint)
            line.pack(anchor="w", fill="x")
            ttk.Label(line, text="%s:" % name,
                      foreground="#666666").pack(side="left")
            # URL ~75 字符 (~540px): 超出左列可视宽时折行而不是被裁掉
            link = ttk.Label(line, text=url, foreground="#0a6cc9",
                             cursor="hand2", wraplength=430, justify="left")
            link.pack(side="left", padx=(6, 0))
            link.bind("<Button-1>",
                      lambda _e, u=url: webbrowser.open(u))
            self.tar_hint_links.append(link)
        self.tar_hint_frame = tar_hint
        # 默认联网模式: 收起离线区
        self._apply_image_mode()

        # 部署目录 (可手输, 也可浏览远端目录选择)
        ttk.Label(cfg, text="部署目录:").grid(row=6, column=0, sticky="w")
        dir_row = ttk.Frame(cfg)
        dir_row.grid(row=6, column=1, sticky="ew", padx=(6, 0))
        dir_row.columnconfigure(0, weight=1)
        self.ent_deploy_dir = ttk.Entry(dir_row, textvariable=self.var_deploy_dir)
        self.ent_deploy_dir.grid(row=0, column=0, sticky="ew")
        self.btn_browse_dir = ttk.Button(dir_row, text="浏览…", width=10,
                                         command=self._on_browse_dir)
        self.btn_browse_dir.grid(row=0, column=1, sticky="e", padx=(6, 0))
        self.ent_deploy_dir.bind("<FocusOut>",
                                 lambda _e: self._refresh_dir_info_async())
        self.lbl_dir_hint = ttk.Label(
            cfg,
            text="用途: 存放 docker-compose.yaml / prometheus.yml / 面板 JSON 与监控数据 "
                 "(prom-data, grafana-data); 离线镜像包导入后自动删除. "
                 "可手输或点 \"浏览…\" 在执行机上选择/新建目录; 支持 ~ 与绝对路径, "
                 "建议放数据盘并预留 2GB 以上 (如 /data/ucm-observability)",
            foreground="#666666", wraplength=500, justify="left")
        self.lbl_dir_hint.grid(row=7, column=0, columnspan=4, sticky="w", padx=6)
        self.var_dir_info = tk.StringVar(
            value="连接执行机后将显示实际部署路径与磁盘剩余空间")
        ttk.Label(cfg, textvariable=self.var_dir_info,
                  foreground="#0a6cc9").grid(
            row=8, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 2))

        # vLLM 目标 (一个服务一个输入框, 避免用户手动换行)
        ttk.Label(cfg, text="vLLM 服务地址 (一个服务一个输入框):").grid(
            row=9, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.frm_targets = ttk.Frame(cfg)
        self.frm_targets.grid(row=10, column=0, columnspan=4, sticky="ew", padx=6)
        self.target_rows = []
        self._add_target_row(self.DEFAULT_TARGET)

        target_tools = ttk.Frame(cfg)
        target_tools.grid(row=11, column=0, columnspan=4, sticky="w", padx=6, pady=(2, 0))
        ttk.Button(target_tools, text="+ 添加服务", width=10,
                   command=self._on_add_target).pack(side="left")
        self.lbl_target_hint = ttk.Label(
            target_tools,
            text="格式: 推荐 ip:port (例 10.0.1.9:8000); 兼容 http://ip:port 与 "
                 "http://ip:port/v1, 自动归一化",
            foreground="#666666", wraplength=430, justify="left")
        self.lbl_target_hint.pack(side="left", padx=(8, 0))
        ttk.Label(cfg, text="指标固定从服务 /metrics 采集 (/v1 是 OpenAI API 路径, 无需填写); "
                            "vLLM 与执行机同机时填 host.docker.internal:8000",
                  foreground="#666666", wraplength=500,
                  justify="left").grid(
            row=12, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 2))

        # 自定义面板
        dash_frame = ttk.Frame(cfg)
        dash_frame.grid(row=13, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        ttk.Label(dash_frame, text="自定义面板 JSON (可选, 部署时一并导入):").pack(side="left")
        ttk.Button(dash_frame, text="添加文件…", command=self._on_add_dashboards).pack(
            side="left", padx=(8, 0))
        ttk.Button(dash_frame, text="移除选中", command=self._on_remove_dashboard).pack(
            side="left", padx=(4, 0))
        self.lst_dashboards = tk.Listbox(cfg, height=3, selectmode=tk.EXTENDED,
                                         exportselection=False, font=("Consolas", 9))
        self.lst_dashboards.grid(row=14, column=0, columnspan=4, sticky="ew", padx=6, pady=3)

        # -- 右列: 部署进度 + 日志
        right = ttk.Frame(main)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)

        # -- 部署进度区
        progress = ttk.LabelFrame(right, text="部署进度", padding=8)
        progress.grid(row=0, column=0, sticky="ew")
        progress.columnconfigure(0, weight=1)
        from .steps import StepPanel
        self.step_panel = StepPanel(progress)
        self.step_panel.set_steps(DeployPipeline.STEPS)
        self.step_panel.grid(row=0, column=0, sticky="ew")

        # -- 日志区
        log_frame = ttk.LabelFrame(right, text="日志", padding=4)
        log_frame.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.txt_log = scrolledtext.ScrolledText(
            log_frame, state="disabled", height=12, font=("Consolas", 9), wrap="word")
        for tag, opts in LOG_TAGS.items():
            self.txt_log.tag_configure(tag, **opts)
        self.txt_log.grid(row=0, column=0, sticky="nsew")

        # -- 操作区 (横跨两列)
        actions = ttk.Frame(main)
        actions.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self.btn_deploy = ttk.Button(actions, text="开始部署", command=self._on_deploy)
        self.btn_deploy.pack(side="left")
        self.btn_cancel = ttk.Button(actions, text="取消", command=self._on_cancel, state="disabled")
        self.btn_cancel.pack(side="left", padx=(8, 0))
        self.btn_open = ttk.Button(actions, text="打开 Grafana 面板",
                                   command=self._on_open_grafana, state="disabled")
        self.btn_open.pack(side="left", padx=(8, 0))
        self.btn_update = ttk.Button(actions, text="增量更新…",
                                    command=self._on_update)
        self.btn_update.pack(side="left", padx=(8, 0))
        self.btn_uninstall = ttk.Button(actions, text="卸载…", command=self._on_uninstall)
        self.btn_uninstall.pack(side="left", padx=(8, 0))
        self.btn_deployed = ttk.Button(actions, text="查看已部署…",
                                       command=self._on_view_deployments)
        self.btn_deployed.pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="清空日志", command=self._on_clear_log).pack(side="right")
        ttk.Button(actions, text="导出日志…", command=self._on_export_log).pack(side="right", padx=(8, 0))

        # -- 状态栏
        self.var_status = tk.StringVar(value="就绪")
        status = ttk.Label(self, textvariable=self.var_status, relief="sunken", anchor="w")
        status.pack(fill="x", side="bottom")

    # ------------------------------------------------------------ 基础辅助

    def _on_inner_configure(self, _event):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event):
        # 内层框架随画布等宽, 输入框才能水平拉伸
        self.canvas.itemconfigure(self._canvas_win, width=event.width)

    def _left_scrollable(self) -> bool:
        """左列内容是否超出视口 (即需要滚动)."""
        first, last = self.canvas.yview()
        return first > 0.0 or last < 1.0

    def _on_mousewheel(self, event):
        """指针在左列区域且内容可滚动时滚轮滚动左列; 其余区域不干预 (日志区自带滚动)."""
        if not self._left_scrollable():
            return
        canvas = self.canvas
        x, y = event.x_root, event.y_root
        if not (canvas.winfo_rootx() <= x <= canvas.winfo_rootx() + canvas.winfo_width()
                and canvas.winfo_rooty() <= y <= canvas.winfo_rooty() + canvas.winfo_height()):
            return
        canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def post(self, func, *args):
        """线程安全地在主线程执行."""
        try:
            self.after(0, lambda: func(*args))
        except RuntimeError:
            pass  # 窗口已销毁

    def log(self, message, level="info"):
        def _append():
            stamp = datetime.datetime.now().strftime("%H:%M:%S")
            self.txt_log.config(state="normal")
            self.txt_log.insert("end", "[%s] " % stamp, level)
            self.txt_log.insert("end", message + "\n", level)
            self.txt_log.see("end")
            self.txt_log.config(state="disabled")
        self.post(_append)

    def set_status(self, text):
        self.post(self.var_status.set, text)

    def notify(self, title, message, level="info"):
        def _show():
            if level == "error":
                messagebox.showerror(title, message)
            elif level == "warn":
                messagebox.showwarning(title, message)
            else:
                messagebox.showinfo(title, message)
        self.post(_show)

    def _set_busy(self, busy):
        self.busy = busy
        def _apply():
            state = "disabled" if busy else "normal"
            self.btn_deploy.config(state=state)
            self.btn_update.config(state=state)
            self.btn_uninstall.config(state=state)
            self.btn_deployed.config(state=state)
            self.btn_connect.config(state=state)
            self.btn_cancel.config(state="normal" if busy else "disabled")
        self.post(_apply)

    def _toggle_password(self):
        show = "" if self.var_show_password.get() else "*"
        self.ent_password.config(show=show)

    # ------------------------------------------------------------ 默认值/持久化

    def _load_defaults(self):
        try:
            defaults = compose_defaults()
            self.var_img_prom.set(defaults["prometheus_image"])
            self.var_img_graf.set(defaults["grafana_image"])
            self.var_port_prom.set(str(defaults["prometheus_port"]))
            self.var_port_graf.set(str(defaults["grafana_port"]))
        except Exception as exc:
            self.log("读取 compose 默认值失败: %s" % exc, "warn")

    def _load_saved_config(self):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        if data.get("host"):
            self.var_host.set(data["host"])
        if data.get("port"):
            self.var_port.set(str(data["port"]))
        if data.get("username"):
            self.var_user.set(data["username"])
        if data.get("targets"):
            self._set_targets(data["targets"])
        if data.get("deploy_dir"):
            self.var_deploy_dir.set(data["deploy_dir"])
        # 镜像获取方式: 新版三态键优先, 旧版布尔 offline_mode 兼容映射
        mode = data.get("image_mode")
        if mode not in ("online", "offline", "host"):
            mode = "offline" if data.get("offline_mode") else "online"
        self.var_image_mode.set(mode)
        for svc, path in (data.get("offline_tars") or {}).items():
            if svc not in ("prometheus", "grafana"):
                continue
            if path and os.path.isfile(path):
                self._set_tar_path(svc, path)
        for name, var in (("prometheus_image", self.var_img_prom),
                          ("grafana_image", self.var_img_graf),
                          ("prometheus_port", self.var_port_prom),
                          ("grafana_port", self.var_port_graf),
                          ("prometheus_container", self.var_container_prom),
                          ("grafana_container", self.var_container_graf)):
            if data.get(name):
                var.set(str(data[name]))
        for path in data.get("custom_dashboards") or []:
            self._add_dashboard(path, quiet=True)
        self._apply_image_mode()

    def _save_config(self):
        data = {
            "host": self.var_host.get().strip(),
            "port": self.var_port.get().strip(),
            "username": self.var_user.get().strip(),
            "targets": self._target_values(),
            "deploy_dir": self.var_deploy_dir.get().strip(),
            "prometheus_image": self.var_img_prom.get().strip(),
            "grafana_image": self.var_img_graf.get().strip(),
            "prometheus_port": self.var_port_prom.get().strip(),
            "grafana_port": self.var_port_graf.get().strip(),
            "prometheus_container": self.var_container_prom.get().strip(),
            "grafana_container": self.var_container_graf.get().strip(),
            "image_mode": self.var_image_mode.get(),
            "offline_tars": dict(self.offline_tars),
            "custom_dashboards": list(self._custom_dashboard_paths()),
        }
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        except Exception as exc:
            self.log("保存配置失败: %s" % exc, "warn")

    # ------------------------------------------------------------ vLLM 服务地址行

    MAX_TARGET_ROWS = 16
    DEFAULT_TARGET = "host.docker.internal:8000"

    def _add_target_row(self, value=""):
        """追加一行服务地址输入框 (超过上限忽略), 返回该行记录."""
        if len(self.target_rows) >= self.MAX_TARGET_ROWS:
            self.log("最多支持 %d 个 vLLM 服务地址" % self.MAX_TARGET_ROWS, "warn")
            return None
        row_frame = ttk.Frame(self.frm_targets)
        row_frame.pack(fill="x", pady=(2, 0))
        var = tk.StringVar(value=value or "")
        entry = tk.Entry(row_frame, textvariable=var, font=("Consolas", 10))
        entry.pack(side="left", fill="x", expand=True)
        ttk.Button(row_frame, text="✕", width=3,
                   command=lambda: self._on_remove_target(row_frame)).pack(
            side="left", padx=(4, 0))
        record = {"frame": row_frame, "var": var, "entry": entry,
                  "orig_bg": entry.cget("bg")}
        entry.bind("<FocusOut>", lambda _e, r=record: self._validate_target_row(r))
        self.target_rows.append(record)
        return record

    def _on_add_target(self):
        if self.busy:
            return
        record = self._add_target_row("")
        if record is not None:
            record["entry"].focus_set()

    def _on_remove_target(self, row_frame):
        if self.busy:
            return
        if len(self.target_rows) <= 1:
            # 只剩一行时清空内容而不是移除输入框
            self.target_rows[0]["var"].set("")
            self._validate_target_row(self.target_rows[0])
            return
        self.target_rows = [r for r in self.target_rows
                            if r["frame"] is not row_frame]
        row_frame.destroy()

    def _validate_target_row(self, record):
        """失焦即时校验; 非法输入标红提示."""
        value = record["var"].get().strip()
        if not value or normalize_target(value) is not None:
            record["entry"].configure(bg=record["orig_bg"])
        else:
            record["entry"].configure(bg="#ffdddd")

    def _target_values(self):
        """收集全部非空服务地址 (已去首尾空白)."""
        return [row["var"].get().strip() for row in self.target_rows
                if row["var"].get().strip()]

    def _set_targets(self, values):
        """用地址列表重建输入行 (配置回填用)."""
        for record in list(self.target_rows):
            record["frame"].destroy()
        self.target_rows = []
        for value in values or []:
            self._add_target_row(value)
        if not self.target_rows:
            self._add_target_row(self.DEFAULT_TARGET)

    def _custom_dashboard_paths(self):
        return [self.lst_dashboards.get(idx).split("  ←  ")[-1]
                for idx in range(self.lst_dashboards.size())]

    # ------------------------------------------------------------ 依赖

    def _ensure_deps(self) -> bool:
        global paramiko, yaml
        if paramiko is not None and yaml is not None:
            return True
        if getattr(sys, "frozen", False):
            return False
        self.log("缺少依赖 (paramiko/PyYAML), 尝试自动安装 ...", "warn")
        cmd = [sys.executable, "-m", "pip", "install",
               "--disable-pip-version-check", "--no-input", "paramiko>=3.0.0", "PyYAML>=6.0"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                self.log("自动安装失败, 请手动执行: pip install -r requirements.txt", "error")
                return False
        except Exception as exc:
            self.log("自动安装异常: %s" % exc, "error")
            return False
        try:
            import importlib
            import paramiko as _paramiko
            import yaml as _yaml
            importlib.reload(_paramiko)
            paramiko, yaml = _paramiko, _yaml
        except ImportError:
            self.log("安装后仍无法导入依赖", "error")
            return False
        self.log("依赖安装成功", "ok")
        return True

    # ------------------------------------------------------------ 连接

    def _on_test_connect(self):
        if self.busy:
            return
        host = self.var_host.get().strip()
        user = self.var_user.get().strip()
        if not host or not user:
            messagebox.showerror("缺少信息", "请填写主机地址和用户名")
            return
        self.set_status("正在测试连接...")
        threading.Thread(target=self._worker_test_connect, daemon=True).start()

    def _worker_test_connect(self):
        try:
            if not self._ensure_deps():
                self.set_status("依赖缺失")
                return
            host = self.var_host.get().strip()
            port = int(self.var_port.get().strip() or "22")
            user = self.var_user.get().strip()
            password = self.var_password.get()
            self.log("正在连接 %s@%s:%s ..." % (user, host, port))
            self.remote.close()
            self.remote.connect(host, port, user, password)
            self.log("SSH 连接成功", "ok")
            self._save_config()
            self.post(self.var_conn_state.set, "已连接 %s@%s" % (user, host))
            docker = detect_container_runtime(self.remote, log=self.log)
            version = docker.check_docker()
            self.set_status("已连接 %s@%s (%s)" % (user, host, version))
            self._refresh_dir_info()
        except Exception as exc:
            self.log("连接失败: %s" % exc, "error")
            self.post(self.var_conn_state.set, "连接失败")
            self.set_status("连接失败")
            self.notify("连接失败", str(exc), "error")

    def _on_disconnect(self):
        if self.busy:
            return
        self.remote.close()
        self.var_conn_state.set("未连接")
        self.var_dir_info.set("连接执行机后将显示实际部署路径与磁盘剩余空间")
        self.set_status("已断开连接")
        self.log("已断开连接")

    # ------------------------------------------------------------ 部署目录信息

    def _refresh_dir_info_async(self):
        """部署目录输入框失焦时, 后台刷新实际路径与磁盘剩余空间."""
        if self.busy or not self.remote.is_connected():
            return
        threading.Thread(target=self._refresh_dir_info, daemon=True).start()

    def _refresh_dir_info(self):
        """解析部署目录绝对路径并查询磁盘剩余空间, 更新提示标签."""
        try:
            docker = DockerOps(self.remote)
            home = docker.home_dir()
            resolved = resolve_deploy_dir(self.var_deploy_dir.get(), home)
            free_mb = docker.disk_free_mb(resolved)
            if free_mb < 0:
                self.post(self.var_dir_info.set, "将部署到: %s" % resolved)
            elif free_mb < 2048:
                self.post(self.var_dir_info.set,
                          "将部署到: %s (磁盘仅剩 %s, 建议更换部署目录!)"
                          % (resolved, format_free_mb(free_mb)))
            else:
                self.post(self.var_dir_info.set,
                          "将部署到: %s (磁盘剩余 %s)"
                          % (resolved, format_free_mb(free_mb)))
        except Exception as exc:
            self.post(self.var_dir_info.set, "部署目录解析失败: %s" % exc)

    # ------------------------------------------------------------ 部署目录浏览

    def _on_browse_dir(self):
        """打开远端目录浏览器选部署目录; 未连接时先用当前凭据自动连接."""
        if self.busy:
            return
        host = self.var_host.get().strip()
        user = self.var_user.get().strip()
        if not host or not user:
            messagebox.showerror("缺少信息", "请先填写执行机主机地址和用户名")
            return
        self.set_status("正在打开远端目录浏览...")
        threading.Thread(target=self._worker_browse_dir, daemon=True).start()

    def _worker_browse_dir(self):
        """后台确保 SSH 连接并解析 home/初始目录, 再回到主线程开对话框."""
        try:
            if not self._ensure_deps():
                self.set_status("依赖缺失")
                return
            self._ensure_connection()
            home = DockerOps(self.remote).home_dir()
            initial = resolve_deploy_dir(self.var_deploy_dir.get(), home)
            self.post(self._open_dir_browser, home, initial)
        except Exception as exc:
            self.log("无法打开目录浏览: %s" % exc, "error")
            self.set_status("目录浏览失败")
            self.notify("无法浏览目录",
                        "连接/浏览执行机目录失败:\n%s\n\n请核对主机地址、端口、"
                        "用户名与密码 (可先点 \"连接测试\")" % exc, "error")

    def _ensure_connection(self):
        """确保 SSH 已连接 (未连接时用当前凭据连接); 由后台线程调用, 失败抛异常."""
        if self.remote.is_connected():
            return True
        host = self.var_host.get().strip()
        port = int(self.var_port.get().strip() or "22")
        user = self.var_user.get().strip()
        password = self.var_password.get()
        self.log("正在连接 %s@%s:%s ..." % (user, host, port))
        self.remote.close()
        self.remote.connect(host, port, user, password)
        self.log("SSH 连接成功", "ok")
        self.post(self.var_conn_state.set, "已连接 %s@%s" % (user, host))
        return True

    def _open_dir_browser(self, home, initial):
        """主线程打开远端目录浏览器 (连接与 home 已就绪)."""
        if self.busy:
            return

        def _chosen(path):
            self.var_deploy_dir.set(path)
            self.log("部署目录已选择: %s" % path)
            self.set_status("部署目录: %s" % path)
            self._refresh_dir_info_async()

        RemoteDirBrowser(self, remote=self.remote, home=home, initial=initial,
                         on_choose=_chosen)

    # ------------------------------------------------------------ 镜像获取方式切换

    def _apply_image_mode(self):
        """按镜像获取方式 (联网/离线/执行机) 切换镜像输入区 (互斥, 端口常显)."""
        mode = self.var_image_mode.get()
        online = mode == "online"
        offline = mode == "offline"
        host = mode == "host"
        for frame in self.frm_img_online.values():
            frame.grid() if online else frame.grid_remove()
        for frame in self.frm_img_host.values():
            frame.grid() if host else frame.grid_remove()
        for frame in self.frm_img_offline.values():
            frame.grid() if offline else frame.grid_remove()
        if offline:
            self.tar_hint_frame.grid()
        else:
            self.tar_hint_frame.grid_remove()
        # 服务名标签常驻标签列, 文案随模式切换: 离线模式填的是 "镜像包" 路径,
        # 联网/执行机模式填的是 "镜像" 名 — 不切换输入框旁没有任何指代的问题
        for svc, label in self.lbl_img.items():
            name = "Prometheus" if svc == "prometheus" else "Grafana"
            label.configure(text="%s %s" % (name, "镜像包:" if offline else "镜像:"))

    # ------------------------------------------------------------ 离线镜像包

    def _tar_vars(self, svc):
        """svc 对应的 (路径输入变量, 摘要提示变量)."""
        if svc == "prometheus":
            return self.var_tar_prom, self.var_tar_hint_prom
        return self.var_tar_graf, self.var_tar_hint_graf

    def _tar_path(self, svc) -> str:
        """镜像包路径输入框的当前值 (已去空白)."""
        return self._tar_vars(svc)[0].get().strip()

    @property
    def offline_tars(self) -> dict:
        """已填写的镜像包路径 {svc: path} (空路径忽略; 文件是否存在另行校验)."""
        tars = {}
        for svc in ("prometheus", "grafana"):
            path = self._tar_path(svc)
            if path:
                tars[svc] = path
        return tars

    def _tar_summary(self, path, info=None) -> str:
        """镜像包摘要文本 (大小/包内镜像/架构), 供路径旁的灰字提示."""
        try:
            size_mb = os.path.getsize(path) / (1024.0 * 1024.0)
        except OSError:
            return ""
        if info is None:
            try:
                info = peek_tar(path)
            except DockerError as exc:
                return "(包信息不可读: %s)" % exc
        parts = ["%.1f MB" % size_mb]
        if info.repo_tag:
            parts.append("包内 %s" % info.repo_tag)
        if info.architecture:
            parts.append("%s 架构" % info.architecture)
        return "(%s)" % ", ".join(parts)

    def _set_tar_path(self, svc, path, info=None):
        """写入镜像包路径输入框并刷新摘要 (选包/手输/配置回填共用)."""
        _var, hint_var = self._tar_vars(svc)
        _var.set(path)
        hint_var.set(self._tar_summary(path, info=info))

    def _on_tar_entry_changed(self, svc):
        """镜像包路径输入框失焦: 手输/粘贴的路径同样预检并刷新摘要."""
        if self.busy:
            return
        var, hint_var = self._tar_vars(svc)
        path = var.get().strip()
        if not path:
            hint_var.set("")
            return
        path = os.path.normpath(path)
        var.set(path)
        if not os.path.isfile(path):
            hint_var.set("(文件不存在: %s)" % path)
            return
        try:
            info = peek_tar(path)
        except DockerError as exc:
            hint_var.set("(镜像包无效, 部署时将被拒绝: %s)" % exc)
            return
        hint_var.set(self._tar_summary(path, info=info))

    def _on_pick_tar(self, svc):
        if self.busy:
            return
        path = filedialog.askopenfilename(
            title="选择 %s 离线镜像包" % ("Prometheus" if svc == "prometheus" else "Grafana"),
            filetypes=_TARBALL_FILETYPES,
        )
        if not path:
            return
        path = os.path.normpath(path)
        if not os.path.isfile(path):
            messagebox.showerror("文件不存在", "所选镜像包不存在: %s" % path)
            return
        # 选包即预检: 无效的包当场拒绝, 损坏包不上传 (真实反馈: diffID 报错)
        try:
            info = peek_tar(path)
        except DockerError as exc:
            messagebox.showerror("镜像包无效", "%s\n\n文件: %s" % (exc, path))
            return
        # 真正保存路径 (输入框显示完整本地路径, 可继续手改), 部署时直接使用
        self._set_tar_path(svc, path, info=info)
        self.log("已选择 %s 离线镜像包: %s" % (svc, path))
        self.log("包内镜像: %s (架构: %s)"
                 % (info.repo_tag or "未知", info.architecture or "未知"))

    # ------------------------------------------------------------ 执行机镜像选择

    def _on_pick_host_image(self, svc):
        """打开执行机镜像选择器; 未连接时先用当前凭据自动连接."""
        if self.busy:
            return
        host = self.var_host.get().strip()
        user = self.var_user.get().strip()
        if not host or not user:
            messagebox.showerror("缺少信息", "请先填写执行机主机地址和用户名")
            return
        self.set_status("正在获取执行机镜像列表...")
        threading.Thread(target=self._worker_pick_host_image, args=(svc,),
                         daemon=True).start()

    def _worker_pick_host_image(self, svc):
        """后台确保 SSH 连接并列出执行机本地镜像, 回主线程开选择对话框."""
        try:
            if not self._ensure_deps():
                self.set_status("依赖缺失")
                return
            self._ensure_connection()
            images = detect_container_runtime(self.remote).list_images()
            if not images:
                self.log("执行机上没有本地镜像 (images 为空)", "warn")
                self.set_status("执行机无可用镜像")
                self.post(self.notify, "无可用镜像",
                          "执行机上没有任何本地镜像.\n"
                          "请先在执行机上拉取/导入镜像, 或改用联网/离线模式获取镜像",
                          "warn")
                return
            self.post(self._open_host_image_picker, svc, images)
        except Exception as exc:
            self.log("无法列出执行机镜像: %s" % exc, "error")
            self.set_status("获取镜像列表失败")
            self.post(self.notify, "无法选择执行机镜像",
                      "连接执行机或列出镜像失败:\n%s\n\n请核对主机地址、端口、"
                      "用户名与密码 (可先点 \"连接测试\")" % exc, "error")

    def _open_host_image_picker(self, svc, images):
        """主线程打开执行机镜像选择对话框 (连接与列表已就绪)."""
        if self.busy:
            return

        def _chosen(image, kind, arch):
            var = self.var_img_prom if svc == "prometheus" else self.var_img_graf
            var.set(image)
            kind_names = {"prometheus": "Prometheus", "grafana": "Grafana",
                          "unknown": "未识别", None: "未知"}
            self.log("已选择执行机镜像: %s (用途: %s, 架构: %s)"
                     % (image, kind_names.get(kind, kind), arch or "未知"))
            self.set_status("%s 镜像: %s"
                            % ("Prometheus" if svc == "prometheus" else "Grafana",
                               image))

        HostImagePicker(self, remote=self.remote, svc=svc, images=images,
                        on_choose=_chosen)

    # ------------------------------------------------------------ 自定义面板

    def _add_dashboard(self, path, quiet=False):
        path = os.path.normpath(path)
        for existing in self._custom_dashboard_paths():
            if os.path.normpath(existing) == path:
                return
        ok, title, error = validate_dashboard_file(path)
        if not ok:
            self.log("面板文件无效: %s (%s)" % (path, error), "warn")
            if not quiet:
                messagebox.showerror("无效的面板文件", "%s\n\n%s" % (path, error))
            return
        self.lst_dashboards.insert("end", "%s  ←  %s" % (title, path))
        self.log("已添加自定义面板: %s (%s)" % (title, os.path.basename(path)))

    def _on_add_dashboards(self):
        if self.busy:
            return
        paths = filedialog.askopenfilenames(
            title="选择 Grafana 面板 JSON 文件 (可多选)", filetypes=_DASHBOARD_FILETYPES)
        for path in paths:
            self._add_dashboard(path)

    def _on_remove_dashboard(self):
        if self.busy:
            return
        for index in sorted(self.lst_dashboards.curselection(), reverse=True):
            self.lst_dashboards.delete(index)

    # ------------------------------------------------------------ 部署

    def _collect_config(self):
        targets = []
        for index, value in enumerate(self._target_values(), start=1):
            cleaned = normalize_target(value)
            if cleaned is None:
                for record in self.target_rows:
                    if record["var"].get().strip() == value:
                        record["entry"].configure(bg="#ffdddd")
                raise ValueError(
                    "第 %d 个 vLLM 服务地址格式不正确: %s\n"
                    "推荐 ip:port (例 10.0.1.9:8000); 也兼容 http://ip:port 或 "
                    "http://ip:port/v1 (自动归一化)" % (index, value))
            targets.append(cleaned)
        return DeployConfig(
            host=self.var_host.get().strip(),
            port=int(self.var_port.get().strip() or "22"),
            username=self.var_user.get().strip(),
            password=self.var_password.get(),
            prometheus_image=self.var_img_prom.get().strip(),
            grafana_image=self.var_img_graf.get().strip(),
            prometheus_port=int(self.var_port_prom.get().strip()),
            grafana_port=int(self.var_port_graf.get().strip()),
            prometheus_container=self.var_container_prom.get().strip()
                                  or "prometheus_server",
            grafana_container=self.var_container_graf.get().strip()
                              or "grafana_server",
            vllm_targets=targets,
            deploy_dir=self.var_deploy_dir.get().strip() or "~/ucm-observability",
            custom_dashboards=list(self._custom_dashboard_paths()),
            image_mode=self.var_image_mode.get(),
            offline_tars=self._collect_offline_tars(),
        )

    def _collect_offline_tars(self):
        """离线模式下返回已填写的镜像包路径 (其他模式忽略镜像包).

        文件是否真的存在由 _on_deploy / 部署管线校验 (路径允许先填后补文件).
        """
        if self.var_image_mode.get() != "offline":
            return {}
        return dict(self.offline_tars)

    _IMAGE_MODE_LABELS = {
        "online": "联网自动拉取镜像",
        "offline": "离线导入本地镜像包",
        "host": "使用执行机已有镜像",
    }

    def _on_deploy(self):
        if self.busy:
            return
        try:
            config = self._collect_config()
        except ValueError as exc:
            messagebox.showerror("配置有误", str(exc))
            return
        if not config.host or not config.username:
            messagebox.showerror("缺少信息", "请填写执行机主机地址和用户名")
            return
        if not config.vllm_targets:
            messagebox.showerror("缺少 vLLM 地址", "请至少填写一个 vLLM 服务地址 (ip:port)")
            return
        if config.offline_mode:
            missing = [svc for svc in ("prometheus", "grafana")
                       if not config.offline_tars.get(svc)]
            if missing:
                messagebox.showerror(
                    "缺少离线镜像包",
                    "离线模式下需要先选择: %s 的本地镜像包\n"
                    "(镜像不在执行机上时无法部署, 可点击界面中的下载地址获取)"
                    % "、".join(missing))
                return
            bad = ["%s 镜像包文件不存在: %s"
                   % (svc, config.offline_tars[svc])
                   for svc in ("prometheus", "grafana")
                   if config.offline_tars.get(svc)
                   and not os.path.isfile(config.offline_tars[svc])]
            if bad:
                messagebox.showerror(
                    "镜像包不可用", "\n".join(bad) +
                    "\n\n请核对镜像包路径 (可在输入框中直接修改)")
                return
        else:
            empty = [name for name, value in
                     (("Prometheus", config.prometheus_image),
                      ("Grafana", config.grafana_image)) if not value]
            if empty:
                mode_name = "执行机镜像" if config.host_mode else "联网"
                messagebox.showerror(
                    "缺少镜像名",
                    "%s模式下需要填写/选择: %s 的镜像名" % (mode_name, "、".join(empty)))
                return
        self._save_config()
        self.cancel_event.clear()
        self._set_busy(True)
        self.step_panel.set_steps(DeployPipeline.STEPS)
        self.log("==== 开始部署 ====")
        self.log("镜像获取方式: %s"
                 % self._IMAGE_MODE_LABELS.get(config.image_mode,
                                               config.image_mode))
        self.log("执行机: %s@%s:%s  目标: %s"
                 % (config.username, config.host, config.port,
                    ", ".join(config.vllm_targets)))
        threading.Thread(target=self._worker_deploy, args=(config,), daemon=True).start()

    def _worker_deploy(self, config):
        try:
            if not self._ensure_deps():
                return
            events = UiEvents(self)
            interaction = UiInteraction(self)
            docker = detect_container_runtime(
                self.remote, log=events.on_log, cancelled=self.cancel_event.is_set)
            pipeline = DeployPipeline(
                self.remote, docker, config, interaction, events,
                cancel=self.cancel_event.is_set,
            )
            result = pipeline.run()
            if result.ok:
                self.post(setattr, self, "grafana_url", result.grafana_url)
                self.post(self.btn_open.config, {"state": "normal", "text": "打开 Grafana 面板"})
                self.log("Grafana 面板地址: %s (账号 admin / admin)" % result.grafana_url, "ok")
                self.set_status("部署成功")
                self.log("正在自动打开浏览器 ...")
                self.post(webbrowser.open, result.grafana_url)
                self.notify("部署成功",
                            "Grafana 面板: %s\n账号密码: admin / admin\n\n"
                            "也可点击 \"打开 Grafana 面板\" 按钮再次打开." % result.grafana_url)
            elif result.cancelled:
                self.set_status("已取消部署")
                self.notify("已取消", result.message, "warn")
            else:
                self.set_status("部署失败")
                self.notify("部署失败", result.message, "error")
        except Exception as exc:  # noqa: BLE001 - 兜底
            self.log("部署异常: %s" % exc, "error")
            self.log(traceback.format_exc(), "error")
            self.notify("部署异常", str(exc), "error")
        finally:
            self._set_busy(False)

    def _on_cancel(self):
        if not self.busy:
            return
        self.cancel_event.set()
        self.log("已请求取消, 将在当前操作完成后中止 ...", "warn")
        self.set_status("正在取消…")

    # ------------------------------------------------------------ 打开面板

    def _on_open_grafana(self):
        if not self.grafana_url:
            return
        self.log("打开浏览器: %s" % self.grafana_url)
        webbrowser.open(self.grafana_url)

    # ------------------------------------------------------------ 已部署服务探测

    def _on_view_deployments(self):
        """探测执行机上由本工具部署的监控栈 (容器标签 + 部署标记文件)."""
        if self.busy:
            return
        host = self.var_host.get().strip()
        user = self.var_user.get().strip()
        if not host or not user:
            messagebox.showerror("缺少信息", "请先填写执行机主机地址和用户名")
            return
        self.set_status("正在探测执行机上的已部署服务...")
        threading.Thread(target=self._worker_detect_deployments,
                         daemon=True).start()

    def _worker_detect_deployments(self):
        """后台确保 SSH 连接并探测已部署服务, 回主线程开查看对话框."""
        try:
            if not self._ensure_deps():
                self.set_status("依赖缺失")
                return
            self._ensure_connection()
            docker = detect_container_runtime(self.remote)
            self.set_status("正在读取部署信息...")
            items = docker.find_deployments(
                extra_dirs=[self._current_remote_dir()])
            self.post(self._open_deployments_dialog, items)
        except Exception as exc:  # noqa: BLE001
            self.log("无法探测已部署服务: %s" % exc, "error")
            self.set_status("探测已部署服务失败")
            self.post(self.notify, "无法探测已部署服务",
                      "连接执行机或读取部署信息失败:\n%s\n\n请核对主机地址、"
                      "端口、用户名与密码 (可先点 \"连接测试\")" % exc, "error")

    def _open_deployments_dialog(self, items):
        """主线程打开已部署服务对话框 (连接与探测结果已就绪)."""
        if self.busy:
            return
        if not items:
            self.set_status("未发现已部署服务")
            self.log("执行机上没有发现本工具部署的监控栈 "
                     "(容器 prometheus_server / grafana_server 与部署标记文件均未命中)")
            self.notify("未发现已部署服务",
                        "执行机上没有探测到本工具部署的监控栈。\n"
                        "如需重新部署, 直接填写配置后点 \"开始部署\" 即可。", "warn")
            return

        def _uninstall(remote_dir):
            if not self.remote.is_connected():
                messagebox.showerror("未连接", "请先连接到执行机 (连接测试)")
                return
            self._confirm_and_uninstall(remote_dir)

        def _use_dir(remote_dir):
            self.var_deploy_dir.set(remote_dir)
            self.set_status("部署目录: %s" % remote_dir)
            self.log("已载入部署目录: %s (可直接重新部署)" % remote_dir)
            self._refresh_dir_info_async()

        DeploymentsDialog(self, items=items, on_uninstall=_uninstall,
                          on_use_dir=_use_dir)

    # ------------------------------------------------------------ 卸载

    def _on_update(self):
        """在已有部署上增量更新: 追加 vLLM 目标 + 上传面板, 不动镜像与 Grafana."""
        if self.busy:
            return
        try:
            config = self._collect_config()
        except ValueError as exc:
            messagebox.showerror("配置有误", str(exc))
            return
        # 末行留空的输入框会产生 "" 目标 (normalize_target 空白容忍), 不算要追加的内容
        config.vllm_targets = [t for t in config.vllm_targets if t]
        if not config.host or not config.username:
            messagebox.showerror("缺少信息", "请填写执行机主机地址和用户名")
            return
        if not (config.deploy_dir or "").strip():
            messagebox.showerror(
                "缺少信息", "请填写要更新的部署目录\n(可用 \"查看已部署…\" 把已有部署的目录载入界面)")
            return
        if not config.vllm_targets and not config.custom_dashboards:
            messagebox.showerror(
                "没有可更新的内容",
                "请先在界面填写要追加的 vLLM 服务地址, 或添加自定义面板 JSON 文件")
            return
        parts = []
        if config.vllm_targets:
            parts.append("追加监控目标: %s" % ", ".join(config.vllm_targets))
        if config.custom_dashboards:
            parts.append("上传面板: %d 个" % len(config.custom_dashboards))
        if not messagebox.askyesno(
                "确认增量更新",
                "将在现有部署上增量更新 (不动镜像, 已有面板与历史数据保留):\n"
                "部署目录: %s\n%s\n提交了 vLLM 目标时会强制重建 Prometheus 容器"
                " (仅数秒中断, Grafana 不动) 以重新加载采集配置。\n\n是否继续?"
                % (config.deploy_dir, "\n".join(parts))):
            return
        self._save_config()
        self.cancel_event.clear()
        self._set_busy(True)
        self.step_panel.set_steps(UpdateFlow.STEPS)
        self.log("==== 增量更新 ====")
        self.log("更新部署目录: %s" % config.deploy_dir)
        threading.Thread(target=self._worker_update, args=(config,),
                         daemon=True).start()

    def _worker_update(self, config):
        try:
            if not self._ensure_deps():
                return
            events = UiEvents(self)
            docker = detect_container_runtime(
                self.remote, log=events.on_log, cancelled=self.cancel_event.is_set)
            flow = UpdateFlow(self.remote, docker, config, events,
                              cancel=self.cancel_event.is_set)
            result = flow.run()
            if result.ok:
                self.post(setattr, self, "grafana_url", result.grafana_url)
                self.post(self.btn_open.config, {"state": "normal"})
                self.log("Grafana 面板地址: %s (账号 admin / admin)" % result.grafana_url, "ok")
                self.set_status("增量更新完成")
                self.notify("增量更新完成",
                            "面板与采集目标已应用到现有部署:\n%s\n\n"
                            "如 Grafana 页面已打开，请刷新页面；在顶部将 job 选为 All，"
                            "并在 instance/model_name 中选择新增目标。"
                            % result.remote_dir)
                self.step_panel.set_steps(DeployPipeline.STEPS)
            else:
                self.set_status("增量更新失败")
                self.notify("增量更新失败", result.message, "error")
        except Exception as exc:  # noqa: BLE001
            self.log("增量更新异常: %s" % exc, "error")
            self.log(traceback.format_exc(), "error")
        finally:
            self._set_busy(False)

    def _on_uninstall(self):
        """卸载界面当前配置的部署目录 (传统入口)."""
        if self.busy:
            return
        if not self.remote.is_connected():
            messagebox.showerror("未连接", "请先连接到执行机 (连接测试)")
            return
        self._confirm_and_uninstall(self._current_remote_dir())

    def _confirm_and_uninstall(self, remote_dir):
        """确认后卸载指定目录的部署 (含目录未知拦截与数据去留询问)."""
        if self.busy:
            return
        if not remote_dir:
            messagebox.showerror("无法卸载",
                                 "未能确定该部署的目录 (容器缺少 compose 标签),\n"
                                 "请在执行机上手动清理容器")
            return
        if not messagebox.askyesno(
                "确认卸载",
                "将在执行机上停止并移除 %s 的监控栈容器 (自动探测 Docker Compose "
                "或 nerdctl compose).\n是否继续?" % remote_dir):
            return
        remove_data = messagebox.askyesno(
            "数据目录",
            "是否同时删除部署目录与历史数据 (%s, 含 Prometheus 指标与 Grafana 配置)?\n"
            "选择\"否\"将保留数据目录." % remote_dir)
        self._set_busy(True)
        self.step_panel.set_steps(UninstallFlow.STEPS)
        self.log("==== 开始卸载 ====")
        self.log("卸载目标目录: %s" % remote_dir)
        threading.Thread(target=self._worker_uninstall,
                         args=(remove_data, remote_dir), daemon=True).start()

    def _worker_uninstall(self, remove_data, remote_dir):
        try:
            events = UiEvents(self)
            docker = detect_container_runtime(
                self.remote, log=events.on_log, cancelled=self.cancel_event.is_set)
            flow = UninstallFlow(docker, remote_dir, events,
                                 remove_data=remove_data)
            ok = flow.run()
            if ok:
                self.set_status("卸载完成")
                self.notify("卸载完成", "监控栈容器已停止并移除" +
                            ("，数据目录已删除" if remove_data else "，数据目录已保留"))
                self.step_panel.set_steps(DeployPipeline.STEPS)
            else:
                self.set_status("卸载失败")
                self.notify("卸载失败", "详见日志", "error")
        except Exception as exc:  # noqa: BLE001
            self.log("卸载异常: %s" % exc, "error")
            self.log(traceback.format_exc(), "error")
        finally:
            self._set_busy(False)

    def _current_remote_dir(self):
        deploy_dir = self.var_deploy_dir.get().strip() or "~/ucm-observability"
        if deploy_dir.startswith("/"):
            return deploy_dir.rstrip("/") or "/"
        try:
            home = DockerOps(self.remote).home_dir()
        except Exception:
            return deploy_dir
        return resolve_deploy_dir(deploy_dir, home)

    # ------------------------------------------------------------ 日志

    def _on_clear_log(self):
        self.txt_log.config(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.config(state="disabled")

    def _on_export_log(self):
        path = filedialog.asksaveasfilename(
            title="导出日志", defaultextension=".log",
            initialfile="ucmobs-deploy-%s.log" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S"),
            filetypes=[("日志文件", "*.log"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self.txt_log.get("1.0", "end"))
            self.log("日志已导出: %s" % path, "ok")
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))

    # ------------------------------------------------------------ 退出

    def _on_close(self):
        try:
            self.remote.close()
        except Exception:
            pass
        self.destroy()


def main():
    app = DeployApp()
    app.mainloop()


if __name__ == "__main__":
    main()
