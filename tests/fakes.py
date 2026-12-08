# -*- coding: utf-8 -*-
"""DT 测试替身: SSH 客户端 / SFTP / 命令执行结果的假实现.

remote/docker/deploy 的单元测试均基于这些替身, 不需要真实网络.
"""

from __future__ import annotations


class FakeChannel:
    """模拟 paramiko channel: recv/recv_stderr/exit status."""

    def __init__(self, out=b"", err=b"", code=0):
        self._out = out
        self._err = err
        self._code = code

    def recv_ready(self):
        return bool(self._out)

    def recv(self, n):
        data, self._out = self._out[:n], self._out[n:]
        return data

    def recv_stderr_ready(self):
        return bool(self._err)

    def recv_stderr(self, n):
        data, self._err = self._err[:n], self._err[n:]
        return data

    def exit_status_ready(self):
        return not self._out and not self._err

    def recv_exit_status(self):
        return self._code

    def settimeout(self, timeout):
        pass

    def close(self):
        pass


class HangingChannel(FakeChannel):
    """模拟长时间无输出的命令通道: exit 状态由 release 控制."""

    def __init__(self, code=0):
        super().__init__(b"", b"", code)
        self.release = False
        self.closed = False

    def exit_status_ready(self):
        return self.release

    def close(self):
        self.closed = True


class HangingExec:
    """exec_command 返回值包装 HangingChannel (供 handlers 注入)."""

    def __init__(self, channel):
        self.channel = channel
        self.stdout = FakeFile(b"", channel)
        self.stderr = FakeFile(b"", channel)
        self.stdin = None

    def recreate(self):
        return self


class FakeFile:
    """模拟 paramiko stdout/stderr 文件对象."""

    def __init__(self, data, channel):
        self._data = data
        self.channel = channel

    def read(self):
        data, self._data = self._data, b""
        return data


class FakeExec:
    """一次 exec_command 的返回: (stdin, stdout, stderr).

    保留 out/err/code 属性, 以便 handlers 场景每次重建(避免数据被消费).
    """

    def __init__(self, out="", err="", code=0):
        self.out = out
        self.err = err
        self.code = code
        out_b = out.encode("utf-8") if isinstance(out, str) else out
        err_b = err.encode("utf-8") if isinstance(err, str) else err
        self.channel = FakeChannel(out_b, err_b, code)
        self.stdout = FakeFile(out_b, self.channel)
        self.stderr = FakeFile(err_b, self.channel)
        self.stdin = None

    def recreate(self):
        return FakeExec(self.out, self.err, self.code)


class FakeSFTP:
    """内存 SFTP: 记录上传与目录创建."""

    def __init__(self):
        self.files = {}
        self.dirs = set()
        self.puts = []
        self.closed = False

    def put(self, local_path, remote_path, callback=None):
        with open(local_path, "rb") as fh:
            data = fh.read()
        self.files[remote_path] = data
        self.puts.append((local_path, remote_path))
        if callback:
            callback(len(data), len(data))

    def stat(self, path):
        if path in self.files or path in self.dirs:
            return object()
        raise FileNotFoundError(path)

    def mkdir(self, path):
        if path in self.dirs:
            raise OSError("dir exists: %s" % path)
        self.dirs.add(path)

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self, active=True):
        self._active = active

    def is_active(self):
        return self._active


class FakeSSHClient:
    """模拟 paramiko.SSHClient.

    execs: FakeExec 队列, 依次返回; 空队列返回退出码 0 的空结果.
    handlers: {命令子串: FakeExec}, 优先于队列匹配(适合同命令重复轮询场景).
    """

    def __init__(self, execs=None, sftp=None, active=True, handlers=None):
        self.execs = list(execs or [])
        self.commands = []
        self.handlers = dict(handlers or {})
        self.sftp = sftp if sftp is not None else FakeSFTP()
        self.transport = FakeTransport(active)
        self.closed = False

    def exec_command(self, command, timeout=None):
        self.commands.append(command)
        for key, item in self.handlers.items():
            if key in command:
                fresh = item.recreate()
                return fresh.stdin, fresh.stdout, fresh.stderr
        item = self.execs.pop(0) if self.execs else FakeExec()
        return item.stdin, item.stdout, item.stderr

    def open_sftp(self):
        return self.sftp

    def get_transport(self):
        return self.transport

    def close(self):
        self.closed = True


class RecordingFactory:
    """连接工厂替身: 记录连接参数, 返回预置客户端或抛出异常."""

    def __init__(self, client_or_exception):
        self.calls = []
        self._thing = client_or_exception

    def __call__(self, host, port, username, password, timeout):
        self.calls.append((host, port, username, password, timeout))
        if isinstance(self._thing, Exception):
            raise self._thing
        return self._thing
