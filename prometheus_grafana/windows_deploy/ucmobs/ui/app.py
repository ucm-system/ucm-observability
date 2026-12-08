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
from ..core.deploy import (DeployConfig, DeployEvents, DeployPipeline,
                           Interaction, UninstallFlow, format_free_mb,
                           normalize_target, resolve_deploy_dir)
from ..core.docker import (DockerError, DockerOps, parse_sha256_text,
                           peek_tar, sha256_file)
from ..core.remote import RemoteHost
from ..resources import compose_defaults
from .browse import RemoteDirBrowser

try:
    import paramiko  # noqa: F401
except ImportError:
    paramiko = None

try:
    import yaml  # noqa: F401
except ImportError:
    yaml = None

CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".ucmobs_deploy.json")

IMAGE_DOWNLOAD_URLS = {
    "grafana": "https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Grafana",
    "prometheus": "https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Prometheus",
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
    """把流水线事件投递到 UI (线程安全: 全部经 after)."""

    def __init__(self, app: "DeployApp"):
        self.app = app

    def on_step_start(self, step):
        self.app.post(self.app.step_panel.set_step_status, step.key, "running")
        self.app.post(self.app.set_status,
                      "第 %d/%d 步: %s" % (step.index, step.total, step.title))

    def on_step_end(self, step, status, message):
        self.app.post(self.app.step_panel.set_step_status, step.key, status, message)
        if status == "ok":
            self.app.post(self.app.set_status,
                          "第 %d/%d 步完成: %s" % (step.index, step.total, step.title))
        elif status == "error":
            self.app.post(self.app.set_status, "步骤失败: %s" % step.title)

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
            ttk.Button(buttons, text="重试 docker pull",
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
        self.title("UCM Observability 部署工具 (Prometheus + Grafana)")
        self.geometry("980x800")
        self.minsize(900, 700)

        self.remote = RemoteHost()
        self.busy = False
        self.cancel_event = threading.Event()
        self.grafana_url = ""

        self._build_ui()
        self._load_defaults()
        self._load_saved_config()

        self.title("UCM Observability 一键部署")
        self.geometry("1080x680")
        self.minsize(900, 620)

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
        main.columnconfigure(0, weight=5, minsize=430)
        main.columnconfigure(1, weight=6, minsize=380)
        main.rowconfigure(0, weight=1)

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
        cfg = ttk.LabelFrame(inner, text="部署配置", padding=8)
        cfg.pack(fill="x", pady=(8, 0))
        cfg.columnconfigure(1, weight=1)
        cfg.columnconfigure(3, weight=1)

        self.var_img_prom = tk.StringVar()
        self.var_img_graf = tk.StringVar()
        self.var_port_prom = tk.StringVar()
        self.var_port_graf = tk.StringVar()
        self.var_deploy_dir = tk.StringVar(value="~/ucm-observability")
        self.var_offline = tk.BooleanVar(value=False)
        self.offline_tars = {}

        # 镜像获取方式: 联网 pull / 离线导入 (显式二选一, 避免混填镜像名与镜像包)
        mode_frame = ttk.Frame(cfg)
        mode_frame.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 2))
        ttk.Label(mode_frame, text="镜像获取方式:").pack(side="left")
        ttk.Radiobutton(mode_frame, text="联网: 自动 docker pull",
                        value=False, variable=self.var_offline,
                        command=self._apply_image_mode).pack(side="left", padx=(6, 0))
        ttk.Radiobutton(mode_frame, text="离线: 导入本地镜像包",
                        value=True, variable=self.var_offline,
                        command=self._apply_image_mode).pack(side="left", padx=(6, 0))

        # 镜像名 (联网) 与 离线包选择 (离线) 占同一网格位, 按模式互斥切换; 端口常显
        self.var_tar_prom = tk.StringVar(value="")
        self.var_tar_graf = tk.StringVar(value="")
        self.frm_img_online = {}
        self.frm_img_offline = {}
        image_rows = [
            (1, "prometheus", "Prometheus 镜像:", self.var_img_prom,
             self.var_tar_prom, self.var_port_prom),
            (2, "grafana", "Grafana 镜像:", self.var_img_graf,
             self.var_tar_graf, self.var_port_graf),
        ]
        for row, svc, label_text, img_var, tar_var, port_var in image_rows:
            online = ttk.Frame(cfg)
            online.grid(row=row, column=0, columnspan=2, sticky="ew")
            ttk.Label(online, text=label_text).pack(side="left")
            ttk.Entry(online, textvariable=img_var).pack(
                side="left", fill="x", expand=True, padx=(6, 0))
            self.frm_img_online[svc] = online

            offline = ttk.Frame(cfg)
            offline.grid(row=row, column=0, columnspan=2, sticky="ew")
            ttk.Button(offline, text="选择 %s 镜像包…" % svc.capitalize(),
                       command=lambda s=svc: self._on_pick_tar(s)).pack(side="left")
            ttk.Label(offline, textvariable=tar_var,
                      foreground="#666666").pack(side="left", padx=(4, 0))
            self.frm_img_offline[svc] = offline

            ttk.Label(cfg, text="端口:").grid(row=row, column=2, sticky="e")
            ttk.Entry(cfg, textvariable=port_var, width=7).grid(
                row=row, column=3, sticky="w", padx=6, pady=3)

        # 离线镜像包下载链接 (可直接点击打开; 仅离线模式显示)
        tar_hint = ttk.Frame(cfg)
        tar_hint.grid(row=3, column=0, columnspan=4, sticky="w", padx=6)
        ttk.Label(tar_hint, text="离线镜像包下载地址:", foreground="#666666").pack(
            side="left")
        self.tar_hint_links = []
        for name, url in (("Prometheus", IMAGE_DOWNLOAD_URLS["prometheus"]),
                          ("Grafana", IMAGE_DOWNLOAD_URLS["grafana"])):
            link = ttk.Label(tar_hint, text=url, foreground="#0a6cc9",
                             cursor="hand2")
            link.pack(side="left", padx=(8, 0))
            link.bind("<Button-1>",
                      lambda _e, u=url: webbrowser.open(u))
            self.tar_hint_links.append(link)
            ttk.Label(tar_hint, text="(%s)" % name, foreground="#666666").pack(
                side="left", padx=(2, 0))
        self.tar_hint_frame = tar_hint
        # 默认联网模式: 收起离线区
        self._apply_image_mode()

        # 部署目录 (可手输, 也可浏览远端目录选择)
        ttk.Label(cfg, text="部署目录:").grid(row=4, column=0, sticky="w")
        dir_row = ttk.Frame(cfg)
        dir_row.grid(row=4, column=1, sticky="ew", padx=6, pady=3)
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
            foreground="#666666", wraplength=680, justify="left")
        self.lbl_dir_hint.grid(row=5, column=0, columnspan=4, sticky="w", padx=6)
        self.var_dir_info = tk.StringVar(
            value="连接执行机后将显示实际部署路径与磁盘剩余空间")
        ttk.Label(cfg, textvariable=self.var_dir_info,
                  foreground="#0a6cc9").grid(
            row=6, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 2))

        # vLLM 目标 (一个服务一个输入框, 避免用户手动换行)
        ttk.Label(cfg, text="vLLM 服务地址 (一个服务一个输入框):").grid(
            row=7, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.frm_targets = ttk.Frame(cfg)
        self.frm_targets.grid(row=8, column=0, columnspan=4, sticky="ew", padx=6)
        self.target_rows = []
        self._add_target_row(self.DEFAULT_TARGET)

        target_tools = ttk.Frame(cfg)
        target_tools.grid(row=9, column=0, columnspan=4, sticky="w", padx=6, pady=(2, 0))
        ttk.Button(target_tools, text="+ 添加服务", width=10,
                   command=self._on_add_target).pack(side="left")
        self.lbl_target_hint = ttk.Label(
            target_tools,
            text="格式: 推荐 ip:port (例 10.0.1.9:8000); 兼容 http://ip:port 与 "
                 "http://ip:port/v1, 自动归一化",
            foreground="#666666")
        self.lbl_target_hint.pack(side="left", padx=(8, 0))
        ttk.Label(cfg, text="指标固定从服务 /metrics 采集 (/v1 是 OpenAI API 路径, 无需填写); "
                            "vLLM 与执行机同机时填 host.docker.internal:8000",
                  foreground="#666666").grid(
            row=10, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 2))

        # 自定义面板
        dash_frame = ttk.Frame(cfg)
        dash_frame.grid(row=11, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        ttk.Label(dash_frame, text="自定义面板 JSON (可选, 部署时一并导入):").pack(side="left")
        ttk.Button(dash_frame, text="添加文件…", command=self._on_add_dashboards).pack(
            side="left", padx=(8, 0))
        ttk.Button(dash_frame, text="移除选中", command=self._on_remove_dashboard).pack(
            side="left", padx=(4, 0))
        self.lst_dashboards = tk.Listbox(cfg, height=3, selectmode=tk.EXTENDED,
                                         exportselection=False, font=("Consolas", 9))
        self.lst_dashboards.grid(row=12, column=0, columnspan=4, sticky="ew", padx=6, pady=3)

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
        self.btn_uninstall = ttk.Button(actions, text="卸载…", command=self._on_uninstall)
        self.btn_uninstall.pack(side="left", padx=(8, 0))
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
            self.btn_uninstall.config(state=state)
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
        if "offline_mode" in data:
            self.var_offline.set(bool(data["offline_mode"]))
        for svc, path in (data.get("offline_tars") or {}).items():
            if svc not in ("prometheus", "grafana"):
                continue
            if path and os.path.isfile(path):
                self._set_tar_path(svc, path)
        for name, var in (("prometheus_image", self.var_img_prom),
                          ("grafana_image", self.var_img_graf),
                          ("prometheus_port", self.var_port_prom),
                          ("grafana_port", self.var_port_graf)):
            if data.get(name):
                var.set(str(data[name]))
        for path in data.get("custom_dashboards") or []:
            self._add_dashboard(path, quiet=True)
        self._apply_image_mode()

    def _set_tar_path(self, svc, path, architecture=None):
        """记录镜像包路径并更新展示文本 (选包与配置回填共用)."""
        size_mb = os.path.getsize(path) / (1024.0 * 1024.0)
        var = self.var_tar_prom if svc == "prometheus" else self.var_tar_graf
        text = "%s (%.1f MB" % (os.path.basename(path), size_mb)
        if architecture:
            text += ", %s 架构" % architecture
        var.set(text + ")")
        self.offline_tars[svc] = path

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
            "offline_mode": self.var_offline.get(),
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
            docker = DockerOps(self.remote, log=self.log)
            version = docker.check_docker()
            self.post(self.set_status, "已连接 %s@%s (%s)" % (user, host, version))
            self._refresh_dir_info()
        except Exception as exc:
            self.log("连接失败: %s" % exc, "error")
            self.post(self.var_conn_state.set, "连接失败")
            self.post(self.set_status, "连接失败")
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
                self.post(self.set_status, "依赖缺失")
                return
            if not self.remote.is_connected():
                host = self.var_host.get().strip()
                port = int(self.var_port.get().strip() or "22")
                user = self.var_user.get().strip()
                password = self.var_password.get()
                self.log("正在连接 %s@%s:%s ..." % (user, host, port))
                self.remote.close()
                self.remote.connect(host, port, user, password)
                self.log("SSH 连接成功", "ok")
                self.post(self.var_conn_state.set, "已连接 %s@%s" % (user, host))
            home = DockerOps(self.remote).home_dir()
            initial = resolve_deploy_dir(self.var_deploy_dir.get(), home)
            self.post(self._open_dir_browser, home, initial)
        except Exception as exc:
            self.log("无法打开目录浏览: %s" % exc, "error")
            self.post(self.set_status, "目录浏览失败")
            self.notify("无法浏览目录",
                        "连接/浏览执行机目录失败:\n%s\n\n请核对主机地址、端口、"
                        "用户名与密码 (可先点 \"连接测试\")" % exc, "error")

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

    # ------------------------------------------------------------ 离线镜像包

    def _apply_image_mode(self):
        """按联网/离线模式切换镜像名输入与镜像包选择区 (互斥, 端口常显)."""
        offline = self.var_offline.get()
        for frame in self.frm_img_online.values():
            frame.grid_remove() if offline else frame.grid()
        for frame in self.frm_img_offline.values():
            frame.grid() if offline else frame.grid_remove()
        if offline:
            self.tar_hint_frame.grid()
        else:
            self.tar_hint_frame.grid_remove()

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
        # 旁挂 .sha256 文件 (下载站常见) 存在时本地校验
        sidecar_error = self._check_tar_sidecar_sha256(path)
        if sidecar_error:
            messagebox.showerror(
                "镜像包校验失败",
                "镜像包 sha256 校验未通过: %s\n\n请重新下载镜像包后再选择."
                % sidecar_error)
            return
        # 真正保存路径, 部署时直接使用 (不再仅作展示)
        self._set_tar_path(svc, path, architecture=info.architecture)
        self.log("已选择 %s 离线镜像包: %s" % (svc, path))
        self.log("包内镜像: %s (架构: %s); 部署上传后将再次做远端 sha256 校验"
                 % (info.repo_tag or "未知", info.architecture or "未知"))

    def _check_tar_sidecar_sha256(self, path: str):
        """检查镜像包旁挂的 .sha256 校验文件 (modelscope 下载站提供).

        返回 None 表示通过 (或无校验文件); 否则返回错误描述.
        """
        candidates = [path + ".sha256"]
        root, ext = os.path.splitext(path)
        if ext:
            candidates.append(root + ".sha256")
        sidecar = next((c for c in candidates if os.path.isfile(c)), None)
        if not sidecar:
            return None
        try:
            with open(sidecar, "r", encoding="utf-8", errors="replace") as fh:
                expected = parse_sha256_text(fh.read())
            if not expected:
                self.log("旁挂 .sha256 文件内容无法解析, 跳过本地校验: %s" % sidecar,
                         "warn")
                return None
            actual = sha256_file(path)
            if actual != expected:
                return ("校验文件 %s 中记录的哈希与文件实际内容不一致\n"
                        "  期望: %s\n  实际: %s" % (sidecar, expected, actual))
            self.log("镜像包 sha256 校验通过 (%s)" % sidecar, "ok")
            return None
        except OSError as exc:
            self.log("读取 .sha256 校验文件失败, 跳过本地校验: %s" % exc, "warn")
            return None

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
            vllm_targets=targets,
            deploy_dir=self.var_deploy_dir.get().strip() or "~/ucm-observability",
            custom_dashboards=list(self._custom_dashboard_paths()),
            offline_mode=self.var_offline.get(),
            offline_tars=self._collect_offline_tars(),
        )

    def _collect_offline_tars(self):
        """离线模式下返回已选且存在的镜像包路径 (联网模式忽略镜像包)."""
        if not self.var_offline.get():
            return {}
        tars = {}
        for svc, path in self.offline_tars.items():
            if path and os.path.isfile(path):
                tars[svc] = path
        return tars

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
        else:
            empty = [name for name, value in
                     (("Prometheus", config.prometheus_image),
                      ("Grafana", config.grafana_image)) if not value]
            if empty:
                messagebox.showerror(
                    "缺少镜像名", "联网模式下需要填写: %s 的镜像名" % "、".join(empty))
                return
        self._save_config()
        self.cancel_event.clear()
        self._set_busy(True)
        self.step_panel.set_steps(DeployPipeline.STEPS)
        self.log("==== 开始部署 ====")
        self.log("镜像获取方式: %s" % ("离线导入本地镜像包" if config.offline_mode
                                      else "联网自动 docker pull"))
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
            docker = DockerOps(self.remote, log=events.on_log,
                               cancelled=self.cancel_event.is_set)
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

    # ------------------------------------------------------------ 卸载

    def _on_uninstall(self):
        if self.busy:
            return
        if not self.remote.is_connected():
            messagebox.showerror("未连接", "请先连接到执行机 (连接测试)")
            return
        if not messagebox.askyesno(
                "确认卸载",
                "将在执行机上执行 docker compose down 停止并移除容器.\n是否继续?"):
            return
        remove_data = messagebox.askyesno(
            "数据目录",
            "是否同时删除部署目录与历史数据 (~/ucm-observability, 含 Prometheus 指标与 Grafana 配置)?\n"
            "选择\"否\"将保留数据目录.")
        self._set_busy(True)
        self.step_panel.set_steps(UninstallFlow.STEPS)
        self.log("==== 开始卸载 ====")
        threading.Thread(target=self._worker_uninstall, args=(remove_data,),
                         daemon=True).start()

    def _worker_uninstall(self, remove_data):
        try:
            events = UiEvents(self)
            docker = DockerOps(self.remote, log=events.on_log,
                               cancelled=self.cancel_event.is_set)
            flow = UninstallFlow(docker, self._current_remote_dir(), events,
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
