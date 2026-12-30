# -*- coding: utf-8 -*-
"""容器操作封装 (镜像检查 / 拉取 / 离线导入 / compose 编排 / 端口 / 健康检查).

DockerOps 默认操作 Docker；NerdctlOps (containerd.py) 复用同一接口操作
containerd/nerdctl。两者共用部署流水线、更新流程和卸载流程。

设计要点 (见 docs/design.md §4.2):
- 只依赖 host 的 run / run_stream / upload_file 三个能力, DT 测试用假 host;
- 命令一律 shlex.quote, 目录由上层解析为绝对路径后传入;
- pull/load 通过 run_stream 实时输出行, 供 UI 日志逐步显示.
"""

from __future__ import annotations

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


# 部署标记文件 (部署时写入部署目录, 供日后探测/展示/卸载 — find_deployments)
DEPLOYMENT_MARKER = ".ucmobs-deploy.json"

# 本工具部署的容器名 (与 compose 模板一致, 探测已部署服务用)
SERVICE_CONTAINERS = ("prometheus_server", "grafana_server")


class TarPeekInfo(NamedTuple):
    """docker save 镜像包的元信息 (peek_tar 返回)."""

    repo_tag: Optional[str]   # 包内镜像名, 如 grafana/grafana:latest
    architecture: Optional[str]  # 如 amd64 / arm64; 无法读取时为 None
    image_id: Optional[str] = None   # 包内镜像 ID (sha256:<hex>); 老格式读不到为 None


def same_image_id(first: Optional[str], second: Optional[str]) -> bool:
    """判断两个镜像 ID 是否指向同一镜像.

    容忍两种写法差异: `sha256:` 前缀有无, 以及 docker CLI 常见的 12 位短 ID
    截断 (短 ID 是长 ID 的前缀). 任一为空/过短则视为无法判定, 返回 False.
    """
    def _bare(value):
        value = (value or "").strip().lower()
        if value.startswith("sha256:"):
            value = value[len("sha256:"):]
        return value
    a, b = _bare(first), _bare(second)
    if not a or not b:
        return False
    if len(a) < len(b):
        a, b = b, a
    return len(b) >= 4 and a.startswith(b)


def short_image_id(value: Optional[str], length: int = 12) -> str:
    """镜像 ID 的展示形式 (sha256: 前缀去掉, 截断到 12 位短 ID)."""
    bare = (value or "").strip().lower()
    if bare.startswith("sha256:"):
        bare = bare[len("sha256:"):]
    return bare[:length] if bare else "未知"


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


