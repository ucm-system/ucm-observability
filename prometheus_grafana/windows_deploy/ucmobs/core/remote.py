# -*- coding: utf-8 -*-
"""远程执行机连接与命令执行 (SSH/SFTP).

设计要点 (见 docs/design.md §4.1):
- RemoteHost 只依赖注入的 client_factory, 便于 DT 测试;
- run()  阻塞式执行, 返回 CommandResult(code, out, err);
- run_stream() 流式执行, 逐行回调(实时日志), 兼容 \r 进度行(docker pull);
- upload_file()/upload_dir() 带进度回调与远端目录自动创建.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import time
from typing import Callable, List, NamedTuple, Optional

try:
    import paramiko  # noqa: F401
except ImportError:  # pragma: no cover - 环境差异
    paramiko = None


class RemoteError(RuntimeError):
    """远程操作失败."""


class NotConnectedError(RemoteError):
    """尚未建立 SSH 连接."""


class CommandResult(NamedTuple):
    code: int
    out: str
    err: str

    @property
    def combined(self) -> str:
        return (self.out + self.err).strip()


def _paramiko_factory(host, port, username, password, timeout):
    if paramiko is None:
        raise RemoteError("缺少依赖 paramiko, 请先安装: pip install paramiko")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=host,
        port=port,
        username=username,
        password=password,
        timeout=timeout,
        banner_timeout=timeout,
        auth_timeout=timeout,
        look_for_keys=False,
        allow_agent=False,
    )
    return client


class RemoteHost:
    """一台通过 SSH 访问的执行机."""

    def __init__(self, client_factory: Optional[Callable] = None):
        self.client_factory = client_factory or _paramiko_factory
        self.client = None

    # ---------------------------------------------------------------- 连接

    def connect(self, host: str, port: int = 22, username: str = "root",
                password: Optional[str] = None, timeout: int = 15):
        """建立 SSH 连接; 失败抛出原始异常(paramiko.AuthenticationError 等)."""
        self.close()
        client = self.client_factory(host, int(port), username, password, timeout)
        self.client = client
        return client

    def is_connected(self) -> bool:
        if self.client is None:
            return False
        try:
            transport = self.client.get_transport()
        except Exception:
            return False
        return transport is not None and transport.is_active()

    def close(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = None

    def _require_connected(self):
        if not self.is_connected():
            raise NotConnectedError("SSH 连接不可用, 请先连接执行机")

    # ---------------------------------------------------------------- 命令

    def run(self, command: str, timeout: int = 180) -> CommandResult:
        """执行命令并等待结束."""
        self._require_connected()
        _stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
        code = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        return CommandResult(code, out, err)

    def list_dir(self, path: str, timeout: int = 30) -> List[str]:
        """列出远端目录下的子目录名 (仅目录, 不含隐藏目录, ls 排序).

        供 UI 目录浏览器使用; 失败 (目录不存在/无权限) 抛 RemoteError.
        """
        path = (path or "/").rstrip("/") or "/"
        result = self.run("ls -1p %s/" % shlex.quote(path), timeout=timeout)
        if result.code != 0:
            detail = (result.err or result.out or "").strip()
            detail = detail.splitlines()[-1] if detail else "退出码 %d" % result.code
            raise RemoteError("无法读取目录 %s: %s" % (path, detail))
        return [line.rstrip("/")
                for line in result.out.splitlines()
                if line.endswith("/")]

    def make_dir(self, path: str, timeout: int = 30) -> None:
        """在远端创建目录 (mkdir -p, 允许已存在); 失败抛 RemoteError."""
        if not path or not path.strip():
            raise RemoteError("目录名不能为空")
        path = path.strip()
        result = self.run("mkdir -p %s" % shlex.quote(path), timeout=timeout)
        if result.code != 0:
            detail = (result.err or result.out or "").strip()
            detail = detail.splitlines()[-1] if detail else "退出码 %d" % result.code
            raise RemoteError("无法创建目录 %s: %s" % (path, detail))

    def run_stream(self, command: str, timeout: int = 600,
                   on_line: Optional[Callable[[str], None]] = None,
                   on_idle: Optional[Callable[[float], None]] = None,
                   idle_interval: float = 10.0) -> CommandResult:
        """执行命令并流式回调输出行 (stdout+stderr 合并).

        兼容 docker pull 的 \\r 覆盖式进度行: 按 \\n 或 \\r 切分.

        on_idle(elapsed): 无输出持续 idle_interval 秒时周期回调, elapsed 为距
        上次输出的秒数; 用于心跳提示与静默期取消 (回调抛出的异常会先关闭通道
        再向上传播).
        """
        self._require_connected()
        _stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
        chan = stdout.channel
        full = ""
        pending = ""
        deadline = time.monotonic() + timeout
        last_activity = time.monotonic()
        next_idle = last_activity + max(idle_interval, 0.0)
        while True:
            try:
                chunk = b""
                while chan.recv_ready():
                    chunk += chan.recv(65536)
                while chan.recv_stderr_ready():
                    chunk += chan.recv_stderr(65536)
                if chunk:
                    decoded = chunk.decode("utf-8", "replace")
                    full += decoded
                    pending = _emit_complete_lines(pending + decoded, on_line)
                    last_activity = time.monotonic()
                    next_idle = last_activity + max(idle_interval, 0.0)
                if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                    break
                if on_idle and time.monotonic() >= next_idle:
                    elapsed = time.monotonic() - last_activity
                    next_idle = time.monotonic() + max(idle_interval, 0.0)
                    on_idle(elapsed)
                if time.monotonic() >= deadline:
                    raise RemoteError("命令执行超时 (%ss): %s" % (timeout, command[:100]))
            except Exception:
                # 回调 (取消/心跳) 或超时异常: 关闭通道避免悬挂, 再向上传播
                try:
                    chan.close()
                except Exception:
                    pass
                raise
            time.sleep(0.02)
        if pending.strip() and on_line:
            on_line(pending.rstrip())
        code = chan.recv_exit_status()
        return CommandResult(code, full, "")

    # ---------------------------------------------------------------- 上传

    def upload_file(self, local_path: str, remote_path: str,
                    progress: Optional[Callable[[int, int], None]] = None,
                    timeout: int = 0):
        """SFTP 上传单个文件, 自动创建远端父目录.

        progress(transferred, total) 已节流: 首次/每+5%/每1s/完成 时触发.
        """
        self._require_connected()
        sftp = self.client.open_sftp()
        try:
            parent = posixpath.dirname(remote_path)
            if parent:
                self._sftp_mkdir_p(sftp, parent)
            if progress is None:
                sftp.put(local_path, remote_path)
            else:
                state = {"last_time": 0.0, "last_pct": -100}

                def _throttled(transferred, total):
                    now = time.monotonic()
                    pct = int(transferred * 100 / total) if total else 100
                    due = (
                        state["last_pct"] < 0
                        or pct >= state["last_pct"] + 5
                        or pct >= 100
                        or now - state["last_time"] >= 1.0
                    )
                    if due:
                        state["last_time"] = now
                        state["last_pct"] = pct
                        try:
                            progress(transferred, total)
                        except Exception:
                            pass

                sftp.put(local_path, remote_path, callback=_throttled)
        finally:
            try:
                sftp.close()
            except Exception:
                pass

    def upload_dir(self, local_dir: str, remote_dir: str,
                   on_file: Optional[Callable[[str, int, int], None]] = None,
                   progress: Optional[Callable[[int, int], None]] = None) -> List[str]:
        """递归上传目录, 返回已上传的远端文件路径列表.

        on_file(remote_relpath, index, count) 在每个文件上传前触发.
        """
        self._require_connected()
        files: List[str] = []
        for root, _dirs, names in os.walk(local_dir):
            for name in sorted(names):
                files.append(os.path.relpath(os.path.join(root, name), local_dir))
        files.sort()
        uploaded: List[str] = []
        for idx, rel in enumerate(files, start=1):
            local_path = os.path.join(local_dir, rel)
            remote_path = remote_dir.rstrip("/") + "/" + rel.replace(os.sep, "/")
            if on_file:
                on_file(rel.replace(os.sep, "/"), idx, len(files))
            self.upload_file(local_path, remote_path, progress=progress)
            uploaded.append(remote_path)
        return uploaded

    @staticmethod
    def _sftp_mkdir_p(sftp, path: str):
        parts = [p for p in path.split("/") if p]
        if path.startswith("/"):
            current = "/"
        else:
            current = ""
        for part in parts:
            current = (current.rstrip("/") + "/" + part) if current else part
            if not current:
                continue
            try:
                sftp.stat(current)
            except (FileNotFoundError, IOError):
                try:
                    sftp.mkdir(current)
                except Exception:
                    # 并发/已存在等场景: stat 再确认
                    try:
                        sftp.stat(current)
                    except Exception:
                        raise


def _emit_complete_lines(text: str, on_line: Optional[Callable[[str], None]]) -> str:
    """把已完成的行(\n 或 \r 结尾)回调出去, 返回未完成的尾部."""
    if on_line is None:
        # 无回调时直接丢弃已完成行, 只保留尾部等待拼接
        segments = re.split(r"[\r\n]", text)
        return segments[-1]
    segments = re.split(r"[\r\n]", text)
    pending = segments.pop()
    for segment in segments:
        line = segment.rstrip()
        if line:
            on_line(line)
    return pending
