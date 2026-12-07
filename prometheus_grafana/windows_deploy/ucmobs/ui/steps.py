# -*- coding: utf-8 -*-
"""步骤指示面板: 让用户随时知道部署进行到哪一步.

- 每个步骤一行: 状态图标 + 标题 + 实时详情;
- 状态: pending(待执行) / running(进行中) / ok(完成) / error(失败) / skip(跳过);
- 底部总进度条按已完成步骤数推进.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

ICONS = {
    "pending": "○",
    "running": "●",
    "error": "✗",
    "ok": "✓",
    "skip": "−",
}

COLORS = {
    "pending": "#888888",
    "running": "#0a6cc9",
    "error": "#c62828",
    "ok": "#1d8a3e",
    "skip": "#999999",
}


class StepPanel(ttk.Frame):
    def __init__(self, master, steps=None, **kwargs):
        super().__init__(master, **kwargs)
        self._rows = {}
        self._steps = []
        self._done = 0
        self.columnconfigure(1, weight=1)
        self._progress = ttk.Progressbar(self, maximum=1, value=0, mode="determinate")
        self._progress.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        self._first_row = 1
        self.set_steps(steps or [])

    # ------------------------------------------------------------ 接口

    def set_steps(self, steps):
        """重建步骤行; steps: [(key, title), ...]."""
        for widget in self.grid_slaves(row=self._first_row):
            widget.destroy()
        self._rows = {}
        self._steps = list(steps)
        self._done = 0
        for index, (key, title) in enumerate(self._steps):
            row = self._first_row + index
            icon = tk.Label(self, text=ICONS["pending"], width=3,
                            fg=COLORS["pending"], font=("Microsoft YaHei UI", 11, "bold"))
            icon.grid(row=row, column=0, sticky="w")
            label = tk.Label(self, text="%d. %s" % (index + 1, title),
                             fg=COLORS["pending"], font=("Microsoft YaHei UI", 10))
            label.grid(row=row, column=1, sticky="w")
            detail = tk.Label(self, text="", fg="#666666",
                              font=("Microsoft YaHei UI", 9), anchor="w")
            detail.grid(row=row, column=2, sticky="ew", padx=(8, 0))
            self.columnconfigure(2, weight=1)
            self._rows[key] = {"icon": icon, "label": label, "detail": detail,
                               "status": "pending"}
        self._progress.configure(maximum=max(1, len(self._steps)), value=0)

    def reset(self):
        self.set_steps(self._steps)

    def set_step_status(self, key, status, message=""):
        row = self._rows.get(key)
        if row is None:
            return
        if status == "ok":
            self._done = min(self._done + 1, len(self._steps))
            self._progress.configure(value=self._done)
        row["status"] = status
        row["icon"].configure(text=ICONS.get(status, "?"), fg=COLORS.get(status, "#000"))
        row["label"].configure(fg=COLORS.get(status, "#000"))
        if message:
            self.set_step_detail(key, message)
        elif status == "running":
            self.set_step_detail(key, "")
        if status == "error":
            row["icon"].configure(fg=COLORS["error"])
            row["label"].configure(fg=COLORS["error"])
        elif status == "skip":
            self.set_step_detail(key, "已跳过")

    def set_step_detail(self, key, message):
        row = self._rows.get(key)
        if row is None:
            return
        text = (message or "")
        if len(text) > 90:
            text = "..." + text[-90:]
        row["detail"].configure(text=text)

    def step_detail(self, key):
        row = self._rows.get(key)
        return row["detail"]["text"] if row else ""

    def is_empty(self):
        return not self._steps
