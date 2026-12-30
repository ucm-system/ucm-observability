# -*- coding: utf-8 -*-
"""DT 测试: 无 Docker 时通过 containerd/nerdctl 自动部署."""

import json

import pytest
import yaml

from ucmobs.core.containerd import NerdctlOps, detect_container_runtime
from ucmobs.core.deploy import (DeployConfig, DeployEvents, DeployPipeline,
                                UninstallFlow, UpdateFlow)
from ucmobs.core.docker import DockerError, DockerOps
from ucmobs.core.remote import RemoteHost

from fakes import FakeExec, FakeSSHClient


def _host(handlers=None, execs=None):
    client = FakeSSHClient(handlers=handlers, execs=execs)
    host = RemoteHost(client_factory=lambda *args: client)
    host.connect("10.0.0.5", 22, "root", "pw")
    return host, client


def _nerdctl(handlers=None, execs=None, logs=None):
    host, client = _host(handlers=handlers, execs=execs)
    ops = NerdctlOps(
        host,
        log=(lambda message, level="info": logs.append((message, level)))
        if logs is not None else None,
    )
    return ops, host, client


def _image_json(kind="prometheus", arch="amd64"):
    if kind == "prometheus":
        config = {"Entrypoint": ["/bin/prometheus"], "Cmd": []}
    elif kind == "grafana":
        config = {"Entrypoint": [],
                  "Cmd": ["/usr/share/grafana/bin/grafana", "server"]}
    else:
        config = {"Entrypoint": ["/usr/local/bin/custom"], "Cmd": []}
    return json.dumps([{
        "Id": "sha256:" + "a" * 64,
        "Architecture": arch,
        "Os": "linux",
        "Config": config,
    }])


# ------------------------------------------------------------ runtime 自动选择


def test_detect_runtime_prefers_docker_when_available():
    host, client = _host({
        "docker --version": FakeExec(out="Docker version 27.0.3\n"),
        "docker info": FakeExec(out="Server Version: 27.0.3\n"),
    })
    runtime = detect_container_runtime(host)
    assert type(runtime) is DockerOps
    assert client.commands == ["docker --version", "docker info"]


def test_detect_runtime_falls_back_when_dockerd_is_down():
    host, _client = _host({
        "docker --version": FakeExec(out="Docker version 27.0.3\n"),
        "docker info": FakeExec(code=1, err="Cannot connect to the Docker daemon"),
        "nerdctl --version": FakeExec(out="nerdctl version 2.1.0\n"),
    })
    assert type(detect_container_runtime(host)) is NerdctlOps


def test_detect_runtime_falls_back_to_containerd_nerdctl():
    logs = []
    host, client = _host({
        "docker --version": FakeExec(code=127, err="command not found"),
        "nerdctl --version": FakeExec(out="nerdctl version 2.1.0\n"),
    })
    runtime = detect_container_runtime(
        host, log=lambda message, level="info": logs.append((message, level)))
    assert type(runtime) is NerdctlOps
    assert runtime.cli == "nerdctl"
    assert runtime.compose_cmd == "nerdctl compose"
    assert "docker --version" in client.commands
    assert "nerdctl --version" in client.commands
    assert any("containerd" in message for message, _level in logs)


def test_detect_runtime_reports_both_missing():
    host, _client = _host({
        "docker --version": FakeExec(code=127, err="command not found"),
        "nerdctl --version": FakeExec(code=127, err="command not found"),
    })
    with pytest.raises(DockerError, match="未检测到可用的容器运行时"):
        detect_container_runtime(host)


# ------------------------------------------------------------ nerdctl 环境


def test_nerdctl_check_checks_containerd_connection():
    logs = []
    ops, _host_obj, client = _nerdctl({
        "nerdctl --version": FakeExec(out="nerdctl version 2.1.0\n"),
        "nerdctl info": FakeExec(out="Server:\n Version: 2.1.0\n"),
    }, logs=logs)
    version = ops.check_docker()
    assert "2.1.0" in version
    assert client.commands == ["nerdctl --version", "nerdctl info"]
    assert any("containerd" in message and "nerdctl" in message
               for message, _level in logs)


def test_nerdctl_check_fails_when_unreachable():
    ops, _host_obj, _client = _nerdctl({
        "nerdctl --version": FakeExec(out="nerdctl version 2.1.0\n"),
        "nerdctl info": FakeExec(code=1, err="failed to dial containerd.sock"),
    })
    with pytest.raises(DockerError, match="无法连接 containerd"):
        ops.check_docker()


def test_nerdctl_ensure_compose_uses_nerdctl_compose():
    ops, _host_obj, client = _nerdctl({
        "nerdctl compose version": FakeExec(out="nerdctl compose version 2.1.0\n"),
    })
    assert ops.ensure_compose() == "nerdctl compose"
    assert client.commands == ["nerdctl compose version"]


