# -*- coding: utf-8 -*-
"""执行机侧选择对话框: 远端目录浏览 + 执行机已有镜像选择 + 已部署服务查看.

设计要点:
- Toplevel 子窗口, 由 DeployApp 在已连接 (或连接成功) 后打开;
- 只依赖 remote 的少数能力 (list_dir/make_dir/run), DT 测试用假 host;
- 确定后通过 on_choose 回调返回选择结果; 取消/关闭不改任何状态.
"""

from __future__ import annotations

import posixpath
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from ..core.deploy import resolve_deploy_dir
from ..core.containerd import detect_container_runtime


class RemoteDirBrowser(tk.Toplevel):
    """远端目录浏览器; 确定选择时调用 on_choose(绝对路径).

    行为: 只依赖 remote 的 list_dir / make_dir + home 解析 (~ 展开);
    双击/回车进入子目录, "上级" 回父目录, "新建文件夹" mkdir -p 并进入;
    路径栏可手输跳转; 取消/关闭不改任何状态.
    """

    def __init__(self, master, remote, home: str, initial: str = "",
                 on_choose=None,
                 title: str = "选择部署目录 (执行机)"):
        super().__init__(master)
        self.title(title)
        self.transient(master)
        self.remote = remote
        self.home = (home or "/").rstrip("/") or "/"
        self.on_choose = on_choose
        self._fallback_used = False

        self.var_current = tk.StringVar()
        self.var_status = tk.StringVar()
        self._build()

        # 初始目录: 优先用户当前填写值; 不存在则逐级回退到可列出的祖先目录
        self.current = self._normalize(initial or self.home)
        self.var_current.set(self.current)
        if not self._enter(self.current, silent=True):
            probe = self.current
            while probe not in ("", "/"):
                probe = posixpath.dirname(probe)
                if self._enter(probe, silent=True):
                    break
            if probe in ("", "/"):
                self._enter("/", silent=True)

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        try:
            self.grab_set()
        except Exception:  # 无窗口管理器 (DT 环境) 时忽略
            pass
        self.bind("<Escape>", lambda _event: self._cancel())

    # ------------------------------------------------------------ 界面

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.minsize(560, 360)

        top = ttk.Frame(self, padding=(10, 10, 10, 4))
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="目录:").grid(row=0, column=0, sticky="w")
        self.ent_path = ttk.Entry(top, textvariable=self.var_current)
        self.ent_path.grid(row=0, column=1, sticky="ew", padx=6)
        self.ent_path.bind("<Return>", self._on_jump)
        ttk.Button(top, text="跳转", width=6,
                   command=self._on_jump).grid(row=0, column=2, sticky="w")
        ttk.Button(top, text="上级 ↑", width=8,
                   command=self._on_up).grid(row=0, column=3, sticky="w", padx=(6, 0))
        ttk.Button(top, text="新建文件夹…", width=12,
                   command=self._on_mkdir).grid(row=0, column=4, sticky="w", padx=(6, 0))

        mid = ttk.Frame(self, padding=(10, 4, 10, 4))
        mid.grid(row=1, column=0, sticky="nsew")
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(0, weight=1)
        self.lst_dirs = tk.Listbox(mid, selectmode=tk.BROWSE, exportselection=False,
                                   font=("Consolas", 10))
        self.lst_dirs.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.lst_dirs.yview)
        self.lst_dirs.configure(yscrollcommand=vsb.set)
        vsb.grid(row=0, column=1, sticky="ns")
        self.lst_dirs.bind("<Double-Button-1>", self._on_open_selected)
        self.lst_dirs.bind("<Return>", self._on_open_selected)
        # 双击/回车进入后阻止事件向父窗口传播 (避免重复导航)

        # 状态/提示可含较长错误文本, 折行避免被裁 (对话框最小宽 560)
        ttk.Label(self, textvariable=self.var_status, foreground="#cc3300",
                  padding=(12, 0), wraplength=520,
                  justify="left").grid(row=2, column=0, sticky="w")

        hint = ttk.Label(
            self, foreground="#666666", padding=(12, 0, 4, 0), wraplength=520,
            justify="left",
            text="列表为子目录, 双击进入; \"确定\" 使用上方当前目录 (该目录已存在或将在部署时创建)")
        hint.grid(row=3, column=0, sticky="w")

        bottom = ttk.Frame(self, padding=(10, 4, 10, 10))
        bottom.grid(row=4, column=0, sticky="ew")
        self.btn_ok = ttk.Button(bottom, text="确定 (使用此目录)", command=self._confirm)
        self.btn_ok.pack(side="right")
        ttk.Button(bottom, text="取消", command=self._cancel).pack(
            side="right", padx=(6, 0))

    # ------------------------------------------------------------ 路径处理

    def _normalize(self, path: str) -> str:
        """归一化为绝对路径: ~ 与相对路径基于 home, 消除 .. 与多余斜杠."""
        resolved = resolve_deploy_dir(path or self.home, self.home)
        if resolved in ("", "/"):
            return "/"
        return posixpath.normpath(resolved)

    def _selected_name(self):
        selection = self.lst_dirs.curselection()
        if not selection:
            return None
        return self.lst_dirs.get(selection[0])

    # ------------------------------------------------------------ 动作

    def _enter(self, path: str, silent: bool = False) -> bool:
        """进入目录并刷新子目录列表; 失败显示错误并返回 False."""
        path = self._normalize(path)
        try:
            subdirs = self.remote.list_dir(path)
        except Exception as exc:  # noqa: BLE001 - 展示给用户
            if not silent:
                self.var_status.set("无法读取目录: %s" % exc)
            return False
        self.current = path
        self.var_current.set(path)
        self.lst_dirs.delete(0, tk.END)
        for name in subdirs:
            self.lst_dirs.insert(tk.END, name)
        self.var_status.set("%d 个子目录" % len(subdirs))
        return True

    def _on_jump(self, _event=None):
        target = self.var_current.get().strip()
        if not target:
            self.var_status.set("请输入目录路径")
            return
        if not self._enter(target):
            # 跳转失败时把路径栏还原为当前目录
            self.var_current.set(self.current)

    def _on_up(self):
        parent = posixpath.dirname(self.current)
        if parent == self.current:  # 已在根目录
            return
        self._enter(parent)

    def _on_open_selected(self, _event=None):
        name = self._selected_name()
        if not name:
            return "break"
        self._enter(posixpath.join(self.current, name))
        return "break"

    def _on_mkdir(self):
        name = simpledialog.askstring(
            "新建文件夹", "在 %s 下创建目录名:" % self.current, parent=self)
        name = (name or "").strip()
        if not name:
            return
        if "/" in name or name in (".", "..") or name.startswith("-"):
            self.var_status.set("目录名不合法: %r (不能包含 /, 不能以 - 开头)" % name)
            return
        target = posixpath.join(self.current, name)
        try:
            self.remote.make_dir(target)
        except Exception as exc:  # noqa: BLE001 - 展示给用户
            self.var_status.set("创建失败: %s" % exc)
            return
        self._enter(target)

    def _confirm(self):
        path = self._normalize(self.var_current.get().strip() or self.current)
        if self.on_choose:
            self.on_choose(path)
        self._close()

    def _cancel(self):
        self._close()

    def _close(self):
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()


