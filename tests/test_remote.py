# -*- coding: utf-8 -*-
"""DT 测试: ucmobs.core.remote (SSH 连接 / 命令执行 / 流式输出 / SFTP 上传)."""

import os

import pytest

from ucmobs.core.remote import (NotConnectedError, RemoteError, RemoteHost)

from fakes import FakeExec, FakeSSHClient, FakeSFTP, RecordingFactory


def make_host(client_or_exc):
    factory = RecordingFactory(client_or_exc)
    return RemoteHost(client_factory=factory), factory


# ------------------------------------------------------------------ 连接


def test_connect_passes_arguments_and_sets_client():
    client = FakeSSHClient()
    host, factory = make_host(client)
    host.connect("10.0.0.5", 2222, "ops", "secret", timeout=9)
    assert factory.calls == [("10.0.0.5", 2222, "ops", "secret", 9)]
    assert host.client is client
    assert host.is_connected()


def test_connect_failure_raises_and_client_stays_none():
    host, _factory = make_host(RuntimeError("auth failed"))
    with pytest.raises(RuntimeError, match="auth failed"):
        host.connect("10.0.0.5", 22, "root", "bad")
    assert host.client is None
    assert not host.is_connected()


def test_is_connected_false_when_transport_inactive():
    client = FakeSSHClient(active=False)
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    assert not host.is_connected()


def test_run_requires_connection():
    host, _ = make_host(FakeSSHClient())
    with pytest.raises(NotConnectedError):
        host.run("echo hi")
    with pytest.raises(NotConnectedError):
        host.upload_file("x", "y")


def test_close_is_idempotent_and_disconnects():
    client = FakeSSHClient()
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    host.close()
    host.close()
    assert client.closed
    assert host.client is None
    assert not host.is_connected()


# ------------------------------------------------------------------ run


def test_run_returns_code_out_err():
    client = FakeSSHClient(execs=[FakeExec(out="hello\n", err="warn\n", code=0)])
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    result = host.run("echo hello")
    assert result.code == 0
    assert result.out == "hello\n"
    assert result.err == "warn\n"
    assert result.combined == "hello\nwarn"
    assert client.commands == ["echo hello"]


def test_run_nonzero_code_preserved():
    client = FakeSSHClient(execs=[FakeExec(out="", err="No such file", code=127)])
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    result = host.run("missing-cmd")
    assert result.code == 127
    assert "No such file" in result.err


# ------------------------------------------------------------------ run_stream


def test_run_stream_emits_lines_and_returns_full_output():
    client = FakeSSHClient(execs=[FakeExec(out="alpha\nbeta\n", code=0)])
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    lines = []
    result = host.run_stream("some-cmd", on_line=lines.append)
    assert lines == ["alpha", "beta"]
    assert result.code == 0
    assert result.out == "alpha\nbeta\n"


def test_run_stream_handles_carriage_return_progress_lines():
    client = FakeSSHClient(
        execs=[FakeExec(out="layer1: 10%\rlayer1: 50%\rlayer1: done\n", code=0)]
    )
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    lines = []
    result = host.run_stream("docker pull", on_line=lines.append)
    assert lines == ["layer1: 10%", "layer1: 50%", "layer1: done"]
    assert "layer1: done" in result.out


def test_run_stream_merges_stderr_into_stream():
    client = FakeSSHClient(execs=[FakeExec(out="out1\n", err="err1\n", code=1)])
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    lines = []
    result = host.run_stream("cmd", on_line=lines.append)
    assert "out1" in lines and "err1" in lines
    assert result.code == 1


def test_run_stream_without_callback_returns_output():
    client = FakeSSHClient(execs=[FakeExec(out="a\nb\n", code=0)])
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    result = host.run_stream("cmd")
    assert result.out == "a\nb\n"


def test_run_stream_emits_final_partial_line():
    client = FakeSSHClient(execs=[FakeExec(out="no-newline-at-end", code=0)])
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    lines = []
    host.run_stream("cmd", on_line=lines.append)
    assert lines == ["no-newline-at-end"]


