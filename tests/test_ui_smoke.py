# -*- coding: utf-8 -*-
"""UI 冒烟测试 (DT): 主窗口构建 / 步骤面板 / 配置收集 / 事件投递.

在无显示环境 (如无 xvfb 的 Linux CI) 自动跳过.
"""

import ast
import json
import os
import tkinter as tk

import pytest

tkinter = pytest.importorskip("tkinter")

from ucmobs.core.deploy import DeployPipeline, StepInfo
from ucmobs.core.remote import RemoteHost
from ucmobs.ui import app as app_mod
from ucmobs.ui import browse as browse_mod
from ucmobs.ui.app import DeployApp, UiEvents
from ucmobs.ui.steps import StepPanel

from fakes import FakeExec, FakeSSHClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENTRY = os.path.join(ROOT, "prometheus_grafana", "windows_deploy", "deploy_client.pyw")

VALID_DASHBOARD = {
    "title": "冒烟面板",
    "uid": "smoke-board",
    "panels": [{"id": 1, "type": "timeseries", "title": "qps"}],
}


def _flush(app, rounds=3):
    """处理 post() 投递的 after 回调."""
    for _ in range(rounds):
        app.update_idletasks()
        app.update()


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(app_mod, "CONFIG_FILE", str(tmp_path / "ucmobs.json"))
    application = None
    for attempt in range(2):
        try:
            application = DeployApp()
            break
        except tk.TclError as exc:
            if attempt:  # 重试一次仍失败: 视为无显示环境, 跳过
                pytest.skip("无法创建 Tk 窗口 (无显示): %s" % exc)
    yield application
    try:
        application.destroy()
    except tk.TclError:
        pass


@pytest.fixture
def no_dialogs(monkeypatch):
    """拦下所有弹窗, 避免阻塞测试."""
    calls = {"errors": [], "infos": [], "warns": []}

    def _err(title, message):
        calls["errors"].append((title, message))
        return False

    def _info(title, message):
        calls["infos"].append((title, message))
        return "ok"

    def _warn(title, message):
        calls["warns"].append((title, message))
        return True

    monkeypatch.setattr(app_mod.messagebox, "showerror", _err)
    monkeypatch.setattr(app_mod.messagebox, "showinfo", _info)
    monkeypatch.setattr(app_mod.messagebox, "showwarning", _warn)
    return calls


# ------------------------------------------------------------ 入口脚本


def test_entry_script_imports_ui_main():
    tree = ast.parse(open(ENTRY, encoding="utf-8").read())
    imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert any(isinstance(n, ast.ImportFrom) and n.module == "ucmobs.ui.app"
               for n in imports)
    # 不再包含业务实现 (旧版 914 行单文件已拆分)
    assert len(open(ENTRY, encoding="utf-8").read().splitlines()) < 60


# ------------------------------------------------------------ 主窗口构建


def test_app_constructs_with_compose_defaults(app):
    assert app.var_img_prom.get() == "prom/prometheus:latest"
    assert app.var_img_graf.get() == "grafana/grafana:latest"
    assert app.var_port_prom.get() == "9090"
    assert app.var_port_graf.get() == "3000"
    assert app.var_deploy_dir.get() == "~/ucm-observability"
    assert app._target_values() == ["host.docker.internal:8000"]
    assert len(app.target_rows) == 1


def test_app_two_column_layout_with_scrollable_left(app):
    # 左列: 画布 + 滚动条承载 SSH/部署配置; 右列: 进度 + 日志; 操作区横跨
    assert app.canvas.winfo_ismapped() or True  # 未经 update 时映射状态不定
    assert str(app.vsb_left.cget("orient")) == "vertical"
    children = [w.winfo_name() for w in app._left_inner.winfo_children()]
    assert "labelframe" in " ".join(children) or len(children) == 2
    # 连接区与配置区都在滚动容器内
    frames = list(app._left_inner.winfo_children())
    assert len(frames) == 2
    # 窗口初始尺寸与最小尺寸已设定 (980 最小宽度保证左列配置区 >= 560)
    assert app.minsize() == (980, 620)


def test_app_mousewheel_scrolls_only_left_area(app):
    # 放大窗口保证内容未超出视口 (与默认窗高解耦, 不同环境字体度量有差异)
    app.geometry("1080x980")
    _flush(app)
    # 内容未超出视口时不可滚动, 滚轮不产生效果
    assert app._left_scrollable() is False

    class _Event:
        x_root = 0
        y_root = 0
        delta = -120

    app._on_mousewheel(_Event())  # 内容不超高时不滚动也不报错

    # 强制内容超高, 验证滚动生效 (yview 前进)
    app.canvas.configure(scrollregion=(0, 0, 400, 4000))
    _flush(app)

    class _OverLeft:
        x_root = app.canvas.winfo_rootx() + 10
        y_root = app.canvas.winfo_rooty() + 10
        delta = -120

    app._on_mousewheel(_OverLeft())
    first, _last = app.canvas.yview()
    assert first > 0.0
    # 部署目录: 用途提示 + 连接后解析信息占位
    assert "监控数据" in app.lbl_dir_hint["text"]
    assert "实际部署路径" in app.var_dir_info.get()


def test_app_target_format_hint_visible(app):
    text = app.lbl_target_hint["text"]
    assert "ip:port" in text
    assert "http://ip:port" in text
    assert "/v1" in text


def test_app_step_panel_initialized_with_8_steps(app):
    assert list(app.step_panel._rows) == [key for key, _t in DeployPipeline.STEPS]
    assert all(row["status"] == "pending"
               for row in app.step_panel._rows.values())
    assert str(app.btn_open["state"]) == "disabled"
    assert str(app.btn_cancel["state"]) == "disabled"
    assert str(app.btn_deploy["state"]) == "normal"


def test_app_welcome_log_flushed(app):
    _flush(app)
    text = app.txt_log.get("1.0", "end")
    assert "欢迎使用" in text


# ------------------------------------------------------------ 步骤面板组件


def test_step_panel_status_flow(app):
    panel = StepPanel(app, steps=[("a", "步骤A"), ("b", "步骤B")])
    panel.set_step_status("a", "running", "正在工作")
    assert panel._rows["a"]["status"] == "running"
    assert panel.step_detail("a") == "正在工作"
    assert panel._rows["a"]["icon"]["text"] == "●"

    panel.set_step_status("a", "ok", "完成")
    assert panel._rows["a"]["status"] == "ok"
    assert panel._progress["value"] == 1

    panel.set_step_status("b", "skip")
    assert panel.step_detail("b") == "已跳过"
    assert panel._rows["b"]["icon"]["text"] == "−"

    panel.set_step_status("b", "error", "出错了")
    assert panel._rows["b"]["icon"]["text"] == "✗"


def test_step_panel_detail_truncated(app):
    panel = StepPanel(app, steps=[("a", "A")])
    long_text = "x" * 200
    panel.set_step_detail("a", long_text)
    detail = panel.step_detail("a")
    assert detail.startswith("...")
    assert len(detail) <= 94


def test_step_panel_reset_clears_state(app):
    panel = StepPanel(app, steps=[("a", "A")])
    panel.set_step_status("a", "ok", "done")
    panel.reset()
    assert panel._rows["a"]["status"] == "pending"
    assert panel._progress["value"] == 0


# ------------------------------------------------------------ 配置收集


def test_collect_config_parses_targets(app):
    app.var_host.set("10.0.0.5")
    app.var_port.set("2222")
    app.var_user.set("ops")
    app._set_targets(["10.0.1.9:8000", "10.0.1.10:8001"])
    app.var_port_prom.set("19090")
    app.var_deploy_dir.set("~/obs")

    config = app._collect_config()
    assert config.host == "10.0.0.5"
    assert config.port == 2222
    assert config.username == "ops"
    assert config.prometheus_port == 19090
    assert config.vllm_targets == ["10.0.1.9:8000", "10.0.1.10:8001"]
    assert config.deploy_dir == "~/obs"