class HostImagePicker(tk.Toplevel):
    """执行机已有镜像选择器; 校验通过后调用 on_choose(镜像名, 用途, 架构).

    用于"执行机镜像"获取模式: 列表来自 docker images (DeployApp 后台拉取
    后传入); 点 "确定" 时用 docker image inspect 读取所选镜像的启动命令,
    校验用途与服务匹配 (拿 Grafana 镜像当 Prometheus 用是确定性错误):
    - 匹配 -> on_choose 并关闭;
    - 不匹配 -> 状态栏提示重新选择, 对话框保留;
    - 识别不出 (自建镜像) / inspect 失败 -> askyesno 交用户决定.
    """

    _KIND_NAMES = {"prometheus": "Prometheus", "grafana": "Grafana"}

    def __init__(self, master, remote, svc: str, images,
                 on_choose=None, title: str = "选择执行机镜像"):
        super().__init__(master)
        self.title("%s - %s" % (title, self._KIND_NAMES.get(svc, svc)))
        self.transient(master)
        self.remote = remote
        self.svc = svc
        self.images = list(images)
        self.on_choose = on_choose

        self.var_status = tk.StringVar(
            value="共 %d 个本地镜像" % len(self.images))
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        try:
            self.grab_set()
        except Exception:  # 无窗口管理器 (DT 环境) 时忽略
            pass
        self.bind("<Escape>", lambda _event: self._cancel())

    # ------------------------------------------------------------ 界面

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.minsize(480, 360)

        body = ttk.Frame(self, padding=(10, 10, 10, 4))
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.lst_images = tk.Listbox(body, selectmode=tk.BROWSE,
                                     exportselection=False,
                                     font=("Consolas", 10))
        self.lst_images.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(body, orient="vertical", command=self.lst_images.yview)
        self.lst_images.configure(yscrollcommand=vsb.set)
        vsb.grid(row=0, column=1, sticky="ns")
        self.lst_images.bind("<Double-Button-1>", self._on_double_click)
        self.lst_images.bind("<Return>", self._on_double_click)
        for name in self.images:
            self.lst_images.insert(tk.END, name)

        # 状态/提示可含较长错误文本, 折行避免被裁 (对话框最小宽 480)
        ttk.Label(self, textvariable=self.var_status, foreground="#cc3300",
                  padding=(12, 0), wraplength=440,
                  justify="left").grid(row=2, column=0, sticky="w")

        service = self._KIND_NAMES.get(self.svc, self.svc)
        hint = ttk.Label(
            self, foreground="#666666", padding=(12, 0, 4, 0), wraplength=440,
            justify="left",
            text="列表为执行机本地镜像 (docker images); 确定时会校验所选镜像"
                 "是否为 %s 镜像, 双击等同确定" % service)
        hint.grid(row=3, column=0, sticky="w")

        bottom = ttk.Frame(self, padding=(10, 4, 10, 10))
        bottom.grid(row=4, column=0, sticky="ew")
        self.btn_ok = ttk.Button(bottom, text="确定 (使用此镜像)",
                                 command=self._confirm)
        self.btn_ok.pack(side="right")
        ttk.Button(bottom, text="取消", command=self._cancel).pack(
            side="right", padx=(6, 0))

    # ------------------------------------------------------------ 动作

    def _selected_image(self):
        selection = self.lst_images.curselection()
        if not selection:
            return None
        return self.images[selection[0]]

    def _on_double_click(self, _event=None):
        self._confirm()
        return "break"

    def _confirm(self):
        image = self._selected_image()
        if not image:
            self.var_status.set("请先在列表中选择一个镜像")
            return
        self.var_status.set("正在校验镜像 %s ..." % image)
        try:
            runtime = detect_container_runtime(self.remote)
            kind = runtime.image_kind(image)
            arch = runtime.image_arch(image)
        except Exception as exc:  # noqa: BLE001 - 展示给用户
            self.var_status.set("镜像信息读取失败: %s" % exc)
            return
        service = self._KIND_NAMES.get(self.svc, self.svc)
        if kind not in (None, "unknown", self.svc):
            other = self._KIND_NAMES.get(kind, kind)
            self.var_status.set(
                "%s 是 %s 镜像, 不是 %s 镜像, 请重新选择" % (image, other, service))
            return
        if kind in (None, "unknown"):
            ok = messagebox.askyesno(
                "镜像用途未识别",
                "无法从镜像 %s 的启动命令确认它是 %s 镜像.\n"
                "选错镜像会导致服务启动失败; 仍要使用该镜像吗?" % (image, service))
            if not ok:
                self.var_status.set("已取消, 请重新选择")
                return
        if self.on_choose:
            self.on_choose(image, kind, arch)
        self.destroy()

    def _cancel(self):
        self.destroy()