def test_run_stream_idle_callback_fires_while_silent():
    """命令长时间无输出时周期回调 on_idle (elapsed 为静默秒数)."""
    from fakes import HangingChannel, HangingExec
    channel = HangingChannel(code=0)
    client = FakeSSHClient(handlers={"sleep": HangingExec(channel)})
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    calls = []

    def on_idle(elapsed):
        calls.append(elapsed)
        if len(calls) >= 3:
            channel.release = True  # 第 3 次心跳后命令结束

    result = host.run_stream("sleep 100", timeout=5, on_idle=on_idle,
                             idle_interval=0)
    assert result.code == 0
    assert len(calls) == 3
    assert all(e >= 0 for e in calls)


def test_run_stream_on_idle_exception_closes_channel_and_propagates():
    """on_idle 抛异常 (如取消) 时: 关闭通道, 异常向上传播."""
    from fakes import HangingChannel, HangingExec
    channel = HangingChannel(code=0)
    client = FakeSSHClient(handlers={"sleep": HangingExec(channel)})
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")

    def on_idle(_elapsed):
        channel.release = True
        raise RuntimeError("cancelled-by-user")

    with pytest.raises(RuntimeError, match="cancelled-by-user"):
        host.run_stream("sleep 100", timeout=5, on_idle=on_idle,
                        idle_interval=0)
    assert channel.closed is True


def test_run_stream_no_idle_callback_when_output_flows():
    """输出到达即重置静默计时: 短暂间隔 (小于 idle_interval) 不触发心跳."""
    from fakes import HangingChannel, HangingExec
    channel = HangingChannel(code=0)
    channel._out = b"progress\n"
    client = FakeSSHClient(handlers={"loop": HangingExec(channel)})
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    calls = []
    lines = []

    orig_ready = channel.recv_ready

    def _ready():
        if orig_ready():
            return True
        channel.release = True  # 输出耗尽即结束命令
        return False

    channel.recv_ready = _ready
    host.run_stream("loop", timeout=5, on_line=lines.append,
                    on_idle=calls.append, idle_interval=1.0)
    assert lines == ["progress"]
    assert calls == []


# ------------------------------------------------------------------ 上传


def test_upload_file_creates_parent_dirs_and_records(tmp_path):
    local = tmp_path / "pkg.tar"
    local.write_bytes(b"tar-bytes")
    sftp = FakeSFTP()
    client = FakeSSHClient(sftp=sftp)
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    seen = []
    host.upload_file(str(local), "/home/root/ucm/images/pkg.tar",
                     progress=lambda done, total: seen.append((done, total)))
    assert sftp.files["/home/root/ucm/images/pkg.tar"] == b"tar-bytes"
    # 父目录被递归创建
    assert "/home" in sftp.dirs
    assert "/home/root" in sftp.dirs
    assert "/home/root/ucm" in sftp.dirs
    assert "/home/root/ucm/images" in sftp.dirs
    assert seen == [(9, 9)]


def test_upload_file_without_progress_still_puts(tmp_path):
    local = tmp_path / "a.yml"
    local.write_text("x: 1", encoding="utf-8")
    sftp = FakeSFTP()
    host, _ = make_host(FakeSSHClient(sftp=sftp))
    host.connect("h", 22, "u", "p")
    host.upload_file(str(local), "/opt/a.yml")
    assert sftp.files["/opt/a.yml"] == b"x: 1"


# ------------------------------------------------------------ 目录浏览 (list_dir / make_dir)


def test_list_dir_returns_only_subdirectories():
    client = FakeSSHClient(handlers={
        "ls -1p": FakeExec(out="bin/\ndata/\nREADME.md\nsoft\n.tmp/\n", code=0)
    })
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    # 只有带 / 后缀的行是目录; "soft" (无后缀, 文件或符号链接) 与普通文件被过滤
    assert host.list_dir("/data") == ["bin", "data", ".tmp"]
    assert client.commands[0].startswith("ls -1p ")