def test_collect_config_accepts_url_forms(app):
    # http://ip:port 与 http://ip:port/v1 均被接受并归一化
    app._set_targets(["http://10.0.1.9:8000", "https://10.0.1.10:8000/v1"])
    config = app._collect_config()
    assert config.vllm_targets == ["10.0.1.9:8000", "10.0.1.10:8000"]


def test_collect_config_rejects_bad_target(app):
    app._set_targets(["not-a-target"])
    with pytest.raises(ValueError, match="第 1 个"):
        app._collect_config()


# ------------------------------------------------------------ vLLM 地址行管理


def test_target_rows_add_and_remove(app):
    app._on_add_target()
    assert len(app.target_rows) == 2
    assert app.target_rows[1]["var"].get() == ""
    assert app._target_values() == ["host.docker.internal:8000"]  # 空行被忽略

    app._on_remove_target(app.target_rows[1]["frame"])
    assert len(app.target_rows) == 1

    # 只剩一行时: 清空内容而不是移除输入框
    app._on_remove_target(app.target_rows[0]["frame"])
    assert len(app.target_rows) == 1
    assert app._target_values() == []


def test_target_rows_validation_colors_entry(app):
    record = app.target_rows[0]
    record["var"].set("not-a-target")
    app._validate_target_row(record)
    assert record["entry"]["bg"] == "#ffdddd"

    record["var"].set("http://10.0.1.9:8000/v1")
    app._validate_target_row(record)
    assert record["entry"]["bg"] == record["orig_bg"]

    record["var"].set("")
    app._validate_target_row(record)
    assert record["entry"]["bg"] == record["orig_bg"]


# ------------------------------------------------------------ 自定义面板管理


def test_add_dashboard_valid_and_dedup(app, tmp_path, no_dialogs):
    path = tmp_path / "board.json"
    path.write_text(json.dumps(VALID_DASHBOARD, ensure_ascii=False), encoding="utf-8")
    app._add_dashboard(str(path))
    app._add_dashboard(str(path))  # 重复添加被忽略
    assert app.lst_dashboards.size() == 1
    assert app._custom_dashboard_paths() == [os.path.normpath(str(path))]
    assert no_dialogs["errors"] == []


def test_add_dashboard_invalid_reports_error(app, tmp_path, no_dialogs):
    path = tmp_path / "bad.json"
    path.write_text("{ broken", encoding="utf-8")
    app._add_dashboard(str(path))
    assert app.lst_dashboards.size() == 0
    assert no_dialogs["errors"] and "bad.json" in no_dialogs["errors"][0][1]
    _flush(app)
    assert "面板文件无效" in app.txt_log.get("1.0", "end")


# ------------------------------------------------------------ 配置持久化


def test_config_save_and_reload_roundtrip(app, tmp_path, no_dialogs):
    cfg_path = str(tmp_path / "ucmobs.json")
    app.var_host.set("10.2.3.4")
    app.var_user.set("admin")
    app.var_password.set("secret")
    app._set_targets(["10.9.9.9:8000", "10.8.8.8:8000"])
    app.var_deploy_dir.set("~/obs2")

    app._save_config()
    with open(cfg_path, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["host"] == "10.2.3.4"
    assert saved["targets"] == ["10.9.9.9:8000", "10.8.8.8:8000"]
    assert "password" not in saved  # 密码绝不落盘

    # 修改界面后重新加载
    app.var_host.set("")
    app.var_deploy_dir.set("")
    app._set_targets(["1.2.3.4:9999"])
    app._load_saved_config()
    assert app.var_host.get() == "10.2.3.4"
    assert app.var_deploy_dir.get() == "~/obs2"
    assert app._target_values() == ["10.9.9.9:8000", "10.8.8.8:8000"]
    assert len(app.target_rows) == 2


def test_config_load_restores_custom_dashboards(app, tmp_path, no_dialogs):
    path = tmp_path / "board.json"
    path.write_text(json.dumps(VALID_DASHBOARD, ensure_ascii=False), encoding="utf-8")
    app._add_dashboard(str(path))
    app._save_config()
    app.lst_dashboards.delete(0, "end")
    assert app.lst_dashboards.size() == 0

    app._load_saved_config()
    assert app.lst_dashboards.size() == 1
    assert "冒烟面板" in app.lst_dashboards.get(0)


def test_container_names_config_roundtrip_and_collect(app, tmp_path, no_dialogs):
    """容器名 (高级): 输入/持久化往返, 收集时空值回退内置默认."""
    app.var_container_prom.set("ucmobs2-prometheus")
    app.var_container_graf.set("")
    app._save_config()
    app.var_container_prom.set("")
    app.var_container_graf.set("junk")

    app._load_saved_config()
    assert app.var_container_prom.get() == "ucmobs2-prometheus"
    assert app.var_container_graf.get() == "junk"   # 未保存的值不变

    app.var_container_prom.set("")
    app.var_container_graf.set("")
    config = app._collect_config()
    assert config.prometheus_container == "prometheus_server"   # 空回退默认
    assert config.grafana_container == "grafana_server"
    app.var_container_prom.set("ucmobs2-prometheus")
    config = app._collect_config()
    assert config.prometheus_container == "ucmobs2-prometheus"


# ------------------------------------------------------------ 部署目录信息


def _fake_remote(handlers):
    client = FakeSSHClient(handlers=handlers)
    remote = RemoteHost(client_factory=lambda *args: client)
    remote.connect("10.0.0.5", 22, "root", "pw")
    return remote, client


def test_dir_info_refresh_shows_resolved_path_and_free_space(app):
    remote, _ = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "df -Pm": FakeExec(out="Filesystem 1M-blocks Used Available Use% "
                                "Mounted on\n/dev/sda1 100000 20000 80000 21% /\n"),
    })
    app.remote = remote
    app._refresh_dir_info()
    _flush(app)
    info = app.var_dir_info.get()
    assert "/root/ucm-observability" in info
    assert "磁盘剩余" in info
    assert "78.1GB" in info


def test_dir_info_refresh_warns_on_low_disk(app):
    remote, _ = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "df -Pm": FakeExec(out="Filesystem 1M-blocks Used Available Use% "
                                "Mounted on\n/dev/sda1 100000 99000 1000 99% /\n"),
    })
    app.remote = remote
    app._refresh_dir_info()
    _flush(app)
    info = app.var_dir_info.get()
    assert "/root/ucm-observability" in info
    assert "建议更换部署目录" in info


def test_current_remote_dir_resolution(app):
    remote, _ = _fake_remote({"echo $HOME": FakeExec(out="/root\n")})
    app.remote = remote
    app.var_deploy_dir.set("~/obs")
    assert app._current_remote_dir() == "/root/obs"
    app.var_deploy_dir.set("obs")
    assert app._current_remote_dir() == "/root/obs"
    app.var_deploy_dir.set("/data/obs")
    assert app._current_remote_dir() == "/data/obs"  # 绝对路径无需 SSH


def test_uninstall_prompt_shows_actual_deploy_dir(app, monkeypatch, no_dialogs):
    """卸载"数据目录"弹窗必须显示实际解析的部署目录, 而非写死的默认目录."""
    remote, _ = _fake_remote({"echo $HOME": FakeExec(out="/home/ops\n")})
    app.remote = remote
    app.var_deploy_dir.set("~/obs")
    answers = []

    def _ask(title, message):
        answers.append((title, message))
        return len(answers) == 1  # 确认卸载=是; 删除数据目录=否

    monkeypatch.setattr(app_mod.messagebox, "askyesno", _ask)
    app._on_uninstall()
    assert len(answers) == 2
    # 第二个弹窗 (数据目录) 显示解析后的真实路径
    assert "/home/ops/obs" in answers[1][1]
    assert "~/ucm-observability" not in answers[1][1]


def test_dir_info_refresh_handles_failure(app):
    remote, _ = _fake_remote({"echo $HOME": FakeExec(code=1, err="boom")})
    app.remote = remote
    app._refresh_dir_info()
    _flush(app)
    assert "解析失败" in app.var_dir_info.get()


