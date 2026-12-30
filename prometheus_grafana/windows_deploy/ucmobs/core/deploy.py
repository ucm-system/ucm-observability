# -*- coding: utf-8 -*-
"""部署流水线: 8 步编排 + 步骤事件 + 交互钩子 + 取消.

设计要点 (见 docs/design.md §4.4/§5):
- UI 不做业务: 流水线通过 DeployEvents 汇报进度, 通过 Interaction 询问决策;
- 单线程同步执行, UI 在工作线程调用 run();
- 失败时当前步骤标记 error, 其后步骤标记 skip, run() 返回失败结果而非抛异常;
- 镜像准备策略: 已存在 -> 预选离线包导入 -> 自动 docker pull -> 交互回退.
"""

from __future__ import annotations

import os
import json
import re
import shlex
import shutil
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

import yaml

from .. import __version__
from ..resources import (DASHBOARDS_DIR, DATASOURCE_YML, PROVIDER_YML,
                         load_compose_template, load_prometheus_template)
from .dashboards import collect_dashboards, write_dashboards
from .docker import (DEPLOYMENT_MARKER, DockerError, DockerOps, excerpt,
                     normalize_image, peek_tar, same_image_id, short_image_id)

TARGET_RE = re.compile(r"^(\[[0-9a-fA-F:]+\]|[\w.-]+):(\d+)$")

# Docker 容器名: 字母/数字开头, 其后可为 字母 数字 下划线 点 连字符
CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")

# 容器名缺省值 (与 compose 模板一致; DeployConfig 字段为空时回退)
DEFAULT_CONTAINERS = {"prometheus": "prometheus_server",
                      "grafana": "grafana_server"}

MAX_IMAGE_ATTEMPTS = 3

# 部署目录所在磁盘剩余空间低于该值 (MB) 时提示用户确认
MIN_FREE_MB_WARN = 2048

# Prometheus 指标保留上限 (时间与容量先到为准), 防止监控数据写满磁盘
PROMETHEUS_RETENTION_TIME = "15d"
PROMETHEUS_RETENTION_SIZE = "10GB"

# 数据目录 bind-mount 后归镜像容器内用户写入 (chown 属主, 非 root 登录回退 chmod)
PROMETHEUS_DATA_OWNER = "65534:65534"   # prom/prometheus 镜像内为 nobody
GRAFANA_DATA_OWNER = "472:472"          # grafana/grafana 镜像内为 grafana


class DeployFailed(RuntimeError):
    """部署失败 (业务错误, 消息面向用户)."""


class DeployCancelled(RuntimeError):
    """用户取消."""


def normalize_target(raw: str) -> Optional[str]:
    """归一化单个 vLLM 服务地址为 host:port; 非法返回 None.

    接受三种写法 (指标固定从 /metrics 采集, 路径无意义会被去掉):
    - ip:port           (推荐, 例 10.0.1.9:8000)
    - http://ip:port    (scheme 会被去掉)
    - http://ip:port/v1 (路径会被去掉; /v1 是 OpenAI API 路径, 并非指标路径)
    """
    text = (raw or "").strip()
    cleaned = re.sub(r"^https?://", "", text).split("/")[0].strip()
    if TARGET_RE.match(cleaned):
        return cleaned
    return None


