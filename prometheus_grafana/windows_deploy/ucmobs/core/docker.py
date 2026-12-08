# -*- coding: utf-8 -*-
"""Docker 操作封装 (镜像检查 / 拉取 / 离线导入 / compose 编排 / 端口 / 健康检查).

设计要点 (见 docs/design.md §4.2):
- 只依赖 host 的 run / run_stream / upload_file 三个能力, DT 测试用假 host;
- 命令一律 shlex.quote, 目录由上层解析为绝对路径后传入;
- pull/load 通过 run_stream 实时输出行, 供 UI 日志逐步显示.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import tarfile
import time
from typing import Callable, Iterable, List, NamedTuple, Optional, Set

from .remote import CommandResult, RemoteError


class DockerError(RuntimeError):
    """Docker 操作失败."""


# docker load 输出中表明镜像包损坏的特征 (下载不完整 / 传输截断 / 内容被改写).
# 真实案例: invalid diffID for layer 0: expected "sha256:...", got "sha256:..."
CORRUPT_TAR_PATTERNS = (
    "invalid diffid",
    "invalid checksum",
    "unexpected eof",
    "unexpected end of file",
    "error reading tar",
)

CORRUPT_TAR_HINT = (
    "镜像包内容校验失败: 包很可能在下载或传输过程中损坏 (不完整/被改写).\n"
    "请重新下载镜像包 (下载时注意校验 .sha256 文件) 后重新选择."
)


class TarPeekInfo(NamedTuple):
    """docker save 镜像包的元信息 (peek_tar 返回)."""

    repo_tag: Optional[str]   # 包内镜像名, 如 grafana/grafana:latest
    architecture: Optional[str]  # 如 amd64 / arm64; 无法读取时为 None


def normalize_arch(arch: str) -> Optional[str]:
    """归一化 CPU 架构写法: x86_64/i686->amd64, aarch64->arm64."""
    arch = (arch or "").strip().lower()
    if not arch:
        return None
    if arch in ("x86_64", "amd64", "x86-64"):
        return "amd64"
    if arch in ("aarch64", "arm64", "arm/v8", "arm64v8"):
        return "arm64"
    if arch in ("arm", "arm/v7", "arm32v7"):
        return "arm"
    return arch


def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    """本地文件 SHA-256 (分块读取, 支持大镜像包)."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha256_text(text: str) -> Optional[str]:
    """解析 sha256 工具输出或 .sha256 文件内容中的哈希值."""
    for token in (text or "").split():
        token = token.strip().lower()
        if len(token) == 64 and re.fullmatch(r"[0-9a-f]{64}", token):
            return token
    return None


def peek_tar(local_tar: str) -> TarPeekInfo:
    """读取本地 docker save 镜像包元信息 (镜像名 + 架构).

    - manifest.json 缺失或字段缺失时对应项为 None (老格式/非标准包不阻断导入);
    - 文件根本不是 tar 包时抛 DockerError (在上传前拦截, 避免白传 1GB).
    """
    try:
        with tarfile.open(local_tar, "r:*") as tar:
            manifest_fh = None
            for member in tar.getmembers():
                if member.name == "manifest.json" or member.name.endswith(
                        "/manifest.json"):
                    manifest_fh = tar.extractfile(member)
                    break
            repo_tag = None
            config_name = None
            if manifest_fh is not None:
                try:
                    manifest = json.loads(manifest_fh.read().decode("utf-8"))
                    entry = manifest[0] if isinstance(manifest, list) and manifest else {}
                    tags = entry.get("RepoTags") or []
                    if tags:
                        repo_tag = str(tags[0])
                    config_name = entry.get("Config")
                except Exception:
                    repo_tag = None
            architecture = None
            if config_name:
                for member in tar.getmembers():
                    if member.name == config_name or member.name.endswith("/" + config_name):
                        config_fh = tar.extractfile(member)
                        if config_fh is not None:
                            try:
                                architecture = json.loads(
                                    config_fh.read().decode("utf-8")
                                ).get("architecture")
                            except Exception:
                                architecture = None
                            break
            return TarPeekInfo(repo_tag=repo_tag,
                                architecture=normalize_arch(architecture))
    except DockerError:
        raise
    except (tarfile.ReadError, tarfile.CompressionError, OSError) as exc:
        raise DockerError(
            "镜像包无法读取 (%s): 不是有效的 docker save 镜像包 (可能不是镜像包, "
            "或下载不完整). 请核对文件后重新下载/选择" % exc
        )


def _noop_log(message, level="info"):
    pass


def human_size(num_bytes: float) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return "%d B" % int(value)
            return "%.1f %s" % (value, unit)
        value /= 1024.0
    return "%.1f TB" % value