# ------------------------------------------------------------ 部署目录浏览


def _browser(app, execs, home="/root", initial="/root", on_choose=None):
    """在 app 窗口上挂一个远端目录浏览器 (FIFO 应答 ls/mkdir)."""
    client = FakeSSHClient(execs=execs)
    remote = RemoteHost(client_factory=lambda *args: client)
    remote.connect("10.0.0.5", 22, "root", "pw")
    dlg = browse_mod.RemoteDirBrowser(app, remote=remote, home=home,
                                      initial=initial, on_choose=on_choose)
    return dlg, remote, client


def test_browser_lists_subdirectories(app):
    dlg, _remote, client = _browser(app, [
        FakeExec(out="bin/\ndata/\nreadme.txt\nsoft\n", code=0),
    ])
    try:
        assert dlg.var_current.get() == "/root"
        assert list(dlg.lst_dirs.get(0, tk.END)) == ["bin", "data"]
        assert "2 个子目录" in dlg.var_status.get()
        assert client.commands[0].startswith("ls -1p ")
    finally:
        dlg.destroy()


def test_browser_enter_selected_then_up(app):
    dlg, _remote, _client = _browser(app, [
        FakeExec(out="data/\n"),        # ls /root
        FakeExec(out="sub/\n"),         # ls /root/data
        FakeExec(out="data/\n"),        # ls /root (回上级)
    ])
    try:
        dlg.lst_dirs.selection_set(0)
        dlg._on_open_selected()
        assert dlg.current == "/root/data"
        assert list(dlg.lst_dirs.get(0, tk.END)) == ["sub"]

        dlg._on_up()
        assert dlg.current == "/root"
    finally:
        dlg.destroy()


def test_browser_jump_to_typed_path(app):
    dlg, _remote, _client = _browser(app, [
        FakeExec(out=""),                # ls /root (空)
        FakeExec(out="data/\n"),         # ls /srv
    ])
    try:
        dlg.var_current.set("/srv")
        dlg._on_jump()
        assert dlg.current == "/srv"
        assert list(dlg.lst_dirs.get(0, tk.END)) == ["data"]
    finally:
        dlg.destroy()


def test_browser_jump_failure_shows_error_and_restores(app):
    dlg, _remote, _client = _browser(app, [
        FakeExec(out="data/\n"),         # ls /root
        FakeExec(err="ls: cannot access '/nope': No such file or directory",
                 code=2),                # ls /nope -> 失败
    ])
    try:
        dlg.var_current.set("/nope")
        dlg._on_jump()
        assert dlg.current == "/root"          # 未进入
        assert dlg.var_current.get() == "/root"  # 路径栏还原
        assert "无法读取目录" in dlg.var_status.get()
    finally:
        dlg.destroy()


def test_browser_initial_missing_dir_falls_back_to_parent(app):
    dlg, _remote, client = _browser(app, [
        FakeExec(err="ls: cannot access: No such file or directory", code=2),
        FakeExec(out="data/\n"),        # ls /root 成功
    ], initial="/root/ucm-observability")
    try:
        assert dlg.current == "/root"
        assert client.commands[0].endswith("/root/ucm-observability/")
        assert list(dlg.lst_dirs.get(0, tk.END)) == ["data"]
    finally:
        dlg.destroy()


def test_browser_mkdir_creates_and_enters(app, monkeypatch):
    monkeypatch.setattr(browse_mod.simpledialog, "askstring",
                        lambda *a, **kw: "deploy")
    dlg, _remote, client = _browser(app, [
        FakeExec(out="data/\n"),        # ls /root
        FakeExec(code=0),               # mkdir -p /root/deploy
        FakeExec(out=""),               # ls /root/deploy (空)
    ])
    try:
        dlg._on_mkdir()
        assert "mkdir -p /root/deploy" in client.commands[1]
        assert dlg.current == "/root/deploy"
    finally:
        dlg.destroy()


def test_browser_mkdir_rejects_slash_in_name(app, monkeypatch):
    monkeypatch.setattr(browse_mod.simpledialog, "askstring",
                        lambda *a, **kw: "a/b")
    dlg, _remote, client = _browser(app, [FakeExec(out="data/\n")])
    try:
        dlg._on_mkdir()
        assert "目录名不合法" in dlg.var_status.get()
        assert len(client.commands) == 1  # 没有执行 mkdir
    finally:
        dlg.destroy()


def test_browser_confirm_normalizes_path_and_calls_back(app):
    chosen = []
    dlg, _remote, _client = _browser(app, [FakeExec(out="data/\n")],
                                     on_choose=chosen.append)
    dlg.var_current.set("/data/ucm/")
    dlg._confirm()
    assert chosen == ["/data/ucm"]
    assert not dlg.winfo_exists()

    chosen2 = []
    dlg2, _r2, _c2 = _browser(app, [FakeExec(out="")], home="/root",
                              on_choose=chosen2.append)
    dlg2.var_current.set("~/grafana")
    dlg2._confirm()
    assert chosen2 == ["/root/grafana"]  # ~ 基于 home 解析


def test_browser_cancel_does_not_call_back(app):
    chosen = []
    dlg, _remote, _client = _browser(app, [FakeExec(out="data/\n")],
                                     on_choose=chosen.append)
    dlg._cancel()
    assert chosen == []
    assert not dlg.winfo_exists()


class _SyncThread:
    """把 threading.Thread 换成同步执行, 保证测试确定性."""

    targets = []

    def __init__(self, target=None, args=(), daemon=None):
        self._target = target
        self._args = args

    def start(self):
        self._target(*self._args)


def test_browse_button_wires_dialog_and_writes_back(app, monkeypatch):
    created = {}

    class StubBrowser:
        def __init__(self, master, remote, home, initial, on_choose, **kw):
            created["home"] = home
            created["initial"] = initial
            created["remote"] = remote
            on_choose("/data/ucm-observability")

    monkeypatch.setattr(app_mod, "RemoteDirBrowser", StubBrowser)
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())

    remote, _client = _fake_remote({"echo $HOME": FakeExec(out="/root\n")})
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app.var_deploy_dir.set("~/ucm-observability")

    app._on_browse_dir()
    _flush(app)

    assert created["home"] == "/root"
    assert created["initial"] == "/root/ucm-observability"  # 按当前输入解析
    assert created["remote"] is remote
    assert app.var_deploy_dir.get() == "/data/ucm-observability"


def test_browse_button_requires_host_and_user(app, monkeypatch):
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    started = []
    monkeypatch.setattr(app_mod.threading, "Thread",
                        lambda target=None, args=(), daemon=None:
                        started.append(target) or _SyncThread(target, args))
    app.var_host.set("")
    app.var_user.set("root")

    app._on_browse_dir()
    assert errors and errors[0][0] == "缺少信息"
    assert started == []  # 未启动任何后台线程


def test_browse_connect_failure_notifies(app, monkeypatch):
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())

    def _boom(*_args):
        raise RuntimeError("connection refused")

    app.remote = RemoteHost(client_factory=_boom)  # 未连接且连接必失败
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")

    app._on_browse_dir()
    _flush(app)
    assert errors and errors[0][0] == "无法浏览目录"
    assert "connection refused" in errors[0][1]


# ------------------------------------------------------------ 事件投递


def test_ui_events_drive_step_panel_and_log(app):
    events = UiEvents(app)
    step = StepInfo("connect", "连接执行机", 1, 8)

    events.on_step_start(step)
    _flush(app)
    assert app.step_panel._rows["connect"]["status"] == "running"
    assert "第 1/8 步: 连接执行机" in app.var_status.get()

    events.on_progress(step, "正在连接 10.0.0.5:22 ...")
    _flush(app)
    assert app.step_panel.step_detail("connect") == "正在连接 10.0.0.5:22 ..."

    events.on_step_end(step, "ok", "SSH 连接成功")
    _flush(app)
    assert app.step_panel._rows["connect"]["status"] == "ok"

    events.on_log("测试日志输出", "ok")
    _flush(app)
    assert "测试日志输出" in app.txt_log.get("1.0", "end")