# ------------------------------------------------------------ 已部署服务


class DeploymentsDialog(tk.Toplevel):
    """执行机上已部署服务 (本工具部署) 的查看/卸载入口.

    items 为容器运行时 find_deployments 的结果 (dir/services/marker);
    选择条目显示详情, 卸载/载入目录通过回调交回主窗口执行 (对话框关闭).
    """

    def __init__(self, master, items, on_uninstall, on_use_dir):
        super().__init__(master)
        self.title("执行机上的已部署服务")
        self.items = list(items)
        self.on_uninstall = on_uninstall
        self.on_use_dir = on_use_dir
        self._build()
        self.transient(master)
        self.protocol("WM_DELETE_WINDOW", self._close)
        try:
            self.grab_set()
        except Exception:  # 无窗口管理器 (DT 环境) 时忽略
            pass
        self.bind("<Escape>", lambda _event: self._close())

    # ------------------------------------------------------------ 界面

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.minsize(640, 440)

        top = ttk.Frame(self, padding=(10, 10, 10, 4))
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, foreground="#666666", wraplength=600, justify="left",
                  text="以下为探测到的本工具部署的监控栈 (依据容器 "
                       "prometheus_server / grafana_server 与部署标记文件); "
                       "选择条目查看详情, 可卸载或把目录载入界面").pack(anchor="w")

        mid = ttk.Frame(self, padding=(10, 4, 10, 4))
        mid.grid(row=1, column=0, sticky="nsew")
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(0, weight=1)
        self.lst = tk.Listbox(mid, selectmode=tk.BROWSE, exportselection=False,
                              font=("Consolas", 10))
        self.lst.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.lst.yview)
        self.lst.configure(yscrollcommand=vsb.set)
        vsb.grid(row=0, column=1, sticky="ns")
        self.lst.bind("<<ListboxSelect>>", self._on_select)
        for item in self.items:
            self.lst.insert(tk.END, self._item_label(item))
        if self.items:
            self.lst.selection_set(0)
            self.lst.event_generate("<<ListboxSelect>>")

        detail = ttk.Frame(self, padding=(10, 4, 10, 4))
        detail.grid(row=2, column=0, sticky="ew")
        detail.columnconfigure(0, weight=1)
        self.txt_detail = tk.Text(detail, height=10, wrap="word",
                                  font=("Consolas", 9), state="disabled",
                                  background="#f6f6f6")
        self.txt_detail.grid(row=0, column=0, sticky="ew")

        bottom = ttk.Frame(self, padding=(10, 4, 10, 10))
        bottom.grid(row=3, column=0, sticky="ew")
        self.btn_use_dir = ttk.Button(bottom, text="目录载入到界面",
                                      command=self._on_use_dir)
        self.btn_use_dir.pack(side="right")
        self.btn_uninstall = ttk.Button(bottom, text="卸载此部署…",
                                        command=self._on_uninstall)
        self.btn_uninstall.pack(side="right", padx=(0, 6))
        ttk.Button(bottom, text="关闭", command=self._close).pack(side="left")

        self._render_detail()

    def _item_label(self, item):
        services = item.get("services") or {}
        if services:
            running = all("up" in (s.get("status") or "").lower()
                          for s in services.values())
            state = "运行中" if running else "容器未全部运行"
        else:
            state = "目录/数据残留 (无容器)"
        return "%s — %s" % (item.get("dir") or "(目录未知)", state)

    # ------------------------------------------------------------ 动作

    def _selected(self):
        selection = self.lst.curselection()
        if not selection:
            return None
        return self.items[selection[0]]

    def _on_select(self, _event=None):
        self._render_detail()

    def _render_detail(self):
        item = self._selected()
        self.txt_detail.config(state="normal")
        self.txt_detail.delete("1.0", "end")
        if item is None:
            self.txt_detail.insert("end", "(未选择)")
        else:
            for line in self._detail_lines(item):
                self.txt_detail.insert("end", line + "\n")
        self.txt_detail.config(state="disabled")
        # 目录未知的记录 (容器缺 compose 标签) 无法通过本工具卸载
        usable = bool(item and item.get("dir"))
        state = "normal" if usable else "disabled"
        self.btn_uninstall.config(state=state)
        self.btn_use_dir.config(state=state)

    def _detail_lines(self, item):
        lines = ["部署目录: %s" % (item.get("dir")
                                   or "(未知 — 容器缺少 compose 标签)")]
        services = item.get("services") or {}
        if services:
            lines.append("容器:")
            for name in sorted(services):
                info = services[name]
                lines.append("  %s  %s  [%s]"
                             % (name, info.get("image", "?"),
                                info.get("status", "?")))
        else:
            lines.append("容器: (无 — 可能已停止并移除, 目录保留)")
        marker = item.get("marker")
        if marker:
            lines.append("部署信息 (标记文件):")
            lines.append("  部署时间: %s" % marker.get("deployed_at", "未知"))
            lines.append("  工具版本: %s" % marker.get("tool_version", "未知"))
            images = marker.get("images") or {}
            if images:
                lines.append("  镜像: %s" % ", ".join(
                    "%s=%s" % (k, v) for k, v in sorted(images.items())))
            ports = marker.get("ports") or {}
            if ports:
                lines.append("  端口: %s" % ", ".join(
                    "%s=%s" % (k, v) for k, v in sorted(ports.items())))
            targets = marker.get("vllm_targets") or []
            if targets:
                lines.append("  vLLM 目标: %s" % ", ".join(targets))
        else:
            lines.append("部署信息: 无标记文件 (较早版本部署或非本工具部署)")
        return lines

    def _on_uninstall(self):
        item = self._selected()
        if not item or not item.get("dir"):
            return
        remote_dir = item["dir"]
        self._close()
        self.on_uninstall(remote_dir)

    def _on_use_dir(self):
        item = self._selected()
        if not item or not item.get("dir"):
            return
        remote_dir = item["dir"]
        self._close()
        self.on_use_dir(remote_dir)

    def _close(self):
        self.destroy()