def test_list_dir_empty_directory_returns_empty_list():
    client = FakeSSHClient(handlers={"ls -1p": FakeExec(out="", code=0)})
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    assert host.list_dir("/data") == []


def test_list_dir_failure_raises_with_detail():
    client = FakeSSHClient(handlers={
        "ls -1p": FakeExec(err="ls: cannot access '/nope': No such file or directory\n",
                           code=2)
    })
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    with pytest.raises(RemoteError, match="无法读取目录 /nope"):
        host.list_dir("/nope")


def test_list_dir_permission_denied_message_contains_reason():
    client = FakeSSHClient(handlers={
        "ls -1p": FakeExec(err="ls: cannot open directory '/root/x': Permission denied\n",
                           code=2)
    })
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    with pytest.raises(RemoteError, match="Permission denied"):
        host.list_dir("/root/x")


def test_make_dir_runs_mkdir_p():
    client = FakeSSHClient(handlers={"mkdir": FakeExec(code=0)})
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    host.make_dir("/data/ucm-observability")
    assert client.commands == ["mkdir -p /data/ucm-observability"]


def test_make_dir_failure_raises():
    client = FakeSSHClient(handlers={
        "mkdir": FakeExec(err="mkdir: cannot create directory '/proc/x': "
                              "Permission denied\n", code=1)
    })
    host, _ = make_host(client)
    host.connect("h", 22, "u", "p")
    with pytest.raises(RemoteError, match="无法创建目录 /proc/x.*Permission denied"):
        host.make_dir("/proc/x")


def test_make_dir_rejects_empty_path():
    host, _ = make_host(FakeSSHClient())
    host.connect("h", 22, "u", "p")
    with pytest.raises(RemoteError, match="不能为空"):
        host.make_dir("   ")


def test_upload_dir_walks_sorted_and_reports_each_file(tmp_path):
    (tmp_path / "dashboards").mkdir()
    (tmp_path / "docker-compose.yaml").write_text("services: {}", encoding="utf-8")
    (tmp_path / "prometheus.yml").write_text("global: {}", encoding="utf-8")
    (tmp_path / "dashboards" / "b.json").write_text("{}", encoding="utf-8")
    (tmp_path / "dashboards" / "a.json").write_text("{}", encoding="utf-8")

    sftp = FakeSFTP()
    host, _ = make_host(FakeSSHClient(sftp=sftp))
    host.connect("h", 22, "u", "p")
    reports = []
    uploaded = host.upload_dir(str(tmp_path), "/srv/ucm", on_file=lambda rel, i, n: reports.append((rel, i, n)))
    # 排序: dashboards/a.json, dashboards/b.json, docker-compose.yaml, prometheus.yml
    assert [r[0] for r in reports] == [
        "dashboards/a.json", "dashboards/b.json",
        "docker-compose.yaml", "prometheus.yml",
    ]
    assert reports[0][1] == 1 and reports[-1][2] == 4
    assert uploaded == [
        "/srv/ucm/dashboards/a.json", "/srv/ucm/dashboards/b.json",
        "/srv/ucm/docker-compose.yaml", "/srv/ucm/prometheus.yml",
    ]
    assert "/srv/ucm/dashboards" in sftp.dirs


def test_upload_dir_empty_dir(tmp_path):
    sftp = FakeSFTP()
    host, _ = make_host(FakeSSHClient(sftp=sftp))
    host.connect("h", 22, "u", "p")
    assert host.upload_dir(str(tmp_path), "/srv/empty") == []
    assert sftp.puts == []


def test_upload_dir_progress_passed_through(tmp_path):
    (tmp_path / "f.bin").write_bytes(b"12345678")
    sftp = FakeSFTP()
    host, _ = make_host(FakeSSHClient(sftp=sftp))
    host.connect("h", 22, "u", "p")
    seen = []
    host.upload_dir(str(tmp_path), "/srv/x", progress=lambda d, t: seen.append((d, t)))
    assert seen == [(8, 8)]