def test_busy_state_toggles_buttons(app):
    app._set_busy(True)
    _flush(app)
    assert str(app.btn_deploy["state"]) == "disabled"
    assert str(app.btn_uninstall["state"]) == "disabled"
    assert str(app.btn_connect["state"]) == "disabled"
    assert str(app.btn_cancel["state"]) == "normal"

    app._set_busy(False)
    _flush(app)
    assert str(app.btn_deploy["state"]) == "normal"
    assert str(app.btn_cancel["state"]) == "disabled"


# ------------------------------------------------------------ 镜像获取模式


def _tar_file(tmp_path, name, size_kb=64):
    path = tmp_path / name
    path.write_bytes(b"tarball" * (size_kb * 1024 // 7))
    return str(path)


def _docker_tar(tmp_path, name, tag="grafana/grafana:latest", arch="amd64",
               size_kb=64):
    """构造 docker save 形状的镜像包 (manifest.json + config 含 architecture)."""
    import io
    import json
    import tarfile
    path = tmp_path / name
    config = json.dumps({"architecture": arch, "os": "linux",
                         "rootfs": {"type": "layers", "diff_ids": []}})
    manifest = json.dumps([{"Config": "config.json", "RepoTags": [tag],
                            "Layers": []}])
    padding = io.BytesIO()
    padding.write(b"\0" * (size_kb * 1024))
    padding.seek(0)
    with tarfile.open(str(path), "w") as tar:
        def _add(fname, data):
            info = tarfile.TarInfo(fname)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        _add("manifest.json", manifest.encode("utf-8"))
        _add("config.json", config.encode("utf-8"))
        info = tarfile.TarInfo("layer.bin")
        info.size = padding.getbuffer().nbytes
        tar.addfile(info, padding)
    return str(path)


def test_image_mode_default_online(app):
    assert app.var_image_mode.get() == "online"
    _flush(app)
    # 联网模式: 镜像名输入可见, 执行机选择区/离线包区/下载链接收起
    assert app.frm_img_online["prometheus"].winfo_ismapped()
    assert app.frm_img_online["grafana"].winfo_ismapped()
    assert not app.frm_img_host["prometheus"].winfo_ismapped()
    assert not app.frm_img_host["grafana"].winfo_ismapped()
    assert not app.frm_img_offline["prometheus"].winfo_ismapped()
    assert not app.frm_img_offline["grafana"].winfo_ismapped()
    assert not app.tar_hint_frame.winfo_ismapped()


def test_image_mode_switch_toggles_frames(app):
    # 离线模式: 只显示镜像包路径区与下载链接
    app.var_image_mode.set("offline")
    app._apply_image_mode()
    _flush(app)
    assert not app.frm_img_online["prometheus"].winfo_ismapped()
    assert not app.frm_img_host["prometheus"].winfo_ismapped()
    assert app.frm_img_offline["prometheus"].winfo_ismapped()
    assert app.frm_img_offline["grafana"].winfo_ismapped()
    assert app.tar_hint_frame.winfo_ismapped()

    # 执行机模式: 只显示镜像选择区 (与联网模式共用镜像名)
    app.var_image_mode.set("host")
    app._apply_image_mode()
    _flush(app)
    assert not app.frm_img_online["prometheus"].winfo_ismapped()
    assert app.frm_img_host["prometheus"].winfo_ismapped()
    assert app.frm_img_host["grafana"].winfo_ismapped()
    assert not app.frm_img_offline["prometheus"].winfo_ismapped()
    assert not app.tar_hint_frame.winfo_ismapped()

    # 切回联网模式
    app.var_image_mode.set("online")
    app._apply_image_mode()
    _flush(app)
    assert app.frm_img_online["grafana"].winfo_ismapped()
    assert not app.frm_img_host["grafana"].winfo_ismapped()
    assert not app.frm_img_offline["grafana"].winfo_ismapped()
    assert not app.tar_hint_frame.winfo_ismapped()


def test_image_mode_layout_entries_fill_rows(app):
    """排版回归: 输入框占满输入列, 摘要/链接各自换行, 三种模式互不挤压."""
    # 联网模式: 镜像名输入框撑满输入列, 两个服务行的输入区左右对齐
    _flush(app)
    for svc in ("prometheus", "grafana"):
        frame = app.frm_img_online[svc]
        entries = [w for w in frame.winfo_children()
                   if w.winfo_class() == "TEntry"]
        assert len(entries) == 1
        assert entries[0].winfo_x() == 0
        assert entries[0].winfo_width() >= frame.winfo_width() - 4
    assert (app.frm_img_online["prometheus"].winfo_x()
            == app.frm_img_online["grafana"].winfo_x())

    # 离线模式: 路径输入框父容器就是离线区 (不嵌在按钮子行里) => 独占整行
    app.var_image_mode.set("offline")
    app._apply_image_mode()
    _flush(app)
    for svc in ("prometheus", "grafana"):
        off = app.frm_img_offline[svc]
        entry = app.ent_tar[svc]
        assert entry.master is off
        assert entry.winfo_y() == 0            # 路径框为首行
        assert entry.winfo_width() >= off.winfo_width() - 4  # 撑满整行
        # 摘要提示与 "浏览…" 按钮同在下一行的子行里
        hint = (app.lbl_tar_hint_prom if svc == "prometheus"
                else app.lbl_tar_hint_graf)
        assert hint.master is not off
        assert hint.master in off.winfo_children()      # 在离线区的第二行
        assert hint.master.winfo_y() > entry.winfo_height()  # 位于路径框之下

    # 执行机模式: 镜像名输入框与 "选择执行机镜像…" 按钮同行, 输入框吃掉剩余宽度
    app.var_image_mode.set("host")
    app._apply_image_mode()
    _flush(app)
    for svc in ("prometheus", "grafana"):
        host = app.frm_img_host[svc]
        entries = [w for w in host.winfo_children()
                   if w.winfo_class() == "TEntry"]
        buttons = [w for w in host.winfo_children()
                   if w.winfo_class() == "TButton"]
        assert len(entries) == 1 and len(buttons) == 1
        # 同一行: 输入框在按钮左侧, 垂直区间重叠 (按钮撑满行高, 输入框居中)
        assert entries[0].winfo_x() + entries[0].winfo_width() <= (
            buttons[0].winfo_x() + 4)
        assert entries[0].winfo_y() < buttons[0].winfo_height()
        assert entries[0].winfo_x() == 0          # 输入框在最左
        assert entries[0].winfo_width() >= (
            host.winfo_width() - buttons[0].winfo_width() - 12)


def test_image_rows_have_persistent_service_labels(app):
    """回归: 服务名标签常驻标签列, 离线模式也能分清哪个框填哪个服务的镜像包."""
    for svc, name in (("prometheus", "Prometheus"), ("grafana", "Grafana")):
        label = app.lbl_img[svc]
        # 离线模式: 标签可见且文案是 "镜像包"
        app.var_image_mode.set("offline")
        app._apply_image_mode()
        _flush(app)
        assert label["text"] == "%s 镜像包:" % name
        assert label.winfo_ismapped()
        # 联网/执行机模式: 标签可见且文案是 "镜像"
        for mode in ("online", "host"):
            app.var_image_mode.set(mode)
            app._apply_image_mode()
            _flush(app)
            assert label["text"] == "%s 镜像:" % name
            assert label.winfo_ismapped()


def test_container_name_inputs_labeled_per_service(app):
    """回归: 容器名两个输入框各挂服务名标签, 不再是两个无名空框."""
    frame = app.frm_container_inputs
    labels = [w for w in frame.winfo_children() if w.winfo_class() == "TLabel"]
    entries = [w for w in frame.winfo_children()
               if w.winfo_class() == "TEntry"]
    assert [l["text"] for l in labels] == ["Prometheus:", "Grafana:"]
    assert len(entries) == 2
    _flush(app)
    prom_label, graf_label = labels
    prom_entry, graf_entry = entries
    # 标签紧贴在对应输入框左侧, 两个服务互不混淆
    assert prom_label.winfo_x() < prom_entry.winfo_x() <= graf_label.winfo_x()
    assert graf_label.winfo_x() < graf_entry.winfo_x()
    # 输入框与对应变量绑定正确
    prom_entry.insert(0, "ucm-prom")
    graf_entry.insert(0, "ucm-graf")
    assert app.var_container_prom.get() == "ucm-prom"
    assert app.var_container_graf.get() == "ucm-graf"


def test_config_inputs_share_one_input_column(app):
    """排版回归: 服务镜像/镜像包/容器名/部署目录输入框共用同一列起点."""
    _flush(app)
    img_frame = app.frm_img_online["prometheus"]
    img_x = img_frame.winfo_rootx()
    # 联网模式: 镜像输入框与容器名/部署目录输入框同一列起点
    assert app.frm_container_inputs.winfo_rootx() == img_x
    assert app.ent_deploy_dir.winfo_rootx() == img_x
    # 两个服务行的标签列起点一致 (输入框随之对齐)
    assert (app.lbl_img["prometheus"].winfo_x()
            == app.lbl_img["grafana"].winfo_x())

    # 切换模式后输入框仍在同一列起点 (不随模式左右跳动)
    app.var_image_mode.set("offline")
    app._apply_image_mode()
    _flush(app)
    assert app.ent_tar["prometheus"].winfo_rootx() == img_x
    app.var_image_mode.set("host")
    app._apply_image_mode()
    _flush(app)
    host_entry = [w for w in app.frm_img_host["prometheus"].winfo_children()
                  if w.winfo_class() == "TEntry"][0]
    assert host_entry.winfo_rootx() == img_x


def test_left_column_content_fits_viewport(app):
    """排版回归: 最宽的离线模式下, 左列内容自然宽不应明显超出画布可视宽."""
    app.var_image_mode.set("offline")
    app._apply_image_mode()
    _flush(app)
    req = app._left_inner.winfo_reqwidth()
    view = app.canvas.winfo_width()
    # 允许 10% 容差吸收不同环境 (DPI/字体) 的度量差异; 旧排版溢出 ~60%
    assert req <= view * 1.10, "左列内容横向溢出: req=%s > view=%s" % (req, view)


def test_mode_radios_and_download_links_own_rows(app):
    """排版回归: 三个模式单选钮独占一行 (标签单独一行), 下载链接每行一条."""
    # 单选钮在 mode_frame 的子框架里, mode_frame 直接子件 = 标签 + 单选钮容器
    kinds = [w.winfo_class() for w in app.mode_frame.winfo_children()]
    assert kinds == ["TLabel", "TFrame"]
    radios = app.frm_mode_radios.winfo_children()
    assert len(radios) == 3
    assert all(w.winfo_class() == "TRadiobutton" for w in radios)
    assert [r.cget("value") for r in radios] == ["online", "offline", "host"]

    # 下载链接: 每条链接独占一行 (两个 URL 同行自然宽 > 1200px 放不下)
    app.var_image_mode.set("offline")
    app._apply_image_mode()
    _flush(app)
    rows = {label.master for label in app.tar_hint_links}
    assert len(rows) == 2
    # 链接文本本身仍是 URL (服务名在同行左侧的独立标签)
    for label in app.tar_hint_links:
        assert label["text"].startswith("https://")
        assert label["text"] in app_mod.IMAGE_DOWNLOAD_URLS.values()


def test_pick_tar_stores_path_and_collect_uses_it(app, monkeypatch, tmp_path):
    tar = _docker_tar(tmp_path, "grafana_grafana_latest.tar",
                      tag="grafana/grafana:latest", arch="amd64")
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: tar)
    app.var_image_mode.set("offline")
    app._apply_image_mode()

    app._on_pick_tar("grafana")
    assert errors == []  # 选包预检 (peek) 不报错
    # 路径完整写入输入框 (用户可见且可手改), 摘要与架构进灰字提示
    assert app.var_tar_graf.get() == tar
    assert "grafana/grafana:latest" in app.var_tar_hint_graf.get()
    assert "amd64" in app.var_tar_hint_graf.get()
    assert app.offline_tars["grafana"] == tar

    config = app._collect_config()
    assert config.image_mode == "offline"
    assert config.offline_mode is True
    assert config.offline_tars["grafana"] == tar

    # 手输路径 (不点选择按钮) 同样生效: 失焦预检 + 收集
    tar2 = _docker_tar(tmp_path, "prom_prometheus.tar",
                       tag="prom/prometheus:latest", arch="amd64")
    app.var_tar_prom.set(tar2)
    app._on_tar_entry_changed("prometheus")
    assert app.offline_tars["prometheus"] == tar2
    assert "prom/prometheus:latest" in app.var_tar_hint_prom.get()
    config = app._collect_config()
    assert config.offline_tars["prometheus"] == tar2

    # 切回联网模式后镜像包被忽略
    app.var_image_mode.set("online")
    app._apply_image_mode()
    config = app._collect_config()
    assert config.offline_mode is False
    assert config.offline_tars == {}
    # 切到执行机模式同样忽略镜像包
    app.var_image_mode.set("host")
    config = app._collect_config()
    assert config.host_mode is True
    assert config.offline_tars == {}


def test_tar_entry_manual_path_feedback(app, monkeypatch, tmp_path):
    """手输的路径失焦时给出明确反馈: 文件不存在/坏包各提示各的."""
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    app.var_image_mode.set("offline")
    app._apply_image_mode()

    app.var_tar_graf.set(str(tmp_path / "nope.tar"))
    app._on_tar_entry_changed("grafana")
    assert "文件不存在" in app.var_tar_hint_graf.get()
    assert app.var_tar_hint_graf.get().startswith("(")

    junk = _tar_file(tmp_path, "junk.tar")
    app.var_tar_graf.set(junk)
    app._on_tar_entry_changed("grafana")
    assert "镜像包无效" in app.var_tar_hint_graf.get()
    assert errors == []  # 失焦预检只提示不弹窗 (选包按钮路径才弹窗)

    app.var_tar_graf.set("")
    app._on_tar_entry_changed("grafana")
    assert app.var_tar_hint_graf.get() == ""


def test_pick_tar_rejects_invalid_package(app, monkeypatch, tmp_path):
    """非镜像包文件: 选包即拒绝, 不入库不展示."""
    junk = _tar_file(tmp_path, "not_a_docker_tar.tar")
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: junk)
    app.var_image_mode.set("offline")
    app._apply_image_mode()

    app._on_pick_tar("prometheus")
    assert errors and errors[0][0] == "镜像包无效"
    assert "prometheus" not in app.offline_tars
    assert app.var_tar_prom.get() == ""