def parse_targets(text: str) -> List[str]:
    """解析多行 vLLM 目标 (host:port), 非法行抛 ValueError."""
    targets: List[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        cleaned = normalize_target(line)
        if cleaned is None:
            raise ValueError(
                "vLLM 地址格式不正确: %r "
                "(推荐 ip:port, 例如 10.0.0.5:8000; 也兼容 http://ip:port 或 "
                "http://ip:port/v1, 会自动归一化)" % raw
            )
        targets.append(cleaned)
    return targets


def resolve_deploy_dir(deploy_dir: str, home: str) -> str:
    """把用户填写的部署目录解析为绝对路径 (~ 与相对路径基于 home)."""
    deploy_dir = (deploy_dir or "").strip()
    if deploy_dir.startswith("~"):
        deploy_dir = home + deploy_dir[1:]
    elif not deploy_dir.startswith("/"):
        deploy_dir = home + "/" + deploy_dir
    return deploy_dir.rstrip("/") or "/"


def format_free_mb(free_mb: int) -> str:
    """磁盘剩余空间展示文本 (入参单位 MB)."""
    if free_mb >= 1024:
        return "%.1fGB" % (free_mb / 1024.0)
    return "%dMB" % free_mb


def _prometheus_config_text(targets: List[str]) -> str:
    """按目标列表生成 prometheus.yml 文本 (部署与增量更新共用)."""
    data = load_prometheus_template()
    scrape_configs = []
    for index, target in enumerate(targets, start=1):
        job_name = "vllm" if index == 1 else "vllm-%d" % index
        scrape_configs.append({
            "job_name": job_name,
            "static_configs": [{"targets": [target]}],
        })
    data["scrape_configs"] = scrape_configs
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _targets_from_prometheus_config(data) -> List[str]:
    """从 prometheus.yml 数据结构提取全部 static_configs 目标 (保序去重).

    增量更新时用于读回执行机上的现有采集目标, 与新目标合并。
    """
    targets: List[str] = []
    for job in (data or {}).get("scrape_configs") or []:
        if not isinstance(job, dict):
            continue
        for static in job.get("static_configs") or []:
            if not isinstance(static, dict):
                continue
            for target in static.get("targets") or []:
                if target and target not in targets:
                    targets.append(str(target))
    return targets


# ---------------------------------------------------------------- 数据结构


@dataclass
class DeployConfig:
    host: str = ""
    port: int = 22
    username: str = "root"
    password: str = ""
    prometheus_image: str = "prom/prometheus:latest"
    grafana_image: str = "grafana/grafana:latest"
    prometheus_port: int = 9090
    grafana_port: int = 3000
    # 容器名 (docker 容器名全主机唯一): 默认沿用模板内置名; 同机部署第二套
    # 监控栈时改容器名避开与第一套的冲突 (否则 compose up 报
    # "The container name ... is already in use")
    prometheus_container: str = "prometheus_server"
    grafana_container: str = "grafana_server"
    vllm_targets: List[str] = field(default_factory=list)
    deploy_dir: str = "~/ucm-observability"
    custom_dashboards: List[str] = field(default_factory=list)
    # 镜像获取方式三选一: online=联网 docker pull / offline=上传本地镜像包 / host=用执行机已有镜像
    image_mode: str = "online"
    offline_tars: Dict[str, str] = field(default_factory=dict)
    health_timeout: float = 300.0

    def __post_init__(self):
        # 兼容旧布尔写法 (旧配置文件/旧调用方传 offline_mode 布尔)
        if isinstance(self.image_mode, bool):
            self.image_mode = "offline" if self.image_mode else "online"
        elif self.image_mode not in ("online", "offline", "host"):
            raise ValueError(
                "未知的镜像获取方式: %r (应为 online/offline/host)" % (self.image_mode,))

    @property
    def offline_mode(self) -> bool:
        """是否离线模式 (向后兼容的只读视图)."""
        return self.image_mode == "offline"

    @property
    def host_mode(self) -> bool:
        """是否执行机镜像模式 (直接使用执行机上已有镜像, 不 pull 不导入)."""
        return self.image_mode == "host"


@dataclass
class StepInfo:
    key: str
    title: str
    index: int
    total: int

    def label(self) -> str:
        return "步骤 %d/%d: %s" % (self.index, self.total, self.title)


@dataclass
class DeployResult:
    ok: bool = False
    grafana_url: str = ""
    prometheus_url: str = ""
    username: str = "admin"
    password: str = "admin"
    remote_dir: str = ""
    message: str = ""
    cancelled: bool = False


class DeployEvents:
    """流水线事件接收器; UI 与 DT 测试各自实现覆写."""

    def on_step_start(self, step: StepInfo):
        pass

    def on_step_end(self, step: StepInfo, status: str, message: str):
        """status: 'ok' | 'error' | 'skip'."""

    def on_progress(self, step: StepInfo, message: str):
        pass

    def on_log(self, message: str, level: str = "info"):
        pass


class Interaction:
    """交互钩子; UI 用对话框实现, DT 测试用脚本实现."""

    def confirm(self, title: str, message: str) -> bool:
        return True

    def choose_image_source(self, svc: str, image: str, reason: str) -> str:
        """返回 'pull' | 'tar' | 'abort'."""
        return "abort"

    def pick_tar_file(self, svc: str) -> Optional[str]:
        return None


# ---------------------------------------------------------------- 流水线


class DeployPipeline:
    STEPS = [
        ("connect", "连接执行机"),
        ("env", "检查环境"),
        ("images", "准备镜像"),
        ("config", "生成配置"),
        ("upload", "上传文件"),
        ("start", "启动服务"),
        ("health", "健康检查"),
        ("done", "部署完成"),
    ]

    def __init__(self, remote, docker: DockerOps, config: DeployConfig,
                 interaction: Interaction, events: DeployEvents,
                 cancel: Optional[Callable[[], bool]] = None):
        self.remote = remote
        self.docker = docker
        self.config = config
        self.interaction = interaction
        self.events = events
        self._cancel = cancel or (lambda: False)
        self._images: Dict[str, str] = {}
        self._remote_dir = ""
        self._staging = ""
        self._remote_arch: Optional[str] = None

    # ------------------------------------------------------------ 入口

    def run(self) -> DeployResult:
        try:
            self._validate()
        except DeployFailed as exc:
            return DeployResult(ok=False, message="部署失败: %s" % exc)
        self._images = {
            "prometheus": normalize_image(self.config.prometheus_image),
            "grafana": normalize_image(self.config.grafana_image),
        }
        # 容器名: 空值回退默认 (与模板内置名一致), 去空白
        self._containers = {
            "prometheus": (self.config.prometheus_container or "").strip()
                          or DEFAULT_CONTAINERS["prometheus"],
            "grafana": (self.config.grafana_container or "").strip()
                       or DEFAULT_CONTAINERS["grafana"],
        }
        aborting = False
        cancelled = False
        failure: Optional[Exception] = None
        try:
            for index, (key, title) in enumerate(self.STEPS, start=1):
                step = StepInfo(key, title, index, len(self.STEPS))
                if aborting:
                    self._end(step, "skip", "已跳过")
                    continue
                self._start(step)
                try:
                    handler = getattr(self, "_step_" + key)
                    message = handler(step) or ""
                    self._end(step, "ok", message)
                except DeployCancelled as exc:
                    cancelled = True
                    aborting = True
                    self._end(step, "error", "已取消: %s" % (exc or "用户请求取消"))
                except Exception as exc:  # noqa: BLE001 - 统一转换为结果
                    aborting = True
                    failure = exc
                    self._end(step, "error", str(exc))
                    if not isinstance(exc, DeployFailed):
                        self.log(traceback.format_exc(), "error")
        finally:
            if self._staging:
                shutil.rmtree(self._staging, ignore_errors=True)

        result = DeployResult(
            ok=not aborting,
            cancelled=cancelled,
            remote_dir=self._remote_dir,
        )
        result.grafana_url = "http://%s:%d" % (self.config.host, self.config.grafana_port)
        result.prometheus_url = "http://%s:%d" % (self.config.host, self.config.prometheus_port)
        if aborting:
            result.message = "已取消部署" if cancelled else "部署失败: %s" % failure
        else:
            result.message = "部署成功"
        return result

    # ------------------------------------------------------------ 事件辅助

    def log(self, message: str, level: str = "info"):
        self.events.on_log(message, level)

    def _progress(self, step: StepInfo, message: str):
        self.events.on_progress(step, message)

    def _start(self, step: StepInfo):
        self.log("==== %s ====" % step.label())
        self.events.on_step_start(step)

    def _end(self, step: StepInfo, status: str, message: str):
        self.events.on_step_end(step, status, message)
        if status == "ok" and message:
            self.log("完成: %s" % message, "ok")
        elif status == "error":
            self.log("失败: %s" % message, "error")

    def _check_cancel(self):
        if self._cancel():
            raise DeployCancelled("用户请求取消")

    # ------------------------------------------------------------ 校验

    def _validate(self):
        config = self.config
        if not config.host.strip():
            raise DeployFailed("请填写执行机地址")
        if not (1 <= int(config.port) <= 65535):
            raise DeployFailed("SSH 端口无效: %s" % config.port)
        if not config.username.strip():
            raise DeployFailed("请填写 SSH 用户名")
        for name, port in (("Prometheus", config.prometheus_port),
                           ("Grafana", config.grafana_port)):
            if not (1 <= int(port) <= 65535):
                raise DeployFailed("%s 端口无效: %s" % (name, port))
        for name, cname in (("Prometheus", config.prometheus_container),
                            ("Grafana", config.grafana_container)):
            cname = (cname or "").strip()
            if not CONTAINER_NAME_RE.match(cname):
                raise DeployFailed(
                    "%s 容器名无效: %r (须以字母/数字开头, 只含 字母 数字 _ . -)"
                    % (name, cname))
        if not config.vllm_targets:
            raise DeployFailed("请至少填写一个 vLLM 服务地址 (host:port)")
        for image in (config.prometheus_image, config.grafana_image):
            if not (image or "").strip():
                raise DeployFailed("容器镜像名不能为空")
        if not (config.deploy_dir or "").strip():
            raise DeployFailed("部署目录不能为空")

    # ------------------------------------------------------------ 各步骤

    def _step_connect(self, step: StepInfo) -> str:
        self._check_cancel()
        config = self.config
        if self.remote.is_connected():
            self.log("SSH 已连接, 复用现有连接 (%s@%s)" % (config.username, config.host))
            return "SSH 已连接"
        self._progress(step, "正在连接 %s@%s:%s ..." % (config.username, config.host, config.port))
        try:
            self.remote.connect(config.host, int(config.port),
                                config.username, config.password)
        except Exception as exc:  # noqa: BLE001 - 网络错误统一处理
            raise DeployFailed(
                "SSH 连接失败: %s (请检查地址/端口/账号密码)" % exc
            )
        self._progress(step, "SSH 连接成功")
        return "SSH 连接成功"

    def _step_env(self, step: StepInfo) -> str:
        self._check_cancel()
        runtime_name = getattr(self.docker, "runtime_name", "docker")
        self._progress(step, "检查 %s 与 %s compose ..."
                       % (runtime_name, runtime_name))
        self.docker.check_docker()
        self.docker.ensure_compose()
        self._progress(step, "检查执行机 CPU 架构 ...")
        self._remote_arch = self.docker.remote_arch()
        home = self.docker.home_dir()
        self._remote_dir = resolve_deploy_dir(self.config.deploy_dir, home)
        self.log("部署目录: %s" % self._remote_dir)
        free_mb = self._check_disk(step)
        self._check_fs_type(step)
        ports = (self.config.prometheus_port, self.config.grafana_port)
        # own_dir=self._remote_dir: 只豁免本部署目录容器的端口 —
        # 其它容器(含同机另一套监控栈)占用的端口必须确认, 不能放行到 compose up 才炸
        conflicts = self.docker.port_conflicts(ports, own_dir=self._remote_dir)
        if conflicts:
            self.log(
                "端口被其他进程占用: %s" % ", ".join(str(p) for p in conflicts),
                "warn",
            )
            ok = self.interaction.confirm(
                "端口被占用",
                "以下端口已被非 %s 进程占用: %s\n是否仍要继续部署?"
                % (runtime_name, ", ".join(str(p) for p in conflicts)),
            )
            if not ok:
                raise DeployFailed("用户取消: 端口被占用 (%s)"
                                   % ", ".join(str(p) for p in conflicts))
            self.log("用户选择继续 (端口: %s)" % ", ".join(map(str, conflicts)), "warn")
        else:
            self._progress(step, "端口检查通过: %s 空闲"
                           % ", ".join(str(p) for p in ports))
        suffix = "" if free_mb is None else ", 磁盘剩余 %s" % format_free_mb(free_mb)
        return "环境就绪 (部署目录 %s%s)" % (self._remote_dir, suffix)

    def _check_disk(self, step: StepInfo) -> Optional[int]:
        """部署目录所在磁盘剩余空间检查, 不足时提示确认; 返回剩余 MB (未知返回 None)."""
        free_mb = self.docker.disk_free_mb(self._remote_dir)
        if free_mb < 0:
            self.log("无法获取磁盘剩余空间 (df), 跳过空间检查", "warn")
            return None
        self.log("部署目录所在磁盘剩余 %s" % format_free_mb(free_mb))
        if free_mb < MIN_FREE_MB_WARN:
            ok = self.interaction.confirm(
                "磁盘空间不足",
                "部署目录 %s 所在磁盘仅剩 %s.\n"
                "监控数据将写入该目录 (Prometheus 指标保留上限 %s 或 %s, "
                "Grafana 数据占用很小).\n是否仍要继续部署?"
                % (self._remote_dir, format_free_mb(free_mb),
                   PROMETHEUS_RETENTION_TIME, PROMETHEUS_RETENTION_SIZE),
            )
            if not ok:
                raise DeployFailed(
                    "磁盘空间不足: 剩余 %s, 建议更换部署目录或清理磁盘"
                    % format_free_mb(free_mb)
                )
            self.log("用户选择继续 (磁盘剩余 %s)" % format_free_mb(free_mb), "warn")
        return free_mb

    def _check_fs_type(self, step: StepInfo) -> str:
        """部署目录文件系统检查: NFS 上部署需用户确认 (见下方确认框说明)."""
        fs_type = self.docker.filesystem_type(self._remote_dir)
        if not fs_type:
            self.log("无法识别部署目录文件系统类型, 跳过文件系统检查", "warn")
            return ""
        self.log("部署目录文件系统: %s" % fs_type)
        if fs_type.lower().startswith("nfs"):
            # Prometheus 官方不支持 NFS 存 TSDB (数据损坏风险); Grafana 首次
            # 启动的 sqlite 建库在 NFS 上可能极慢甚至锁死 (健康检查超时主因)
            ok = self.interaction.confirm(
                "部署目录在 NFS 上",
                "部署目录 %s 位于 NFS 文件系统 (%s).\n\n"
                "Prometheus 官方不支持 NFS 存储监控数据 (有数据损坏风险); "
                "Grafana 首次启动的 sqlite 建库在 NFS 上可能极慢甚至卡死, "
                "是健康检查超时的常见原因.\n"
                "建议把部署目录改到本地磁盘 (如 /data/ucm-observability).\n\n"
                "是否仍要在 NFS 上继续部署?" % (self._remote_dir, fs_type),
            )
            if not ok:
                raise DeployFailed(
                    "部署目录 %s 在 NFS 文件系统上: 建议改用本地磁盘目录后重新部署"
                    % self._remote_dir
                )
            self.log("用户选择在 NFS 部署目录上继续 (%s)" % fs_type, "warn")
        return fs_type

    def _step_images(self, step: StepInfo) -> str:
        summary = []
        for svc in ("prometheus", "grafana"):
            self._check_cancel()
            summary.append("%s: %s" % (svc, self._ensure_image(step, svc)))
        return "; ".join(summary)

    def _check_image_arch(self, step: StepInfo, svc: str, image: str):
        """在线路径镜像架构校验 (已存在 / pull 后), 与离线包路径的清单校验对齐.

        执行机上现存的镜像可能是别处导入/错误镜像源拉取的, 实际架构与
        执行机 CPU 不符时启动即崩 (或执行报 exec format error); 无法读取
        架构时跳过校验 (不阻断部署).
        """
        if not self._remote_arch:
            return
        arch = self.docker.image_arch(image)
        if not arch:
            self.log("[%s] 无法读取镜像 %s 的架构信息, 跳过架构校验"
                     % (svc, image), "warn")
            return
        if arch == self._remote_arch:
            self.log("[%s] 镜像架构匹配: %s (%s)" % (svc, image, arch))
            return
        ok = self.interaction.confirm(
            "镜像架构不匹配",
            "镜像 %s 在执行机上的实际架构为 %s, 与执行机 CPU 架构 (%s) 不符.\n\n"
            "架构不符的镜像通常无法运行 (启动即崩溃或健康检查失败).\n"
            "建议检查镜像源是否按执行机架构提供镜像 (如显式指定带架构后缀的 tag).\n"
            "是否仍要使用该镜像继续部署?"
            % (image, arch, self._remote_arch),
        )
        if not ok:
            raise DeployFailed(
                "镜像 %s 架构 (%s) 与执行机 CPU 架构 (%s) 不匹配: "
                "请改用 %s 架构的镜像" % (image, arch, self._remote_arch,
                                          self._remote_arch)
            )
        self.log("[%s] 用户选择继续使用架构不匹配的镜像 (%s, 执行机 %s)"
                 % (svc, image, self._remote_arch), "warn")

    def _ensure_image(self, step: StepInfo, svc: str) -> str:
        image = self._images[svc]
        self._progress(step, "[%s] 检查镜像 %s ..." % (svc, image))
        # 执行机镜像模式: 只认执行机上已有的镜像, 绝不 pull / 导入
        if self.config.host_mode:
            return self._use_host_image(step, svc, image)

        preselected = self.config.offline_tars.get(svc)
        if preselected and not os.path.isfile(preselected):
            self.log("[%s] 预选镜像包已不存在, 忽略: %s" % (svc, preselected), "warn")
            preselected = None

        if self.docker.image_exists(image):
            if not preselected:
                # 未提供镜像包: 执行机上已有同名镜像即可复用
                self._progress(step, "[%s] 镜像已存在, 跳过下载" % svc)
                self._check_image_arch(step, svc, image)
                return image
            # 提供了镜像包: 同名镜像内容未必相同 (旧构建/坏镜像/同名异包),
            # 必须比对镜像 ID — 只有内容一致才复用, 否则重新导入覆盖标签,
            # 不然旧镜像顶着同名标签继续被 compose 使用, 用户传的包形同虚设
            if self._check_tar_matches_host(step, svc, image, preselected):
                self._check_image_arch(step, svc, image)
                return image
            # 不一致 / 无法比对: 落到下方离线/预选分支, 按镜像包重新导入

        # 离线模式: 只用本地镜像包, 绝不 docker pull
        if self.config.offline_mode:
            if preselected:
                self.log("[%s] 离线模式: 使用本地镜像包 %s" % (svc, preselected))
                self._images[svc] = self._load_tar(step, svc, preselected, image)
                return self._images[svc]
            raise DeployFailed(
                "离线模式下无法获取服务 [%s] 的镜像 %s: 执行机上不存在该镜像, "
                "且未选择本地镜像包. 请选择 Prometheus/Grafana 镜像包后重试, "
                "或切换为联网模式自动拉取" % (svc, image)
            )

        if preselected:
            self.log("[%s] 使用预选离线镜像包: %s" % (svc, preselected))
            self._images[svc] = self._load_tar(step, svc, preselected, image)
            return self._images[svc]

        runtime_name = getattr(self.docker, "runtime_name", "docker")
        self._progress(step, "[%s] 镜像 %s 不存在, 自动 %s pull ..."
                       % (svc, image, runtime_name))
        result = self._pull(step, image)
        if result.code == 0 and self.docker.image_exists(image):
            self._check_image_arch(step, svc, image)
            return image

        reason = excerpt(result.out or "无输出")
        for attempt in range(1, MAX_IMAGE_ATTEMPTS + 1):
            action = self.interaction.choose_image_source(svc, image, reason)
            if action == "abort":
                raise DeployFailed("用户终止: 无法准备服务 [%s] 的镜像 %s" % (svc, image))
            if action == "pull":
                self.log("[%s] 重试 %s pull (第 %d 次) ..."
                         % (svc, runtime_name, attempt))
                result = self._pull(step, image)
                if result.code == 0 and self.docker.image_exists(image):
                    self._check_image_arch(step, svc, image)
                    return image
                reason = excerpt(result.out or "无输出")
                continue
            if action == "tar":
                path = self.interaction.pick_tar_file(svc)
                if path:
                    self._images[svc] = self._load_tar(step, svc, path, image)
                    return self._images[svc]
                self.log("[%s] 未选择镜像包, 重新询问" % svc, "warn")
        raise DeployFailed(
            "镜像准备失败: %s (已尝试 %d 次仍无法获取)" % (image, MAX_IMAGE_ATTEMPTS)
        )

    def _check_tar_matches_host(self, step: StepInfo, svc: str, image: str,
                                local_tar: str) -> bool:
        """执行机上已有同名镜像时, 比对镜像包内容 (镜像 ID).

        - 一致 -> True: 直接复用执行机镜像 (日志明确告知, 不再上传导入);
        - 不一致 -> False: 日志说明差异, 按镜像包重新导入 (load 会把同名
          标签指向包内镜像, 旧镜像变为悬空 <none>);
        - 无法比对 (包无 ID / inspect 失败) -> False: 保守按包导入 —
          用户既然指定了包, 拿不到证据就不应沿用执行机上的旧镜像.
        """
        try:
            info = peek_tar(local_tar)
        except DockerError:
            return False   # 无效包: 交给 _load_tar 的预检给出完整报错
        host_id = self.docker.image_id(image)
        if same_image_id(host_id, info.image_id):
            message = ("[%s] 执行机已有镜像与镜像包内容一致 (ID %s), "
                       "直接使用执行机已有镜像, 跳过导入"
                       % (svc, short_image_id(host_id)))
            self._progress(step, message)
            self.log(message, "ok")
            return True
        if host_id is None or info.image_id is None:
            self.log("[%s] 无法比对执行机镜像与镜像包 (执行机 ID: %s, 镜像包 ID: %s), "
                     "按镜像包重新导入"
                     % (svc, host_id or "未知", info.image_id or "未知"), "warn")
        else:
            self.log("[%s] 执行机已有镜像 %s 与镜像包不一致 (执行机 %s, 镜像包 %s), "
                     "将重新导入镜像包覆盖同名标签"
                     % (svc, image, short_image_id(host_id),
                        short_image_id(info.image_id)), "warn")
        return False

    def _use_host_image(self, step: StepInfo, svc: str, image: str) -> str:
        """执行机镜像模式: 校验镜像在执行机上且用途匹配后直接使用.

        该模式面向"执行机上已手动拉好/导入镜像"的场景 (如离线机房先在
        执行机 docker load 过): UI 端从 docker images 列表选择镜像名并即时
        校验用途; 这里在部署时再校验一遍, 防止手输镜像名或镜像被删后
        静默走向 pull (与用户"用本机镜像"的意图相悖).
        """
        if not self.docker.image_exists(image):
            raise DeployFailed(
                "执行机镜像模式下, 服务 [%s] 的镜像 %s 不在执行机上: "
                "请点 \"选择执行机镜像…\" 从执行机已有镜像中选取, "
                "或切换为联网/离线模式" % (svc, image))
        self._check_image_kind(step, svc, image)
        self._check_image_arch(step, svc, image)
        self.log("[%s] 使用执行机已有镜像: %s" % (svc, image))
        return image

    def _check_image_kind(self, step: StepInfo, svc: str, image: str):
        """校验镜像用途与服务匹配 (依据 entrypoint/cmd 关键字, docker.image_kind).

        不匹配 (拿 Grafana 镜像当 Prometheus 用) 是确定性错误, 直接失败;
        识别不出 (自建镜像) 只警告不阻断; inspect 失败 (老 docker) 跳过.
        """
        kind = self.docker.image_kind(image)
        if kind is None:
            self.log("[%s] 无法读取镜像 %s 的启动命令, 跳过用途校验" % (svc, image),
                     "warn")
            return
        if kind == svc:
            self.log("[%s] 镜像用途校验通过: %s" % (svc, image))
            return
        if kind == "unknown":
            self.log("[%s] 无法识别镜像 %s 的用途 (自建镜像?), 按选择继续"
                     % (svc, image), "warn")
            return
        names = {"prometheus": "Prometheus", "grafana": "Grafana"}
        raise DeployFailed(
            "镜像用途不匹配: %s 是 %s 镜像, 不是服务 [%s] 需要的 %s 镜像. "
            "请在 \"选择执行机镜像…\" 中改选正确镜像, 或切换镜像获取方式"
            % (image, names.get(kind, kind), svc, names[svc]))

    # docker pull 输出中的重复性进度行 (可带 layer ID 前缀 "abc123: ");
    # 仅节流进主日志, 步骤详情仍逐行刷新
    _PULL_NOISY_LINE = re.compile(
        r"^(?:[0-9a-f]{12}: )?(Downloading|Extracting|Verifying|Pulling fs|Waiting)\b"
    )
    PULL_LOG_THROTTLE_S = 5.0

    def _pull(self, step: StepInfo, image: str):
        state = {"last_noisy_log": 0.0}
        runtime_name = getattr(self.docker, "runtime_name", "docker")

        def _on_line(line: str):
            self._check_cancel()  # 有输出时也响应取消 (拉取中可随时中止)
            line = (line or "").rstrip()
            if not line:
                return
            self._progress(step, "[%s] %s" % (image, line))
            now = time.monotonic()
            if self._PULL_NOISY_LINE.match(line.strip()):
                # 进度行最多每 5 秒进一次主日志
                if now - state["last_noisy_log"] >= self.PULL_LOG_THROTTLE_S:
                    state["last_noisy_log"] = now
                    self.log("%s pull %s: %s" % (runtime_name, image, line.strip()))
            else:
                # 里程碑行 (Pulling from / Digest / Status / 错误) 全部进主日志
                self.log("%s pull %s: %s" % (runtime_name, image, line.strip()))

        def _on_idle(elapsed: float):
            self._check_cancel()  # 静默期同样响应取消
            message = ("%s pull %s 无新输出 %.0fs (下载较慢或网络不可达), "
                       "可点 \"取消\" 中止 ..." % (runtime_name, image, elapsed))
            self.log(message, "warn")
            self._progress(step, "[%s] %s" % (image, message))

        return self.docker.pull_image(image, on_line=_on_line, on_idle=_on_idle)

    def _load_tar(self, step: StepInfo, svc: str, local_tar: str, image: str) -> str:
        self._check_cancel()

        # 上传前预检: 无效的包立即失败 (避免上传 1GB 后才发现), 并做架构比对
        try:
            info = peek_tar(local_tar)
        except DockerError as exc:
            raise DeployFailed(str(exc))
        if info.repo_tag:
            self.log("[%s] 镜像包内镜像: %s (架构: %s)"
                 % (svc, info.repo_tag, info.architecture or "未知"))
        if info.architecture and self._remote_arch \
                and info.architecture != self._remote_arch:
            ok = self.interaction.confirm(
                "镜像架构不匹配",
                "服务 [%s] 的镜像包架构为 %s, 而执行机 CPU 架构为 %s.\n"
                "架构不匹配的镜像通常无法运行 (或健康检查失败).\n"
                "是否仍要导入该镜像包?" % (svc, info.architecture, self._remote_arch),
            )
            if not ok:
                raise DeployFailed(
                    "镜像包架构不匹配: 包为 %s, 执行机为 %s; 请下载 %s 架构的镜像包"
                    % (info.architecture, self._remote_arch, self._remote_arch)
                )
            self.log("[%s] 用户选择继续导入架构不匹配的镜像包 (%s -> %s)"
                     % (svc, info.architecture, self._remote_arch), "warn")

        images_dir = self._remote_dir + "/images"
        total_size = os.path.getsize(local_tar)

        def _on_progress(done: int, total: int):
            percent = int(done * 100 / total) if total else 100
            self._progress(
                step,
                "[%s] 上传镜像包: %d%% (%s / %s)"
                % (svc, percent, _mb(done), _mb(total or total_size)),
            )

        def _on_line(line: str):
            self._progress(step, "[%s] %s" % (svc, line))

        return self.docker.load_tar(
            svc, local_tar, image, images_dir,
            on_progress=_on_progress, on_line=_on_line,
        )

    def _step_config(self, step: StepInfo) -> str:
        self._check_cancel()
        self._staging = tempfile.mkdtemp(prefix="ucmobs_stage_")
        self._progress(step, "生成 prometheus.yml (%d 个采集目标) ..."
                       % len(self.config.vllm_targets))
        self._stage_prometheus()
        self._progress(step, "生成 docker-compose.yaml ...")
        self._stage_compose()
        shutil.copy(DATASOURCE_YML, os.path.join(self._staging, "grafana-datasource.yml"))
        shutil.copy(PROVIDER_YML, os.path.join(self._staging, "grafana-dashboard-provider.yml"))

        custom_count = len(self.config.custom_dashboards)
        self._progress(step, "收集面板 (内置 + 自定义 %d 个) ..." % custom_count)
        items = collect_dashboards(
            DASHBOARDS_DIR, self.config.custom_dashboards,
            log=lambda message, level="info": self.log(message, level),
        )
        write_dashboards(items, os.path.join(self._staging, "dashboards"))
        self.log("待导入面板 %d 个: %s"
                 % (len(items), ", ".join(item.title for item in items)))
        self._stage_deploy_marker()
        return "配置已生成 (面板 %d 个)" % len(items)

    def _stage_deploy_marker(self):
        """部署标记文件 (随部署文件上传到部署目录).

        供本工具日后探测/展示/卸载: DockerOps.find_deployments 读取
        (容器 compose 标签定位目录, 标记文件补充部署信息). 只记录非敏感
        信息 — 镜像/端口/采集目标/时间, 绝不写密码.
        """
        info = {
            "schema": "ucmobs-deploy/1",
            "tool_version": __version__,
            "deployed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "host": self.config.host,
            "remote_dir": self._remote_dir,
            "image_mode": self.config.image_mode,
            "images": dict(self._images),
            "containers": dict(self._containers),
            "runtime": getattr(self.docker, "runtime_kind", "docker"),
            "ports": {"prometheus": int(self.config.prometheus_port),
                      "grafana": int(self.config.grafana_port)},
            "vllm_targets": list(self.config.vllm_targets),
            "custom_dashboards": len(self.config.custom_dashboards),
        }
        path = os.path.join(self._staging, DEPLOYMENT_MARKER)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(info, fh, ensure_ascii=False, indent=2)

    def _stage_prometheus(self):
        with open(os.path.join(self._staging, "prometheus.yml"), "w",
                  encoding="utf-8") as fh:
            fh.write(_prometheus_config_text(self.config.vllm_targets))

    def _stage_compose(self):
        compose = load_compose_template()
        services = compose.setdefault("services", {})
        persistence = {
            "prometheus": "${PWD}/prom-data:/prometheus",
            "grafana": "${PWD}/grafana-data:/var/lib/grafana",
        }
        ports = {
            "prometheus": "%d:9090" % int(self.config.prometheus_port),
            "grafana": "%d:3000" % int(self.config.grafana_port),
        }
        # 显式给出启动参数并限制指标保留, 防止监控数据无限增长写满磁盘
        prometheus_command = [
            "--config.file=/etc/prometheus/prometheus.yml",
            "--storage.tsdb.path=/prometheus",
            "--storage.tsdb.retention.time=%s" % PROMETHEUS_RETENTION_TIME,
            "--storage.tsdb.retention.size=%s" % PROMETHEUS_RETENTION_SIZE,
            "--web.enable-lifecycle",
        ]
        for svc, image in self._images.items():
            service = services.get(svc)
            if service is None:
                continue
            if image:
                service["image"] = image
            # 容器名可配置: docker 容器名全主机唯一, 同机第二套栈必须改名,
            # 否则 compose up 报 "The container name ... is already in use"
            service["container_name"] = self._containers[svc]
            service["ports"] = [ports[svc]]
            service["restart"] = "unless-stopped"
            if svc == "prometheus":
                service["command"] = list(prometheus_command)
                if getattr(self.docker, "runtime_kind", "docker") == "containerd":
                    # host.docker.internal is the UI's default same-host target.
                    # Docker Desktop provides it implicitly; nerdctl needs an
                    # explicit host-gateway mapping (nerdctl >= 1.3).
                    hosts = service.setdefault("extra_hosts", [])
                    if "host.docker.internal:host-gateway" not in hosts:
                        hosts.append("host.docker.internal:host-gateway")
            volumes = service.setdefault("volumes", [])
            if persistence[svc] not in volumes:
                volumes.append(persistence[svc])
        with open(os.path.join(self._staging, "docker-compose.yaml"), "w", encoding="utf-8") as fh:
            yaml.safe_dump(compose, fh, sort_keys=False, allow_unicode=True)

    def _step_upload(self, step: StepInfo) -> str:
        self._check_cancel()
        data_dirs = [self._remote_dir,
                     self._remote_dir + "/prom-data",
                     self._remote_dir + "/grafana-data"]
        self.docker.make_dirs(*data_dirs)
        # 数据目录是 bind mount, 需放行给镜像容器内用户 (nobody/grafana) 写入,
        # 否则容器启动后写入数据目录 permission denied 会反复重启
        self._progress(step, "放行数据目录写权限 (prometheus=nobody, grafana=grafana) ...")
        self.docker.grant_dir_write(self._remote_dir + "/prom-data",
                                    PROMETHEUS_DATA_OWNER)
        self.docker.grant_dir_write(self._remote_dir + "/grafana-data",
                                    GRAFANA_DATA_OWNER)
        self._progress(step, "上传部署文件到 %s ..." % self._remote_dir)

        def _on_file(rel: str, index: int, count: int):
            self._progress(step, "上传 %s (%d/%d) ..." % (rel, index, count))

        uploaded = self.remote.upload_dir(self._staging, self._remote_dir, on_file=_on_file)
        return "已上传 %d 个文件" % len(uploaded)

    def _step_start(self, step: StepInfo) -> str:
        self._check_cancel()
        runtime_name = getattr(self.docker, "runtime_name", "docker")
        result = self.docker.compose_up(
            self._remote_dir,
            on_line=lambda line: self._progress(step, line),
        )
        if result.code != 0:
            logs = self.docker.compose_logs(self._remote_dir)
            if logs.out.strip():
                self.log("---- %s compose logs ----" % runtime_name, "error")
                self.log(logs.out.strip(), "error")
            raise DeployFailed("%s compose up 失败 (退出码 %d), 详见日志"
                               % (runtime_name, result.code))
        return "容器已启动"

    def _step_health(self, step: StepInfo) -> str:
        self._check_cancel()
        runtime_name = getattr(self.docker, "runtime_name", "docker")
        ps = self.docker.compose_ps(self._remote_dir)
        self.log(ps.out.strip() or "(compose ps 无输出)")
        if not self.docker.all_containers_up(ps.out):
            logs = self.docker.compose_logs(self._remote_dir)
            if logs.out.strip():
                self.log("---- %s compose logs ----" % runtime_name, "error")
                self.log(logs.out.strip(), "error")
            raise DeployFailed("容器未能正常运行, 详见日志")

        self._progress(step, "容器运行正常, 等待 Grafana 就绪 ...")
        ready = self.docker.wait_grafana_ready(
            self.config.grafana_port, timeout=self.config.health_timeout,
            on_poll=lambda attempt, timeout: self._progress(
                step, "等待 Grafana 就绪 (第 %d 次探测, 最长 %.0fs) ..." % (attempt, timeout)
            ),
        )
        if not ready:
            if self._cancel():
                raise DeployCancelled("等待 Grafana 就绪时取消")
            logs = self.docker.compose_logs(self._remote_dir)
            if logs.out.strip():
                self.log("---- %s compose logs ----" % runtime_name, "error")
                self.log(logs.out.strip(), "error")
            grafana_logs = self.docker.compose_logs(self._remote_dir, tail=80,
                                                    service="grafana")
            if grafana_logs.out.strip():
                self.log("---- %s compose logs grafana ----" % runtime_name, "error")
                self.log(grafana_logs.out.strip(), "error")
            # 超时后区分两种情况: 容器还在运行 -> 多半是首次启动建库慢;
            # 容器已退出/重启 -> 崩溃, 提示语不同
            ps_again = self.docker.compose_ps(self._remote_dir)
            if self.docker.all_containers_up(ps_again.out):
                hint = ""
                if not grafana_logs.out.strip():
                    hint = (" (Grafana 无任何日志输出, 疑似卡在启动早期或启动即崩溃 — "
                            "NFS 上的 sqlite 初始化可能锁死进程或触发段错误, "
                            "请核对容器退出码)")
                raise DeployFailed(
                    "Grafana 健康检查超时 (%.0fs): 容器均在运行但 Grafana 尚未应答%s — "
                    "首次启动建库较慢 (NFS/慢磁盘常见), 稍候通常即可就绪, "
                    "可用浏览器访问 Grafana 面板确认; 详见日志"
                    % (self.config.health_timeout, hint)
                )
            raise DeployFailed(
                "Grafana 健康检查超时 (%.0fs), 且容器已退出或重启中 "
                "(疑似崩溃, 而非启动慢), 详见日志" % self.config.health_timeout
            )
        return "Prometheus 与 Grafana 均已就绪"

    def _step_done(self, step: StepInfo) -> str:
        result = DeployResult(ok=True)
        result.grafana_url = "http://%s:%d" % (self.config.host, self.config.grafana_port)
        result.prometheus_url = "http://%s:%d" % (self.config.host, self.config.prometheus_port)
        self.log("==============================================", "ok")
        self.log("部署成功!", "ok")
        self.log("Grafana 面板:  %s  (账号 admin / admin)" % result.grafana_url, "ok")
        self.log("Prometheus:    %s" % result.prometheus_url, "ok")
        self.log("部署目录:      %s" % self._remote_dir, "info")
        self.log("==============================================", "ok")
        return "Grafana 面板: %s" % result.grafana_url


# ---------------------------------------------------------------- 卸载


class UninstallFlow:
    STEPS = [
        ("stop", "停止服务"),
        ("clean", "清理文件"),
    ]

    def __init__(self, docker: DockerOps, remote_dir: str, events: DeployEvents,
                 remove_data: bool = False, cancel: Optional[Callable[[], bool]] = None):
        self.docker = docker
        self.remote_dir = remote_dir
        self.events = events
        self.remove_data = remove_data
        self._cancel = cancel or (lambda: False)

    def run(self) -> bool:
        failure: Optional[Exception] = None
        for index, (key, title) in enumerate(self.STEPS, start=1):
            step = StepInfo(key, title, index, len(self.STEPS))
            if failure is not None:
                self.events.on_step_end(step, "skip", "已跳过")
                continue
            self.events.on_log("==== %s ====" % step.label())
            self.events.on_step_start(step)
            try:
                message = getattr(self, "_step_" + key)(step) or ""
                self.events.on_step_end(step, "ok", message)
            except Exception as exc:  # noqa: BLE001
                failure = exc
                self.events.on_step_end(step, "error", str(exc))
                self.events.on_log("卸载失败: %s" % exc, "error")
        return failure is None

    def _remote_dir_exists(self) -> bool:
        result = self.docker.host.run("test -d %s && echo yes || echo no"
                                      % shlex.quote(self.remote_dir))
        return result.out.strip().endswith("yes")

    def _step_stop(self, step: StepInfo) -> str:
        if self._cancel():
            raise DeployCancelled()
        if not self._remote_dir_exists():
            self.events.on_log("部署目录不存在, 无需停止: %s" % self.remote_dir)
            return "无已部署服务"
        # 卸载不走部署流水线的 env 步骤, compose 形式 (插件版 `docker compose` /
        # 独立版 `docker-compose`) 从未被探测, DockerOps 默认按插件版拼命令 —
        # 只有独立版 docker-compose 的执行机会报 'compose' is not a docker
        # command. 先探测再 down.
        self.docker.ensure_compose()
        result = self.docker.compose_down(
            self.remote_dir,
            on_line=lambda line: self.events.on_progress(step, line),
        )
        if result.code != 0:
            runtime_name = getattr(self.docker, "runtime_name", "docker")
            raise DeployFailed("%s compose down 失败: %s"
                               % (runtime_name, excerpt(result.combined)))
        return "容器已停止并移除"

    def _step_clean(self, step: StepInfo) -> str:
        if self._cancel():
            raise DeployCancelled()
        if self.remove_data:
            self.docker.remove_dir(self.remote_dir)
            return "已删除部署目录(含数据): %s" % self.remote_dir
        return "已保留部署目录与数据: %s" % self.remote_dir


# ---------------------------------------------------------------- 增量更新


class UpdateFlow:
    """在已有部署上增量更新: 追加 vLLM 采集目标 + 上传自定义面板.

    与重新部署的区别: 不动镜像与容器编排 — 面板直接上传到部署目录的
    dashboards/, Grafana 文件 provider 周期扫描 (默认 10s) 自动加载;
    采集目标有变化时重写 prometheus.yml, 并强制重建 prometheus 容器
    (单文件 bind mount 必须重建容器才会重新挂载新配置; --no-deps 不动
    Grafana; 历史数据在 prom-data 卷, 不丢失)。适合给已在运行的监控栈
    加新服务 / 新面板, 不影响已有数据与面板。
    """

    STEPS = [
        ("connect", "连接执行机"),
        ("check", "检查现有部署"),
        ("targets", "合并采集目标"),
        ("dashboards", "上传面板"),
        ("apply", "应用配置"),
    ]

    def __init__(self, remote, docker, config: DeployConfig, events,
                 cancel: Optional[Callable[[], bool]] = None):
        self.remote = remote
        self.docker = docker
        self.config = config
        self.events = events
        self._cancel = cancel or (lambda: False)
        self._remote_dir = ""
        self._existing_targets: List[str] = []
        self._merged_targets: List[str] = []
        self._marker: Optional[dict] = None
        self._ports: Dict[str, int] = {}

    # ------------------------------------------------------------ 编排

    def run(self) -> DeployResult:
        try:
            self._validate()
        except DeployFailed as exc:
            return DeployResult(ok=False, message="更新失败: %s" % exc)
        failure: Optional[Exception] = None
        cancelled = False
        for index, (key, title) in enumerate(self.STEPS, start=1):
            step = StepInfo(key, title, index, len(self.STEPS))
            if failure is not None:
                self.events.on_step_end(step, "skip", "已跳过")
                continue
            self.events.on_log("==== %s ====" % step.label())
            self.events.on_step_start(step)
            try:
                message = getattr(self, "_step_" + key)(step) or ""
                self.events.on_step_end(step, "ok", message)
            except DeployCancelled as exc:
                cancelled = True
                failure = exc
                self.events.on_step_end(step, "error", str(exc))
                self.events.on_log("已取消: %s" % exc, "warn")
            except Exception as exc:  # noqa: BLE001
                failure = exc
                self.events.on_step_end(step, "error", str(exc))
                self.events.on_log("更新失败: %s" % exc, "error")
        if failure is None:
            result = DeployResult(ok=True)
            result.remote_dir = self._remote_dir
            # 端口以部署为准 (旧部署无标记时从远端 compose 解析), 不采信界面输入
            grafana_port = self._ports.get("grafana") or self.config.grafana_port
            prom_port = self._ports.get("prometheus") or self.config.prometheus_port
            result.grafana_url = "http://%s:%d" % (self.config.host, grafana_port)
            result.prometheus_url = "http://%s:%d" % (self.config.host, prom_port)
            return result
        if cancelled:
            return DeployResult(ok=False, message="更新已取消")
        return DeployResult(ok=False, message="更新失败: %s" % failure)

    def _log(self, message: str, level: str = "info"):
        self.events.on_log(message, level)

    def _progress(self, step: StepInfo, message: str):
        self.events.on_progress(step, message)

    def _check_cancel(self):
        if self._cancel():
            raise DeployCancelled("用户请求取消")

    # ------------------------------------------------------------ 校验

    def _validate(self):
        config = self.config
        if not config.host.strip():
            raise DeployFailed("请填写执行机地址")
        if not (1 <= int(config.port) <= 65535):
            raise DeployFailed("SSH 端口无效: %s" % config.port)
        if not config.username.strip():
            raise DeployFailed("请填写 SSH 用户名")
        if not (config.deploy_dir or "").strip():
            raise DeployFailed("请填写部署目录")
        # 追加目标可为空 (仅上传面板), 但填了的必须合法
        for target in config.vllm_targets:
            if not TARGET_RE.match(target):
                raise DeployFailed(
                    "vLLM 服务地址格式不正确: %s (推荐 ip:port)" % target)
        if not config.vllm_targets and not config.custom_dashboards:
            raise DeployFailed("请先填写要追加的 vLLM 服务地址, 或添加自定义面板文件")

    # ------------------------------------------------------------ 步骤

    def _step_connect(self, step: StepInfo) -> str:
        self._check_cancel()
        config = self.config
        if self.remote.is_connected():
            self._log("SSH 已连接, 复用现有连接 (%s@%s)"
                      % (config.username, config.host))
            return "SSH 已连接"
        self._progress(step, "正在连接 %s@%s:%s ..."
                       % (config.username, config.host, config.port))
        try:
            self.remote.connect(config.host, int(config.port),
                                config.username, config.password)
        except Exception as exc:  # noqa: BLE001 - 网络错误统一处理
            raise DeployFailed(
                "SSH 连接失败: %s (请检查地址/端口/账号密码)" % exc)
        self._progress(step, "SSH 连接成功")
        return "SSH 连接成功"

    def _step_check(self, step: StepInfo) -> str:
        self._check_cancel()
        home = self.docker.home_dir()
        self._remote_dir = resolve_deploy_dir(self.config.deploy_dir, home)
        self._progress(step, "部署目录: %s" % self._remote_dir)
        # 增量更新的前提: 该目录确有本工具形态的部署 (compose + prometheus.yml)
        compose = self.docker.host.run(
            "cat %s" % shlex.quote(self._remote_dir + "/docker-compose.yaml"))
        if compose.code != 0 or not (compose.out or "").strip():
            raise DeployFailed(
                "目录 %s 不是已部署的监控栈 (缺少 docker-compose.yaml)。\n"
                "请核对部署目录, 或用 \"查看已部署…\" 把已有部署的目录载入界面"
                % self._remote_dir)
        prom = self.docker.host.run(
            "cat %s" % shlex.quote(self._remote_dir + "/prometheus.yml"))
        if prom.code != 0 or not (prom.out or "").strip():
            raise DeployFailed(
                "目录 %s 缺少 prometheus.yml, 无法合并采集目标" % self._remote_dir)
        try:
            self._existing_targets = _targets_from_prometheus_config(
                yaml.safe_load(prom.out))
        except yaml.YAMLError as exc:
            raise DeployFailed("解析远端 prometheus.yml 失败: %s" % exc)
        self._marker = self.docker.read_deploy_marker(self._remote_dir)
        if self._marker:
            ports = self._marker.get("ports") or {}
            self._ports = {k: int(v) for k, v in ports.items() if v}
        self._log("现有采集目标 %d 个: %s"
                  % (len(self._existing_targets),
                     ", ".join(self._existing_targets) or "(无)"))
        return "部署目录有效"

    def _step_targets(self, step: StepInfo) -> str:
        self._check_cancel()
        merged = list(self._existing_targets)
        added = []
        for target in self.config.vllm_targets:
            if target in merged:
                self._log("采集目标已存在, 跳过: %s" % target, "warn")
                continue
            merged.append(target)
            added.append(target)
        self._merged_targets = merged
        if not added:
            self._log("无新增采集目标 (prometheus.yml 保持不变)")
            return "无新增采集目标"
        self._log("新增采集目标 %d 个: %s" % (len(added), ", ".join(added)), "ok")
        return "新增 %d 个目标" % len(added)

    def _step_dashboards(self, step: StepInfo) -> str:
        self._check_cancel()
        if not self.config.custom_dashboards:
            self._log("无自定义面板上传")
            return "无面板上传"
        items = collect_dashboards(
            None, self.config.custom_dashboards,
            log=lambda message, level="info": self._log(message, level))
        self._log("待上传面板 %d 个: %s"
                  % (len(items), ", ".join(item.title for item in items)))
        self.docker.make_dirs(self._remote_dir + "/dashboards")
        staging = tempfile.mkdtemp(prefix="ucmobs_update_")
        try:
            names = write_dashboards(items, staging)
            for index, name in enumerate(names, start=1):
                self._progress(step, "上传面板 %s (%d/%d) ..."
                               % (name, index, len(names)))
                self.remote.upload_file(
                    os.path.join(staging, name),
                    "%s/dashboards/%s" % (self._remote_dir, name))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self._log("面板已上传, Grafana 将在 ~10 秒内自动加载 (无需重启)", "ok")
        return "已上传 %d 个面板" % len(items)

    def _step_apply(self, step: StepInfo) -> str:
        self._check_cancel()
        targets_changed = len(self._merged_targets) != len(self._existing_targets)
        if targets_changed:
            self._progress(step, "重写 prometheus.yml (%d 个采集目标) ..."
                           % len(self._merged_targets))
            staging = tempfile.mkdtemp(prefix="ucmobs_update_")
            try:
                local = os.path.join(staging, "prometheus.yml")
                with open(local, "w", encoding="utf-8") as fh:
                    fh.write(_prometheus_config_text(self._merged_targets))
                self.remote.upload_file(
                    local, "%s/prometheus.yml" % self._remote_dir)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        # 单文件 bind mount 在容器创建时绑定旧 inode, 仅 restart 可能仍读到旧/
        # 被截断的配置。只要用户本次仍是带着 vLLM 目标来更新的, 就强制重建
        # prometheus (--no-deps 不动 Grafana) 以确保 prometheus.yml 被重新挂载并生效;
        # 这也修复了旧版本写入了配置但仅 restart 没生效、再次增量更新时目标已
        # 在文件里而被判定"无新增" -> 永远不会重新应用配置的问题。
        if self.config.vllm_targets:
            if not targets_changed:
                self._log("采集目标已写入 prometheus.yml; 重建 prometheus 以重新加载配置 ...")
            self._progress(step, "强制重建 prometheus 容器以应用采集目标 (仅 prometheus, 不动 Grafana) ...")
            self.docker.ensure_compose()
            result = self.docker.compose_recreate_service(
                self._remote_dir, "prometheus",
                on_line=lambda line: self._progress(step, line))
            if result.code != 0:
                raise DeployFailed("重建 prometheus 失败: %s"
                                   % excerpt(result.combined))
            self._log("prometheus 已重建, 新采集目标已生效 (历史数据保留)", "ok")
            self._log("Grafana 看板若已打开, 请刷新页面; "
                      "顶部 job=All, 并将 instance/model_name 选为新增目标", "info")
        else:
            self._log("仅上传面板, 未变更采集目标, 未重建 prometheus")
        marker = self._refresh_marker()
        if marker and marker.get("ports"):
            self._ports = dict(marker["ports"])
        return "更新完成"

    def _refresh_marker(self) -> Optional[dict]:
        """把合并后的采集目标写回部署标记文件 (查看已部署 显示最新状态).

        无标记的旧部署: 从远端 docker-compose.yaml 解析镜像/容器名/端口
        补建标记 (之后探测/卸载/再次更新都有据可查); 解析失败仅告警跳过。
        """
        marker = dict(self._marker) if self._marker else self._build_marker_from_compose()
        if marker is None:
            self._log("未能更新部署标记文件 (读取现有部署信息失败), 跳过", "warn")
            return None
        marker["schema"] = "ucmobs-deploy/1"
        marker["vllm_targets"] = list(self._merged_targets)
        marker["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        staging = tempfile.mkdtemp(prefix="ucmobs_update_")
        try:
            local = os.path.join(staging, DEPLOYMENT_MARKER)
            with open(local, "w", encoding="utf-8") as fh:
                json.dump(marker, fh, ensure_ascii=False, indent=2)
            self.remote.upload_file(
                local, "%s/%s" % (self._remote_dir, DEPLOYMENT_MARKER))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return marker

    def _build_marker_from_compose(self) -> Optional[dict]:
        """旧部署 (无标记文件): 从远端 compose 提取部署信息补建标记."""
        result = self.docker.host.run(
            "cat %s" % shlex.quote(self._remote_dir + "/docker-compose.yaml"))
        try:
            compose = yaml.safe_load(result.out or "")
        except yaml.YAMLError:
            return None
        services = (compose or {}).get("services") or {}
        info: dict = {"tool_version": __version__,
                     "host": self.config.host,
                     "remote_dir": self._remote_dir,
                     "images": {}, "containers": {}, "ports": {}}
        for svc, service in services.items():
            if not isinstance(service, dict):
                continue
            if service.get("image"):
                info["images"][svc] = service["image"]
            if service.get("container_name"):
                info["containers"][svc] = service["container_name"]
            for mapping in service.get("ports") or []:
                match = re.match(r"(\d+):", str(mapping))
                if match:
                    info["ports"][svc] = int(match.group(1))
        return info


def _mb(num_bytes: float) -> str:
    value = num_bytes / (1024.0 * 1024.0)
    if value >= 1024:
        return "%.1fGB" % (value / 1024.0)
    return "%.1fMB" % value
