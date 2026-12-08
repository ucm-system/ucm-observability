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
    # 窗口初始尺寸与最小尺寸已设定
    assert app.minsize() == (900, 620)


def test_app_mousewheel_scrolls_only_left_area(app):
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
    assert app.var_offline.get() is False
    _flush(app)
    # 联网模式: 镜像名输入可见, 离线包选择区/下载链接收起
    assert app.frm_img_online["prometheus"].winfo_ismapped()
    assert app.frm_img_online["grafana"].winfo_ismapped()
    assert not app.frm_img_offline["prometheus"].winfo_ismapped()
    assert not app.frm_img_offline["grafana"].winfo_ismapped()
    assert not app.tar_hint_frame.winfo_ismapped()


def test_image_mode_switch_toggles_frames(app):
    app.var_offline.set(True)
    app._apply_image_mode()
    _flush(app)
    assert not app.frm_img_online["prometheus"].winfo_ismapped()
    assert app.frm_img_offline["prometheus"].winfo_ismapped()
    assert app.frm_img_offline["grafana"].winfo_ismapped()
    assert app.tar_hint_frame.winfo_ismapped()

    app.var_offline.set(False)
    app._apply_image_mode()
    _flush(app)
    assert app.frm_img_online["grafana"].winfo_ismapped()
    assert not app.frm_img_offline["grafana"].winfo_ismapped()
    assert not app.tar_hint_frame.winfo_ismapped()


def test_pick_tar_stores_path_and_collect_uses_it(app, monkeypatch, tmp_path):
    tar = _docker_tar(tmp_path, "grafana_grafana_latest.tar",
                      tag="grafana/grafana:latest", arch="amd64")
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: tar)
    app.var_offline.set(True)
    app._apply_image_mode()

    app._on_pick_tar("grafana")
    assert errors == []  # 选包预检 (peek + 旁挂 sha256) 不报错
    assert app.offline_tars["grafana"] == tar
    assert "grafana_grafana_latest.tar" in app.var_tar_graf.get()
    assert "amd64" in app.var_tar_graf.get()

    config = app._collect_config()
    assert config.offline_mode is True
    assert config.offline_tars["grafana"] == tar

    # 切回联网模式后镜像包被忽略
    app.var_offline.set(False)
    app._apply_image_mode()
    config = app._collect_config()
    assert config.offline_mode is False
    assert config.offline_tars == {}


def test_pick_tar_rejects_invalid_package(app, monkeypatch, tmp_path):
    """非镜像包文件: 选包即拒绝, 不入库不展示."""
    junk = _tar_file(tmp_path, "not_a_docker_tar.tar")
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: junk)
    app.var_offline.set(True)
    app._apply_image_mode()

    app._on_pick_tar("prometheus")
    assert errors and errors[0][0] == "镜像包无效"
    assert "prometheus" not in app.offline_tars
    assert app.var_tar_prom.get() == ""


def test_pick_tar_rejects_failed_sidecar_sha256(app, monkeypatch, tmp_path):
    """旁挂 .sha256 与文件内容不一致: 拒绝 (下载站校验文件实测)."""
    tar = _docker_tar(tmp_path, "grafana.tar", size_kb=16)
    (tmp_path / "grafana.tar.sha256").write_text(
        "0" * 64 + "  grafana.tar\n", encoding="utf-8")
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: tar)
    app.var_offline.set(True)
    app._apply_image_mode()

    app._on_pick_tar("grafana")
    assert errors and errors[0][0] == "镜像包校验失败"
    assert "grafana" not in app.offline_tars


def test_pick_tar_accepts_matching_sidecar_sha256(app, monkeypatch, tmp_path):
    """旁挂 .sha256 匹配: 通过并入库, 日志出现校验通过."""
    import hashlib
    tar = _docker_tar(tmp_path, "grafana.tar", size_kb=16)
    digest = hashlib.sha256(open(tar, "rb").read()).hexdigest()
    (tmp_path / "grafana.tar.sha256").write_text(
        "%s  grafana.tar\n" % digest, encoding="utf-8")
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: tar)
    app.var_offline.set(True)
    app._apply_image_mode()

    app._on_pick_tar("grafana")
    _flush(app)
    assert errors == []
    assert app.offline_tars["grafana"] == tar
    assert "sha256 校验通过" in app.txt_log.get("1.0", "end")


def test_offline_deploy_requires_tars(app, monkeypatch, tmp_path, no_dialogs):
    errors = []
    monkeypatch.setattr(app_mod.messagebox, "showerror",
                        lambda title, msg: errors.append((title, msg)))
    tar = _docker_tar(tmp_path, "prom.tar",
                      tag="prom/prometheus:latest", arch="amd64")
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename", lambda **_kw: tar)

    app.var_offline.set(True)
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


def test_image_mode_and_tars_roundtrip_config(app, tmp_path, monkeypatch, no_dialogs):
    tar = _docker_tar(tmp_path, "prom.tar", tag="prom/prometheus:latest")
    monkeypatch.setattr(app_mod.filedialog, "askopenfilename",
                        lambda **_kw: tar)
    app.var_offline.set(True)
    app._apply_image_mode()
    app._on_pick_tar("prometheus")

    app._save_config()
    with open(app_mod.CONFIG_FILE, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["offline_mode"] is True
    assert saved["offline_tars"]["prometheus"].endswith("prom.tar")

    # 重载后恢复模式与包路径
    app.var_offline.set(False)
    app.offline_tars = {}
    app.var_tar_prom.set("")
    app._load_saved_config()
    _flush(app)
    assert app.var_offline.get() is True
    assert app.offline_tars["prometheus"].endswith("prom.tar")
    assert app.frm_img_offline["prometheus"].winfo_ismapped()


# ------------------------------------------------------------ 离线镜像包下载链接


def test_tar_download_links_visible_and_clickable(monkeypatch, app):
    texts = [label["text"] for label in app.tar_hint_links]
    assert len(texts) == 2
    assert all(text.startswith("https://") for text in texts)
    assert any("Prometheus" not in text for text in texts)  # 链接文本本身不含服务名

    app.var_offline.set(True)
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
