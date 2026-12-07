#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
UCM Observability 部署工具 (Windows 客户端)

通过 SSH 将 Prometheus + Grafana 部署到远程服务器。
双击运行 (pyw 无控制台窗口), 若关联了 Python 可直接双击。
"""

import os
import re
import sys
import shlex
import shutil
import threading
import subprocess
import tempfile
import traceback
import webbrowser
import json
import time
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog

try:
    import yaml
except ImportError:
    yaml = None

try:
    import paramiko
except ImportError:
    paramiko = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# 内置依赖清单, 在脚本模式下用于自动安装
REQUIREMENTS_FILE = os.path.join(SCRIPT_DIR, "requirements.txt")
REQUIREMENTS_TEXT = (
    "paramiko>=3.0.0\n"
    "PyYAML>=6.0\n"
)

# 运行 pip 时禁止弹出输入 / 降低版本检查噪音
PIP_BASE = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]

if getattr(sys, 'frozen', False):
    RESOURCE_DIR = sys._MEIPASS
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = os.path.normpath(os.path.join(_BASE_DIR, os.pardir))

PROMETHEUS_YML = os.path.join(RESOURCE_DIR, "prometheus.yml")
COMPOSE_YML = os.path.join(RESOURCE_DIR, "docker-compose.yaml")
DATASOURCE_YML = os.path.join(RESOURCE_DIR, "grafana-datasource.yml")
PROVIDER_YML = os.path.join(RESOURCE_DIR, "grafana-dashboard-provider.yml")
DASHBOARDS_DIR = os.path.join(RESOURCE_DIR, "dashboards")

GRAFANA_PORT = 3000
PROMETHEUS_PORT = 9090

# 本地配置持久化 (密码永不保存)
CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "ucm-observability")
CONFIG_FILE = os.path.join(CONFIG_DIR, "deploy_config.json")

# 镜像包下载地址 (离线环境可先下载镜像包, 再通过本工具上传导入)
IMAGE_DOWNLOAD_URLS = {
    "prometheus": "https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Prometheus",
    "grafana": "https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Grafana",
}


# ---------------------------------------------------------------------------
# Remote host helpers (paramiko)
# ---------------------------------------------------------------------------

def merge_output(out, err):
    """将 stdout 与 stderr 合并为用于展示的文本 (不用于逻辑判断)。"""
    out = (out or "").strip()
    err = (err or "").strip()
    if out and err:
        return out + "\n" + err
    return out or err


def error_excerpt(out, err, limit=500):
    """从命令输出中提取最能说明失败原因的片段。

    用于异常消息 (而不是只提示"详见日志"): 优先取包含错误关键词的行,
    没有则退回最后几行; 输出为空返回空串。
    """
    lines = [l.strip() for l in merge_output(out, err).splitlines() if l.strip()]
    if not lines:
        return ""
    keywords = ("error", "failed", "failure", "timeout", "timed out", "denied",
                "not found", "no such", "cannot", "unauthorized", "refused",
                "unreachable", "invalid", "conflict")
    picked = [l for l in lines if any(k in l.lower() for k in keywords)]
    if not picked:
        picked = lines
    text = " | ".join(picked[-4:])
    if len(text) > limit:
        text = "..." + text[-limit:]
    return text


class RemoteHost:
    def __init__(self):
        self.client = None
        self.compose_cmd = "docker compose"

    def is_connected(self):
        if self.client is None:
            return False
        t = self.client.get_transport()
        return t is not None and t.is_active()

    def connect(self, host, port, user, password):
        # 先关闭已有连接, 避免反复"连接测试"时旧连接泄漏、
        # 触发服务器 sshd MaxStartups 限制
        self.close()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=host, port=port, username=user, password=password,
            timeout=15, banner_timeout=15, auth_timeout=15,
            look_for_keys=False, allow_agent=False,
        )
        self.client = client

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None

    def run(self, command, timeout=180):
        if self.client is None:
            raise RuntimeError("SSH 连接未建立或已断开")
        stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
        code = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        # 注意: 不要把 stderr 拼进 out。调用方基于 stdout 判断命令输出
        # (如镜像存在性检测), stderr 的警告噪音会造成误判。
        return code, out, err

    def upload_dir(self, local_dir, remote_dir, log=None):
        sftp = self.client.open_sftp()
        try:
            self._sftp_mkdir_p(sftp, remote_dir)
            for name in sorted(os.listdir(local_dir)):
                lp = os.path.join(local_dir, name)
                rp = remote_dir.rstrip("/") + "/" + name
                if os.path.isdir(lp):
                    self._sftp_mkdir_p(sftp, rp)
                    for fn in sorted(os.listdir(lp)):
                        local_file = os.path.join(lp, fn)
                        remote_file = rp.rstrip("/") + "/" + fn
                        sftp.put(local_file, remote_file)
                        if log:
                            log(f"上传 {name}/{fn}")
                else:
                    sftp.put(lp, rp)
                    if log:
                        log(f"上传 {name}")
        finally:
            sftp.close()

    def upload_file(self, local_path, remote_path, log=None):
        sftp = self.client.open_sftp()
        try:
            rdir = remote_path.rsplit("/", 1)[0]
            if rdir:
                self._sftp_mkdir_p(sftp, rdir)
            sftp.put(local_path, remote_path)
            if log:
                log(f"上传 {os.path.basename(local_path)} -> {remote_path}")
        finally:
            sftp.close()

    @staticmethod
    def _sftp_mkdir_p(sftp, path):
        parts = path.strip("/").split("/")
        cur = "/" if path.startswith("/") else ""
        for part in parts:
            cur = cur.rstrip("/") + "/" + part
            try:
                sftp.stat(cur)
            except FileNotFoundError:
                sftp.mkdir(cur)


# ---------------------------------------------------------------------------
# GUI Application
# ---------------------------------------------------------------------------

class DeployApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("UCM Observability 部署工具  (Prometheus + Grafana)")
        self.geometry("940x820")
        self.minsize(860, 660)

        self.remote = RemoteHost()
        self.deploying = False
        self._connecting = False
        self._deps_ready = False
        self.deployments = {}
        # 预选的离线镜像包 {服务: 本地文件路径}, 部署时自动上传导入
        self._offline_tar = {"prometheus": None, "grafana": None}

        self._build_ui()
        self._load_images_from_compose()
        self._load_saved_config()
        # 依赖自动安装放到后台线程执行, 避免阻塞 Tk 主循环导致窗口"未响应"
        self.after(500, self._start_dependency_check)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _set_busy(self, busy):
        """部署/卸载进行期间统一禁用所有会干扰后台线程的按钮。"""
        state = "disabled" if busy else "normal"
        self.btn_deploy.config(state=state)
        self.btn_uninstall.config(state=state)
        self.btn_disconnect.config(state=state)
        if not busy and not self._connecting:
            self.btn_connect.config(state=state, text="连接测试")

    # ---- UI building ------------------------------------------------------

    def _build_ui(self):
        pad = {"padx": 8, "pady": 4}

        main = ttk.Frame(self, padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)

        # SSH connection
        frm = ttk.LabelFrame(main, text="SSH \u8fde\u63a5", padding=8)
        frm.grid(row=0, column=0, sticky="ew")
        frm.columnconfigure(1, weight=1)

        self.var_host = tk.StringVar()
        self.var_port = tk.StringVar(value="22")
        self.var_user = tk.StringVar(value="root")
        self.var_password = tk.StringVar()
        self.var_show_pwd = tk.BooleanVar(value=False)

        ttk.Label(frm, text="主机:").grid(row=0, column=0, sticky="w")
        self.ent_host = ttk.Entry(frm, textvariable=self.var_host, width=30)
        self.ent_host.grid(row=0, column=1, sticky="ew", **pad)
        ttk.Label(frm, text="端口:").grid(row=0, column=2, sticky="w")
        self.ent_port = ttk.Entry(frm, textvariable=self.var_port, width=6)
        self.ent_port.grid(row=0, column=3, sticky="w", **pad)

        ttk.Label(frm, text="用户名:").grid(row=1, column=0, sticky="w")
        self.ent_user = ttk.Entry(frm, textvariable=self.var_user, width=30)
        self.ent_user.grid(row=1, column=1, sticky="ew", **pad)
        ttk.Label(frm, text="密码:").grid(row=1, column=2, sticky="w")
        self.ent_password = ttk.Entry(frm, textvariable=self.var_password, width=20, show="*")
        self.ent_password.grid(row=1, column=3, sticky="w", **pad)
        ttk.Checkbutton(frm, text="显示密码", variable=self.var_show_pwd,
                        command=self._toggle_password).grid(row=1, column=4, sticky="w", padx=(4, 0))

        # 在任意 SSH 输入框按回车即触发“连接测试” (登录表单的常见习惯)
        for _ent in (self.ent_host, self.ent_port, self.ent_user, self.ent_password):
            _ent.bind("<Return>", lambda _e: self.on_test_connect())

        btn_frm = ttk.Frame(frm)
        btn_frm.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.btn_connect = ttk.Button(btn_frm, text="\u8fde\u63a5\u6d4b\u8bd5", command=self.on_test_connect)
        self.btn_connect.pack(side="left")
        self.btn_disconnect = ttk.Button(btn_frm, text="\u65ad\u5f00", command=self.on_disconnect)
        self.btn_disconnect.pack(side="left", padx=(6, 0))

        # Container images & ports
        frm2 = ttk.LabelFrame(main, text="容器镜像与端口", padding=8)
        frm2.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        frm2.columnconfigure(1, weight=1)

        self.var_img_prom = tk.StringVar()
        self.var_img_graf = tk.StringVar()
        self.var_port_prom = tk.StringVar(value=str(PROMETHEUS_PORT))
        self.var_port_graf = tk.StringVar(value=str(GRAFANA_PORT))
        # 远端部署目录 (支持 ~ 前缀), 默认 ~/ucm-observability
        self.var_remote_dir = tk.StringVar(value="~/ucm-observability")
        ttk.Label(frm2, text="Prometheus 镜像:").grid(row=0, column=0, sticky="w")
        ttk.Entry(frm2, textvariable=self.var_img_prom).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Label(frm2, text="端口:").grid(row=0, column=2, sticky="e")
        ttk.Entry(frm2, textvariable=self.var_port_prom, width=7).grid(row=0, column=3, sticky="w", **pad)
        ttk.Button(frm2, text="下载地址",
                   command=lambda: self._open_url(IMAGE_DOWNLOAD_URLS["prometheus"])
                   ).grid(row=0, column=4, sticky="w")
        ttk.Label(frm2, text="Grafana 镜像:").grid(row=1, column=0, sticky="w")
        ttk.Entry(frm2, textvariable=self.var_img_graf).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Label(frm2, text="端口:").grid(row=1, column=2, sticky="e")
        ttk.Entry(frm2, textvariable=self.var_port_graf, width=7).grid(row=1, column=3, sticky="w", **pad)
        ttk.Button(frm2, text="下载地址",
                   command=lambda: self._open_url(IMAGE_DOWNLOAD_URLS["grafana"])
                   ).grid(row=1, column=4, sticky="w")
        ttk.Label(frm2, text="部署目录:").grid(row=2, column=0, sticky="w")
        ttk.Entry(frm2, textvariable=self.var_remote_dir).grid(row=2, column=1, sticky="ew", **pad)
        ttk.Label(
            frm2,
            text="远端服务器上的部署目录（支持 ~ 前缀），配置文件与数据目录都在其下。",
            foreground="#777",
        ).grid(row=2, column=2, columnspan=3, sticky="w", padx=8)
        ttk.Label(
            frm2,
            text="镜像名称自动读取自 docker-compose.yaml，一般无需修改；仅当服务器上镜像名称不同或需指定版本时才修改。",
            foreground="#777",
        ).grid(row=3, column=0, columnspan=5, sticky="w", pady=(4, 0))

        # 离线镜像包预选: 服务器无法连外网 (docker pull 会失败) 时,
        # 部署前主动提供本地镜像包, 部署时自动上传导入, 无需中途弹窗选择
        ttk.Label(frm2, text="离线镜像包:").grid(row=4, column=0, sticky="w")
        tar_frm = ttk.Frame(frm2)
        tar_frm.grid(row=4, column=1, columnspan=4, sticky="ew")
        self.var_tar_prom = tk.StringVar(value="未选择")
        self.var_tar_graf = tk.StringVar(value="未选择")
        self.lbl_tar_prom = ttk.Label(tar_frm, textvariable=self.var_tar_prom, foreground="#777")
        self.lbl_tar_graf = ttk.Label(tar_frm, textvariable=self.var_tar_graf, foreground="#777")
        ttk.Button(tar_frm, text="Prometheus 包...",
                   command=lambda: self.on_pick_offline_tar("prometheus")).pack(side="left")
        self.lbl_tar_prom.pack(side="left", padx=(4, 12))
        ttk.Button(tar_frm, text="Grafana 包...",
                   command=lambda: self.on_pick_offline_tar("grafana")).pack(side="left")
        self.lbl_tar_graf.pack(side="left", padx=(4, 12))
        ttk.Button(tar_frm, text="清除", command=self.on_clear_offline_tars).pack(side="left")

        # vLLM targets
        frm3 = ttk.LabelFrame(main, text="vLLM \u670d\u52a1\u5730\u5740 (\u6bcf\u884c\u4e00\u4e2a, \u683c\u5f0f host:port)", padding=8)
        frm3.grid(row=2, column=0, sticky="nsew", pady=(8, 0))
        frm3.columnconfigure(0, weight=1)
        frm3.rowconfigure(0, weight=1)

        self.txt_targets = tk.Text(frm3, height=4, font=("Consolas", 10))
        self.txt_targets.insert("1.0", "host.docker.internal:8000")
        sb = ttk.Scrollbar(frm3, command=self.txt_targets.yview)
        self.txt_targets.config(yscrollcommand=sb.set)
        self.txt_targets.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

        # 输入时逐行校验地址格式, 即时反馈 (不再等到点“开始部署”才报错)
        self.var_targets_hint = tk.StringVar(value="")
        self.lbl_targets_hint = ttk.Label(frm3, textvariable=self.var_targets_hint, foreground="#777")
        self.lbl_targets_hint.grid(row=1, column=0, columnspan=2, sticky="w")
        self.txt_targets.bind("<KeyRelease>", lambda _e: self._update_targets_hint())
        self.txt_targets.bind("<FocusOut>", lambda _e: self._update_targets_hint())
        self._update_targets_hint()

        # Existing deployments on the server
        frm_dep = ttk.LabelFrame(main, text="服务器上已部署的面板服务 (连接后自动探测)", padding=8)
        frm_dep.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        frm_dep.columnconfigure(0, weight=1)

        cols = ("container", "status", "port", "url")
        self.tree_dep = ttk.Treeview(frm_dep, columns=cols, show="headings", height=3, selectmode="browse")
        self.tree_dep.heading("container", text="容器")
        self.tree_dep.heading("status", text="状态")
        self.tree_dep.heading("port", text="端口")
        self.tree_dep.heading("url", text="访问地址")
        self.tree_dep.column("container", width=150, anchor="w")
        self.tree_dep.column("status", width=120, anchor="w")
        self.tree_dep.column("port", width=60, anchor="center")
        self.tree_dep.column("url", width=230, anchor="w")
        self.tree_dep.grid(row=0, column=0, sticky="ew")

        dep_btn = ttk.Frame(frm_dep)
        dep_btn.grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Button(dep_btn, text="重新探测", command=self.on_detect_deployments).pack(side="left")
        ttk.Button(dep_btn, text="打开页面", command=self.on_open_selected_deployment).pack(side="left", padx=(6, 0))
        ttk.Button(dep_btn, text="卸载选中", command=self.on_uninstall_selected_deployment).pack(side="left", padx=(6, 0))

        # Action buttons
        frm4 = ttk.Frame(main)
        frm4.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        self.btn_deploy = ttk.Button(frm4, text="\u5f00\u59cb\u90e8\u7f72", command=self.on_deploy)
        self.btn_deploy.pack(side="left")
        self.btn_uninstall = ttk.Button(frm4, text="\u5378\u8f7d", command=self.on_uninstall)
        self.btn_uninstall.pack(side="left", padx=(6, 0))
        ttk.Button(frm4, text="\u6e05\u7a7a\u65e5\u5fd7", command=self.on_clear_log).pack(side="left", padx=(6, 0))
        ttk.Button(frm4, text="导出日志", command=self.on_export_log).pack(side="left", padx=(6, 0))

        # Log area
        frm5 = ttk.LabelFrame(main, text="日志", padding=4)
        frm5.grid(row=5, column=0, sticky="nsew", pady=(8, 0))
        frm5.columnconfigure(0, weight=1)
        frm5.rowconfigure(0, weight=1)

        self.txt_log = scrolledtext.ScrolledText(
            frm5, state="disabled", height=18, font=("Consolas", 9), wrap="word"
        )
        self.txt_log.grid(row=0, column=0, sticky="nsew")

        # Status bar
        self.var_status = tk.StringVar(value="\u672a\u8fde\u63a5")
        st = ttk.Label(self, textvariable=self.var_status, relief="sunken", anchor="w")
        st.pack(fill="x", side="bottom")

        main.rowconfigure(5, weight=1)

    def _load_images_from_compose(self):
        try:
            with open(COMPOSE_YML, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            svcs = data.get("services") or {}
            if "prometheus" in svcs:
                self.var_img_prom.set(svcs["prometheus"].get("image", ""))
                hp = self._extract_host_port(svcs["prometheus"].get("ports", []))
                if hp:
                    self.var_port_prom.set(str(hp))
            if "grafana" in svcs:
                self.var_img_graf.set(svcs["grafana"].get("image", ""))
                hp = self._extract_host_port(svcs["grafana"].get("ports", []))
                if hp:
                    self.var_port_graf.set(str(hp))
        except Exception:
            pass

    @staticmethod
    def _extract_host_port(ports):
        for p in ports or []:
            if isinstance(p, dict):
                pub = p.get("published")
                if pub:
                    return int(pub)
            else:
                parts = str(p).split(":")
                if len(parts) == 2:
                    host = parts[0]
                elif len(parts) >= 3:
                    host = parts[1]
                else:
                    host = None
                if host:
                    try:
                        return int(host)
                    except ValueError:
                        pass
        return None

    def _open_url(self, url):
        try:
            webbrowser.open(url)
            self.log(f"已打开: {url}", "info")
        except Exception as e:
            self.log(f"无法打开浏览器: {e}", "error")

    @staticmethod
    def _normalize_image(image):
        image = (image or "").strip()
        if not image:
            return image
        tail = image.rsplit("/", 1)[-1]
        if ":" not in tail:
            image += ":latest"
        return image

    # ---- Log / status helpers (thread-safe) -------------------------------

    def log(self, msg, level="info"):
        prefix = {"info": "[信息]", "ok": "[成功]", "error": "[错误]", "warn": "[警告]"}
        ts = time.strftime("%H:%M:%S")
        text = f"[{ts}] {prefix.get(level, '[?]')} {msg}"
        self.after(0, self._append_log, text)

    def _append_log(self, text):
        self.txt_log.config(state="normal")
        self.txt_log.insert("end", text + "\n")
        self.txt_log.see("end")
        self.txt_log.config(state="disabled")

    def set_status(self, text):
        self.after(0, lambda: self.var_status.set(text))

    def notify(self, title, message):
        self.after(0, lambda: messagebox.showinfo(title, message))

    # ---- Dependency auto-install ------------------------------------------

    def _detect_missing_deps(self):
        missing = []
        if yaml is None:
            missing.append("PyYAML")
        if paramiko is None:
            missing.append("paramiko")
        return missing

    def _reload_missing(self):
        global yaml, paramiko
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError:
            yaml = None
        try:
            import paramiko
        except ImportError:
            paramiko = None

    def _pip_install(self, missing):
        cmd = list(PIP_BASE)
        if os.path.isfile(REQUIREMENTS_FILE):
            cmd += ["-r", REQUIREMENTS_FILE]
            self.log(f"\u6267\u884c: pip install -r {REQUIREMENTS_FILE}", "info")
        else:
            pkgs = missing or ["paramiko>=3.0.0", "PyYAML>=6.0"]
            cmd += pkgs
            self.log(f"\u6267\u884c: pip install {' '.join(pkgs)}", "info")
        try:
            # 显式指定 UTF-8 解码: text=True 在中文 Windows 上默认用 GBK,
            # 解码 pip 的 UTF-8 输出会乱码甚至抛 UnicodeDecodeError
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=300,
            )
            out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip()
            for text in [out, err]:
                for line in text.splitlines():
                    line = line.strip()
                    if line and "[notice]" not in line.lower():
                        self.log(line, "info")
            if proc.returncode != 0:
                self.log(f"pip install \u8fd4\u56de\u7801 {proc.returncode}", "error")
                return False
            self.log("pip install \u5b8c\u6210", "ok")
            return True
        except subprocess.TimeoutExpired:
            self.log("pip install \u8d85\u65f6 (300s)", "error")
        except Exception as e:
            self.log(f"pip install \u5f02\u5e38: {e}", "error")
        return False

    def _start_dependency_check(self):
        """在后台线程执行依赖检查/安装, 避免 pip 阻塞 Tk 主循环。"""
        threading.Thread(target=self._ensure_dependencies, daemon=True).start()

    def _ensure_dependencies(self):
        try:
            if getattr(sys, "frozen", False):
                self.log("\u4f9d\u8d56\u68c0\u67e5: Python \u8fd0\u884c\u65f6\u5df2\u5185\u7f6e\u5728 exe \u4e2d", "ok")
                self._deps_ready = True
                return
            missing = self._detect_missing_deps()
            if not missing:
                self.log("\u4f9d\u8d56\u68c0\u67e5\u901a\u8fc7: paramiko, PyYAML", "ok")
                self._deps_ready = True
                return
            self.log(f"\u68c0\u6d4b\u5230\u7f3a\u5c11\u4f9d\u8d56: {', '.join(missing)}, \u5f00\u59cb\u81ea\u52a8\u5b89\u88c5...", "warn")
            if self._pip_install(missing):
                self._reload_missing()
                still = self._detect_missing_deps()
                if still:
                    self.log(f"\u5b89\u88c5\u5b8c\u6210\u4f46\u4ecd\u6709\u4f9d\u8d56\u7f3a\u5931: {', '.join(still)}", "error")
                else:
                    self.log("\u4f9d\u8d56\u5b89\u88c5\u6210\u529f", "ok")
                    self._deps_ready = True
                    # 启动时 yaml 缺失会导致 _load_images_from_compose 静默失败,
                    # 依赖就绪后重新回填镜像名称与端口
                    if not self.var_img_prom.get() and not self.var_img_graf.get():
                        self.after(0, self._load_images_from_compose)
                        self.log("已重新读取 docker-compose.yaml 回填镜像信息", "info")
            else:
                self.log("\u4f9d\u8d56\u5b89\u88c5\u5931\u8d25, \u8bf7\u624b\u52a8\u6267\u884c: pip install -r requirements.txt", "error")
        finally:
            if not self._deps_ready:
                self._deps_ready = True  # 安装已结束(无论成败), 允许 on_deploy 给出明确提示
                self.after(0, lambda: self.btn_deploy.config(state="normal"))

    # ---- Modal dialogs from worker thread ---------------------------------

    def ask_text(self, title, prompt, initial=""):
        evt = threading.Event()
        result = {"value": None}

        def _show():
            dlg = tk.Toplevel(self)
            dlg.title(title)
            dlg.transient(self)
            dlg.grab_set()
            frm = ttk.Frame(dlg, padding=16)
            frm.pack(fill="both", expand=True)
            ttk.Label(frm, text=prompt, wraplength=420).pack(anchor="w")
            var = tk.StringVar(value=initial)
            ent = ttk.Entry(frm, textvariable=var, width=50)
            ent.pack(fill="x", pady=8)

            def on_ok():
                result["value"] = var.get()
                evt.set()
                dlg.destroy()

            def on_cancel():
                result["value"] = None
                evt.set()
                dlg.destroy()

            bf = ttk.Frame(frm)
            bf.pack(fill="x", pady=(4, 0))
            ttk.Button(bf, text="\u786e\u5b9a", command=on_ok).pack(side="left")
            ttk.Button(bf, text="\u53d6\u6d88", command=on_cancel).pack(side="right")
            ent.focus_set()
            dlg.protocol("WM_DELETE_WINDOW", on_cancel)
            dlg.geometry(f"+{self.winfo_rootx() + 120}+{self.winfo_rooty() + 160}")

        self.after(0, _show)
        evt.wait()
        return result["value"]

    def ask_yesno(self, title, message):
        evt = threading.Event()
        result = {"ok": False}

        def _show():
            result["ok"] = messagebox.askyesno(title, message)
            evt.set()

        self.after(0, _show)
        evt.wait()
        return result["ok"]

    def ask_choice(self, title, prompt, options):
        evt = threading.Event()
        result = {"value": None}

        def _show():
            dlg = tk.Toplevel(self)
            dlg.title(title)
            dlg.transient(self)
            dlg.grab_set()
            frm = ttk.Frame(dlg, padding=16)
            frm.pack(fill="both", expand=True)
            ttk.Label(frm, text=prompt, wraplength=460).pack(anchor="w")
            lb = tk.Listbox(frm, height=min(len(options), 10), width=60, exportselection=False)
            for opt in options:
                lb.insert("end", opt)
            if options:
                lb.selection_set(0)
            sb = ttk.Scrollbar(frm, command=lb.yview)
            lb.config(yscrollcommand=sb.set)
            row = ttk.Frame(frm)
            row.pack(fill="both", expand=True, pady=8)
            lb.pack(side="left", fill="both", expand=True)
            sb.pack(side="left", fill="y")

            def on_ok():
                sel = lb.curselection()
                result["value"] = options[sel[0]] if sel else None
                evt.set()
                dlg.destroy()

            def on_cancel():
                result["value"] = None
                evt.set()
                dlg.destroy()

            bf = ttk.Frame(frm)
            bf.pack(fill="x", pady=(4, 0))
            ttk.Button(bf, text="\u9009\u62e9", command=on_ok).pack(side="left")
            ttk.Button(bf, text="\u53d6\u6d88", command=on_cancel).pack(side="right")
            lb.focus_set()
            dlg.protocol("WM_DELETE_WINDOW", on_cancel)
            dlg.geometry(f"+{self.winfo_rootx() + 120}+{self.winfo_rooty() + 160}")

        self.after(0, _show)
        evt.wait()
        return result["value"]

    def ask_openfile(self, title, prompt, filetypes):
        evt = threading.Event()
        result = {"value": None}

        def _show():
            dlg = tk.Toplevel(self)
            dlg.title(title)
            dlg.transient(self)
            dlg.grab_set()
            frm = ttk.Frame(dlg, padding=16)
            frm.pack(fill="both", expand=True)
            ttk.Label(frm, text=prompt, wraplength=460, justify="left").pack(anchor="w")
            var = tk.StringVar()

            def on_pick():
                path = filedialog.askopenfilename(title=title, parent=dlg, filetypes=filetypes)
                if path:
                    var.set(path)

            row = ttk.Frame(frm)
            row.pack(fill="x", pady=8)
            ent = ttk.Entry(row, textvariable=var, width=52)
            ent.pack(side="left", fill="x", expand=True)
            ttk.Button(row, text="浏览...", command=on_pick).pack(side="left", padx=(6, 0))

            def on_ok():
                result["value"] = var.get().strip() or None
                evt.set()
                dlg.destroy()

            def on_cancel():
                result["value"] = None
                evt.set()
                dlg.destroy()

            bf = ttk.Frame(frm)
            bf.pack(fill="x", pady=(4, 0))
            ttk.Button(bf, text="确定", command=on_ok).pack(side="left")
            ttk.Button(bf, text="取消", command=on_cancel).pack(side="right")
            dlg.protocol("WM_DELETE_WINDOW", on_cancel)
            dlg.geometry(f"+{self.winfo_rootx() + 120}+{self.winfo_rooty() + 160}")

        self.after(0, _show)
        evt.wait()
        return result["value"]

    # ---- UI action handlers -----------------------------------------------

    def on_test_connect(self):
        if self.deploying or self._connecting:
            return
        self._connecting = True
        # 测试期间禁用按钮并给出按钮级反馈, 防止连点造成并发连接/状态竞争
        self.btn_connect.config(state="disabled", text="测试中...")
        self.set_status("\u6b63\u5728\u6d4b\u8bd5\u8fde\u63a5...")
        t = threading.Thread(target=self._test_worker, daemon=True)
        t.start()

    def _test_worker(self):
        try:
            self._connect_from_ui()
            self.log("SSH 连接成功", "ok")
            code, out, err = self.remote.run("docker --version")
            if code == 0 and out.strip():
                ver = out.strip().splitlines()[0]
                self.log(f"远程 docker: {ver}")
                if self._ensure_compose_cmd():
                    self.log(f"compose 命令: {self.remote.compose_cmd}")
                else:
                    self.log("未检测到 docker compose，部署/卸载功能不可用", "warn")
                self._detect_and_refresh()
            else:
                self.log("远程未检测到 docker", "warn")
            self._save_config()
            self.set_status(f"已连接 {self.var_user.get()}@{self.var_host.get()}")
        except Exception as e:
            self.log(f"连接失败: {e}", "error")
            self.set_status("连接失败")
        finally:
            self._connecting = False
            if not self.deploying:
                self.after(0, lambda: self.btn_connect.config(state="normal", text="连接测试"))

    def on_disconnect(self):
        # 部署/卸载进行中断开连接会导致部署线程中途失败、
        # 远程残留半部署状态, 因此忙时禁止断开 (按钮同时被 _set_busy 禁用)
        if self.deploying:
            messagebox.showwarning(
                "操作无效",
                "部署/卸载正在进行中，请等待完成后再断开连接。",
            )
            return
        self.remote.close()
        self.var_status.set("已断开")
        self.log("已断开连接", "info")
        self._refresh_dep_tree([])

    def _toggle_password(self):
        self.ent_password.config(show="" if self.var_show_pwd.get() else "*")

    def on_export_log(self):
        """将日志区全部内容另存为文件, 便于排障与归档。"""
        default_name = "ucm_obs_" + time.strftime("%Y%m%d_%H%M%S") + ".log"
        path = filedialog.asksaveasfilename(
            title="导出日志", initialfile=default_name,
            defaultextension=".log",
            filetypes=[("日志文件", "*.log"), ("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            content = self.txt_log.get("1.0", "end")
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            self.log(f"日志已导出: {path}", "ok")
        except Exception as e:
            self.log(f"导出日志失败: {e}", "error")

    def on_clear_log(self):
        self.txt_log.config(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.config(state="disabled")

    # ---- 预选离线镜像包 ------------------------------------------------------

    def on_pick_offline_tar(self, svc):
        """预选服务 [svc] 的本地镜像包: 选择时立即校验包内容并详细报错。"""
        path = filedialog.askopenfilename(
            title=f"选择 {svc} 镜像包",
            filetypes=[("镜像包 (*.tar *.tar.gz *.tgz)", "*.tar *.tar.gz *.tgz"),
                       ("所有文件 (*.*)", "*.*")],
        )
        if not path:
            return
        ok, detail, tags, _image_id = self._inspect_image_tar(path)
        if not ok:
            self._offline_tar[svc] = None
            self._set_offline_tar_label(svc, "无效镜像包 (原因见日志)", bad=True)
            self.log(f"镜像包无效 [{svc}]: {path}", "error")
            self.log(f"  原因: {detail}", "error")
            messagebox.showerror(f"镜像包无效 ({svc})", detail)
            return
        self._offline_tar[svc] = path
        expected = self._normalize_image(
            self.var_img_prom.get() if svc == "prometheus" else self.var_img_graf.get()
        )
        shown = os.path.basename(path)
        if expected in tags:
            self._set_offline_tar_label(svc, f"{shown} (含 {expected} ✓)")
        else:
            self._set_offline_tar_label(
                svc, f"{shown} (含 {', '.join(tags[:3])}, 部署时自动 tag 为 {expected})")
        self.log(f"已预选 {svc} 镜像包: {path} (包含镜像: {', '.join(tags)})", "ok")

    def on_clear_offline_tars(self):
        self._offline_tar = {"prometheus": None, "grafana": None}
        self._set_offline_tar_label("prometheus", "未选择")
        self._set_offline_tar_label("grafana", "未选择")
        self.log("已清除预选的离线镜像包", "info")

    def _set_offline_tar_label(self, svc, text, bad=False):
        lbl = self.lbl_tar_prom if svc == "prometheus" else self.lbl_tar_graf
        var = self.var_tar_prom if svc == "prometheus" else self.var_tar_graf
        var.set(text)
        lbl.config(foreground="#c62828" if bad else "#777")

    # ---- Existing deployments detection / management ----------------------

    def on_detect_deployments(self):
        if self.deploying:
            return
        if not self.remote.is_connected():
            self.log("未连接服务器，无法探测已部署服务", "warn")
            return
        threading.Thread(target=self._detect_and_refresh, daemon=True).start()

    def _detect_and_refresh(self):
        try:
            deps = self._detect_existing_deployments()
            self.after(0, self._refresh_dep_tree, deps)
            if deps:
                self.log(f"探测到 {len(deps)} 个已部署的面板服务，可在列表中选择打开或卸载", "ok")
            else:
                self.log("未探测到已部署的面板服务", "info")
        except Exception as e:
            self.log(f"探测已部署服务失败: {e}", "warn")

    def _detect_existing_deployments(self):
        fmt = '{{.Names}}|{{.Status}}|{{.Ports}}|{{.Label "com.docker.compose.project.working_dir"}}'
        cmd = "docker ps -a --format " + shlex.quote(fmt)
        code, out, _err = self.remote.run(cmd, timeout=60)
        if code != 0:
            self.log("docker ps 执行失败，无法探测已部署服务", "warn")
            return []
        host = self.var_host.get().strip()
        deps = []
        for line in out.splitlines():
            parts = line.split("|")
            if len(parts) < 4:
                continue
            name, status, ports, workdir = (p.strip() for p in parts[:4])
            if "grafana" not in name.lower():
                continue
            if workdir in ("<no value>", "<nil>"):
                workdir = ""
            port = None
            m = re.search(r":(\d+)->", ports)
            if m:
                port = m.group(1)
            deps.append({
                "name": name,
                "status": status,
                "port": port or "-",
                "url": f"http://{host}:{port}" if port else "",
                "workdir": workdir,
            })
        return deps

    def _refresh_dep_tree(self, deployments):
        self.deployments = {}
        self.tree_dep.delete(*self.tree_dep.get_children())
        for d in deployments:
            iid = self.tree_dep.insert("", "end", values=(d["name"], d["status"], d["port"], d["url"] or "-"))
            self.deployments[iid] = d

    def on_open_selected_deployment(self):
        sel = self.tree_dep.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择一个服务")
            return
        d = self.deployments.get(sel[0])
        if not d:
            return
        if not d["url"]:
            messagebox.showwarning("无法打开", "该容器未发布端口或已停止，无法生成访问地址")
            return
        self._open_url(d["url"])

    def on_uninstall_selected_deployment(self):
        if self.deploying:
            return
        if not self.remote.is_connected():
            # 断开/掉线后列表可能仍有残留条目, 此时执行会抛出
            # NoneType 内部异常, 提前给出友好提示
            messagebox.showwarning(
                "未连接",
                "SSH 连接已断开，请先重新连接服务器，再执行卸载。",
            )
            return
        sel = self.tree_dep.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择一个服务")
            return
        d = self.deployments.get(sel[0])
        if not d:
            return
        target = d["workdir"] or d["name"]
        if not messagebox.askyesno(
            "确认卸载",
            f"将停止并移除: {target}\n(compose 部署会移除整个项目，含关联的 Prometheus 容器)\n\n是否继续？",
        ):
            return
        self.deploying = True
        self._set_busy(True)
        threading.Thread(target=self._uninstall_selected_worker, args=(d,), daemon=True).start()

    def _uninstall_selected_worker(self, d):
        try:
            if d.get("workdir"):
                qdir = shlex.quote(d["workdir"])
                code, out, err = self.remote.run(f"cd {qdir} && {self.remote.compose_cmd} down", timeout=300)
                merged = merge_output(out, err)
                if merged:
                    self.log(merged)
                if code == 0:
                    self.log(f"已卸载 compose 项目: {d['workdir']}", "ok")
                else:
                    self.log("docker compose down 失败，改为直接移除容器 ...", "warn")
                    code, out, err = self.remote.run(f"docker rm -f {shlex.quote(d['name'])}", timeout=120)
                    merged = merge_output(out, err)
                    if merged:
                        self.log(merged)
                    if code != 0:
                        raise RuntimeError(
                            f"移除容器 {d['name']} 失败: {error_excerpt(out, err) or '详见日志'}")
                    self.log(f"已移除容器 {d['name']}", "ok")
            else:
                code, out, err = self.remote.run(f"docker rm -f {shlex.quote(d['name'])}", timeout=120)
                merged = merge_output(out, err)
                if merged:
                    self.log(merged)
                if code != 0:
                    raise RuntimeError(
                        f"移除容器 {d['name']} 失败: {error_excerpt(out, err) or '详见日志'}")
                self.log(f"已移除容器 {d['name']}", "ok")
            self.notify("卸载完成", f"{d['name']} 已停止并移除")
        except Exception as e:
            self.log(f"卸载失败: {e}", "error")
            self.notify("卸载失败", str(e))
        finally:
            self.deploying = False
            self.after(0, self._set_busy, False)
            if self.remote.is_connected():
                self._detect_and_refresh()

    def on_deploy(self):
        if self.deploying:
            return
        if paramiko is None or yaml is None:
            # 依赖已在启动时于后台线程自动安装; 此处不再同步执行 pip,
            # 避免阻塞 GUI 主线程 (窗口未响应)。
            if not self._deps_ready:
                messagebox.showinfo(
                    "依赖安装中",
                    "依赖正在后台自动安装，请稍候片刻后再点击“开始部署”。\n"
                    "若长时间无进展或安装失败，请手动执行:\n"
                    "pip install -r requirements.txt",
                )
            else:
                messagebox.showerror(
                    "缺少依赖",
                    "自动安装失败，请手动执行:\npip install -r requirements.txt",
                )
            return
        self.deploying = True
        self._set_busy(True)
        t = threading.Thread(target=self._deploy_worker, daemon=True)
        t.start()

    def on_uninstall(self):
        if self.deploying:
            return
        if paramiko is None or yaml is None:
            messagebox.showerror("\u7f3a\u5c11\u4f9d\u8d56", "\u8bf7\u5148\u5b89\u88c5\u5fc5\u8981\u4f9d\u8d56")
            return
        if not self.remote.is_connected():
            messagebox.showerror("\u672a\u8fde\u63a5", "\u8bf7\u5148\u8fde\u63a5\u5230\u670d\u52a1\u5668")
            return
        if not messagebox.askyesno("\u786e\u8ba4\u5378\u8f7d", "\u5c06\u6267\u884c docker compose down \u505c\u6b62\u5e76\u79fb\u9664\u5bb9\u5668\uff0c\u662f\u5426\u7ee7\u7eed\uff1f"):
            return
        self.deploying = True
        self._set_busy(True)
        t = threading.Thread(target=self._uninstall_worker, daemon=True)
        t.start()

    def _uninstall_worker(self):
        try:
            self._run_uninstall()
        except Exception as e:
            self.log(f"[\u9519\u8bef] {e}", "error")
            self.log(traceback.format_exc(), "error")
            self.notify("\u5378\u8f7d\u5931\u8d25", str(e))
        finally:
            self.deploying = False
            self.after(0, self._set_busy, False)
            if self.remote.is_connected():
                self._detect_and_refresh()

    def _run_uninstall(self):
        self.log("==== \u5f00\u59cb\u5378\u8f7d ====")
        code, out, _err = self.remote.run("echo $HOME")
        home_dir = out.strip()
        remote_dir = self._resolve_remote_dir(home_dir)
        self.log(f"\u5378\u8f7d\u76ee\u5f55: {remote_dir}")
        qdir = shlex.quote(remote_dir)
        code, out, err = self.remote.run(f"cd {qdir} && {self.remote.compose_cmd} down", timeout=180)
        merged = merge_output(out, err)
        if merged:
            self.log(merged)
        if code == 0:
            self.log("\u5378\u8f7d\u5b8c\u6210: \u5bb9\u5668\u5df2\u505c\u6b62\u5e76\u79fb\u9664", "ok")
            self._ask_remove_data_dir(remote_dir)
            self.notify("\u5378\u8f7d\u5b8c\u6210", "docker compose down \u6267\u884c\u6210\u529f\uff0c\u5bb9\u5668\u5df2\u79f3\u9664")
            return
        # 配置目录下没有部署 (目录不存在/曾部署在其他位置):
        # 回退为探测服务器上已有的面板服务并统一卸载, 与"卸载选中"入口行为一致
        self.log("默认目录下未找到部署，探测服务器上已有的面板服务 ...", "warn")
        deps = self._detect_existing_deployments()
        if not deps:
            self.log("未发现可卸载的面板服务", "warn")
            self.notify("\u5378\u8f7d\u63d0\u793a", "未发现可卸载的面板服务")
            return
        removed = 0
        for d in deps:
            if d.get("workdir"):
                wq = shlex.quote(d["workdir"])
                c2, o2, e2 = self.remote.run(
                    f"cd {wq} && {self.remote.compose_cmd} down", timeout=300)
                m2 = merge_output(o2, e2)
                if m2:
                    self.log(m2)
                if c2 == 0:
                    self.log(f"已卸载 compose 项目: {d['workdir']}", "ok")
                    removed += 1
                    continue
                self.log(f"compose down 失败, 改为直接移除容器 {d['name']} ...", "warn")
            c3, o3, e3 = self.remote.run(
                f"docker rm -f {shlex.quote(d['name'])}", timeout=120)
            m3 = merge_output(o3, e3)
            if m3:
                self.log(m3)
            if c3 == 0:
                self.log(f"已移除容器 {d['name']}", "ok")
                removed += 1
            else:
                self.log(f"移除容器 {d['name']} 失败", "error")
        if removed:
            self.log(f"共卸载 {removed} 个面板服务", "ok")
            self.notify("\u5378\u8f7d\u5b8c\u6210", f"共停止并移除 {removed} 个面板服务")
        else:
            raise RuntimeError("未能卸载任何面板服务")

    def _ask_remove_data_dir(self, remote_dir):
        """卸载后询问是否同时删除数据目录 (历史指标 / Grafana 配置), 默认保留。"""
        ok = self.ask_yesno(
            "\u5220\u9664\u6570\u636e\u76ee\u5f55",
            f"\u662f\u5426\u540c\u65f6\u5220\u9664\u90e8\u7f72\u76ee\u5f55\u4e0b\u7684\u6570\u636e\u76ee\u5f55\n"
            f"(Prometheus \u5386\u53f2\u6307\u6807\u3001Grafana \u7528\u6237\u4e0e\u770b\u677f\u4fee\u6539)?\n\n"
            f"\u76ee\u5f55: {remote_dir}\n"
            f"\u9009\u62e9\"\u5426\"\u4fdd\u7559\u6570\u636e, \u4e0b\u6b21\u90e8\u7f72\u65f6\u5386\u53f2\u6570\u636e\u4ecd\u53ef\u7ee7\u7eed\u4f7f\u7528\u3002",
        )
        if not ok:
            self.log("已保留数据目录 (prom-data / grafana-data)", "info")
            return
        qdir = shlex.quote(remote_dir)
        code, out, err = self.remote.run(f"rm -rf {qdir}/prom-data {qdir}/grafana-data", timeout=120)
        if code == 0:
            self.log("已删除数据目录 (prom-data / grafana-data)", "ok")
        else:
            self.log(f"删除数据目录失败: {merge_output(out, err)}", "warn")

    def _deploy_worker(self):
        try:
            self._run_deploy()
        except Exception as e:
            self.log(f"[\u9519\u8bef] {e}", "error")
            self.log(traceback.format_exc(), "error")
            self.notify("\u90e8\u7f72\u5931\u8d25", str(e))
        finally:
            self.deploying = False
            self.after(0, self._set_busy, False)

    def _connect_from_ui(self):
        host = self.var_host.get().strip()
        port = int(self.var_port.get().strip() or "22")
        user = self.var_user.get().strip()
        password = self.var_password.get()
        if not host or not user:
            raise RuntimeError("\u8bf7\u586b\u5199\u4e3b\u673a\u5730\u5740\u548c\u7528\u6237\u540d")
        self.remote.connect(host, port, user, password)

    # ---- Core deploy flow -------------------------------------------------

    def _run_deploy(self):
        host = self.var_host.get().strip()
        port = int(self.var_port.get().strip() or "22")
        user = self.var_user.get().strip()
        password = self.var_password.get()
        if not host or not user:
            raise RuntimeError("\u8bf7\u586b\u5199\u4e3b\u673a\u5730\u5740\u548c\u7528\u6237\u540d")

        prometheus_port = self._require_port(self.var_port_prom, "Prometheus \u7aef\u53e3")
        grafana_port = self._require_port(self.var_port_graf, "Grafana \u7aef\u53e3")
        self.log(f"\u914d\u7f6e\u7aef\u53e3: Prometheus={prometheus_port}, Grafana={grafana_port}", "info")

        self.log("==== \u5f00\u59cb\u90e8\u7f72 ====")

        # 1. SSH connect
        if not self.remote.is_connected():
            self.log(f"\u6b63\u5728\u8fde\u63a5 {user}@{host}:{port} ...")
            self.remote.connect(host, port, user, password)
            self.log("SSH \u8fde\u63a5\u6210\u529f", "ok")
            self.set_status(f"\u5df2\u8fde\u63a5 {user}@{host}")

        # 2. Check docker
        code, out, _err = self.remote.run("docker --version")
        if code != 0 or not out.strip():
            raise RuntimeError("\u8fdc\u7a0b\u670d\u52a1\u5668\u672a\u5b89\u88c5 docker \u6216\u65e0\u6cd5\u6267\u884c docker \u547d\u4ee4")
        self.log(f"docker: {out.strip().splitlines()[-1]}")

        # 3. Check compose
        if not self._ensure_compose_cmd():
            raise RuntimeError("远程服务器未安装 docker compose")
        self.log(f"{self.remote.compose_cmd} 已安装")

        # 4. Check images
        image_map = self._collect_images()
        missing = []
        for svc, image in image_map.items():
            if not image:
                continue
            q = shlex.quote(self._normalize_image(image))
            cmd = f"docker images --filter reference={q} --format '{{{{.Repository}}}}:{{{{.Tag}}}}'"
            # 镜像存在性只依据 stdout 判断, stderr 的 daemon 警告不参与判断
            code, out, err = self.remote.run(cmd)
            if code == 0 and out.strip():
                self.log(f"镜像存在: {image}  (服务: {svc})", "ok")
                # 用户在服务器已有镜像时仍预选了包: 比较镜像内容 (image ID),
                # 一致 -> 不传包, 直接使用服务器上的镜像; 不一致 -> 导入预选包
                pkg = self._offline_tar.get(svc)
                if pkg and not os.path.isfile(pkg):
                    self.log(f"预选镜像包已不存在, 忽略: {pkg}", "warn")
                    pkg = None
                if pkg:
                    ok, detail = self._sync_preselected_package(svc, self._normalize_image(image), pkg)
                    if not ok:
                        raise RuntimeError(f"服务 [{svc}] 预选镜像包导入失败: {detail}")
            else:
                self.log(f"镜像不存在: {image}  (服务: {svc})", "warn")
                if code != 0 and err.strip():
                    self.log(f"docker images 命令告警: {err.strip()[:300]}", "warn")
                missing.append((svc, image))
        if missing:
            need_search = [
                s for s, _i in missing
                if not (self._offline_tar.get(s) and os.path.isfile(self._offline_tar[s]))
            ]
            if need_search:
                self.log("部分镜像不存在，尝试在服务器上搜索相近镜像 ...", "info")
            else:
                self.log("部分镜像不存在, 将使用预选的本地镜像包自动导入 ...", "info")
        for svc, image in missing:
            # 优先使用界面预选的本地镜像包 (服务器无法连外网时的主路径):
            # 自动上传 + docker load 导入, 全程无弹窗打断
            pre_tar = self._offline_tar.get(svc)
            if pre_tar and not os.path.isfile(pre_tar):
                self.log(f"预选镜像包已不存在, 忽略: {pre_tar}", "warn")
                pre_tar = None
            if pre_tar:
                self.log(
                    f"服务 [{svc}] 镜像不存在, 使用预选本地镜像包导入: {os.path.basename(pre_tar)}",
                    "info",
                )
                ok, detail = self._load_image_from_tar(svc, self._normalize_image(image), tar_path=pre_tar)
                if not ok:
                    raise RuntimeError(f"服务 [{svc}] 镜像导入失败: {detail}")
                continue
            keyword = "prometheus" if "prom" in svc.lower() else svc.lower()
            cmd2 = f"docker images --format '{{{{.Repository}}}}:{{{{.Tag}}}}' | grep -i {shlex.quote(keyword)}"
            code2, out2, _err2 = self.remote.run(cmd2)
            candidates = [l.strip() for l in out2.splitlines() if l.strip()]
            if candidates:
                self.log(f"搜索到相近镜像: {', '.join(candidates)}", "info")
                choice = self.ask_choice(
                    "选择镜像",
                    f"服务 [{svc}] 的镜像 '{image}' 不存在，但服务器上找到以下相近镜像：\n\n请选择要使用的镜像：",
                    candidates,
                )
                if choice:
                    image_map[svc] = choice
                    if "prom" in svc.lower():
                        self.var_img_prom.set(choice)
                    else:
                        self.var_img_graf.set(choice)
                    self.log(f"服务 [{svc}] 使用镜像: {choice}", "ok")
                    continue
            opt_pull = "尝试 docker pull (服务器需可连外网)"
            opt_tar = "上传本地镜像包 (.tar) 并导入"
            opt_cancel = "取消部署"
            action = self.ask_choice(
                "镜像不存在",
                f"服务 [{svc}] 需要的镜像 '{image}' 在服务器上不存在。\n\n"
                f"镜像包下载地址:\n"
                f"  - Grafana: {IMAGE_DOWNLOAD_URLS['grafana']}\n"
                f"  - Prometheus: {IMAGE_DOWNLOAD_URLS['prometheus']}\n\n"
                f"若服务器无法连外网 (docker pull 会失败)，请选择 '{opt_tar}'，\n"
                f"程序将通过 SFTP 上传镜像包并执行 docker load 导入。",
                [opt_pull, opt_tar, opt_cancel],
            )
            if action == opt_pull:
                new = self.ask_text(
                    "镜像名称",
                    f"要拉取的镜像名称 (留空使用 {image}):",
                    initial=image,
                )
                if new and new.strip():
                    image_map[svc] = new.strip()
                    if "prom" in svc.lower():
                        self.var_img_prom.set(new.strip())
                    else:
                        self.var_img_graf.set(new.strip())
            elif action == opt_tar:
                ok, detail = self._load_image_from_tar(svc, self._normalize_image(image))
                if not ok:
                    raise RuntimeError(f"服务 [{svc}] 镜像导入失败: {detail}")
            else:
                raise RuntimeError("用户取消部署")

        # 5. Parse vLLM targets
        targets = self._parse_targets()
        if not targets:
            raise RuntimeError("\u8bf7\u81f3\u5c11\u586b\u5199\u4e00\u4e2a vLLM \u670d\u52a1\u5730\u5740")
        self.log(f"vLLM \u91c7\u96c6\u76ee\u6807: {', '.join(targets)}", "ok")

        # 5.5 从服务器侧探测 vLLM target 可达性, 尽早暴露地址错误/vLLM 未启动等问题
        unreachable = self._check_targets_reachable(targets)
        if unreachable:
            ok = self.ask_yesno(
                "vLLM \u76ee\u6807\u4e0d\u53ef\u8fbe",
                f"\u4ee5\u4e0b vLLM \u5730\u5740\u4ece\u670d\u52a1\u5668\u4e0a\u65e0\u6cd5\u8bbf\u95ee:\n"
                f"  {', '.join(unreachable)}\n\n"
                f"\u5e38\u89c1\u539f\u56e0: vLLM \u672a\u542f\u52a8 / \u5730\u5740\u6216\u7aef\u53e3\u586b\u5199\u9519\u8bef / \u9632\u706b\u5899\u62e6\u622a\u3002\n"
                f"\u82e5 vLLM \u7a0d\u540e\u624d\u542f\u52a8, \u53ef\u9009\u62e9\u7ee7\u7eed\u90e8\u7f72\u3002\n\n"
                f"\u662f\u5426\u4ecd\u7136\u7ee7\u7eed\u90e8\u7f72?",
            )
            if not ok:
                raise RuntimeError("\u7528\u6237\u53d6\u6d88\u90e8\u7f72: vLLM \u76ee\u6807\u4e0d\u53ef\u8fbe")

        # 6. Check port availability
        self._check_ports()

        # 7. Stage files
        staging = tempfile.mkdtemp(prefix="ucm_obs_")
        try:
            self._stage_files(staging, image_map, targets)
            self.log("\u6587\u4ef6\u7f16\u6392\u5b8c\u6210", "ok")

            # 8. Upload
            code, out, _err = self.remote.run("echo $HOME")
            home_dir = out.strip()
            remote_dir = self._resolve_remote_dir(home_dir)
            self.log(f"\u4e0a\u4f20\u6587\u4ef6\u5230 {remote_dir} ...")
            self.remote.upload_dir(staging, remote_dir, log=self.log)
            self.log("\u6587\u4ef6\u4e0a\u4f20\u5b8c\u6210", "ok")

            # 9. docker compose up
            qdir = shlex.quote(remote_dir)
            code, out, err = self.remote.run(f"cd {qdir} && {self.remote.compose_cmd} up -d", timeout=600)
            merged = merge_output(out, err)
            if merged:
                self.log(merged)
            if code != 0:
                _, lout, lerr = self.remote.run(f"cd {qdir} && {self.remote.compose_cmd} logs --tail=200", timeout=120)
                self.log("===== docker compose \u5931\u8d25\u65e5\u5fd7 =====", "error")
                self.log(merge_output(lout, lerr), "error")
                # 失败原因直接写进异常消息, 不再只提示"详见日志";
                # 拉取镜像超时/被拒时, 额外给出离线镜像包建议
                reason = error_excerpt(out, err) or error_excerpt(lout, lerr)
                if reason:
                    detail = f"docker compose up 失败: {reason}"
                else:
                    detail = "docker compose up 失败, 详见日志"
                low = merge_output(out, err).lower()
                if any(k in low for k in (
                        "i/o timeout", "context deadline exceeded", "registry",
                        "unauthorized", "toomanyrequests")):
                    detail += ("\n原因: 服务器无法连接镜像仓库 (Docker Hub)。"
                               "\n建议: 在界面预选本地镜像包后重新部署, 程序会自动上传导入。")
                raise RuntimeError(detail)

            # 10. Verify
            code, out, err = self.remote.run(f"cd {qdir} && {self.remote.compose_cmd} ps", timeout=60)
            merged = merge_output(out, err)
            if merged:
                self.log(merged)
            if not self._verify_containers(out):
                _, lout, lerr = self.remote.run(f"cd {qdir} && {self.remote.compose_cmd} logs --tail=200", timeout=120)
                self.log("===== \u5bb9\u5668\u672a\u6b63\u5e38\u542f\u52a8 =====", "error")
                self.log(merge_output(lout, lerr), "error")
                reason = error_excerpt(lout, lerr)
                if reason:
                    raise RuntimeError(f"容器未能正常启动: {reason}")
                raise RuntimeError("容器未能正常启动, 详见上方 compose 日志")

            # 11. Done
            url = f"http://{host}:{grafana_port}"
            self.log("", "ok")
            self.log("==============================================", "ok")
            self.log("部署成功!", "ok")
            self._save_config()
            self.log(f"Grafana 访问地址: {url}", "ok")
            self.log("默认账号密码: admin / admin", "info")
            self.log(f"Prometheus: http://{host}:{prometheus_port}", "ok")
            self.log("==============================================", "ok")
            self.log("正在打开 Grafana 页面 ...", "info")
            self.after(0, self._open_url, url)
            self.notify("部署成功", f"Grafana: {url}\n账号密码: admin / admin")
            self._detect_and_refresh()
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    # ---- Helper methods ---------------------------------------------------

    def _collect_images(self):
        with open(COMPOSE_YML, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        svcs = data.get("services") or {}
        m = {}
        if "prometheus" in svcs:
            m["prometheus"] = self.var_img_prom.get().strip()
        if "grafana" in svcs:
            m["grafana"] = self.var_img_graf.get().strip()
        return m

    # ---- Local config persistence (密码永不保存) --------------------------

    def _load_saved_config(self):
        """启动时加载上次使用的配置 (密码除外), 覆盖 compose 模板默认值。"""
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return
        try:
            if data.get("host"):
                self.var_host.set(str(data["host"]))
            if data.get("port"):
                self.var_port.set(str(data["port"]))
            if data.get("user"):
                self.var_user.set(str(data["user"]))
            if data.get("img_prom"):
                self.var_img_prom.set(str(data["img_prom"]))
            if data.get("img_graf"):
                self.var_img_graf.set(str(data["img_graf"]))
            if data.get("port_prom"):
                self.var_port_prom.set(str(data["port_prom"]))
            if data.get("port_graf"):
                self.var_port_graf.set(str(data["port_graf"]))
            if data.get("remote_dir"):
                self.var_remote_dir.set(str(data["remote_dir"]))
            if data.get("targets"):
                self.txt_targets.delete("1.0", "end")
                self.txt_targets.insert("1.0", str(data["targets"]))
            self._update_targets_hint()
            self.log("已加载本地保存的配置 (密码除外)", "info")
        except Exception as e:
            self.log(f"读取本地配置失败: {e}", "warn")

    def _save_config(self):
        """连接/部署成功后持久化当前配置 (密码永不写入)。"""
        data = {
            "host": self.var_host.get().strip(),
            "port": self.var_port.get().strip(),
            "user": self.var_user.get().strip(),
            "img_prom": self.var_img_prom.get().strip(),
            "img_graf": self.var_img_graf.get().strip(),
            "port_prom": self.var_port_prom.get().strip(),
            "port_graf": self.var_port_graf.get().strip(),
            "remote_dir": self.var_remote_dir.get().strip(),
            "targets": self.txt_targets.get("1.0", "end").strip(),
        }
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            self.log("配置已保存到本地 (密码除外)", "info")
        except Exception as e:
            self.log(f"保存配置失败: {e}", "warn")

    def _ensure_compose_cmd(self):
        code, _, _ = self.remote.run("docker compose version", timeout=30)
        if code == 0:
            self.remote.compose_cmd = "docker compose"
            return True
        code, _, _ = self.remote.run("docker-compose --version", timeout=30)
        if code == 0:
            self.remote.compose_cmd = "docker-compose"
            return True
        return False

    @staticmethod
    def _inspect_image_tar(path):
        """校验本地镜像包并读取包内镜像信息。

        返回 (ok, detail, tags, image_id):
        - ok=False 时 detail 为可直接展示给用户的具体原因;
        - tags 为包内 RepoTags 列表;
        - image_id 为包内镜像的 config 摘要 (与 docker inspect .Id 同源),
          可与服务器上的镜像 ID 比较内容是否一致; 无法读取时为 None。
        在上传前执行, 坏包立刻被发现, 避免白传几百 MB 才报错。
        """
        try:
            import tarfile
        except ImportError:
            return False, "当前 Python 环境缺少 tarfile 模块, 无法校验镜像包", [], None
        try:
            with tarfile.open(path, "r:*") as tf:
                names = tf.getnames()
                member = next((n for n in names if os.path.basename(n) == "manifest.json"), None)
                if not member:
                    top = ", ".join(os.path.basename(n) for n in names[:5]) or "(空归档)"
                    return False, (
                        f"不是 docker save 导出的镜像包: 未找到 manifest.json "
                        f"(包内条目: {top} 共 {len(names)} 项)"
                    ), [], None
                raw = tf.extractfile(member).read()
        except tarfile.ReadError as e:
            return False, f"文件不是有效的 tar / tar.gz / tgz 归档: {e}", [], None
        except (OSError, EOFError) as e:
            return False, f"读取镜像包文件失败: {e}", [], None
        try:
            manifest = json.loads(raw.decode("utf-8", "replace"))
            tags = []
            image_id = None
            for idx, item in enumerate(manifest):
                item = item or {}
                tags.extend(t for t in (item.get("RepoTags") or []) if t and t != "<none>:<none>")
                if idx == 0:
                    cfg = str(item.get("Config") or "")
                    if cfg:
                        base = cfg[:-5] if cfg.endswith(".json") else cfg
                        image_id = "sha256:" + base.lower()
        except (ValueError, TypeError, AttributeError) as e:
            return False, f"manifest.json 内容异常, 不是有效的镜像清单: {e}", [], None
        if not tags:
            return False, "镜像包内没有带名称的镜像 (RepoTags 为空, 请用 docker save <镜像名:tag> 重新导出)", [], None
        return True, "", tags, image_id

    @staticmethod
    def _verify_layer_digests(path):
        """逐层校验镜像包数据完整性 (与 docker load 的 diffID 校验一致).

        docker load 导入时会重新计算每层数据的 sha256 摘要, 并与镜像配置文件中的
        rootfs.diff_ids 比对, 不一致即报 invalid diffID 并失败 —— 几乎总是镜像包
        本身损坏 (常见于下载不完整). 上传前在本地做同样的校验, 可在浪费几百 MB
        甚至 1GB 传输之前发现坏包. 返回 (ok, detail).
        """
        import gzip
        import hashlib
        import tarfile
        import zlib

        class _Peeked:
            """把已预读的头部字节拼回流前面, 供 gzip 解压使用."""
            def __init__(self, stream, head):
                self._s = stream
                self._head = head
            def read(self, n=-1):
                if not self._head:
                    return self._s.read(n)
                if n is None or n < 0:
                    data = self._head + self._s.read()
                    self._head = b""
                    return data
                data, self._head = self._head[:n], self._head[n:]
                if len(data) < n:
                    data += self._s.read(n - len(data))
                return data

        try:
            tf = tarfile.open(path, "r:*")
        except tarfile.ReadError as e:
            return False, f"文件不是有效的 tar 归档: {e}"
        except (OSError, EOFError) as e:
            return False, f"读取镜像包文件失败: {e}"
        with tf:
            names = tf.getnames()
            m_member = next((n for n in names if os.path.basename(n) == "manifest.json"), None)
            if not m_member:
                return False, "未找到 manifest.json, 无法校验镜像层"
            try:
                manifest = json.loads(tf.extractfile(m_member).read().decode("utf-8", "replace"))
                entry = (manifest or [{}])[0] or {}
                cfg_name = str(entry.get("Config") or "")
                layers = [str(x) for x in (entry.get("Layers") or [])]
            except (ValueError, TypeError, OSError, EOFError) as e:
                return False, f"读取镜像包清单失败: {e}"
            if not cfg_name:
                return False, "manifest.json 缺少 Config 字段 (不是 docker save 导出的镜像包)"
            c_member = next(
                (n for n in names if n == cfg_name or os.path.basename(n) == os.path.basename(cfg_name)),
                None,
            )
            if not c_member:
                return False, f"未找到镜像配置文件: {cfg_name}"
            try:
                cfg = json.loads(tf.extractfile(c_member).read().decode("utf-8", "replace")) or {}
                diff_ids = [str(d) for d in ((cfg.get("rootfs") or {}).get("diff_ids") or [])]
            except (ValueError, TypeError, OSError, EOFError) as e:
                return False, f"读取镜像配置文件失败: {cfg_name} ({e})"
            if not layers and not diff_ids:
                return True, "无镜像层数据, 跳过层校验"
            if len(diff_ids) != len(layers):
                return False, f"镜像层数不匹配: manifest 列出 {len(layers)} 层, 配置声明 {len(diff_ids)} 层"
            for i, layer_name in enumerate(layers):
                l_member = next(
                    (n for n in names
                     if n == layer_name or os.path.basename(n) == os.path.basename(layer_name)),
                    None,
                )
                if not l_member:
                    return False, f"未找到第 {i + 1} 层数据: {layer_name}"
                stream = tf.extractfile(l_member)
                if stream is None:
                    return False, f"第 {i + 1} 层数据无法读取: {layer_name}"
                h = hashlib.sha256()
                try:
                    head = stream.read(2)
                    if head == b"\x1f\x8b":
                        # gzip 压缩层: diffID 摘要计算的是解压后的数据
                        with gzip.GzipFile(fileobj=_Peeked(stream, head)) as gz:
                            while True:
                                chunk = gz.read(1024 * 1024)
                                if not chunk:
                                    break
                                h.update(chunk)
                    else:
                        if head:
                            h.update(head)
                        while True:
                            chunk = stream.read(1024 * 1024)
                            if not chunk:
                                break
                            h.update(chunk)
                except (OSError, EOFError, ValueError, zlib.error) as e:
                    return False, f"第 {i + 1} 层数据读取/解压失败: {layer_name} ({e})"
                got = "sha256:" + h.hexdigest()
                want = diff_ids[i].strip().lower()
                if not want.startswith("sha256:"):
                    want = "sha256:" + want
                if got != want:
                    return False, (
                        f"第 {i + 1} 层数据校验失败: 期望 {want}, 实际 {got}. "
                        f"镜像包很可能下载不完整或已损坏, 请删除后重新下载; "
                        f"若重新下载后仍报同样错误, 说明源文件有问题, 请反馈给镜像包发布方"
                    )
        return True, f"{len(layers)} 层数据摘要全部匹配"

    def _sync_preselected_package(self, svc, required, pkg_path):
        """服务器已有 required 镜像且用户预选了镜像包时的同步策略。

        比较包内镜像与服务器镜像的 image ID (config 摘要):
        - 一致 -> 不上传, 直接使用服务器上的镜像 (省去几百 MB 传输);
        - 不一致 / 无法比较 -> 导入预选包 (docker load 会把该 tag 更新为包内内容)。
        返回 (ok, detail)。
        """
        ok, detail, tags, pkg_id = self._inspect_image_tar(pkg_path)
        if not ok:
            self.log(f"预选镜像包校验失败 [{svc}]: {detail}", "warn")
            return False, f"镜像包校验失败: {detail}"
        if pkg_id is None:
            self.log("无法读取预选镜像包的 image ID, 按不一致处理, 导入预选包", "warn")
        code, out, err = self.remote.run(
            "docker inspect --format '{{.Id}}' " + shlex.quote(required), timeout=60)
        server_id = out.strip().lower() if code == 0 else ""
        if pkg_id and server_id and pkg_id == server_id:
            self.log(
                f"预选镜像包与服务器镜像内容一致 (image ID {server_id[:19]}...), "
                f"不上传, 直接使用服务器上的镜像", "ok",
            )
            return True, "consistent"
        if server_id:
            self.log(
                f"服务器镜像与预选镜像包不一致 "
                f"(服务器 {server_id[:19]}... / 包 {str(pkg_id)[:19] if pkg_id else '未知'}...), "
                f"导入预选包 ...", "warn",
            )
        return self._load_image_from_tar(svc, required, tar_path=pkg_path)

    def _load_image_from_tar(self, svc, required_image, tar_path=None):
        """上传镜像包到服务器并 docker load 导入, 确保存在 required_image。

        tar_path 为 None 时弹窗让用户选择。返回 (ok, detail):
        失败时 detail 携带具体的失败原因 (文件校验/上传/docker load 退出码与输出等)。
        """
        if tar_path is None:
            tar_path = self.ask_openfile(
                "选择镜像包",
                f"请选择服务 [{svc}] 需要的镜像包文件 (.tar / .tar.gz):\n"
                f"可从以下地址下载:\n  - {IMAGE_DOWNLOAD_URLS.get(svc, IMAGE_DOWNLOAD_URLS['grafana'])}",
                # tkinter filedialog 的多个通配符必须用空格分隔, 分号会导致过滤器失效
                [("镜像包 (*.tar *.tar.gz *.tgz)", "*.tar *.tar.gz *.tgz"), ("所有文件 (*.*)", "*.*")],
            )
            if not tar_path:
                self.log("未选择镜像包", "warn")
                return False, "未选择镜像包"

        if not os.path.isfile(tar_path):
            return False, f"镜像包文件不存在或已被移动: {tar_path}"
        ok, detail, tags, _pkg_id = self._inspect_image_tar(tar_path)
        if not ok:
            self.log(f"镜像包校验失败 [{svc}]: {detail}", "error")
            return False, f"镜像包校验失败: {detail}"
        if required_image not in tags:
            self.log(
                f"镜像包内容为 {', '.join(tags)}, 与所需镜像 {required_image} 不一致, "
                f"导入后将自动 docker tag 补齐", "warn",
            )

        # docker load 会逐层重算数据摘要, 坏包往往要等上传完才暴露
        # (invalid diffID); 上传前先在本地做同样的逐层校验, 避免白传几百 MB
        self.log("校验镜像包各层数据完整性 (大包约需数秒) ...", "info")
        v_ok, v_detail = self._verify_layer_digests(tar_path)
        if not v_ok:
            self.log(f"镜像包内容校验失败: {v_detail}", "error")
            return False, f"镜像包内容校验失败: {v_detail}"
        self.log(f"镜像包内容校验通过: {v_detail}", "ok")

        # 镜像列表只取 stdout, 避免 stderr 噪音进入集合影响前后对比
        _, before, _err = self.remote.run("docker images --format '{{.Repository}}:{{.Tag}}'")
        before_set = {l.strip() for l in before.splitlines() if l.strip()}

        code, out, _e = self.remote.run("echo $HOME")
        home_dir = out.strip()
        fname = os.path.basename(tar_path).replace('"', "").replace("'", "")
        remote_path = f"{self._resolve_remote_dir(home_dir)}/images/{fname}"
        size_mb = os.path.getsize(tar_path) / (1024 * 1024)
        self.log(f"上传镜像包 {fname} ({size_mb:.1f} MB) 到服务器，文件较大时请耐心等待 ...", "info")
        try:
            self.remote.upload_file(tar_path, remote_path, log=self.log)
        except Exception as e:
            self.log(f"镜像包上传失败: {e}", "error")
            return False, f"镜像包上传失败: {e}"
        self.log("镜像包上传完成", "ok")

        qpath = shlex.quote(remote_path)
        if remote_path.endswith((".tar.gz", ".tgz")):
            load_cmd = f"gunzip -c {qpath} | docker load"
        else:
            load_cmd = f"docker load -i {qpath}"
        self.log(f"执行: {load_cmd}")
        code, out, err = self.remote.run(load_cmd, timeout=3600)
        merged = merge_output(out, err)
        if merged:
            self.log(merged)
        if code != 0:
            self.log("docker load 执行失败", "error")
            return False, (
                f"docker load 退出码 {code}: {error_excerpt(out, err) or '详见上方日志'}"
                f" (镜像包已通过本地逐层校验, 若仍失败请检查服务器磁盘空间 df -h 与 docker 状态)"
            )

        _, after, _err2 = self.remote.run("docker images --format '{{.Repository}}:{{.Tag}}'")
        after_set = {l.strip() for l in after.splitlines() if l.strip()}
        if required_image in after_set:
            self.log(f"镜像导入成功: {required_image}", "ok")
            return True, required_image

        new_images = sorted(after_set - before_set)
        target = None
        if len(new_images) == 1:
            target = new_images[0]
            self.log(f"导入的镜像为 {target}", "info")
        elif new_images:
            self.log(f"镜像包导入了多个镜像: {', '.join(new_images)}", "info")
            target = self.ask_choice(
                "选择镜像",
                f"镜像包导入了多个镜像，请选择用于服务 [{svc}] 的镜像\n(将被标记为 {required_image}):",
                new_images,
            )
        if target:
            code, out, err = self.remote.run(
                f"docker tag {shlex.quote(target)} {shlex.quote(required_image)}", timeout=60
            )
            if code == 0:
                self.log(f"已将 {target} 标记为 {required_image}", "ok")
                return True, target
            self.log(f"docker tag 失败: {merge_output(out, err)}", "error")
            return False, f"docker tag {target} -> {required_image} 失败: {error_excerpt(out, err) or '详见日志'}"
        detail = f"导入后未发现所需镜像 {required_image}"
        if not new_images:
            detail += f" (docker load 后镜像列表无新增; 包内容: {', '.join(tags)})"
        self.log(detail, "error")
        return False, detail

    _TARGET_RE = re.compile(r"^(\[[0-9a-fA-F:]+\]|[\w.-]+):(\d+)$")

    @classmethod
    def _validate_target_line(cls, s):
        """校验单行 target (支持 host:port 与 [IPv6]:port), 返回规范化地址或抛 ValueError。"""
        s = s.strip()
        s = re.sub(r"^https?://", "", s)
        s = s.split("/")[0].strip()
        if not cls._TARGET_RE.match(s):
            raise ValueError(f"格式不正确 (应为 host:port 或 [IPv6]:port)")
        return s

    def _update_targets_hint(self):
        """逐行校验 vLLM 地址输入, 在输入框下方即时显示结果。"""
        raw = self.txt_targets.get("1.0", "end")
        errors = []
        count = 0
        for i, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            count += 1
            try:
                self._validate_target_line(line)
            except ValueError as e:
                errors.append(f"第{i}行 {e}")
        if errors:
            self.var_targets_hint.set("✗ " + "; ".join(errors))
            self.lbl_targets_hint.config(foreground="#c62828")
        elif count:
            self.var_targets_hint.set(f"✓ {count} 个地址格式正确")
            self.lbl_targets_hint.config(foreground="#2e7d32")
        else:
            self.var_targets_hint.set("每行一个 vLLM 地址, 格式 host:port (示例: 10.0.0.1:8000)")
            self.lbl_targets_hint.config(foreground="#777")

    def _parse_targets(self):
        raw = self.txt_targets.get("1.0", "end").strip()
        if not raw:
            return []
        lines = raw.splitlines()
        targets = []
        for line in lines:
            if not line.strip():
                continue
            try:
                targets.append(self._validate_target_line(line))
            except ValueError as e:
                raise RuntimeError(f"vLLM 地址 {line.strip()}: {e}") from None
        return targets

    def _resolve_remote_dir(self, home_dir):
        """解析远端部署目录: 支持 ~ 前缀与相对路径, 返回绝对路径 (不带尾部斜杠)。"""
        d = (self.var_remote_dir.get() or "").strip() or "~/ucm-observability"
        if d.startswith("~"):
            d = home_dir.rstrip("/") + d[1:]
        elif not d.startswith("/"):
            d = home_dir.rstrip("/") + "/" + d
        return d.rstrip("/")

    def _collect_host_ports(self):
        ports = []
        p = self._get_port(self.var_port_prom, PROMETHEUS_PORT)
        if p:
            ports.append(p)
        p = self._get_port(self.var_port_graf, GRAFANA_PORT)
        if p:
            ports.append(p)
        return ports

    @staticmethod
    def _get_port(var, default):
        try:
            v = int(var.get().strip())
            if 1 <= v <= 65535:
                return v
        except (ValueError, AttributeError):
            pass
        return default

    @staticmethod
    def _require_port(var, label):
        try:
            v = int(var.get().strip())
        except (ValueError, AttributeError):
            raise RuntimeError(f"{label} \u4e0d\u662f\u6709\u6548\u7684\u6570\u5b57")
        if not 1 <= v <= 65535:
            raise RuntimeError(f"{label} \u8d85\u51fa\u6709\u6548\u8303\u56f4 (1-65535)")
        return v

    def _parse_listening_ports(self, text):
        ports = set()
        for line in text.splitlines():
            if "LISTEN" in line:
                m = re.search(r":(\d+)\s", line)
                if m:
                    ports.add(int(m.group(1)))
        return ports

    def _parse_docker_ports(self, text):
        ports = set()
        for seg in text.replace(",", " ").split():
            seg = seg.strip()
            m = re.match(r".*?:(\d+)->", seg)
            if m:
                ports.add(int(m.group(1)))
        return ports

    def _check_ports(self):
        ports = self._collect_host_ports()
        if not ports:
            return
        code, out, _err = self.remote.run("ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null")
        listening = self._parse_listening_ports(out)
        busy = [p for p in ports if p in listening]
        if not busy:
            self.log(f"\u7aef\u53e3\u68c0\u67e5\u901a\u8fc7: {', '.join(map(str, ports))} \u5747\u7a7a\u95f2", "ok")
            return
        busy = sorted(set(busy))
        code, out2, _err2 = self.remote.run("docker ps --format '{{.Ports}}'")
        own = self._parse_docker_ports(out2)
        remaining = [p for p in busy if p not in own]
        if remaining:
            self.log(f"\u7aef\u53e3\u88ab\u5360\u7528: {', '.join(map(str, remaining))}", "warn")
            ok = self.ask_yesno("\u7aef\u53e3\u88ab\u5360\u7528",
                                f"\u4ee5\u4e0b\u7aef\u53e3\u5df2\u88ab\u5360\u7528: {', '.join(map(str, remaining))}\n\n"
                                f"\u662f\u5426\u4ecd\u7136\u7ee7\u7eed\u90e8\u7f72?")
            if not ok:
                raise RuntimeError("\u7528\u6237\u53d6\u6d88\u90e8\u7f72: \u7aef\u53e3\u88ab\u5360\u7528")
        else:
            self.log(f"\u7aef\u53e3 {', '.join(map(str, busy))} \u5df2\u7531\u5f53\u524d\u5bb9\u5668\u4f7f\u7528, \u53ef\u7ee7\u7eed", "info")

    def _check_targets_reachable(self, targets):
        """从服务器侧探测每个 vLLM target 是否可达, 返回不可达列表。

        优先用 bash 内置 /dev/tcp 做 TCP 探测 (不依赖服务器安装 curl),
        失败时再用 curl 做 HTTP 探测兜底。不可达只警告, 由调用方决定是否中止。
        """
        unreachable = []
        for t in targets:
            host, _, port = t.rpartition(":")
            if not host or not port.isdigit():
                unreachable.append(t)
                self.log(f"地址格式异常, 跳过探测: {t}", "warn")
                continue
            if host.startswith("["):
                # bash /dev/tcp 不支持 IPv6 字面量, 直接用 curl 探测
                cmd = f"curl -s -o /dev/null -m 5 -w '%{{http_code}}' http://{t}/metrics"
                code, out, _e = self.remote.run(cmd, timeout=30)
                if code == 0 and out.strip()[:1] in ("2", "3"):
                    self.log(f"vLLM 目标可达 (HTTP {out.strip()} {t})", "ok")
                else:
                    unreachable.append(t)
                    self.log(f"无法从服务器访问 {t} (vLLM 未启动? 地址/端口错误? 防火墙?)", "warn")
                continue
            # 去掉 IPv6 字面量的方括号以外的字符交给 bash; host/port 已通过格式校验
            cmd = f"timeout 5 bash -c 'exec 3<>/dev/tcp/{host}/{port}' 2>/dev/null"
            code, _out, _err = self.remote.run(cmd, timeout=30)
            if code == 0:
                self.log(f"vLLM 目标可达 (TCP {t})", "ok")
                continue
            cmd2 = f"curl -s -o /dev/null -m 5 -w '%{{http_code}}' http://{t}/metrics"
            code2, out2, _e2 = self.remote.run(cmd2, timeout=30)
            if code2 == 0 and out2.strip()[:1] in ("2", "3"):
                self.log(f"vLLM 目标可达 (HTTP {out2.strip()} {t})", "ok")
            else:
                unreachable.append(t)
                self.log(f"无法从服务器访问 {t} (vLLM 未启动? 地址/端口错误? 防火墙?)", "warn")
        return unreachable

    def _stage_files(self, staging, image_map, targets):
        os.makedirs(os.path.join(staging, "dashboards"), exist_ok=True)

        # prometheus.yml: one job per vLLM target (job_name: vllm, vllm-2, ...)
        with open(PROMETHEUS_YML, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        # 只重建 vllm 系列的 job, 保留模板中手工添加的其他 scrape_configs
        # (如 prometheus 自监控、node-exporter 等), 避免被静默丢弃
        existing = []
        for cfg in (data.get("scrape_configs") or []):
            if not str((cfg or {}).get("job_name", "")).startswith("vllm"):
                existing.append(cfg)
        scrape_configs = existing
        for i, target in enumerate(targets, start=1):
            job_name = "vllm" if i == 1 else f"vllm-{i}"
            scrape_configs.append({
                "job_name": job_name,
                "static_configs": [{"targets": [target]}],
            })
        data["scrape_configs"] = scrape_configs
        with open(os.path.join(staging, "prometheus.yml"), "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, sort_keys=False)

        # docker-compose.yaml with corrected images and ports
        prom_port = self._get_port(self.var_port_prom, PROMETHEUS_PORT)
        graf_port = self._get_port(self.var_port_graf, GRAFANA_PORT)
        with open(COMPOSE_YML, encoding="utf-8") as f:
            cdata = yaml.safe_load(f) or {}
        svcs = cdata.get("services") or {}
        for svc, img in image_map.items():
            if img and svc in svcs:
                svcs[svc]["image"] = img
        if "prometheus" in svcs:
            svcs["prometheus"]["ports"] = [f"{prom_port}:9090"]
        if "grafana" in svcs:
            svcs["grafana"]["ports"] = [f"{graf_port}:3000"]
        with open(os.path.join(staging, "docker-compose.yaml"), "w", encoding="utf-8") as f:
            yaml.safe_dump(cdata, f, sort_keys=False)

        # Supporting files
        shutil.copy(DATASOURCE_YML, os.path.join(staging, "grafana-datasource.yml"))
        shutil.copy(PROVIDER_YML, os.path.join(staging, "grafana-dashboard-provider.yml"))

        # Dashboard JSONs
        if os.path.isdir(DASHBOARDS_DIR):
            for fn in os.listdir(DASHBOARDS_DIR):
                if fn.endswith(".json"):
                    shutil.copy(os.path.join(DASHBOARDS_DIR, fn),
                                os.path.join(staging, "dashboards", fn))

    def _verify_containers(self, ps_output):
        lines = [l.strip() for l in ps_output.splitlines() if l.strip()]
        if len(lines) < 2:
            return False
        statuses = []
        for l in lines[1:]:
            m = re.search(r"(Up\s|running|healthy)", l)
            if m:
                statuses.append(m.group(1))
            else:
                statuses.append("down")
        return all(s in ("Up ", "running", "healthy") for s in statuses)

    def _on_close(self):
        # 部署/卸载进行中关闭窗口会硬杀 worker 线程, 远程可能残留
        # 半部署状态, 需要用户显式确认
        if self.deploying:
            if not messagebox.askyesno(
                "部署进行中",
                "部署/卸载正在进行中，关闭窗口可能导致远程服务器残留半部署状态。\n\n确定要关闭吗？",
            ):
                return
        self.remote.close()
        self.destroy()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app = DeployApp()
    app.mainloop()