def excerpt(text: str, limit: int = 400) -> str:
    text = (text or "").strip().replace("\r", " ")
    if len(text) <= limit:
        return text
    return "..." + text[-limit:]


def normalize_image(image: str) -> str:
    """补全缺省 tag: prom/prometheus -> prom/prometheus:latest."""
    image = (image or "").strip()
    if not image:
        return image
    tail = image.rsplit("/", 1)[-1]
    if ":" not in tail and "@" not in tail:
        return image + ":latest"
    return image


class LineDeduper:
    """连续重复行去重 (docker pull 的 \\r 进度行防刷屏)."""

    def __init__(self, sink: Optional[Callable[[str], None]]):
        self._sink = sink
        self._last: Optional[str] = None

    def __call__(self, line: str):
        if line == self._last:
            return
        self._last = line
        if self._sink:
            self._sink(line)


class DockerOps:
    """面向一台已连接执行机的 Docker 操作集合."""

    def __init__(self, host, log: Optional[Callable] = None,
                 cancelled: Optional[Callable[[], bool]] = None):
        self.host = host
        self._emit = log or _noop_log
        self._cancelled = cancelled or (lambda: False)
        self.compose_cmd = "docker compose"
        self._has_curl: Optional[bool] = None

    def log(self, message: str, level: str = "info"):
        self._emit(message, level)

    # ------------------------------------------------------------ 基础检查

    def check_docker(self) -> str:
        result = self.host.run("docker --version")
        if result.code != 0 or not result.out.strip():
            raise DockerError(
                "执行机未安装 docker 或无法执行 docker 命令 (详见日志), "
                "请先安装: https://docs.docker.com/engine/install/"
            )
        version = result.out.strip().splitlines()[-1]
        self.log("docker: %s" % version, "ok")
        return version

    def ensure_compose(self) -> str:
        result = self.host.run("docker compose version")
        if result.code == 0 and result.out.strip():
            self.compose_cmd = "docker compose"
            self.log("docker compose (v2) 可用", "ok")
            return self.compose_cmd
        result = self.host.run("docker-compose --version")
        if result.code == 0 and result.out.strip():
            self.compose_cmd = "docker-compose"
            self.log("docker-compose (v1) 可用", "ok")
            return self.compose_cmd
        raise DockerError(
            "执行机未安装 docker compose (v1/v2 均未检测到), "
            "请安装: https://docs.docker.com/compose/install/"
        )

    def remote_arch(self) -> Optional[str]:
        """执行机 CPU 架构 (uname -m), 归一化为 amd64/arm64/...; 失败返回 None."""
        try:
            result = self.host.run("uname -m")
        except RemoteError as exc:
            self.log("无法获取执行机 CPU 架构 (%s), 跳过架构检查" % exc, "warn")
            return None
        if result.code != 0 or not result.out.strip():
            return None
        arch = normalize_arch(result.out.strip().splitlines()[0])
        self.log("执行机 CPU 架构: %s" % arch, "ok")
        return arch

    # ------------------------------------------------------------ 镜像

    def image_exists(self, image: str) -> bool:
        image = normalize_image(image)
        if not image:
            return False
        query = shlex.quote(image)
        result = self.host.run(
            "docker images --filter reference=%s --format '{{.Repository}}:{{.Tag}}'" % query
        )
        return result.code == 0 and bool(result.out.strip())

    def image_id(self, image: str) -> Optional[str]:
        image = normalize_image(image)
        if not image:
            return None
        query = shlex.quote(image)
        result = self.host.run(
            "docker images --filter reference=%s --format '{{.ID}}'" % query
        )
        if result.code != 0:
            return None
        return result.out.strip().splitlines()[0] if result.out.strip() else None

    def pull_image(self, image: str,
                   on_line: Optional[Callable[[str], None]] = None,
                   on_idle: Optional[Callable[[float], None]] = None,
                   idle_interval: float = 5.0) -> CommandResult:
        """docker pull, 流式回调输出行; 静默超过 idle_interval 秒时回调 on_idle.

        超时(远端无响应)转换为退出码 1 的结果而非异常, 便于上层弹窗重试.
        """
        image = normalize_image(image)
        self.log("开始 docker pull %s ..." % image)
        try:
            result = self.host.run_stream(
                "docker pull %s" % shlex.quote(image), timeout=1800,
                on_line=on_line, on_idle=on_idle, idle_interval=idle_interval,
            )
        except RemoteError as exc:
            self.log("docker pull 中断: %s" % exc, "error")
            return CommandResult(
                1,
                "docker pull 超时中断: 远端长时间无响应, 网络可能不通或 registry "
                "不可达 (%s)" % exc,
                "",
            )
        if result.code == 0:
            self.log("docker pull 完成: %s" % image, "ok")
        else:
            self.log("docker pull 失败 (退出码 %d)" % result.code, "error")
        return result

    def load_tar(self, svc: str, local_tar: str, image: str,
                 remote_images_dir: str,
                 on_progress: Optional[Callable[[int, int], None]] = None,
                 on_line: Optional[Callable[[str], None]] = None) -> str:
        """上传本地镜像包并 docker load, 返回实际可用的镜像名.

        - 上传后在执行机做 sha256sum 对比, 损坏/截断的包立即报错 (提示重新下载);
        - 优先校验目标镜像名; 包内镜像名不同时返回包内镜像名(上层用它改写 compose);
        - 包内只有镜像 ID 时尝试 docker tag 成目标名.
        """
        image = normalize_image(image)
        if not os.path.isfile(local_tar):
            raise DockerError("本地镜像包不存在: %s" % local_tar)
        base = os.path.basename(local_tar)
        size = os.path.getsize(local_tar)
        remote_tar = remote_images_dir.rstrip("/") + "/" + base

        self.make_dirs(remote_images_dir)
        self.log("上传镜像包 %s (%s) 到执行机 ..." % (base, human_size(size)))
        self.host.upload_file(local_tar, remote_tar, progress=on_progress)
        self.log("镜像包上传完成, 校验完整性 (sha256) ...")
        self._verify_uploaded_sha256(local_tar, remote_tar)

        self.log("校验通过, 执行 docker load ...")
        result = self.host.run_stream(
            "docker load -i %s" % shlex.quote(remote_tar), timeout=1800, on_line=on_line
        )
        self.host.run("rm -f %s" % shlex.quote(remote_tar))

        if result.code != 0:
            output = (result.out or "") + (result.err or "")
            lowered = output.lower()
            if any(pattern in lowered for pattern in CORRUPT_TAR_PATTERNS):
                raise DockerError("%s\n\n原始报错: %s"
                                  % (CORRUPT_TAR_HINT, excerpt(output)))
            raise DockerError(
                "docker load 失败 (退出码 %d): %s" % (result.code, excerpt(output))
            )
        names = re.findall(r"Loaded image: (\S+)", result.out)
        ids = re.findall(r"Loaded image ID: (\S+)", result.out)

        if image in names or self.image_exists(image):
            self.log("镜像导入成功: %s" % image, "ok")
            return image
        if names:
            effective = names[0]
            self.log(
                "镜像包内为 %s, 与配置的 %s 不同, 部署将使用包内镜像名" % (effective, image),
                "warn",
            )
            return effective
        if ids:
            tag_result = self.host.run("docker tag %s %s" % (shlex.quote(ids[0]), shlex.quote(image)))
            if tag_result.code == 0:
                self.log("镜像已重打标签为 %s" % image, "ok")
                return image
        raise DockerError(
            "docker load 完成, 但未检测到镜像 %s (输出: %s)" % (image, excerpt(result.out))
        )

    def _verify_uploaded_sha256(self, local_tar: str, remote_tar: str):
        """对比上传后文件的 sha256; 远端无 sha256sum 时告警跳过 (老系统兜底)."""
        result = self.host.run("sha256sum %s" % shlex.quote(remote_tar))
        remote_hash = parse_sha256_text((result.out or "") + (result.err or "")) \
            if result.code == 0 else None
        if not remote_hash:
            self.log("执行机未返回 sha256 (code=%d), 跳过完整性校验"
                     % result.code, "warn")
            return
        local_hash = sha256_file(local_tar)
        if remote_hash != local_hash:
            self.host.run("rm -f %s" % shlex.quote(remote_tar))
            raise DockerError(
                "完整性校验失败: 上传后的镜像包 sha256 与本地不一致\n"
                "  本地: %s\n  远端: %s\n"
                "传输过程可能出错 (网络抖动/磁盘故障), 请重试; 反复失败建议重新下载镜像包"
                % (local_hash, remote_hash)
            )
        self.log("镜像包完整性校验通过 (sha256 一致)", "ok")

    # ------------------------------------------------------------ compose

    def _in_dir(self, remote_dir: str, subcommand: str) -> str:
        return "cd %s && %s %s" % (shlex.quote(remote_dir), self.compose_cmd, subcommand)

    def compose_up(self, remote_dir: str,
                   on_line: Optional[Callable[[str], None]] = None) -> CommandResult:
        self.log("执行 docker compose up -d ...")
        result = self.host.run_stream(self._in_dir(remote_dir, "up -d"),
                                      timeout=900, on_line=on_line)
        return result

    def compose_ps(self, remote_dir: str) -> CommandResult:
        return self.host.run(self._in_dir(remote_dir, "ps"), timeout=120)

    def compose_down(self, remote_dir: str,
                     on_line: Optional[Callable[[str], None]] = None) -> CommandResult:
        return self.host.run_stream(self._in_dir(remote_dir, "down"),
                                    timeout=300, on_line=on_line)

    def compose_logs(self, remote_dir: str, tail: int = 200) -> CommandResult:
        return self.host.run(self._in_dir(remote_dir, "logs --tail=%d" % tail), timeout=120)

    @staticmethod
    def all_containers_up(ps_text: str) -> bool:
        rows = [line for line in (ps_text or "").splitlines() if line.strip()]
        if len(rows) < 2:
            return False
        return all(
            re.search(r"\b(up|running|healthy)\b", line, re.IGNORECASE)
            for line in rows[1:]
        )

    # ------------------------------------------------------------ 目录

    def make_dirs(self, *dirs: str):
        for directory in dirs:
            if not directory:
                continue
            result = self.host.run("mkdir -p %s" % shlex.quote(directory))
            if result.code != 0:
                raise DockerError(
                    "创建远端目录失败: %s (%s)" % (directory, excerpt(result.combined))
                )

    def remove_dir(self, remote_dir: str):
        result = self.host.run("rm -rf -- %s" % shlex.quote(remote_dir))
        if result.code != 0:
            raise DockerError(
                "删除远端目录失败: %s (%s)" % (remote_dir, excerpt(result.combined))
            )

    def home_dir(self) -> str:
        result = self.host.run("echo $HOME")
        home = result.out.strip().splitlines()[0] if result.out.strip() else ""
        if result.code != 0 or not home:
            raise DockerError("无法获取执行机用户主目录 (echo $HOME)")
        return home

    def disk_free_mb(self, path: str) -> int:
        """查询目标路径所在文件系统剩余空间 (MB); 无法解析时返回 -1."""
        result = self.host.run("df -Pm %s" % shlex.quote(path or "/"))
        lines = [line for line in (result.out or "").splitlines()
                 if line.strip()]
        if not lines:
            return -1
        parts = lines[-1].split()
        if len(parts) < 4:
            return -1
        try:
            return int(parts[3])
        except ValueError:
            return -1

    # ------------------------------------------------------------ 端口

    def listening_ports(self) -> Set[int]:
        result = self.host.run("ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null")
        ports: Set[int] = set()
        for line in result.out.splitlines():
            if "LISTEN" not in line:
                continue
            for match in re.finditer(r":(\d+)\s", line):
                ports.add(int(match.group(1)))
        return ports

    def published_ports(self) -> Set[int]:
        result = self.host.run("docker ps --format '{{.Ports}}'")
        ports: Set[int] = set()
        for segment in (result.out or "").replace(",", " ").split():
            match = re.match(r".*?:(\d+)->", segment)
            if match:
                ports.add(int(match.group(1)))
        return ports

    def port_conflicts(self, ports: Iterable[int]) -> List[int]:
        """返回被非本机 docker 容器占用的端口列表."""
        candidates = list(dict.fromkeys(ports))
        listening = self.listening_ports()
        busy = [p for p in candidates if p in listening]
        if not busy:
            return []
        published = self.published_ports()
        return [p for p in busy if p not in published]

    # ------------------------------------------------------------ 健康检查

    def _detect_curl(self) -> bool:
        if self._has_curl is None:
            result = self.host.run("command -v curl >/dev/null 2>&1 && echo yes || echo no")
            self._has_curl = result.out.strip().endswith("yes")
        return self._has_curl

    def probe_http_ok(self, url: str, timeout: int = 5) -> bool:
        if self._detect_curl():
            result = self.host.run(
                f"curl -s -o /dev/null -w '%{{http_code}}' --max-time {timeout} {shlex.quote(url)}"
            )
            return result.code == 0 and result.out.strip() == "200"
        result = self.host.run(
            "wget -q -O /dev/null -T %d %s" % (timeout, shlex.quote(url))
        )
        return result.code == 0

    def wait_grafana_ready(self, port: int, timeout: float = 90.0, interval: float = 3.0,
                           on_poll: Optional[Callable[[int, float], None]] = None) -> bool:
        """轮询远端 Grafana /api/health 直至 200 或超时; 支持取消."""
        url = "http://127.0.0.1:%d/api/health" % port
        deadline = time.monotonic() + timeout
        attempt = 0
        while True:
            if self._cancelled():
                return False
            attempt += 1
            if self.probe_http_ok(url):
                return True
            if on_poll:
                on_poll(attempt, timeout)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(interval, remaining))