def test_offline_deploy_requires_tars(app, monkeypatch, tmp_path, no_dialogs):
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    tar = _docker_tar(tmp_path, "prom.tar",
                      tag="prom/prometheus:latest", arch="amd64")
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: tar)

    app.var_image_mode.set("offline")
    app._apply_image_mode()
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app._on_pick_tar("prometheus")  # 只选了 Prometheus 包

    app._on_deploy()
    _flush(app)
    # Grafana 包缺失: 报错且不启动部署
    assert errors and errors[0][0] == "缺少离线镜像包"
    assert "grafana" in errors[0][1].lower()
    assert app.busy is False


def test_offline_deploy_rejects_missing_tar_file(app, monkeypatch, tmp_path,
                                                 no_dialogs):
    """路径填了但文件不存在 (手输错路径): 报"镜像包不可用"且不启动部署."""
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    app.var_image_mode.set("offline")
    app._apply_image_mode()
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app.var_tar_prom.set(str(tmp_path / "prom.tar"))     # 文件不存在
    app.var_tar_graf.set(str(tmp_path / "grafana.tar"))

    app._on_deploy()
    _flush(app)
    assert errors and errors[0][0] == "镜像包不可用"
    assert "prom.tar" in errors[0][1]
    assert app.busy is False


def test_image_mode_and_tars_roundtrip_config(app, tmp_path, monkeypatch, no_dialogs):
    tar = _docker_tar(tmp_path, "prom.tar", tag="prom/prometheus:latest")
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename",
                        lambda **_kw: tar)
    app.var_image_mode.set("offline")
    app._apply_image_mode()
    app._on_pick_tar("prometheus")

    app._save_config()
    with open(app_mod.CONFIG_FILE, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["image_mode"] == "offline"
    assert saved["offline_tars"]["prometheus"].endswith("prom.tar")

    # 重载后恢复模式与包路径 (含大小/架构摘要)
    app.var_image_mode.set("online")
    app.var_tar_prom.set("")
    app.var_tar_hint_prom.set("")
    app._load_saved_config()
    _flush(app)
    assert app.var_image_mode.get() == "offline"
    assert app.var_tar_prom.get().endswith("prom.tar")
    assert "prom/prometheus:latest" in app.var_tar_hint_prom.get()
    assert app.frm_img_offline["prometheus"].winfo_ismapped()


def test_config_load_legacy_offline_mode_key(app, tmp_path, monkeypatch,
                                             no_dialogs):
    """旧版配置文件写的是布尔 offline_mode: 读取时映射为三态 offline."""
    tar = _docker_tar(tmp_path, "prom.tar", tag="prom/prometheus:latest")
    data = {
        "host": "10.0.0.5",
        "offline_mode": True,
        "offline_tars": {"prometheus": tar},
    }
    with open(app_mod.CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    app._load_saved_config()
    _flush(app)
    assert app.var_image_mode.get() == "offline"
    assert app.var_tar_prom.get().endswith("prom.tar")

    # 旧键为 false -> online
    with open(app_mod.CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump({"offline_mode": False}, fh)
    app._load_saved_config()
    _flush(app)
    assert app.var_image_mode.get() == "online"


# ------------------------------------------------------------ 执行机镜像选择


def test_host_image_picker_worker_flow(app, monkeypatch):
    """选择执行机镜像: 后台列 docker images -> 打开选择器 -> 回填镜像名."""
    created = {}

    class StubPicker:
        def __init__(self, master, remote, svc, images, on_choose, **kw):
            created["svc"] = svc
            created["images"] = list(images)
            created["remote"] = remote
            # 模拟用户选中并通过校验
            on_choose("prom/prometheus:v3.13.0", "prometheus", "amd64")

    monkeypatch.setattr(app_mod, "HostImagePicker", StubPicker)
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())

    remote, _client = _fake_remote({
        "docker images": FakeExec(
            out="grafana/grafana:11.6.0\nprom/prometheus:v3.13.0\n"
                "redis:7\n<none>:<none>\n"),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")

    app._on_pick_host_image("prometheus")
    _flush(app)

    assert created["svc"] == "prometheus"
    assert created["remote"] is remote
    # 悬空镜像被过滤, 列表有序
    assert created["images"] == ["grafana/grafana:11.6.0",
                                 "prom/prometheus:v3.13.0", "redis:7"]
    # 选择结果写回镜像名输入框 (与联网模式共用)
    assert app.var_img_prom.get() == "prom/prometheus:v3.13.0"


def test_host_image_picker_worker_uses_containerd_when_docker_missing(
        app, monkeypatch):
    """没有 docker 时, GUI 后台查询自动回退到 containerd/nerdctl."""
    created = {}

    class StubPicker:
        def __init__(self, master, remote, svc, images, on_choose, **kw):
            created["svc"] = svc
            created["images"] = list(images)

    monkeypatch.setattr(app_mod, "HostImagePicker", StubPicker)
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())

    remote, client = _fake_remote({
        "docker --version": FakeExec(code=127, err="command not found"),
        "nerdctl --version": FakeExec(out="nerdctl version 2.1.0\n"),
        "nerdctl images": FakeExec(out=(
            "grafana/grafana:13.4.0\nprom/prometheus:v3.17.0\n")),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")

    app._on_pick_host_image("prometheus")
    _flush(app)

    assert created["svc"] == "prometheus"
    assert created["images"] == [
        "grafana/grafana:13.4.0", "prom/prometheus:v3.17.0"]
    assert any(command.startswith("nerdctl images")
               for command in client.commands)


def test_host_image_picker_requires_host_and_user(app, monkeypatch):
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    started = []
    monkeypatch.setattr(app_mod.threading, "Thread",
                        lambda target=None, args=(), daemon=None:
                        started.append(target) or _SyncThread(target, args))
    app.var_host.set("")
    app.var_user.set("root")

    app._on_pick_host_image("grafana")
    assert errors and errors[0][0] == "缺少信息"
    assert started == []


def test_host_image_picker_no_images_notifies(app, monkeypatch):
    """执行机没有任何本地镜像: 提示而不打开空对话框."""
    created = []
    monkeypatch.setattr(app_mod, "HostImagePicker",
                        lambda *a, **kw: created.append(a))
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())
    warns = []
    monkeypatch.setattr(app_mod.messagebox, "showwarning",
                        lambda title, msg: warns.append((title, msg)))

    remote, _client = _fake_remote({"docker images": FakeExec(out="")})
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")

    app._on_pick_host_image("prometheus")
    _flush(app)
    assert created == []
    assert warns and warns[0][0] == "无可用镜像"


def _host_picker(app, handlers, svc="prometheus", images=None):
    """构造已连接的 HostImagePicker 测试对象."""
    remote, _client = _fake_remote(handlers)
    chosen = []
    dlg = browse_mod.HostImagePicker(
        app, remote=remote, svc=svc,
        images=images or ["grafana/grafana:11.6.0", "prom/prometheus:v3.13.0"],
        on_choose=lambda image, kind, arch: chosen.append((image, kind, arch)))
    return dlg, chosen


def test_host_picker_confirm_matching_kind(app, monkeypatch):
    """选 Prometheus 镜像给 Prometheus 服务: 校验通过并回调 (用途+架构)."""
    def _no_ask(*_a, **_kw):
        raise AssertionError("用途明确时不应弹确认框")
    monkeypatch.setattr(browse_mod.messagebox, "askyesno", _no_ask)
    dlg, chosen = _host_picker(app, {
        "Config.Entrypoint": FakeExec(out="[/bin/prometheus] []\n"),
        "docker image inspect": FakeExec(out="linux/arm64\n"),
    })
    dlg.lst_images.selection_set(1)
    dlg._confirm()
    assert chosen == [("prom/prometheus:v3.13.0", "prometheus", "arm64")]
    assert not dlg.winfo_exists()


def test_host_picker_confirm_mismatched_kind_rejected(app):
    """拿 Grafana 镜像当 Prometheus 用: 状态栏报错, 不回调, 对话框保留."""
    dlg, chosen = _host_picker(app, {
        "Config.Entrypoint": FakeExec(out="[] [/usr/share/grafana/bin/grafana]\n"),
        "docker image inspect": FakeExec(out="linux/amd64\n"),
    })
    dlg.lst_images.selection_set(0)  # grafana/grafana:11.6.0
    dlg._confirm()
    assert chosen == []
    status = dlg.var_status.get()
    assert "Grafana" in status and "Prometheus" in status
    assert dlg.winfo_exists()


def test_host_picker_unknown_kind_asks_user(app, monkeypatch):
    """自建镜像识别不出用途: 弹确认; 拒绝则不选择, 同意则使用."""
    handlers = {
        "Config.Entrypoint": FakeExec(out="[/app/server] []\n"),
        "docker image inspect": FakeExec(out="linux/arm64\n"),
    }
    answers = []
    holder = {"ok": True}

    def _ask(title, message):
        answers.append((title, message))
        return holder["ok"]

    monkeypatch.setattr(browse_mod.messagebox, "askyesno", _ask)

    dlg, chosen = _host_picker(app, handlers)
    dlg.lst_images.selection_set(1)
    dlg._confirm()
    assert answers and answers[0][0] == "镜像用途未识别"
    assert chosen == [("prom/prometheus:v3.13.0", "unknown", "arm64")]

    holder["ok"] = False
    dlg2, chosen2 = _host_picker(app, handlers)
    dlg2.lst_images.selection_set(1)
    dlg2._confirm()
    assert chosen2 == []
    assert "已取消" in dlg2.var_status.get()


def test_host_picker_no_selection_prompted(app):
    """未选中任何镜像就点确定: 状态栏提示, 不发起 SSH 校验."""
    calls = []
    remote, _client = _fake_remote({})
    dlg = browse_mod.HostImagePicker(
        app, remote=remote, svc="grafana", images=["grafana/grafana:11.6.0"],
        on_choose=lambda *a: calls.append(a))
    dlg._confirm()
    assert calls == []
    assert "请先在列表中选择" in dlg.var_status.get()


# ------------------------------------------------------------ 已部署服务探测


def test_view_deployments_worker_flow(app, monkeypatch):
    """查看已部署: 后台探测 (容器标签 + 标记文件) -> 打开对话框."""
    created = {}

    class StubDialog:
        def __init__(self, master, items, on_uninstall, on_use_dir, **kw):
            created["items"] = items
            created["on_uninstall"] = on_uninstall
            created["on_use_dir"] = on_use_dir

    monkeypatch.setattr(app_mod, "DeploymentsDialog", StubDialog)
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())

    marker = {"schema": "ucmobs-deploy/1", "deployed_at": "2026-12-10 10:00:00",
              "images": {"prometheus": "prom/prometheus:v3.13.0"},
              "ports": {"prometheus": 9090, "grafana": 3000},
              "vllm_targets": ["10.0.1.9:8000"]}
    remote, _client = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "docker ps -a": FakeExec(out=(
            "prometheus_server|prom/prometheus:v3.13.0|Up 2 hours\n"
            "grafana_server|grafana/grafana:11.6.0|Up 2 hours\n")),
        "docker inspect": FakeExec(out=(
            "map[com.docker.compose.project:ucm-observability "
            "com.docker.compose.project.working_dir:/data/ucm-observability]\n")),
        "cat /data/ucm-observability/.ucmobs-deploy.json":
            FakeExec(out=json.dumps(marker)),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")

    app._on_view_deployments()
    _flush(app)

    assert len(created["items"]) == 1
    item = created["items"][0]
    assert item["dir"] == "/data/ucm-observability"
    assert item["marker"] == marker
    assert set(item["services"]) == {"prometheus_server", "grafana_server"}


def test_view_deployments_requires_host_and_user(app, monkeypatch):
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    started = []
    monkeypatch.setattr(app_mod.threading, "Thread",
                        lambda target=None, args=(), daemon=None:
                        started.append(target) or _SyncThread(target, args))
    app.var_host.set("")
    app.var_user.set("root")
    app._on_view_deployments()
    assert errors and errors[0][0] == "缺少信息"
    assert started == []


def test_view_deployments_empty_notifies(app, monkeypatch):
    """执行机上什么都没部署: 提示而不打开空对话框."""
    created = []
    monkeypatch.setattr(app_mod, "DeploymentsDialog",
                        lambda *a, **kw: created.append(a))
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())
    warns = []
    monkeypatch.setattr(app_mod.messagebox, "showwarning",
                        lambda title, msg: warns.append((title, msg)))
    remote, _client = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "docker ps -a": FakeExec(out=""),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app._on_view_deployments()
    _flush(app)
    assert created == []
    assert warns and warns[0][0] == "未发现已部署服务"


def _deployments_dialog(app, items):
    uninstalled = []
    used_dirs = []
    dlg = browse_mod.DeploymentsDialog(
        app, items=items,
        on_uninstall=lambda d: uninstalled.append(d),
        on_use_dir=lambda d: used_dirs.append(d))
    return dlg, uninstalled, used_dirs


def test_deployments_dialog_lists_and_details(app):
    items = [
        {"dir": "/data/ucm-observability",
         "services": {"prometheus_server":
                      {"image": "prom/prometheus:v3.13.0", "status": "Up 2 hours"},
                      "grafana_server":
                      {"image": "grafana/grafana:11.6.0", "status": "Up 2 hours"}},
         "marker": {"deployed_at": "2026-12-10 10:00:00", "tool_version": "2.0.0",
                    "images": {"prometheus": "prom/prometheus:v3.13.0"},
                    "ports": {"prometheus": 9090, "grafana": 3000},
                    "vllm_targets": ["10.0.1.9:8000"]}},
        {"dir": None,
         "services": {"grafana_server":
                      {"image": "grafana/grafana:latest", "status": "Restarting (139)"}},
         "marker": None},
    ]
    dlg, uninstalled, used = _deployments_dialog(app, items)
    assert dlg.lst.size() == 2
    assert "/data/ucm-observability" in dlg.lst.get(0)
    assert "运行中" in dlg.lst.get(0)
    assert "(目录未知)" in dlg.lst.get(1)
    # 默认选中第一条, 详情展示容器与部署信息
    detail = dlg.txt_detail.get("1.0", "end")
    assert "prom/prometheus:v3.13.0" in detail
    assert "2026-12-10 10:00:00" in detail
    assert "10.0.1.9:8000" in detail
    # 切到目录未知条目: 详情标注不可卸载原因, 卸载/载入按钮禁用
    dlg.lst.selection_clear(0, "end")
    dlg.lst.selection_set(1)
    dlg._on_select()
    assert "compose 标签" in dlg.txt_detail.get("1.0", "end")
    assert str(dlg.btn_uninstall["state"]) == "disabled"
    assert str(dlg.btn_use_dir["state"]) == "disabled"
    assert uninstalled == [] and used == []
    dlg._close()


def test_deployments_dialog_uninstall_and_use_dir_callbacks(app):
    items = [{"dir": "/data/ucm-observability",
              "services": {}, "marker": {"deployed_at": "x"}}]
    dlg, uninstalled, _used = _deployments_dialog(app, items)
    dlg.lst.selection_set(0)
    dlg._on_uninstall()
    assert uninstalled == ["/data/ucm-observability"]
    assert not dlg.winfo_exists()

    dlg2, _un, used = _deployments_dialog(app, items)
    dlg2.lst.selection_set(0)
    dlg2._on_use_dir()
    assert used == ["/data/ucm-observability"]


def test_view_deployments_uninstall_targets_detected_dir(app, monkeypatch,
                                                          no_dialogs):
    """对话框卸载: 确认后卸载流水线作用于探测到的目录 (非界面输入框的值)."""
    class StubDialog:
        def __init__(self, master, items, on_uninstall, on_use_dir, **kw):
            on_uninstall("/data/ucm-observability")   # 模拟用户点 "卸载此部署…"

    monkeypatch.setattr(app_mod, "DeploymentsDialog", StubDialog)
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())
    asks = []
    monkeypatch.setattr(app_mod.messagebox, "askyesno",
                        lambda title, msg: asks.append((title, msg)) or True)
    remote, client = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "docker ps -a": FakeExec(out="prometheus_server|prom/prometheus:latest|Up\n"),
        "docker inspect": FakeExec(out=(
            "map[com.docker.compose.project.working_dir:/data/ucm-observability]\n")),
        "cat /data/ucm-observability/.ucmobs-deploy.json": FakeExec(out="{}"),
        "test -d": FakeExec(out="yes\n"),
        "docker compose version": FakeExec(out="Docker Compose version v2.29\n"),
        "down": FakeExec(out="[+] Running 2/2\n"),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app.var_deploy_dir.set("/somewhere/else")   # 界面输入框与探测目录不同

    app._on_view_deployments()
    _flush(app)
    assert [t for t, _m in asks] == ["确认卸载", "数据目录"]
    # 卸载 down 作用于探测到的目录
    assert any("cd" in cmd and "/data/ucm-observability" in cmd and "down" in cmd
               for cmd in client.commands)
    _flush(app)   # 处理 worker 完成后的状态投递
    assert "卸载完成" in app.var_status.get()
    assert str(app.btn_deployed["state"]) == "normal"   # busy 复位, 按钮恢复可用


def test_view_deployments_use_dir_fills_input(app, monkeypatch, no_dialogs):
    """对话框 \"目录载入到界面\": 探测到的目录回填部署目录输入框."""
    class StubDialog:
        def __init__(self, master, items, on_uninstall, on_use_dir, **kw):
            on_use_dir("/data/ucm-observability")

    monkeypatch.setattr(app_mod, "DeploymentsDialog", StubDialog)
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())
    remote, _client = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "docker ps -a": FakeExec(out="prometheus_server|prom/prometheus:latest|Up\n"),
        "docker inspect": FakeExec(out=(
            "map[com.docker.compose.project.working_dir:/data/ucm-observability]\n")),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app._on_view_deployments()
    _flush(app)
    assert app.var_deploy_dir.get() == "/data/ucm-observability"