def test_nerdctl_ensure_compose_missing():
    ops, _host_obj, _client = _nerdctl({
        "nerdctl compose version": FakeExec(code=1, err="unknown command"),
    })
    with pytest.raises(DockerError, match="nerdctl compose"):
        ops.ensure_compose()


# ------------------------------------------------------------ 镜像 / compose


def test_nerdctl_image_metadata_from_inspect_json():
    ops, _host_obj, client = _nerdctl({
        "nerdctl image inspect": FakeExec(out=_image_json()),
    })
    assert ops.image_arch("prom/prometheus:v3.17.0") == "amd64"
    assert ops.image_kind("prom/prometheus:v3.17.0") == "prometheus"
    assert ops.image_id("prom/prometheus:v3.17.0") == "sha256:" + "a" * 64
    assert client.commands
    assert all(command.startswith("nerdctl image inspect ")
               for command in client.commands)


@pytest.mark.parametrize("kind,expected", [
    ("prometheus", "prometheus"),
    ("grafana", "grafana"),
    ("other", "unknown"),
])
def test_nerdctl_image_kind_detects_entrypoint_or_cmd(kind, expected):
    ops, _host_obj, _client = _nerdctl({
        "nerdctl image inspect": FakeExec(out=_image_json(kind)),
    })
    assert ops.image_kind("example/image:latest") == expected


def test_nerdctl_list_images_and_pull():
    logs = []
    ops, _host_obj, client = _nerdctl({
        "nerdctl images": FakeExec(out=(
            "grafana/grafana:13.4.0\nprom/prometheus:v3.17.0\n<none>:<none>\n")),
        "nerdctl pull": FakeExec(out="Pulling from prom/prometheus\n"),
    }, logs=logs)
    assert ops.list_images() == [
        "grafana/grafana:13.4.0", "prom/prometheus:v3.17.0"]
    result = ops.pull_image("prom/prometheus:v3.17.0")
    assert result.code == 0
    assert any(command == "nerdctl pull prom/prometheus:v3.17.0"
               for command in client.commands)


def test_nerdctl_offline_load_uploads_and_uses_nerdctl_load(tmp_path):
    tar = tmp_path / "prom.tar"
    tar.write_bytes(b"fake-docker-archive")
    ops, _host_obj, client = _nerdctl({
        "nerdctl load": FakeExec(out="Loaded image: prom/prometheus:latest\n"),
    })
    result = ops.load_tar("prometheus", str(tar), "prom/prometheus:latest",
                          "/root/obs/images")
    assert result == "prom/prometheus:latest"
    assert any(command.startswith("nerdctl load -i /root/obs/images/")
               for command in client.commands)
    assert "/root/obs/images/prom.tar" in client.sftp.files


def test_nerdctl_compose_up_and_update_recreate_commands():
    ops, _host_obj, client = _nerdctl()
    ops.compose_up("/srv/ucm")
    assert client.commands[-1] == (
        "cd /srv/ucm && nerdctl compose up -d --force-recreate")
    ops.compose_recreate_service("/srv/ucm", "prometheus")
    assert client.commands[-1] == (
        "cd /srv/ucm && nerdctl compose up -d --force-recreate prometheus")
    assert "--no-deps" not in client.commands[-1]


def test_nerdctl_published_ports_use_compose_config_files_label():
    ops, _host_obj, client = _nerdctl({
        "ss -ltn": FakeExec(out=(
            "LISTEN 0 128 0.0.0.0:9090 0.0.0.0:*\n"
            "LISTEN 0 128 0.0.0.0:3000 0.0.0.0:*\n")),
        "nerdctl ps": FakeExec(out=(
            "0.0.0.0:9090->9090/tcp\n"
            "0.0.0.0:3000->3000/tcp\n")),
    })
    assert ops.published_ports("/data/obs") == {9090, 3000}
    assert "com.docker.compose.project.config_files=/data/obs/docker-compose.yaml" \
        in client.commands[-1]
    assert ops.port_conflicts([9090, 3000], own_dir="/data/obs") == []


def test_nerdctl_find_deployments_uses_config_files_label():
    marker = {
        "schema": "ucmobs-deploy/1", "runtime": "containerd",
        "images": {"prometheus": "prom/prometheus:latest",
                   "grafana": "grafana/grafana:latest"},
        "ports": {"prometheus": 9090, "grafana": 3000},
        "vllm_targets": ["10.0.1.9:8000"],
    }
    labels = json.dumps({
        "com.docker.compose.project.config_files":
            "/data/ucm-observability/docker-compose.yaml",
    })
    ops, _host_obj, _client = _nerdctl({
        "nerdctl ps -a": FakeExec(out=(
            "prometheus_server|prom/prometheus:latest|Up 2 hours\n"
            "grafana_server|grafana/grafana:latest|Up 2 hours\n")),
        "nerdctl inspect": FakeExec(out=labels),
        "cat /data/ucm-observability/.ucmobs-deploy.json":
            FakeExec(out=json.dumps(marker)),
    })
    items = ops.find_deployments()
    assert len(items) == 1
    assert items[0]["dir"] == "/data/ucm-observability"
    assert items[0]["marker"] == marker
    assert set(items[0]["services"]) == {
        "prometheus_server", "grafana_server"}


