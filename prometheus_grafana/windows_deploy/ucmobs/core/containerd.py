# -*- coding: utf-8 -*-
"""containerd / nerdctl backend for the deployment tool.

When Docker is not available on the execution host, ``detect_container_runtime``
falls back to nerdctl, which talks directly to containerd.  The rest of the
deployment pipeline (image preparation, compose, health checks, updates and
uninstall) is shared with the Docker backend.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from typing import Callable, Optional

from .docker import DockerError, DockerOps, excerpt, normalize_arch, normalize_image


class NerdctlOps(DockerOps):
    """DockerOps-compatible operations implemented with containerd's nerdctl CLI."""

    def __init__(self, host, log: Optional[Callable] = None,
                 cancelled: Optional[Callable[[], bool]] = None):
        super().__init__(host, log=log, cancelled=cancelled)
        self.cli = "nerdctl"
        self.runtime_name = "nerdctl"
        self.runtime_title = "containerd / nerdctl"
        self.runtime_kind = "containerd"
        self.compose_cmd = "nerdctl compose"
        # nerdctl compose up does not implement Docker Compose's --no-deps.
        # Prometheus has no dependencies, so --force-recreate alone recreates
        # only the target service used by the incremental update flow.
        self.recreate_flags = "--force-recreate"

    # ------------------------------------------------------------ 运行环境

    def check_docker(self) -> str:
        """检查 nerdctl 并确认它能够连接 containerd（接口名沿用 DockerOps）."""
        result = self.host.run("nerdctl --version")
        if result.code != 0 or not result.out.strip():
            raise DockerError(
                "执行机未检测到可用的 nerdctl（containerd 命令行），"
                "请安装 containerd + nerdctl，并确保 nerdctl compose 可用"
            )
        version = result.out.strip().splitlines()[-1]
        info = self.host.run("nerdctl info")
        if info.code != 0 or not info.out.strip():
            raise DockerError(
                "nerdctl 已安装但无法连接 containerd 服务: %s"
                % excerpt(info.combined)
            )
        self.log("nerdctl: %s" % version, "ok")
        self.log("containerd 已连接（通过 nerdctl，不依赖 Docker）", "ok")
        return version

    def ensure_compose(self) -> str:
        result = self.host.run("nerdctl compose version")
        if result.code != 0 or not result.out.strip():
            raise DockerError(
                "执行机未检测到可用的 nerdctl compose，请安装包含 Compose 的 nerdctl（建议 nerdctl-full）"
            )
        self.compose_cmd = "nerdctl compose"
        self.log("nerdctl compose 可用（containerd 运行时）", "ok")
        return self.compose_cmd

    # ------------------------------------------------------------ 镜像查询

    def _inspect_image_json(self, image: str) -> Optional[dict]:
        """Return the docker-compatible nerdctl image inspect object."""
        image = normalize_image(image)
        if not image:
            return None
        result = self.host.run(
            "nerdctl image inspect %s" % shlex.quote(image))
        if result.code != 0 or not (result.out or "").strip():
            return None
        try:
            data = json.loads(result.out)
        except (TypeError, ValueError):
            return None
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) else None

    def image_arch(self, image: str) -> Optional[str]:
        entry = self._inspect_image_json(image)
        if not entry:
            return None
        arch = entry.get("Architecture") or entry.get("architecture")
        if not arch:
            return None
        return normalize_arch(str(arch))

    def image_kind(self, image: str) -> Optional[str]:
        entry = self._inspect_image_json(image)
        if not entry:
            return None
        config = entry.get("Config") or entry.get("config") or {}
        if not isinstance(config, dict):
            return None
        text = json.dumps(
            [config.get("Entrypoint"), config.get("Cmd")]).lower()
        has_prom = "prometheus" in text
        has_graf = "grafana" in text
        if has_prom and not has_graf:
            return "prometheus"
        if has_graf and not has_prom:
            return "grafana"
        return "unknown"

    def image_id(self, image: str) -> Optional[str]:
        # nerdctl's docker-compatible image inspect intentionally returns the
        # platform config digest under Id (same meaning as docker save manifest
        # Config), so the existing tar-vs-host ID comparison still works.
        entry = self._inspect_image_json(image)
        if not entry:
            return None
        value = entry.get("Id") or entry.get("ID") or entry.get("id")
        return str(value) if value else None

    # ------------------------------------------------------------ 容器 / 端口

    def _container_compose_dir(self, container: str) -> Optional[str]:
        """定位 nerdctl compose 容器所属部署目录.

        nerdctl compose does not set Docker Compose's working_dir label.  It
        records ``com.docker.compose.project.config_files`` instead, e.g.
        ``/data/ucm-observability/docker-compose.yaml``.
        """
        result = self.host.run(
            "nerdctl inspect --format '{{json .Config.Labels}}' %s"
            % shlex.quote(container))
        if result.code != 0 or not (result.out or "").strip():
            return None
        try:
            labels = json.loads(result.out)
        except (TypeError, ValueError):
            return None
        if not isinstance(labels, dict):
            return None
        files = labels.get("com.docker.compose.project.config_files") or ""
        for path in str(files).split(","):
            path = path.strip()
            if path:
                directory = posixpath.dirname(path.rstrip("/"))
                if directory:
                    return directory
        return labels.get("com.docker.compose.project.working_dir") or None

    def published_ports(self, own_dir: Optional[str] = None):
        """nerdctl / containerd 容器发布的宿主机端口."""
        command = "nerdctl ps --format '{{.Ports}}'"
        if own_dir:
            # nerdctl uses config_files (absolute path) instead of working_dir.
            compose_file = own_dir.rstrip("/") + "/docker-compose.yaml"
            label = "label=com.docker.compose.project.config_files=" + compose_file
            command = ("nerdctl ps --filter %s --format '{{.Ports}}'"
                       % shlex.quote(label))
        result = self.host.run(command)
        ports = set()
        for segment in (result.out or "").replace(",", " ").split():
            match = re.match(r".*?:(\d+)->", segment)
            if match:
                ports.add(int(match.group(1)))
        return ports


def detect_container_runtime(host, log: Optional[Callable] = None,
                              cancelled: Optional[Callable[[], bool]] = None) -> DockerOps:
    """Return DockerOps when Docker works, otherwise NerdctlOps for containerd.

    Docker stays the preferred backend for backwards compatibility.  If the
    docker client is absent (or its daemon is not reachable), nerdctl talking
    to containerd is selected; both implement the same interface consumed by
    the deployment/update/uninstall flows and the GUI.
    """
    docker = DockerOps(host, log=log, cancelled=cancelled)
    docker_probe = host.run("docker --version")
    if docker_probe.code == 0:
        # A Docker client can be installed while dockerd is stopped.  Do not
        # select it unless the daemon is actually reachable; otherwise the
        # legacy docker-compose path would fail although containerd is healthy.
        docker_info = host.run("docker info")
        if docker_info.code == 0:
            return docker
    nerd_probe = host.run("nerdctl --version")
    if nerd_probe.code == 0:
        if log:
            log("Docker 不可用，使用 containerd / nerdctl 运行时", "ok")
        return NerdctlOps(host, log=log, cancelled=cancelled)
    raise DockerError(
        "执行机未检测到可用的容器运行时：需要 Docker + Docker Compose，"
        "或 containerd + nerdctl（含 nerdctl compose）。\n"
        "Docker 检测: %s\nnerdctl 检测: %s"
        % (excerpt(docker_probe.combined), excerpt(nerd_probe.combined))
    )