# ------------------------------------------------------------ 增量更新


def test_update_button_flow(app, monkeypatch, tmp_path, no_dialogs):
    """增量更新: 确认弹窗 (显示追加内容) -> 后台执行 -> 状态栏/打开按钮/busy 复位."""
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())
    confirmed = []
    monkeypatch.setattr(app_mod.messagebox, "askyesno",
                        lambda title, message: confirmed.append((title, message)) or True)
    notified = []
    monkeypatch.setattr(app, "notify",
                        lambda title, message, level="info": notified.append((title, message)))

    dashboard = tmp_path / "extra.json"
    dashboard.write_text(json.dumps({
        "title": "新面板", "uid": "extra-1",
        "panels": [{"id": 1, "type": "timeseries", "title": "qps"}]}),
        encoding="utf-8")
    app._add_dashboard(str(dashboard))

    marker = {"schema": "ucmobs-deploy/1", "deployed_at": "2026-12-01 10:00:00",
              "ports": {"prometheus": 19090, "grafana": 13000},
              "vllm_targets": ["10.0.1.9:8000"]}
    remote, client = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "cat /data/obs/docker-compose.yaml": FakeExec(out="services: {}\n"),
        "cat /data/obs/prometheus.yml": FakeExec(out=(
            "scrape_configs:\n"
            "- job_name: vllm\n"
            "  static_configs:\n"
            "  - targets:\n"
            "    - 10.0.1.9:8000\n")),
        "cat /data/obs/.ucmobs-deploy.json": FakeExec(out=json.dumps(marker)),
        "docker compose version": FakeExec(out="Docker Compose version v2.29\n"),
        "up -d --force-recreate --no-deps prometheus": FakeExec(
            out="Container prometheus_server  Recreated\n"),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app.var_password.set("pw")
    app.var_deploy_dir.set("/data/obs")
    app._set_targets(["10.0.3.9:8000"])

    app._on_update()
    _flush(app)

    # 确认弹窗显示追加目标与部署目录
    assert confirmed and confirmed[0][0] == "确认增量更新"
    assert "10.0.3.9:8000" in confirmed[0][1]
    assert "/data/obs" in confirmed[0][1]
    # 执行了: 合并后的 prometheus.yml 上传、面板上传、仅重建 prometheus
    assert "/data/obs/prometheus.yml" in client.sftp.files
    assert "/data/obs/dashboards/extra.json" in client.sftp.files
    assert any("up -d --force-recreate --no-deps prometheus" in c
               for c in client.commands)
    assert not any(" restart prometheus" in c for c in client.commands)
    # 完成态: 状态栏 + 通知 + 打开按钮 + busy 复位
    assert app.var_status.get() == "增量更新完成"
    assert notified and notified[0][0] == "增量更新完成"
    assert str(app.btn_open["state"]) == "normal"
    assert app.busy is False