# ------------------------------------------------------------ 完整流程


def _pipeline_handlers():
    return {
        "nerdctl --version": FakeExec(out="nerdctl version 2.1.0\n"),
        "nerdctl info": FakeExec(out="Server:\n Version: 2.1.0\n"),
        "nerdctl compose version": FakeExec(
            out="nerdctl compose version 2.1.0\n"),
        "echo $HOME": FakeExec(out="/root\n"),
        "uname": FakeExec(out="x86_64\n"),
        "ss -ltn": FakeExec(out=""),
        "nerdctl images": FakeExec(out=(
            "prom/prometheus:v3.17.0\ngrafana/grafana:13.4.0\n")),
        "nerdctl image inspect": FakeExec(out=_image_json()),
        "stat -f": FakeExec(out="ext4\n"),
        "nerdctl compose up": FakeExec(out="Container prometheus_server Started\n"),
        "nerdctl compose ps": FakeExec(out=(
            "NAME                 IMAGE                       COMMAND   SERVICE      CREATED         STATUS        PORTS\n"
            "prometheus_server    prom/prometheus:v3.17.0   ...       prometheus   2 seconds ago   Up 1 second   0.0.0.0:9090->9090/tcp\n"
            "grafana_server       grafana/grafana:13.4.0   ...       grafana      2 seconds ago   Up 1 second   0.0.0.0:3000->3000/tcp\n")),
        "command -v curl": FakeExec(out="yes\n"),
        "curl": FakeExec(out="200"),
    }


def test_pipeline_deploys_with_nerdctl_without_docker():
    host, client = _host(handlers=_pipeline_handlers())
    ops = NerdctlOps(host)
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"])
    pipeline = DeployPipeline(host, ops, cfg, DeployEvents(), DeployEvents())
    result = pipeline.run()
    assert result.ok, result.message
    assert any("nerdctl compose up -d --force-recreate" in command
               for command in client.commands)
    assert not any(command.startswith("docker ") for command in client.commands)

    compose = yaml.safe_load(
        client.sftp.files["/root/ucm-observability/docker-compose.yaml"].decode("utf-8"))
    assert compose["services"]["prometheus"]["extra_hosts"] == [
        "host.docker.internal:host-gateway"]
    marker = json.loads(
        client.sftp.files[
            "/root/ucm-observability/.ucmobs-deploy.json"].decode("utf-8"))
    assert marker["runtime"] == "containerd"


def test_update_flow_recreates_prometheus_with_nerdctl():
    marker = {"schema": "ucmobs-deploy/1",
              "images": {"prometheus": "prom/prometheus:latest",
                         "grafana": "grafana/grafana:latest"},
              "ports": {"prometheus": 9090, "grafana": 3000},
              "vllm_targets": ["10.0.1.9:8000"]}
    handlers = {
        "echo $HOME": FakeExec(out="/root\n"),
        "cat /data/obs/docker-compose.yaml": FakeExec(out="services: {}\n"),
        "cat /data/obs/prometheus.yml": FakeExec(out=yaml.safe_dump({
            "scrape_configs": [
                {"job_name": "vllm",
                 "static_configs": [{"targets": ["10.0.1.9:8000"]}]},
            ],
        }, sort_keys=False)),
        "cat /data/obs/.ucmobs-deploy.json": FakeExec(out=json.dumps(marker)),
        "nerdctl compose version": FakeExec(
            out="nerdctl compose version 2.1.0\n"),
        "nerdctl compose up -d --force-recreate prometheus": FakeExec(
            out="Container prometheus_server Recreated\n"),
    }
    host, client = _host(handlers=handlers)
    ops = NerdctlOps(host)
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=["10.0.3.9:8000"])
    result = UpdateFlow(host, ops, cfg, DeployEvents()).run()
    assert result.ok, result.message
    assert any("nerdctl compose up -d --force-recreate prometheus" in command
               for command in client.commands)
    assert not any(command.startswith("docker ") for command in client.commands)
    assert result.remote_dir == "/data/obs"


def test_uninstall_flow_with_nerdctl():
    host, client = _host(handlers={
        "test -d": FakeExec(out="yes\n"),
        "nerdctl compose version": FakeExec(
            out="nerdctl compose version 2.1.0\n"),
        "nerdctl compose down": FakeExec(out="Container stopped\n"),
    })
    ops = NerdctlOps(host)
    flow = UninstallFlow(ops, "/data/obs", DeployEvents(), remove_data=False)
    assert flow.run() is True
    assert any("nerdctl compose down" in command
               for command in client.commands)
    assert not any(command.startswith("docker ") for command in client.commands)