def peek_tar(local_tar: str) -> TarPeekInfo:
    """读取本地 docker save 镜像包元信息 (镜像名 + 架构).

    - manifest.json 缺失或字段缺失时对应项为 None (老格式/非标准包不阻断导入);
    - 文件根本不是 tar 包时抛 DockerError (在上传前拦截, 避免白传 1GB).

    镜像 ID 从 manifest 的 Config 字段名提取 (docker 25+ OCI 格式为
    "blobs/sha256:<hex>", 老格式为 "<hex>.json") — 用于和执行机上同名
    镜像做内容比对: 同名不同 ID 时必须重新导入, 否则旧镜像顶着同名标签
    继续被使用.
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
            image_id = None
            if config_name:
                stem = config_name.rsplit("/", 1)[-1]
                if stem.endswith(".json"):
                    stem = stem[:-len(".json")]
                if re.fullmatch(r"[0-9a-fA-F]{64}", stem):
                    image_id = "sha256:" + stem.lower()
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
                                architecture=normalize_arch(architecture),
                                image_id=image_id)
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
        self.cli = "docker"
        self.runtime_name = "docker"
        self.runtime_title = "Docker"
        self.runtime_kind = "docker"
        # docker compose 支持 --no-deps；nerdctl compose 的 up 尚未实现该参数
        self.recreate_flags = "--force-recreate --no-deps"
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
            "%s images --filter reference=%s --format '{{.Repository}}:{{.Tag}}'"
            % (self.cli, query)
        )
        return result.code == 0 and bool(result.out.strip())

    def image_arch(self, image: str) -> Optional[str]:
        """执行机上镜像的实际平台架构 (docker image inspect), 归一化后返回.

        在线 pull 路径的架构校验依赖它: 镜像源/代理可能给错架构 (如 arm64
        机器拉到 amd64 镜像, 启动即崩), 离线包路径导入前已用包内清单校验,
        在线路径此前从不校验. 读取失败 (老 docker / inspect 异常) 返回
        None, 由上层跳过校验.
        """
        image = normalize_image(image)
        if not image:
            return None
        result = self.host.run(
            "docker image inspect --format '{{.Os}}/{{.Architecture}}' %s"
            % shlex.quote(image))
        if result.code != 0 or not result.out.strip():
            return None
        # 输出形如 "linux/arm64" / "linux/amd64"; 取架构段归一化
        platform = result.out.strip().splitlines()[-1]
        _os, _sep, arch = platform.partition("/")
        return normalize_arch(arch.strip())

    def list_images(self) -> list:
        """执行机本地镜像列表 (repository:tag 形式, 跳过 <none> 悬空镜像)."""
        result = self.host.run(
            "%s images --format '{{.Repository}}:{{.Tag}}'" % self.cli)
        if result.code != 0:
            raise DockerError(
                "无法列出执行机镜像 (%s)" % excerpt(result.combined))
        names = []
        for line in (result.out or "").splitlines():
            name = line.strip()
            if name and "<none>" not in name:
                names.append(name)
        return sorted(names)

    def image_kind(self, image: str) -> Optional[str]:
        """判断镜像用途: "prometheus" / "grafana" / "unknown"; inspect 失败返回 None.

        依据镜像 entrypoint + cmd 中的关键字 (官方镜像与再打标签镜像均适用):
        prom/prometheus 的 entrypoint 为 /bin/prometheus;
        grafana/grafana 的 cmd 含 /usr/share/grafana/bin/grafana.
        自建镜像识别不出时返回 "unknown", 由上层决定拒绝或确认.
        """
        image = normalize_image(image)
        if not image:
            return None
        result = self.host.run(
            "docker image inspect --format "
            "'{{.Config.Entrypoint}} {{.Config.Cmd}}' %s" % shlex.quote(image))
        if result.code != 0 or not result.out.strip():
            return None
        text = result.out.lower()
        has_prom = "prometheus" in text
        has_graf = "grafana" in text
        if has_prom and not has_graf:
            return "prometheus"
        if has_graf and not has_prom:
            return "grafana"
        return "unknown"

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

    def read_deploy_marker(self, remote_dir: str) -> Optional[dict]:
        """读取部署目录中的部署标记文件 (部署信息); 无/损坏返回 None."""
        path = remote_dir.rstrip("/") + "/" + DEPLOYMENT_MARKER
        result = self.host.run("cat %s" % shlex.quote(path))
        if result.code != 0 or not result.out.strip():
            return None
        try:
            data = json.loads(result.out)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _container_compose_dir(self, container: str) -> Optional[str]:
        """读容器的 compose working_dir 标签 (部署目录); 无标签/失败返回 None."""
        result = self.host.run(
            "docker inspect --format '{{.Config.Labels}}' %s"
            % shlex.quote(container))
        if result.code != 0:
            return None
        match = re.search(
            r"com\.docker\.compose\.project\.working_dir:([^\s\]]+)",
            result.out or "")
        return match.group(1) if match else None

    def find_deployments(self, extra_dirs: Iterable[str] = ()) -> List[dict]:
        """探测执行机上由本工具部署的监控栈.

        容器名已可由用户自定义 (同机多套栈), 探测不依赖容器名:
        ① 只看 compose 容器 (docker/nerdctl ps --filter label=com.docker.compose.
        project), 每个容器经 compose working_dir 标签定位部署目录;
        ② 目录里有部署标记文件 .ucmobs-deploy.json -> 本工具部署
          (容器名无论是否自定义都能识别);
        ③ 无标记但容器名仍是内置默认 (prometheus_server / grafana_server)
          -> 旧版本部署 (固定容器名时代);
        其它 compose 项目 (无标记且名字不匹配) 不列出. extra_dirs 额外
        探查容器已删但目录/数据残留的情况 (如界面当前配置的目录).

        返回 [{dir: str|None, services: {名: {image, status}}, marker: dict|None}],
        按目录排序; 无 dir 的记录表示容器缺少 compose 标签 (无法定位目录,
        不能通过本工具卸载, 仅展示).
        """
        found: dict = {}
        ps = self.host.run(
            "%s ps -a --filter label=com.docker.compose.project "
            "--format '{{.Names}}|{{.Image}}|{{.Status}}'" % self.cli)
        if ps.code == 0:
            for line in (ps.out or "").splitlines():
                parts = [p.strip() for p in line.split("|")]
                if len(parts) != 3 or not parts[0]:
                    continue
                name, image, status = parts
                workdir = self._container_compose_dir(name)
                record = found.get(workdir or "")
                if record is None:
                    record = {"dir": workdir, "services": {}, "marker": None}
                    found[workdir or ""] = record
                record["services"][name] = {"image": image, "status": status}
        for extra in extra_dirs:
            extra = (extra or "").strip().rstrip("/")
            if not extra or extra in found:
                continue
            found[extra] = {"dir": extra, "services": {}, "marker": None}
        deployments = []
        for record in found.values():
            services = record["services"]
            has_default_names = any(
                name in SERVICE_CONTAINERS for name in services)
            if record["dir"] is not None:
                record["marker"] = self.read_deploy_marker(record["dir"])
                # 本工具部署的判定: 有标记文件 (新版本, 容器名可自定义),
                # 或容器名仍是内置默认 (旧版本); 别人的 compose 项目不列
                if not (record["marker"] or has_default_names):
                    continue
            elif not has_default_names:
                # 目录未知: 只有内置默认名的容器才是 (旧版手起容器)
                continue
            deployments.append(record)
        deployments.sort(key=lambda r: (r["dir"] is None, r["dir"] or ""))
        return deployments

    def pull_image(self, image: str,
                   on_line: Optional[Callable[[str], None]] = None,
                   on_idle: Optional[Callable[[float], None]] = None,
                   idle_interval: float = 5.0) -> CommandResult:
        """docker pull, 流式回调输出行; 静默超过 idle_interval 秒时回调 on_idle.

        超时(远端无响应)转换为退出码 1 的结果而非异常, 便于上层弹窗重试.
        """
        image = normalize_image(image)
        self.log("开始 %s pull %s ..." % (self.runtime_name, image))
        try:
            result = self.host.run_stream(
                "%s pull %s" % (self.cli, shlex.quote(image)), timeout=1800,
                on_line=on_line, on_idle=on_idle, idle_interval=idle_interval,
            )
        except RemoteError as exc:
            self.log("%s pull 中断: %s" % (self.runtime_name, exc), "error")
            return CommandResult(
                1,
                "%s pull 超时中断: 远端长时间无响应, 网络可能不通或 registry "
                "不可达 (%s)" % (self.runtime_name, exc),
                "",
            )
        if result.code == 0:
            self.log("%s pull 完成: %s" % (self.runtime_name, image), "ok")
        else:
            self.log("%s pull 失败 (退出码 %d)" % (self.runtime_name, result.code), "error")
        return result

    def load_tar(self, svc: str, local_tar: str, image: str,
                 remote_images_dir: str,
                 on_progress: Optional[Callable[[int, int], None]] = None,
                 on_line: Optional[Callable[[str], None]] = None) -> str:
        """上传本地镜像包并 docker load, 返回实际可用的镜像名.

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
        self.log("镜像包上传完成, 执行 %s load ..." % self.runtime_name)
        result = self.host.run_stream(
            "%s load -i %s" % (self.cli, shlex.quote(remote_tar)), timeout=1800,
            on_line=on_line
        )
        self.host.run("rm -f %s" % shlex.quote(remote_tar))

        if result.code != 0:
            output = (result.out or "") + (result.err or "")
            raise DockerError(
                "%s load 失败 (退出码 %d): %s"
                % (self.runtime_name, result.code, excerpt(output))
            )
        names = re.findall(r"Loaded image: (\S+)", result.out)
        ids = re.findall(r"Loaded image ID: (\S+)", result.out)

        # 判定顺序按"包说了算"优先: 包内 tag 与目标名一致时, docker load 已把
        # 目标名指向刚导入的镜像, 返回目标名安全; 包内是其它名字时必须用包内
        # 名 — 不能因目标名在执行机上已存在就返回它 (旧镜像顶着同名标签,
        # 部署就会继续用旧镜像, 用户上传的包等于白传).
        if image in names:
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
            # 包内只有镜像 ID (未打 tag 的包): 重打标签, 目标名指向刚导入的镜像
            tag_result = self.host.run(
                "%s tag %s %s" % (self.cli, shlex.quote(ids[0]), shlex.quote(image)))
            if tag_result.code == 0:
                self.log("镜像已重打标签为 %s" % image, "ok")
                return image
        if self.image_exists(image):
            # docker load 输出无法解析 (老版本输出差异): 包内 tag 与目标名一致时
            # load 已把目标名指向新镜像, 返回目标名安全; 包内为其它名字时无法
            # 区分, 保守返回目标名 (上层 _ensure_image 的 ID 比对是兜底)
            self.log("镜像导入完成, 目标镜像名 %s 可用" % image, "ok")
            return image
        raise DockerError(
            "%s load 完成, 但未检测到镜像 %s (输出: %s)"
            % (self.runtime_name, image, excerpt(result.out))
        )

    # ------------------------------------------------------------ compose

    def _in_dir(self, remote_dir: str, subcommand: str) -> str:
        return "cd %s && %s %s" % (shlex.quote(remote_dir), self.compose_cmd, subcommand)

    def compose_up(self, remote_dir: str,
                   on_line: Optional[Callable[[str], None]] = None) -> CommandResult:
        # --force-recreate: compose 配置未变时不会动已有容器; 重新部署必须重建
        # 才能应用新上传的 prometheus.yml (采集目标变更), 并替换仍在崩溃循环的
        # 旧容器 (否则要等 Docker 重启退避约 60s 到点才自愈, 健康检查会误报失败)
        self.log("执行 %s up -d --force-recreate ..." % self.compose_cmd)
        result = self.host.run_stream(
            self._in_dir(remote_dir, "up -d --force-recreate"),
            timeout=900, on_line=on_line,
        )
        return result

    def compose_ps(self, remote_dir: str) -> CommandResult:
        return self.host.run(self._in_dir(remote_dir, "ps"), timeout=120)

    def compose_down(self, remote_dir: str,
                     on_line: Optional[Callable[[str], None]] = None) -> CommandResult:
        return self.host.run_stream(self._in_dir(remote_dir, "down"),
                                    timeout=300, on_line=on_line)

    def compose_logs(self, remote_dir: str, tail: int = 200,
                     service: Optional[str] = None) -> CommandResult:
        """compose 日志; service 指定时只取该服务 (定位超时/崩溃时聚焦)."""
        sub = "logs --tail=%d" % tail
        if service:
            sub += " " + shlex.quote(service)
        return self.host.run(self._in_dir(remote_dir, sub), timeout=120)

    def compose_restart(self, remote_dir: str, service: str,
                        on_line: Optional[Callable[[str], None]] = None) -> CommandResult:
        """重启单个 compose 服务 (按服务名, 与容器名无关).

        通用单服务重启入口; 注意单文件 bind mount 的配置变更只在容器
        重建时重新挂载, 增量更新应用新 prometheus.yml 请用
        compose_recreate_service。
        """
        self.log("执行 %s restart %s ..." % (self.compose_cmd, service))
        return self.host.run_stream(
            self._in_dir(remote_dir, "restart %s" % shlex.quote(service)),
            timeout=300, on_line=on_line,
        )

    def compose_recreate_service(self, remote_dir: str, service: str,
                                 on_line: Optional[Callable[[str], None]] = None) -> CommandResult:
        """强制重建单个 compose 服务 (不动其它服务).

        prometheus.yml 是单文件 bind mount: 容器创建时绑定的是旧 inode, 仅
        `compose restart` 不会重新解析挂载, 可能继续读到旧配置/截断内容。
        增量更新写入新采集目标后必须重建容器 (--force-recreate) 重新挂载;
        --no-deps 保证只重建目标服务, Grafana 不受影响。数据卷为宿主机
        bind mount, 重建不会丢历史数据。
        """
        self.log("执行 %s up -d %s %s ..."
                 % (self.compose_cmd, self.recreate_flags, service))
        return self.host.run_stream(
            self._in_dir(remote_dir, "up -d %s %s"
                         % (self.recreate_flags, shlex.quote(service))),
            timeout=300, on_line=on_line,
        )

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

    def grant_dir_write(self, directory: str, owner: str):
        """确保 bind-mount 数据目录可被容器内用户写入 (chown, 失败回退 chmod).

        官方镜像的容器内用户与 SSH 登录用户不同 (prom/prometheus -> nobody:65534,
        grafana/grafana -> grafana:472); mkdir 出来的目录归登录用户所有,
        不放行写权限时容器写入数据目录会 permission denied 反复崩溃重启.
        非 root 登录无法 chown, 此时退回 chmod 放开目录写权限.
        """
        result = self.host.run("chown -R %s %s" % (owner, shlex.quote(directory)))
        if result.code == 0:
            return
        self.log("chown %s -> %s 失败 (%s), 改用 chmod 放开写权限 ..."
                 % (directory, owner, excerpt(result.combined)), "warn")
        result = self.host.run("chmod -R a+rwX %s" % shlex.quote(directory))
        if result.code != 0:
            raise DockerError(
                "数据目录 %s 无法放行容器写权限 (chown/chmod 均失败): %s"
                % (directory, excerpt(result.combined))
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

    def filesystem_type(self, path: str) -> str:
        """查询路径所在文件系统类型 (stat -f -c %T, 如 ext4/xfs/nfs4).

        env 步骤执行时目录可能尚未创建, 失败则逐级回退到最近存在的祖先;
        无法识别 (无 GNU stat / 全部不存在) 返回空串, 由上层跳过检查.
        """
        current = (path or "/").strip() or "/"
        while current:
            result = self.host.run("stat -f -c %T " + shlex.quote(current))
            if result.code == 0 and result.out.strip():
                return result.out.strip().splitlines()[0]
            # 目录尚未创建时逐级回退到最近存在的祖先 ("/data/x" -> "/data" -> "/")
            parent = current.rsplit("/", 1)[0] or "/"
            if parent == current:
                break
            current = parent
        return ""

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

    def published_ports(self, own_dir: Optional[str] = None) -> Set[int]:
        """docker 容器发布的宿主机端口.

        own_dir 指定时只统计该部署目录 (compose working_dir 标签) 的容器 —
        端口冲突检查只豁免"自己"的容器; 其它容器占用的端口必须算冲突,
        否则同机第二套栈会放行到 compose up 才报 port is already allocated.
        """
        command = "%s ps --format '{{.Ports}}'" % self.cli
        if own_dir:
            command = ("%s ps --filter %s --format '{{.Ports}}'" % (
                       self.cli, shlex.quote(
                           "label=com.docker.compose.project.working_dir="
                           + own_dir.rstrip("/"))))
        result = self.host.run(command)
        ports: Set[int] = set()
        for segment in (result.out or "").replace(",", " ").split():
            match = re.match(r".*?:(\d+)->", segment)
            if match:
                ports.add(int(match.group(1)))
        return ports

    def port_conflicts(self, ports: Iterable[int],
                       own_dir: Optional[str] = None) -> List[int]:
        """返回被占用的端口列表 (own_dir 部署目录自身的容器豁免).

        同目录重新部署时, 自己旧容器占的端口不算冲突 (compose 会重建);
        其它 docker 容器与非 docker 进程占用的端口都算冲突, 需交互确认.
        """
        candidates = list(dict.fromkeys(ports))
        listening = self.listening_ports()
        busy = [p for p in candidates if p in listening]
        if not busy:
            return []
        published = self.published_ports(own_dir=own_dir)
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

    def wait_grafana_ready(self, port: int, timeout: float = 300.0, interval: float = 3.0,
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