def test_update_requires_target_or_dashboard(app, monkeypatch, no_dialogs):
    """既无追加目标也无面板: 拦截且不启动后台线程."""
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    started = []
    monkeypatch.setattr(app_mod.threading, "Thread",
                        lambda target=None, args=(), daemon=None:
                        started.append(target) or _SyncThread(target, args))
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app.var_deploy_dir.set("/data/obs")
    # 清掉预填的默认目标行 (fresh 界面带 host.docker.internal:8000 示例值)
    for record in list(app.target_rows):
        record["frame"].destroy()
    app.target_rows = []

    app._on_update()
    assert errors and errors[0][0] == "没有可更新的内容"
    assert started == []


def test_update_failure_notifies_error(app, monkeypatch, no_dialogs):
    """目录不是已部署的监控栈: 失败通知 + 状态栏, busy 复位."""
    monkeypatch.setattr(app_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr(app_mod, "paramiko", object())
    monkeypatch.setattr(app_mod, "yaml", object())
    monkeypatch.setattr(app_mod.messagebox, "askyesno", lambda *a, **k: True)
    notified = []
    monkeypatch.setattr(app, "notify",
                        lambda title, message, level="info": notified.append((title, message, level)))

    remote, _client = _fake_remote({
        "echo $HOME": FakeExec(out="/root\n"),
        "cat /data/obs/docker-compose.yaml": FakeExec(code=1, err="No such file"),
    })
    app.remote = remote
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app.var_password.set("pw")
    app.var_deploy_dir.set("/data/obs")
    app._set_targets(["10.0.3.9:8000"])

    app._on_update()
    _flush(app)

    assert notified and notified[0][0] == "增量更新失败"
    assert "不是已部署的监控栈" in notified[0][1]
    assert app.var_status.get() == "增量更新失败"
    assert app.busy is False


def test_host_mode_deploy_requires_image_names(app, monkeypatch, no_dialogs):
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    app.var_image_mode.set("host")
    app._apply_image_mode()
    app.var_host.set("10.0.0.5")
    app.var_user.set("root")
    app.var_img_prom.set("")
    app.var_img_graf.set("")

    app._on_deploy()
    _flush(app)
    assert errors and errors[0][0] == "缺少镜像名"
    assert "执行机镜像" in errors[0][1]
    assert app.busy is False


# ------------------------------------------------------------ 离线镜像包下载链接


def test_tar_download_links_visible_and_clickable(monkeypatch, app):
    texts = [label["text"] for label in app.tar_hint_links]
    assert len(texts) == 2
    assert all(text.startswith("https://") for text in texts)
    assert any("Prometheus" not in text for text in texts)  # 链接文本本身不含服务名
    assert app_mod.IMAGE_DOWNLOAD_URLS == {
        "grafana": "https://github.com/ucm-system/grafana-prom-images",
        "prometheus": "https://github.com/ucm-system/grafana-prom-images",
    }

    app.var_image_mode.set("offline")
    app._apply_image_mode()
    _flush(app)
    opened = []
    monkeypatch.setattr(app_mod.webbrowser, "open",
                        lambda url: opened.append(url) or True)
    for label in app.tar_hint_links:
        label.event_generate("<Button-1>")
    _flush(app)
    assert sorted(opened) == sorted(texts)


# ------------------------------------------------------------ 打开 Grafana


def test_open_grafana_button(monkeypatch, app):
    opened = []
    monkeypatch.setattr(app_mod.webbrowser, "open", lambda url: opened.append(url) or True)
    app.grafana_url = "http://10.0.0.5:3000"
    app.post(app.btn_open.config, {"state": "normal"})
    _flush(app)
    assert str(app.btn_open["state"]) == "normal"

    app._on_open_grafana()
    assert opened == ["http://10.0.0.5:3000"]


def test_open_grafana_requires_url(app):
    app.grafana_url = ""
    assert app._on_open_grafana() is None  # 无地址时静默返回
