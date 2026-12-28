# -*- coding: utf-8 -*-
"""DT 测试: ucmobs.core.deploy (流水线步骤/事件/暂存产物/失败路径/卸载)."""

import json
import os

import pytest
import yaml

from ucmobs.core.deploy import (DeployConfig, DeployEvents, DeployPipeline,
                                Interaction, UninstallFlow, UpdateFlow,
                                format_free_mb, normalize_target,
                                parse_targets, resolve_deploy_dir)
from ucmobs.core.docker import DockerOps
from ucmobs.core.remote import RemoteHost

from fakes import FakeExec, FakeSSHClient, FakeSFTP

PS_OK = (
    "NAME                 IMAGE                    STATUS\n"
    "prometheus_server    prom/prometheus:latest   Up 12 seconds\n"
    "grafana_server       grafana/grafana:latest   Up 11 seconds (healthy)\n"
)

VALID_CUSTOM = {
    "title": "自定义面板A",
    "uid": "custom-a",
    "panels": [{"id": 1, "type": "timeseries", "title": "qps"}],
}


class EventRecorder(DeployEvents):
    def __init__(self):
        self.starts = []
        self.ends = []
        self.progress = []
        self.logs = []

    def on_step_start(self, step):
        self.starts.append(step.key)

    def on_step_end(self, step, status, message):
        self.ends.append((step.key, status, message))

    def on_progress(self, step, message):
        self.progress.append((step.key, message))

    def on_log(self, message, level="info"):
        self.logs.append((message, level))

    def status_of(self, key):
        for step_key, status, _m in self.ends:
            if step_key == key:
                return status
        return None

    def step_message(self, key):
        for step_key, _s, message in self.ends:
            if step_key == key:
                return message
        return None


class ScriptedInteraction(Interaction):
    def __init__(self, confirms=None, choices=None, tars=None):
        self.confirms = list(confirms or [])
        self.choices = list(choices or [])
        self.tars = list(tars or [])
        self.asked_choices = []
        self.asked_confirms = []

    def confirm(self, title, message):
        self.asked_confirms.append((title, message))
        return self.confirms.pop(0) if self.confirms else True

    def choose_image_source(self, svc, image, reason):
        self.asked_choices.append((svc, image, reason))
        return self.choices.pop(0) if self.choices else "abort"

    def pick_tar_file(self, svc):
        return self.tars.pop(0) if self.tars else None


def base_handlers(images_output="prom/prometheus:latest\n"):
    """happy path 所需的命令应答."""
    return {
        "docker --version": FakeExec(out="Docker version 27.0.3\n"),
        "docker compose version": FakeExec(out="Docker Compose version v2.29\n"),
        "echo $HOME": FakeExec(out="/root\n"),
        "uname": FakeExec(out="x86_64\n"),      # 执行机架构
        "ss -ltn": FakeExec(out=""),
        "docker images": FakeExec(out=images_output),
        "docker image inspect": FakeExec(out="linux/amd64\n"),  # 镜像实际架构
        "stat -f": FakeExec(out="ext4\n"),      # 部署目录文件系统
        "up -d": FakeExec(out="[+] Running 3/3\n", code=0),
        "docker compose ps": FakeExec(out=PS_OK),
        "command -v curl": FakeExec(out="yes\n"),
        "curl": FakeExec(out="200"),
    }


def build_pipeline(handlers=None, execs=None, sftp=None, config=None,
                   interaction=None, events=None, cancel=None):
    client = FakeSSHClient(execs=execs, sftp=sftp, handlers=handlers)
    host = RemoteHost(client_factory=lambda *args: client)
    docker = DockerOps(host)
    cfg = config or DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"])
    pipeline = DeployPipeline(
        host, docker, cfg,
        interaction or ScriptedInteraction(),
        events or EventRecorder(),
        cancel=cancel,
    )
    return pipeline, host, client, (docker)


def write_custom_dashboard(tmp_path, name="custom.json", payload=None):
    path = tmp_path / name
    path.write_text(json.dumps(payload or VALID_CUSTOM, ensure_ascii=False),
                    encoding="utf-8")
    return str(path)


def write_image_tar(tmp_path, name="prom.tar"):
    path = tmp_path / name
    path.write_bytes(b"\0" * 4096)
    return str(path)


def docker_save_tar(tmp_path, name="prom.tar", tag="prom/prometheus:latest",
                    arch="amd64", config_name="cfg.json"):
    """构造 docker save 形状的镜像包 (manifest.json + config 含 architecture).

    config_name 用 64 位哈希命名时可被 peek_tar 读出镜像 ID (用于内容比对).
    """
    import io
    import json
    import tarfile
    path = tmp_path / name
    manifest = json.dumps([{"Config": config_name, "RepoTags": [tag],
                            "Layers": ["layer/"]}], ensure_ascii=False)
    config = json.dumps({"architecture": arch, "os": "linux"})
    with tarfile.open(str(path), "w") as tar:
        for fname, data in (("manifest.json", manifest), (config_name, config)):
            info = tarfile.TarInfo(fname)
            info.size = len(data.encode("utf-8"))
            tar.addfile(info, io.BytesIO(data.encode("utf-8")))
        info = tarfile.TarInfo("layer.bin")
        payload = b"\0" * 512
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return str(path)


# ------------------------------------------------------------ parse_targets


def test_parse_targets_basic_and_scheme():
    assert parse_targets("10.0.0.5:8000") == ["10.0.0.5:8000"]
    assert parse_targets("http://10.0.0.5:8000/metrics\n10.0.0.6:8001\n\n") == [
        "10.0.0.5:8000", "10.0.0.6:8001"
    ]


def test_parse_targets_ipv6():
    assert parse_targets("[::1]:8000") == ["[::1]:8000"]


def test_parse_targets_invalid():
    with pytest.raises(ValueError, match="格式不正确"):
        parse_targets("just-a-host")
    with pytest.raises(ValueError, match="格式不正确"):
        parse_targets("host:notaport")


@pytest.mark.parametrize("raw,expected", [
    ("10.0.1.9:8000", "10.0.1.9:8000"),
    ("  10.0.1.9:8000  ", "10.0.1.9:8000"),
    ("http://10.0.1.9:8000", "10.0.1.9:8000"),
    ("https://10.0.1.9:8000", "10.0.1.9:8000"),
    ("http://10.0.1.9:8000/v1", "10.0.1.9:8000"),
    ("https://10.0.1.9:8000/metrics", "10.0.1.9:8000"),
    ("[::1]:8000", "[::1]:8000"),
    ("http://[::1]:8000/v1", "[::1]:8000"),
])
def test_normalize_target_accepts_variants(raw, expected):
    assert normalize_target(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "just-a-host", "host:notaport",
                                 "http://host", "10.0.0.5:", "http://"])
def test_normalize_target_rejects_invalid(raw):
    assert normalize_target(raw) is None


# ------------------------------------------------------------ 部署目录解析


@pytest.mark.parametrize("deploy_dir,home,expected", [
    ("~/ucm-observability", "/root", "/root/ucm-observability"),
    ("~", "/root", "/root"),
    ("ucm-observability", "/root", "/root/ucm-observability"),
    ("/data/ucmobs", "/root", "/data/ucmobs"),
    ("/data/ucmobs/", "/root", "/data/ucmobs"),
    ("", "/root", "/root"),
    ("  ~/obs  ", "/home/ops", "/home/ops/obs"),
])
def test_resolve_deploy_dir_variants(deploy_dir, home, expected):
    assert resolve_deploy_dir(deploy_dir, home) == expected


def test_format_free_mb():
    assert format_free_mb(512) == "512MB"
    assert format_free_mb(2048) == "2.0GB"
    assert format_free_mb(80000) == "78.1GB"


# ------------------------------------------------------------ happy path


def test_pipeline_happy_path_all_steps_and_events():
    events = EventRecorder()
    sftp = FakeSFTP()
    pipeline, host, client, _ = build_pipeline(
        handlers=base_handlers(), sftp=sftp, events=events,
    )
    result = pipeline.run()

    assert result.ok, result.message
    assert result.cancelled is False
    assert result.grafana_url == "http://10.0.0.5:3000"
    assert result.prometheus_url == "http://10.0.0.5:9090"
    assert result.remote_dir == "/root/ucm-observability"

    # 步骤顺序与状态
    assert events.starts == [key for key, _t in DeployPipeline.STEPS]
    for key, _title in DeployPipeline.STEPS:
        assert events.status_of(key) == "ok", key
    assert "部署成功" in result.message

    # 上传了完整部署文件
    remote_files = sorted(sftp.files)
    assert remote_files == [
        "/root/ucm-observability/.ucmobs-deploy.json",
        "/root/ucm-observability/dashboards/grafana_connector.json",
        "/root/ucm-observability/dashboards/grafana_numeric_summary.json",
        "/root/ucm-observability/dashboards/grafana_request_status.json",
        "/root/ucm-observability/dashboards/grafana_store.json",
        "/root/ucm-observability/dashboards/grafana_vllm.json",
        "/root/ucm-observability/docker-compose.yaml",
        "/root/ucm-observability/grafana-dashboard-provider.yml",
        "/root/ucm-observability/grafana-datasource.yml",
        "/root/ucm-observability/prometheus.yml",
    ]

    # 日志包含步骤头与最终汇总
    assert any("==== 步骤 1/8: 连接执行机 ====" in m for m, _l in events.logs)
    assert any("部署成功!" in m and lvl == "ok" for m, lvl in events.logs)
    assert any("Grafana 面板" in m for m, _l in events.logs)


def test_pipeline_custom_container_names_written_to_compose(tmp_path):
    """容器名可配置 (同机第二套栈): 自定义名写入 compose, 标记文件记录."""
    sftp = FakeSFTP()
    cfg = DeployConfig(
        host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
        prometheus_container="ucmobs2-prometheus",
        grafana_container="ucmobs2-grafana",
        deploy_dir="/data/stack2",
    )
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), sftp=sftp,
                                       config=cfg)
    result = pipeline.run()
    assert result.ok, result.message

    compose = yaml.safe_load(
        sftp.files["/data/stack2/docker-compose.yaml"].decode("utf-8"))
    assert compose["services"]["prometheus"]["container_name"] == "ucmobs2-prometheus"
    assert compose["services"]["grafana"]["container_name"] == "ucmobs2-grafana"
    marker = json.loads(
        sftp.files["/data/stack2/.ucmobs-deploy.json"].decode("utf-8"))
    assert marker["containers"] == {"prometheus": "ucmobs2-prometheus",
                                    "grafana": "ucmobs2-grafana"}


def test_pipeline_rejects_invalid_container_names():
    """非法容器名 (docker 名规则): 校验失败返回结果对象, 不连 SSH."""
    for bad in ("", "-abc", "a b", "名字!"):
        cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                           prometheus_container=bad)
        pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), config=cfg)
        result = pipeline.run()
        assert not result.ok
        assert "容器名无效" in result.message


def test_pipeline_writes_deploy_marker(tmp_path):
    """部署时在部署目录写入标记文件 (供日后探测/展示/卸载), 不含敏感信息."""
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       prometheus_image="prom/prometheus:v2.53.0",
                       deploy_dir="/data/obs")
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), sftp=sftp,
                                       config=cfg)
    result = pipeline.run()
    assert result.ok, result.message

    raw = sftp.files["/data/obs/.ucmobs-deploy.json"].decode("utf-8")
    marker = json.loads(raw)
    assert marker["schema"] == "ucmobs-deploy/1"
    assert marker["remote_dir"] == "/data/obs"
    assert marker["host"] == "10.0.0.5"
    assert marker["images"] == {"prometheus": "prom/prometheus:v2.53.0",
                                "grafana": "grafana/grafana:latest"}
    assert marker["containers"] == {"prometheus": "prometheus_server",
                                   "grafana": "grafana_server"}
    assert marker["ports"] == {"prometheus": 9090, "grafana": 3000}
    assert marker["vllm_targets"] == ["10.0.1.9:8000"]
    assert marker["deployed_at"] and marker["tool_version"]
    assert "password" not in raw.lower()   # 绝不落密码等敏感信息


def test_pipeline_staged_prometheus_targets_and_compose(tmp_path):
    sftp = FakeSFTP()
    cfg = DeployConfig(
        host="10.0.0.5",
        prometheus_image="prom/prometheus:v2.53.0",
        grafana_image="grafana/grafana",
        prometheus_port=19090,
        grafana_port=13000,
        vllm_targets=["10.0.1.9:8000", "10.0.1.10:8000"],
        deploy_dir="~/obs",
    )
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), sftp=sftp,
                                       config=cfg)
    result = pipeline.run()
    assert result.ok, result.message
    assert result.remote_dir == "/root/obs"

    staged_prom = yaml.safe_load(sftp.files["/root/obs/prometheus.yml"].decode("utf-8"))
    jobs = staged_prom["scrape_configs"]
    assert [j["job_name"] for j in jobs] == ["vllm", "vllm-2"]
    assert jobs[0]["static_configs"][0]["targets"] == ["10.0.1.9:8000"]
    assert jobs[1]["static_configs"][0]["targets"] == ["10.0.1.10:8000"]
    assert staged_prom["global"]["scrape_interval"] == "5s"

    compose = yaml.safe_load(sftp.files["/root/obs/docker-compose.yaml"].decode("utf-8"))
    services = compose["services"]
    assert services["prometheus"]["image"] == "prom/prometheus:v2.53.0"
    assert services["prometheus"]["ports"] == ["19090:9090"]
    assert services["prometheus"]["container_name"] == "prometheus_server"
    assert services["grafana"]["image"] == "grafana/grafana:latest"
    assert services["grafana"]["ports"] == ["13000:3000"]
    assert services["grafana"]["container_name"] == "grafana_server"
    # Prometheus 启动参数含数据保留上限 (时间/容量先到为准)
    command = services["prometheus"]["command"]
    assert "--config.file=/etc/prometheus/prometheus.yml" in command
    assert "--storage.tsdb.path=/prometheus" in command
    assert "--storage.tsdb.retention.time=15d" in command
    assert "--storage.tsdb.retention.size=10GB" in command
    for svc, data_dir in (("prometheus", "prom-data"), ("grafana", "grafana-data")):
        volumes = services[svc]["volumes"]
        assert "${PWD}/%s:" % data_dir in " ".join(volumes)
        assert services[svc]["restart"] == "unless-stopped"


def test_pipeline_grants_data_dir_write_permissions():
    """数据目录 bind-mount 需放行给镜像容器内用户, 否则容器 permission denied 重启."""
    sftp = FakeSFTP()
    pipeline, _host, client, _ = build_pipeline(handlers=base_handlers(), sftp=sftp)
    result = pipeline.run()
    assert result.ok, result.message
    commands = "\n".join(client.commands)
    assert "chown -R 65534:65534 /root/ucm-observability/prom-data" in commands
    assert "chown -R 472:472 /root/ucm-observability/grafana-data" in commands


def test_pipeline_chown_denied_falls_back_to_chmod():
    """非 root 登录 chown 失败时回退 chmod a+rwX, 部署仍应成功."""
    handlers = base_handlers()
    handlers["chown"] = FakeExec(code=1, err="Operation not permitted")
    sftp = FakeSFTP()
    pipeline, _host, client, _ = build_pipeline(handlers=handlers, sftp=sftp)
    result = pipeline.run()
    assert result.ok, result.message
    commands = "\n".join(client.commands)
    assert "chmod -R a+rwX /root/ucm-observability/prom-data" in commands
    assert "chmod -R a+rwX /root/ucm-observability/grafana-data" in commands


def test_pipeline_data_dir_permission_failure_fails_upload():
    """chown/chmod 均失败时上传步骤应失败, 而非等到健康检查才报错."""
    handlers = base_handlers()
    handlers["chown"] = FakeExec(code=1, err="Operation not permitted")
    handlers["chmod"] = FakeExec(code=1, err="Read-only file system")
    events = EventRecorder()
    pipeline, _host, _client, _ = build_pipeline(
        handlers=handlers, sftp=FakeSFTP(), events=events)
    result = pipeline.run()
    assert not result.ok
    assert events.status_of("upload") == "error"
    assert "无法放行容器写权限" in result.message


def test_pipeline_custom_dashboards_uploaded(tmp_path):
    custom = write_custom_dashboard(tmp_path)
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       custom_dashboards=[custom])
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), sftp=sftp,
                                       config=cfg, events=events)
    result = pipeline.run()
    assert result.ok, result.message

    custom_remote = "/root/ucm-observability/dashboards/custom.json"
    assert custom_remote in sftp.files
    payload = json.loads(sftp.files[custom_remote].decode("utf-8"))
    assert payload["title"] == "自定义面板A"
    assert any("待导入面板 6 个" in m for m, _l in events.logs)


# ------------------------------------------------------------ 校验失败


def test_pipeline_validation_failure_returns_result_without_steps():
    events = EventRecorder()
    cfg = DeployConfig(host="", vllm_targets=["10.0.1.9:8000"])
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), config=cfg,
                                       events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "执行机地址" in result.message
    assert events.starts == []


def test_pipeline_validation_missing_targets():
    cfg = DeployConfig(host="h", vllm_targets=[])
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), config=cfg)
    result = pipeline.run()
    assert result.ok is False
    assert "vLLM" in result.message


# ------------------------------------------------------------ 失败路径


def test_pipeline_ssh_failure_aborts_with_skipped_steps():
    def failing_factory(host, port, username, password, timeout):
        raise RuntimeError("auth failed")

    host = RemoteHost(client_factory=failing_factory)
    docker = DockerOps(host)
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"])
    events = EventRecorder()
    pipeline = DeployPipeline(host, docker, cfg, ScriptedInteraction(), events)
    result = pipeline.run()
    assert result.ok is False
    assert "SSH 连接失败" in result.message
    assert events.status_of("connect") == "error"
    for key, _title in DeployPipeline.STEPS[1:]:
        assert events.status_of(key) == "skip", key


def test_pipeline_docker_missing_fails_env_step():
    handlers = base_handlers()
    handlers["docker --version"] = FakeExec(code=127, err="command not found")
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "docker" in result.message
    assert events.status_of("connect") == "ok"
    assert events.status_of("env") == "error"
    assert events.status_of("images") == "skip"


def test_pipeline_port_conflict_user_declines():
    handlers = base_handlers()
    handlers["ss -ltn"] = FakeExec(out="LISTEN 0 128 0.0.0.0:9090 0.0.0.0:*\n")
    handlers["docker ps"] = FakeExec(out="")
    interaction = ScriptedInteraction(confirms=[False])
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, interaction=interaction,
                                       events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "端口被占用" in result.message
    assert interaction.asked_confirms[0][0] == "端口被占用"
    assert events.status_of("env") == "error"


def test_pipeline_port_conflict_user_accepts_continues():
    handlers = base_handlers()
    handlers["ss -ltn"] = FakeExec(out="LISTEN 0 128 0.0.0.0:9090 0.0.0.0:*\n")
    handlers["docker ps"] = FakeExec(out="0.0.0.0:9090->9090/tcp\n")  # 自己容器占用
    # 9090 监听且由 docker 发布 -> 不冲突, 无需确认
    interaction = ScriptedInteraction()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, interaction=interaction)
    result = pipeline.run()
    assert result.ok, result.message
    assert interaction.asked_confirms == []


# ------------------------------------------------------------ 磁盘空间检查


def _df_handlers(avail_mb):
    tail = "/dev/sda1 100000 20000 %d 21%% /\n" % avail_mb
    return {"df -Pm": FakeExec(
        out="Filesystem 1M-blocks Used Available Use% Mounted on\n" + tail)}


def test_pipeline_env_checks_disk_and_reports_free():
    handlers = base_handlers()
    handlers.update(_df_handlers(80000))
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert "磁盘剩余" in events.step_message("env")
    assert any("部署目录所在磁盘剩余" in m for m, _l in events.logs)


def test_pipeline_low_disk_asks_confirmation():
    handlers = base_handlers()
    handlers.update(_df_handlers(1024))
    interaction = ScriptedInteraction(confirms=[False])
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers,
                                       interaction=interaction, events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "磁盘空间不足" in result.message
    assert interaction.asked_confirms[0][0] == "磁盘空间不足"
    assert "10GB" in interaction.asked_confirms[0][1]  # 提示保留上限
    assert events.status_of("env") == "error"
    assert events.status_of("images") == "skip"


def test_pipeline_low_disk_user_continues():
    handlers = base_handlers()
    handlers.update(_df_handlers(1024))
    interaction = ScriptedInteraction(confirms=[True])
    pipeline, _, _, _ = build_pipeline(handlers=handlers, interaction=interaction)
    result = pipeline.run()
    assert result.ok, result.message


def test_pipeline_disk_check_unavailable_warns_and_continues():
    handlers = base_handlers()
    handlers["df -Pm"] = FakeExec(out="")  # df 无输出
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert any("跳过空间检查" in m for m, _l in events.logs)


# ------------------------------------------------------------ 文件系统检查 (NFS)


def test_pipeline_nfs_deploy_dir_user_declines():
    """部署目录在 NFS 上且用户拒绝: env 步骤失败, 提示改用本地磁盘."""
    handlers = base_handlers()
    handlers["stat -f"] = FakeExec(out="nfs4\n")
    interaction = ScriptedInteraction(confirms=[False])
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers,
                                        interaction=interaction, events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "NFS" in result.message
    assert interaction.asked_confirms[0][0] == "部署目录在 NFS 上"
    assert events.status_of("env") == "error"
    assert events.status_of("images") == "skip"


def test_pipeline_nfs_deploy_dir_user_accepts_continues():
    """用户确认在 NFS 上继续: 部署照常完成, 日志留有警告."""
    handlers = base_handlers()
    handlers["stat -f"] = FakeExec(out="nfs\n")
    interaction = ScriptedInteraction(confirms=[True])
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers,
                                        interaction=interaction, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert interaction.asked_confirms[0][0] == "部署目录在 NFS 上"
    assert any("用户选择在 NFS 部署目录上继续" in m for m, _l in events.logs)


def test_pipeline_fs_type_unavailable_warns_and_continues():
    """无法识别文件系统类型 (stat 不可用): 记录警告后继续, 不阻断部署."""
    handlers = base_handlers()
    handlers["stat -f"] = FakeExec(code=1, err="stat: invalid option")
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert any("跳过文件系统检查" in m for m, _l in events.logs)


# ------------------------------------------------------------ 镜像获取策略


def _image_missing_handlers():
    handlers = base_handlers(images_output="")
    handlers["docker pull"] = FakeExec(out="Error: pull failed\n", code=1)
    return handlers


def test_pipeline_pull_fails_then_user_provides_tar(tmp_path):
    handlers = _image_missing_handlers()
    prom_tar = write_image_tar(tmp_path, "prom.tar")
    graf_tar = write_image_tar(tmp_path, "graf.tar")
    # 用 tar 文件名区分两条 load 应答
    handlers["images/prom.tar"] = FakeExec(out="Loaded image: prom/prometheus:latest\n")
    handlers["images/graf.tar"] = FakeExec(out="Loaded image: grafana/grafana:latest\n")
    sftp = FakeSFTP()
    interaction = ScriptedInteraction(choices=["tar", "tar"],
                                      tars=[prom_tar, graf_tar])
    events = EventRecorder()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"])
    pipeline, _, _, _ = build_pipeline(handlers=handlers, sftp=sftp,
                                       interaction=interaction, events=events,
                                       config=cfg)
    result = pipeline.run()
    assert result.ok, result.message
    # 两个服务都经历了: pull 失败 -> 询问 -> 提供离线包
    assert [c[0] for c in interaction.asked_choices] == ["prometheus", "grafana"]
    # 镜像包被上传
    assert any(remote.endswith("/images/prom.tar") for remote in sftp.files)
    assert any(remote.endswith("/images/graf.tar") for remote in sftp.files)
    # compose 使用了 load 后的镜像
    compose = yaml.safe_load(sftp.files["/root/ucm-observability/docker-compose.yaml"].decode("utf-8"))
    assert compose["services"]["prometheus"]["image"] == "prom/prometheus:latest"
    assert compose["services"]["grafana"]["image"] == "grafana/grafana:latest"


def test_pipeline_pull_fails_user_aborts(tmp_path):
    handlers = _image_missing_handlers()
    interaction = ScriptedInteraction(choices=["abort"])
    pipeline, _, _, _ = build_pipeline(handlers=handlers, interaction=interaction)
    result = pipeline.run()
    assert result.ok is False
    assert "用户终止" in result.message
    assert result.message.index("prometheus") > 0


def test_pipeline_preselected_offline_tar_used_without_pull(tmp_path):
    """离线模式 + 预选镜像包: 不 pull, 直接上传导入, 全程无交互."""
    handlers = base_handlers(images_output="")  # 镜像不存在
    handlers.pop("docker pull", None)
    handlers.pop("docker images", None)
    handlers.update(_df_handlers(80000))
    handlers["images/grafana.tar"] = FakeExec(out="Loaded image: grafana/grafana:latest\n")
    handlers["images/prom.tar"] = FakeExec(out="Loaded image: prom/prometheus:latest\n")
    prom_tar = write_image_tar(tmp_path, "prom.tar")
    graf_tar = write_image_tar(tmp_path, "grafana.tar")
    execs = [
        FakeExec(out=""),  # prometheus exists check -> missing
        FakeExec(out=""),  # grafana exists check -> missing
    ]
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline",
                       offline_tars={"prometheus": prom_tar,
                                     "grafana": graf_tar})
    interaction = ScriptedInteraction()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, execs=execs,
                                            config=cfg, interaction=interaction)
    result = pipeline.run()
    assert result.ok, result.message
    assert interaction.asked_choices == []  # 无交互, 全自动
    assert not any("docker pull" in cmd for cmd in client.commands)  # 离线绝不 pull
    assert sum(1 for cmd in client.commands if "docker load" in cmd) == 2


def _id_compare_handlers(host_id_out):
    """镜像 ID 比对场景的应答: ID 查询键必须先于 base 的泛化 docker images 键."""
    handlers = {
        "--format '{{.ID}}'": FakeExec(out=host_id_out),
    }
    handlers.update(base_handlers())   # 镜像存在 (docker images 非空)
    handlers.update(_df_handlers(80000))
    return handlers


def test_pipeline_offline_existing_image_same_id_reuses_host(tmp_path):
    """离线模式 + 执行机已有同名镜像且内容一致 (ID 相同): 日志告知后直接复用."""
    hex_id = "ab12cd34ef56" * 5 + "aabb"
    handlers = _id_compare_handlers(hex_id + "\n")
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline",
                       offline_tars={
                           "prometheus": docker_save_tar(
                               tmp_path, "prom.tar",
                               config_name="%s.json" % hex_id),
                           "grafana": docker_save_tar(
                               tmp_path, "graf.tar", tag="grafana/grafana:latest",
                               config_name="%s.json" % hex_id)})
    events = EventRecorder()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, sftp=sftp,
                                           config=cfg, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    # 内容一致: 不上传不导入, 直接用执行机镜像
    assert not any("docker load" in cmd for cmd in client.commands)
    assert not any(local.endswith(".tar") for local, _r in sftp.puts)
    assert any("与镜像包内容一致" in m for m, _l in events.logs)


def test_pipeline_offline_existing_image_different_id_reloads(tmp_path):
    """离线模式 + 同名镜像内容不一致 (ID 不同): 必须重新导入包覆盖同名标签.

    现场症状: 用户传了新镜像包, 部署却继续用执行机上的旧镜像 — 旧逻辑只按
    镜像名判断存在性, 同名旧镜像把导入路径短路了.
    """
    host_hex = "ab12cd34ef56" * 5 + "aabb"
    tar_hex = "1234567890ab" * 5 + "cdcd"
    handlers = _id_compare_handlers(host_hex + "\n")
    handlers["images/prom.tar"] = FakeExec(out="Loaded image: prom/prometheus:latest\n")
    handlers["images/graf.tar"] = FakeExec(out="Loaded image: grafana/grafana:latest\n")
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline",
                       offline_tars={
                           "prometheus": docker_save_tar(
                               tmp_path, "prom.tar",
                               config_name="%s.json" % tar_hex),
                           "grafana": docker_save_tar(
                               tmp_path, "graf.tar", tag="grafana/grafana:latest",
                               config_name="%s.json" % tar_hex)})
    events = EventRecorder()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, sftp=sftp,
                                           config=cfg, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    # 不一致: 两个服务都重新上传并导入
    assert sum(1 for cmd in client.commands if "docker load" in cmd) == 2
    assert any("与镜像包不一致" in m for m, _l in events.logs)


def test_pipeline_offline_existing_image_tar_without_id_loads(tmp_path):
    """镜像包读不出镜像 ID (老格式 config 命名): 无法比对 -> 保守按包导入."""
    handlers = base_handlers()   # 存在; ID 查询落进泛化 "docker images" 键 -> 非哈希
    handlers.update(_df_handlers(80000))
    handlers["images/prom.tar"] = FakeExec(out="Loaded image: prom/prometheus:latest\n")
    handlers["images/graf.tar"] = FakeExec(out="Loaded image: grafana/grafana:latest\n")
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline",
                       offline_tars={"prometheus": docker_save_tar(tmp_path, "prom.tar"),
                                     "grafana": docker_save_tar(tmp_path, "graf.tar",
                                                                tag="grafana/grafana:latest")})
    events = EventRecorder()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, sftp=sftp,
                                           config=cfg, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert sum(1 for cmd in client.commands if "docker load" in cmd) == 2
    assert any("无法比对" in m for m, _l in events.logs)


def test_pipeline_offline_existing_image_host_id_unavailable_loads(tmp_path):
    """执行机查不到已有镜像 ID (老 docker/过滤失败): 无法比对 -> 保守按包导入."""
    tar_hex = "1234567890ab" * 5 + "cdcd"
    handlers = _id_compare_handlers("")   # --format {{.ID}} 输出为空
    handlers["images/prom.tar"] = FakeExec(out="Loaded image: prom/prometheus:latest\n")
    handlers["images/graf.tar"] = FakeExec(out="Loaded image: grafana/grafana:latest\n")
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline",
                       offline_tars={
                           "prometheus": docker_save_tar(
                               tmp_path, "prom.tar",
                               config_name="%s.json" % tar_hex),
                           "grafana": docker_save_tar(
                               tmp_path, "graf.tar", tag="grafana/grafana:latest",
                               config_name="%s.json" % tar_hex)})
    events = EventRecorder()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, sftp=sftp,
                                           config=cfg, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert sum(1 for cmd in client.commands if "docker load" in cmd) == 2
    assert any("无法比对" in m for m, _l in events.logs)


def test_pipeline_offline_mode_without_tar_fails_cleanly(tmp_path):
    """离线模式但未选镜像包且执行机无镜像: 明确报错, 不去 pull."""
    handlers = base_handlers(images_output="")  # 镜像不存在
    handlers.pop("docker pull", None)
    handlers["docker images"] = FakeExec(out="")
    handlers.update(_df_handlers(80000))
    events = EventRecorder()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline", offline_tars={})
    pipeline, _, client, _ = build_pipeline(handlers=handlers, events=events,
                                            config=cfg)
    result = pipeline.run()
    assert result.ok is False
    assert "离线模式" in result.message
    assert not any("docker pull" in cmd for cmd in client.commands)
    assert events.status_of("images") == "error"


def test_pipeline_corrupt_tar_fails_before_upload(tmp_path):
    """镜像包不是有效 tar: 上传前即失败, 不白传大文件 (无效包前置拦截)."""
    handlers = base_handlers(images_output="")  # 镜像不存在 -> 走离线包
    handlers.pop("docker pull", None)
    handlers["docker images"] = FakeExec(out="")
    handlers.update(_df_handlers(80000))
    handlers["images/p.tar"] = FakeExec(out="Loaded image: prom/prometheus:latest\n")
    sftp = FakeSFTP()
    bad_tar = tmp_path / "grafana_corrupt.tar"
    bad_tar.write_bytes(b"HTML error page instead of a tarball" * 100)
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline",
                       offline_tars={"prometheus": write_image_tar(tmp_path, "p.tar"),
                                     "grafana": str(bad_tar)})
    pipeline, _, client, _ = build_pipeline(handlers=handlers, config=cfg,
                                             sftp=sftp)
    result = pipeline.run()
    assert result.ok is False
    assert "无法读取" in result.message
    # 失败发生在上传前: grafana 坏包没有进 SFTP
    uploaded = [remote for _local, remote in sftp.puts]
    assert not any("grafana_corrupt" in r for r in uploaded)
    assert not any("docker load" in cmd for cmd in client.commands
                   if "grafana_corrupt" in cmd)


def test_pipeline_arch_mismatch_blocked_and_overridable(tmp_path):
    """镜像包架构 (arm64) 与执行机 (x86_64) 不符: 默认弹窗确认, 拒绝则终止."""
    handlers = base_handlers(images_output="")
    handlers.pop("docker pull", None)
    handlers["docker images"] = FakeExec(out="")
    handlers.update(_df_handlers(80000))
    handlers["images/grafana.tar"] = FakeExec(out="Loaded image: grafana/grafana:latest\n")
    handlers["images/prom.tar"] = FakeExec(out="Loaded image: prom/prometheus:latest\n")
    prom_tar = docker_save_tar(tmp_path, "prom.tar", arch="amd64")
    graf_tar = docker_save_tar(tmp_path, "grafana.tar",
                               tag="grafana/grafana:latest", arch="arm64")
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       image_mode="offline",
                       offline_tars={"prometheus": prom_tar, "grafana": graf_tar})

    # 拒绝弹窗 -> 终止
    interaction = ScriptedInteraction(confirms=[False])
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, config=cfg,
                                      interaction=interaction, events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "架构不匹配" in result.message
    assert interaction.asked_confirms and interaction.asked_confirms[0][0] == "镜像架构不匹配"
    assert events.status_of("images") == "error"

    # 确认继续 -> 完成导入
    interaction_ok = ScriptedInteraction(confirms=[True])
    pipeline2, _, client2, _ = build_pipeline(handlers=handlers, config=cfg,
                                              interaction=interaction_ok)
    result2 = pipeline2.run()
    assert result2.ok, result2.message
    assert sum(1 for cmd in client2.commands if "docker load" in cmd) == 2


def test_pipeline_online_image_arch_mismatch_blocked_and_overridable():
    """在线路径: 执行机上已有镜像的实际架构与 CPU 不符 -> 弹窗确认, 拒绝则终止.

    (对应现场: 镜像源按错误架构提供镜像, 启动即崩且通常无任何日志;
    离线包路径已有清单校验, 在线路径此前从不校验.)
    """
    handlers = base_handlers()   # 镜像已存在 -> 走 "已存在" 分支的架构校验
    handlers["uname"] = FakeExec(out="aarch64\n")                     # 执行机 arm64
    handlers["docker image inspect"] = FakeExec(out="linux/amd64\n")  # 镜像 amd64

    # 拒绝 -> images 步骤失败
    interaction = ScriptedInteraction(confirms=[False])
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, interaction=interaction,
                                       events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "不匹配" in result.message
    assert interaction.asked_confirms[0][0] == "镜像架构不匹配"
    assert events.status_of("images") == "error"
    assert events.status_of("config") == "skip"

    # 确认继续 (prometheus/grafana 各弹一次) -> 部署完成
    interaction_ok = ScriptedInteraction(confirms=[True, True])
    events_ok = EventRecorder()
    pipeline2, _, _, _ = build_pipeline(handlers=handlers,
                                       interaction=interaction_ok,
                                       events=events_ok)
    result2 = pipeline2.run()
    assert result2.ok, result2.message
    assert len(interaction_ok.asked_confirms) == 2
    assert any("继续使用架构不匹配" in m for m, _l in events_ok.logs)


def test_pipeline_online_image_arch_match_proceeds():
    handlers = base_handlers()   # inspect=amd64 与 uname=x86_64 匹配
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert any("镜像架构匹配" in m for m, _l in events.logs)


def test_pipeline_env_step_reports_arch(tmp_path):
    """环境检查阶段记录执行机架构 (uname), 供镜像包架构比对."""
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert pipeline._remote_arch == "amd64"
    assert any("检查执行机 CPU 架构" in msg for _key, msg in events.progress)


def test_pipeline_online_mode_ignores_stale_preselection(tmp_path):
    """联网模式下配置里残留的镜像包路径仍生效 (兼容旧配置/失败弹窗路径)."""
    handlers = base_handlers(images_output="")
    handlers.pop("docker pull", None)
    handlers.pop("docker images", None)
    handlers.update(_df_handlers(80000))
    handlers["images/grafana.tar"] = FakeExec(out="Loaded image: grafana/grafana:latest\n")
    graf_tar = write_image_tar(tmp_path, "grafana.tar")
    execs = [
        FakeExec(out=""),                            # prometheus exists check -> missing
        FakeExec(out="Status: Downloaded", code=0),  # docker pull prometheus
        FakeExec(out="prom/prometheus:latest"),      # after pull -> exists
        FakeExec(out=""),                            # grafana exists check -> missing
    ]
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       offline_tars={"grafana": graf_tar})  # 未设 offline_mode
    interaction = ScriptedInteraction()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, execs=execs,
                                            config=cfg, interaction=interaction)
    result = pipeline.run()
    assert result.ok, result.message
    assert interaction.asked_choices == []
    assert any("docker pull" in cmd for cmd in client.commands)  # prometheus 走 pull
    assert any("docker load" in cmd for cmd in client.commands)  # grafana 走预选包


def test_pipeline_pull_success_when_missing(tmp_path):
    handlers = base_handlers(images_output="")  # 不存在
    handlers["docker pull"] = FakeExec(out="Status: Downloaded\n", code=0)
    handlers.update(_df_handlers(80000))  # 磁盘检查走 handler, 不消耗 FIFO 队列
    # pull 成功后再查 image_exists -> handlers 依旧返回空 -> 会被判定失败!
    # 因此用队列: 第一次查询(存在性) 空, pull 后查询返回存在
    client = FakeSSHClient(handlers={k: v for k, v in handlers.items() if k != "docker images"})
    client.execs = [
        FakeExec(out=""),                       # prometheus 存在性
        FakeExec(out="prom/prometheus:latest"),  # pull 后确认
        FakeExec(out=""),                        # grafana 存在性
        FakeExec(out="grafana/grafana:latest"),  # pull 后确认
    ]
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("10.0.0.5", 22, "root", "pw")
    docker = DockerOps(host)
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"])
    pipeline = DeployPipeline(host, docker, cfg, ScriptedInteraction(), EventRecorder())
    result = pipeline.run()
    assert result.ok, result.message
    assert any("docker pull prom/prometheus" in cmd for cmd in client.commands)


# ------------------------------------------------------------ 执行机镜像模式


def test_deploy_config_image_mode_compat():
    """image_mode 三态 + 兼容旧布尔 offline_mode + 非法值拒绝."""
    assert DeployConfig().image_mode == "online"
    assert DeployConfig().offline_mode is False
    assert DeployConfig().host_mode is False
    assert DeployConfig(image_mode="offline").offline_mode is True
    assert DeployConfig(image_mode="host").host_mode is True
    # 旧布尔写法 (旧配置/旧调用方)
    assert DeployConfig(image_mode=True).image_mode == "offline"
    assert DeployConfig(image_mode=False).image_mode == "online"
    with pytest.raises(ValueError, match="未知的镜像获取方式"):
        DeployConfig(image_mode="bogus")


def _host_mode_config():
    return DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                        image_mode="host",
                        prometheus_image="prom/prometheus:v3.13.0",
                        grafana_image="grafana/grafana:11.6.0")


def _host_kind_handlers(prom_out, graf_out, **base_kw):
    """执行机镜像模式的应答: 每服务一条 kind-inspect 应答.

    FakeSSHClient 按插入顺序做子串匹配, 因此镜像专属的 kind 键必须放在
    base_handlers 的泛化 "docker image inspect" 之前 (kind/arch 两条 inspect
    命令仅 --format 参数不同).
    """
    handlers = {}
    if prom_out is not None:
        handlers["Entrypoint}} {{.Config.Cmd}}' prom/prometheus"] = \
            FakeExec(out=prom_out)
    if graf_out is not None:
        handlers["Entrypoint}} {{.Config.Cmd}}' grafana/grafana"] = \
            FakeExec(out=graf_out)
    handlers.update(base_handlers(**base_kw))
    return handlers


def test_pipeline_host_mode_uses_existing_images():
    """执行机镜像模式: 镜像已在执行机上 -> 不 pull 不上传, 直接部署."""
    handlers = _host_kind_handlers(
        "[/bin/prometheus] []\n", "[] [/usr/share/grafana/bin/grafana]\n")
    sftp = FakeSFTP()
    events = EventRecorder()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, config=_host_mode_config(),
                                            events=events, sftp=sftp)
    result = pipeline.run()
    assert result.ok, result.message
    # 绝不 pull / load / 上传镜像包 (compose 配置与面板文件照常上传)
    assert not any("docker pull" in cmd for cmd in client.commands)
    assert not any("docker load" in cmd for cmd in client.commands)
    assert not any(local.endswith(".tar") for local, _r in sftp.puts)
    # 用途与架构校验都执行了
    assert any("Config.Entrypoint" in cmd for cmd in client.commands)
    assert any("镜像用途校验通过" in m for m, _l in events.logs)
    assert any("使用执行机已有镜像" in m for m, _l in events.logs)


def test_pipeline_host_mode_missing_image_fails():
    """镜像不在执行机上: 明确报错 (不静默转成 pull)."""
    handlers = _host_kind_handlers(None, None, images_output="")
    handlers.pop("docker pull", None)
    events = EventRecorder()
    pipeline, _, client, _ = build_pipeline(handlers=handlers, config=_host_mode_config(),
                                            events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "不在执行机上" in result.message
    assert not any("docker pull" in cmd for cmd in client.commands)
    assert events.status_of("images") == "error"


def test_pipeline_host_mode_kind_mismatch_fails():
    """用途不匹配 (拿 Grafana 镜像当 Prometheus 用): 确定性错误直接终止."""
    handlers = _host_kind_handlers(
        "[] [/usr/share/grafana/bin/grafana server]\n", None)
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, config=_host_mode_config(),
                                       events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "镜像用途不匹配" in result.message
    assert "Grafana" in result.message
    assert events.status_of("images") == "error"


def test_pipeline_host_mode_unknown_kind_proceeds():
    """自建镜像识别不出用途: 警告但继续 (用户明确选了该镜像)."""
    handlers = _host_kind_handlers("[/app/server] []\n", "[/app/server] []\n")
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, config=_host_mode_config(),
                                       events=events)
    result = pipeline.run()
    assert result.ok, result.message
    assert any("无法识别镜像" in m for m, _l in events.logs)


def test_pipeline_host_mode_arch_mismatch_confirm(tmp_path):
    """执行机镜像模式同样做架构校验: 不匹配默认弹窗, 确认后继续."""
    handlers = _host_kind_handlers("[/bin/prometheus] []\n",
                                   "[] [/usr/share/grafana/bin/grafana]\n")
    handlers["uname"] = FakeExec(out="aarch64\n")                      # 执行机 arm64
    handlers["docker image inspect"] = FakeExec(out="linux/amd64\n")   # 镜像 amd64

    interaction = ScriptedInteraction(confirms=[True, True])  # 两服务均确认继续
    pipeline, _, _, _ = build_pipeline(handlers=handlers, config=_host_mode_config(),
                                       interaction=interaction)
    result = pipeline.run()
    assert result.ok, result.message
    assert len(interaction.asked_confirms) == 2


# ------------------------------------------------------------ 启动/健康失败


def test_pipeline_compose_up_failure_attaches_logs():
    handlers = base_handlers()
    handlers["up -d"] = FakeExec(out="Error response from daemon\n", code=1)
    handlers["logs"] = FakeExec(out="prometheus: exit status 1\n")
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "compose up 失败" in result.message
    assert events.status_of("start") == "error"
    assert any("prometheus: exit status 1" in m for m, _l in events.logs)


def test_pipeline_containers_not_up_fails_health():
    handlers = base_handlers()
    handlers["docker compose ps"] = FakeExec(
        out="NAME IMAGE STATUS\nprometheus_server prom/prometheus Exited (1)\n")
    handlers["logs"] = FakeExec(out="boom\n")
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=handlers, events=events)
    result = pipeline.run()
    assert result.ok is False
    assert "容器未能正常运行" in result.message
    assert events.status_of("health") == "error"


def test_pipeline_grafana_never_ready_fails_health():
    handlers = base_handlers()
    handlers["curl"] = FakeExec(out="000")
    events = EventRecorder()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       health_timeout=0.3)
    pipeline, _, client, _ = build_pipeline(handlers=handlers, events=events, config=cfg)
    result = pipeline.run()
    assert result.ok is False
    assert "健康检查超时" in result.message
    # 容器仍在运行 (ps 两次都是 Up) -> 报错文案指向"启动慢"而非"崩溃"
    assert "容器均在运行" in result.message
    assert any("等待 Grafana 就绪" in msg for _k, msg in events.progress)
    # 超时时额外抓取 grafana 专属日志, 便于排障
    commands = "\n".join(client.commands)
    assert "docker compose logs --tail=80 grafana" in commands


def test_pipeline_grafana_timeout_containers_crashed_distinguishes_message():
    """超时后 ps 复查发现容器已退出: 文案应指向"疑似崩溃"而非"启动慢"."""
    handlers = base_handlers()
    handlers["curl"] = FakeExec(out="000")
    del handlers["docker compose ps"]  # 两次 ps 改由 execs 队列依次应答
    events = EventRecorder()
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"],
                       health_timeout=0.3)
    ps_up = FakeExec(out=PS_OK)
    ps_down = FakeExec(
        out="NAME IMAGE STATUS\n"
            "prometheus_server prom/prometheus Exited (1) 5s ago\n"
            "grafana_server grafana/grafana Restarting (1) 3s ago\n")
    execs = [
        FakeExec(), FakeExec(), FakeExec(),           # df + mkdir x3
        FakeExec(), FakeExec(), FakeExec(),           # (继续 mkdir) + chown x2
        ps_up,                                         # 健康检查第一次 ps: 全 Up
        FakeExec(), FakeExec(),                        # 超时后 compose logs (all/grafana)
        ps_down,                                       # 超时后复查 ps: 已退出
    ]
    pipeline, _, _, _ = build_pipeline(handlers=handlers, execs=execs,
                                       events=events, config=cfg)
    result = pipeline.run()
    assert result.ok is False
    assert "健康检查超时" in result.message
    assert "疑似崩溃" in result.message
    assert "容器均在运行" not in result.message


# ------------------------------------------------------------ 取消


def test_pipeline_cancel_before_start():
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), events=events,
                                       cancel=lambda: True)
    result = pipeline.run()
    assert result.ok is False
    assert result.cancelled is True
    assert "已取消" in result.message
    assert events.status_of("connect") == "error"
    assert events.status_of("done") == "skip"


def test_pipeline_cancel_during_pull_interrupts():
    """拉取过程中取消: 第一条 pull 输出即触发取消, 立即中断而非等命令结束."""
    handlers = base_handlers(images_output="")  # 镜像不存在
    handlers.update(_df_handlers(80000))
    handlers["docker pull"] = FakeExec(out="Downloading 10%\nDownloading 20%\n", code=0)
    client = FakeSSHClient(handlers=handlers)
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("10.0.0.5", 22, "root", "pw")
    events = EventRecorder()
    pipeline = DeployPipeline(
        host, DockerOps(host), DeployConfig(host="10.0.0.5",
                                            vllm_targets=["10.0.1.9:8000"]),
        ScriptedInteraction(), events,
        cancel=lambda: any("docker pull" in cmd for cmd in client.commands),
    )
    result = pipeline.run()
    assert result.cancelled is True
    assert result.ok is False
    assert events.status_of("images") == "error"
    assert any("已取消" in msg for _k, _s, msg in events.ends)


PULL_SAMPLE_OUTPUT = (
    "latest: Pulling from library/grafana\n"
    "261da4165f1e: Pulling fs layer\n"
    "261da4165f1e: Downloading [===>    ]  10.2MB/1.02GB\n"
    "261da4165f1e: Downloading [=======> ] 55.4MB/1.02GB\n"
    "261da4165f1e: Verifying Checksum\n"
    "261da4165f1e: Download complete\n"
    "261da4165f1e: Extracting [========>]  10.2MB/1.02GB\n"
    "Digest: sha256:0123456789abcdef\n"
    "Status: Downloaded newer image for grafana/grafana:latest\n"
)


def test_pipeline_pull_milestones_logged_progress_throttled():
    """pull 里程碑行进主日志; 重复进度行按 5s 节流 (同一批只记一条)."""
    handlers = base_handlers(images_output="")
    handlers.update(_df_handlers(80000))
    handlers["docker pull"] = FakeExec(out=PULL_SAMPLE_OUTPUT, code=0)
    # pull 后再查存在性需要返回存在: 用队列 (去掉 docker images handler)
    client = FakeSSHClient(handlers={k: v for k, v in handlers.items()
                                     if k != "docker images"})
    client.execs = [
        FakeExec(out=""),                       # prometheus 存在性 -> missing
        FakeExec(out="prom/prometheus:latest"),  # pull 后确认
        FakeExec(out=""),                        # grafana 存在性 -> missing
        FakeExec(out="grafana/grafana:latest"),  # pull 后确认
    ]
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("10.0.0.5", 22, "root", "pw")
    events = EventRecorder()
    pipeline = DeployPipeline(
        host, DockerOps(host, log=events.on_log),
        DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"]),
        ScriptedInteraction(), events,
    )
    result = pipeline.run()
    assert result.ok, result.message

    log_text = "\n".join(msg for msg, _level in events.logs)
    # 里程碑全部进主日志
    assert "Pulling from library/grafana" in log_text
    assert "Download complete" in log_text
    assert "Digest: sha256:0123456789abcdef" in log_text
    assert "Status: Downloaded newer image" in log_text
    # 噪音行 (Pulling fs/Downloading/Verifying/Extracting) 同批内被 5s 节流:
    # 仅每轮 pull 的第一条 ("Pulling fs layer") 进主日志, 其余被抑制
    assert log_text.count("Pulling fs layer") == 2  # 两轮 pull 各一条
    assert log_text.count("Downloading [") == 0
    assert log_text.count("Verifying Checksum") == 0
    assert log_text.count("Extracting [") == 0


def test_pipeline_reuses_existing_connection():
    events = EventRecorder()
    client = FakeSSHClient(handlers=base_handlers())
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("10.0.0.5", 22, "root", "pw")
    docker = DockerOps(host)
    cfg = DeployConfig(host="10.0.0.5", vllm_targets=["10.0.1.9:8000"])
    pipeline = DeployPipeline(host, docker, cfg, ScriptedInteraction(), events)
    result = pipeline.run()
    assert result.ok, result.message
    assert any("复用现有连接" in m for m, _l in events.logs)


# ------------------------------------------------------------ 进度事件


def test_pipeline_emits_progress_messages():
    events = EventRecorder()
    pipeline, _, _, _ = build_pipeline(handlers=base_handlers(), events=events)
    pipeline.run()
    progress_keys = [key for key, _m in events.progress]
    # 每个核心步骤都有步内进度
    for key in ("connect", "env", "images", "config", "upload", "start", "health"):
        assert key in progress_keys, key


# ------------------------------------------------------------ 卸载


def test_uninstall_stops_and_removes_data():
    handlers = {
        "test -d": FakeExec(out="yes\n"),
        "docker compose version": FakeExec(out="Docker Compose version v2.29\n"),
        "down": FakeExec(out="[+] Running 2/2\n", code=0),
        "rm -rf": FakeExec(code=0),
    }
    client = FakeSSHClient(handlers=handlers)
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("h", 22, "u", "p")
    docker = DockerOps(host)
    events = EventRecorder()
    flow = UninstallFlow(docker, "/root/ucm-observability", events, remove_data=True)
    assert flow.run() is True
    assert events.status_of("stop") == "ok"
    assert events.status_of("clean") == "ok"
    assert any("rm -rf" in cmd for cmd in client.commands)
    # 卸载会先探测 compose 形式, 再按探测结果拼 down 命令
    assert any("docker compose down" in cmd for cmd in client.commands)


def test_uninstall_missing_dir_is_ok():
    handlers = {"test -d": FakeExec(out="no\n")}
    client = FakeSSHClient(handlers=handlers)
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("h", 22, "u", "p")
    docker = DockerOps(host)
    events = EventRecorder()
    flow = UninstallFlow(docker, "/root/none", events, remove_data=True)
    assert flow.run() is True
    assert "无已部署服务" in events.step_message("stop")


def test_uninstall_down_failure_skips_clean():
    handlers = {
        "test -d": FakeExec(out="yes\n"),
        "docker compose version": FakeExec(out="Docker Compose version v2.29\n"),
        "down": FakeExec(out="error\n", code=1),
    }
    client = FakeSSHClient(handlers=handlers)
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("h", 22, "u", "p")
    docker = DockerOps(host)
    events = EventRecorder()
    flow = UninstallFlow(docker, "/root/ucm-observability", events, remove_data=True)
    assert flow.run() is False
    assert events.status_of("stop") == "error"
    assert events.status_of("clean") == "skip"


def test_uninstall_keeps_data_when_asked():
    handlers = {
        "test -d": FakeExec(out="yes\n"),
        "docker compose version": FakeExec(out="Docker Compose version v2.29\n"),
        "down": FakeExec(out="", code=0),
    }
    client = FakeSSHClient(handlers=handlers)
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("h", 22, "u", "p")
    docker = DockerOps(host)
    events = EventRecorder()
    flow = UninstallFlow(docker, "/root/ucm-observability", events, remove_data=False)
    assert flow.run() is True
    assert not any("rm -rf" in cmd for cmd in client.commands)
    assert "保留" in events.step_message("clean")


def test_uninstall_uses_standalone_compose_when_plugin_missing():
    """现场回退 (2026-12-08): 执行机只有独立版 docker-compose、没有插件版时,
    卸载 down 之前必须探测 compose 形式并用 docker-compose 拼命令,
    否则报 'compose' is not a docker command."""
    handlers = {
        "test -d": FakeExec(out="yes\n"),
        "docker compose version": FakeExec(
            code=1, err="docker: 'compose' is not a docker command.\n"),
        "docker-compose --version": FakeExec(out="docker-compose version 1.29.2\n"),
        "down": FakeExec(out="[+] Running 2/2\n", code=0),
        "rm -rf": FakeExec(code=0),
    }
    client = FakeSSHClient(handlers=handlers)
    host = RemoteHost(client_factory=lambda *a: client)
    host.connect("h", 22, "u", "p")
    docker = DockerOps(host)
    events = EventRecorder()
    flow = UninstallFlow(docker, "/root/ucm-observability", events, remove_data=True)
    assert flow.run() is True
    commands = "\n".join(client.commands)
    assert "docker-compose down" in commands
    assert "docker compose down" not in commands


# ------------------------------------------------------------ 增量更新


def _remote_compose_yml(prometheus_port=9090, grafana_port=3000,
                        prom_container="prometheus_server",
                        graf_container="grafana_server"):
    return yaml.safe_dump({
        "services": {
            "prometheus": {"image": "prom/prometheus:v2.53.0",
                           "container_name": prom_container,
                           "ports": ["%d:9090" % prometheus_port]},
            "grafana": {"image": "grafana/grafana:11.6.0",
                        "container_name": graf_container,
                        "ports": ["%d:3000" % grafana_port]},
        }}, sort_keys=False)


def _remote_prometheus_yml(targets):
    return yaml.safe_dump({
        "global": {"scrape_interval": "5s"},
        "scrape_configs": [
            {"job_name": "vllm" if i == 1 else "vllm-%d" % i,
             "static_configs": [{"targets": [t]}]}
            for i, t in enumerate(targets, start=1)],
    }, sort_keys=False)


def _update_handlers(prom_targets=("10.0.1.9:8000",), marker=None,
                     compose_text=None, deploy_dir="/data/obs"):
    """UpdateFlow 所需的命令应答 (现有部署: compose + prometheus.yml)."""
    handlers = {
        "echo $HOME": FakeExec(out="/root\n"),
        "cat %s/docker-compose.yaml" % deploy_dir: FakeExec(
            out=compose_text or _remote_compose_yml()),
        "cat %s/prometheus.yml" % deploy_dir: FakeExec(
            out=_remote_prometheus_yml(list(prom_targets))),
        "cat %s/.ucmobs-deploy.json" % deploy_dir: (
            FakeExec(code=1) if marker is None else FakeExec(
                out=json.dumps(marker))),
        "docker compose version": FakeExec(out="Docker Compose version v2.29\n"),
        "up -d --force-recreate --no-deps prometheus": FakeExec(
            out="Container prometheus_server  Recreated\nContainer prometheus_server  Starting\n"),
    }
    return handlers


def build_update_flow(handlers=None, sftp=None, config=None, events=None,
                      cancel=None):
    client = FakeSSHClient(handlers=handlers, sftp=sftp)
    host = RemoteHost(client_factory=lambda *args: client)
    docker = DockerOps(host)
    cfg = config or DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                                  vllm_targets=["10.0.3.9:8000"])
    flow = UpdateFlow(host, docker, cfg, events or EventRecorder(), cancel=cancel)
    return flow, host, client, docker


def test_update_adds_targets_and_dashboards(tmp_path):
    """增量更新 happy path: 读回现有目标合并 + 上传面板 + 重建 prometheus."""
    sftp = FakeSFTP()
    marker = {"schema": "ucmobs-deploy/1",
              "deployed_at": "2026-12-01 10:00:00",
              "images": {"prometheus": "prom/prometheus:v2.53.0",
                         "grafana": "grafana/grafana:11.6.0"},
              "ports": {"prometheus": 19090, "grafana": 13000},
              "vllm_targets": ["10.0.1.9:8000"]}
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=["10.0.3.9:8000"],
                       custom_dashboards=[write_custom_dashboard(tmp_path)])
    events = EventRecorder()
    flow, _host, client, _docker = build_update_flow(
        handlers=_update_handlers(marker=marker), sftp=sftp, config=cfg,
        events=events)
    result = flow.run()
    assert result.ok, result.message
    assert [k for k, _t, _m in events.ends if _t == "error"] == []

    # prometheus.yml = 现有 + 新增 (顺序保留, job 名延续 vllm / vllm-2)
    updated = yaml.safe_load(sftp.files["/data/obs/prometheus.yml"].decode("utf-8"))
    targets = [t for job in updated["scrape_configs"]
               for t in job["static_configs"][0]["targets"]]
    assert targets == ["10.0.1.9:8000", "10.0.3.9:8000"]
    assert [job["job_name"] for job in updated["scrape_configs"]] == ["vllm", "vllm-2"]

    # 面板上传到部署目录 dashboards/ (Grafana provider 自动加载)
    assert "/data/obs/dashboards/custom.json" in sftp.files

    # 目标有变化 -> 强制重建 prometheus 以重新挂载新的 prometheus.yml
    # (单文件 bind mount 仅 restart 可能继续读旧 inode), 且 --no-deps 只动它
    assert any("up -d --force-recreate --no-deps prometheus" in c
               for c in client.commands)
    assert not any(" restart prometheus" in c for c in client.commands)

    # 标记文件更新为合并后的目标 (其余部署信息保留)
    refreshed = json.loads(sftp.files["/data/obs/.ucmobs-deploy.json"].decode("utf-8"))
    assert refreshed["vllm_targets"] == ["10.0.1.9:8000", "10.0.3.9:8000"]
    assert refreshed["deployed_at"] == "2026-12-01 10:00:00"
    assert refreshed["updated_at"]

    # 结果 URL 用部署记录的端口, 不采信界面输入框的默认端口
    assert result.grafana_url == "http://10.0.0.5:13000"
    assert result.prometheus_url == "http://10.0.0.5:19090"
    assert result.remote_dir == "/data/obs"


def test_update_existing_targets_still_recreates_prometheus(tmp_path):
    """填的目标已在 prometheus.yml: 不重写文件, 但仍重建 prometheus 重新应用.

    旧版本增量更新只做了 restart, 单文件 bind mount 可能仍挂旧 inode, 出现
    "配置已写入但采集目标没生效"; 重试时目标已在文件里会被判定无新增,
    如果因此跳过重建就永远无法自愈。故用户提交了目标就必须强制重建。
    """
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=["10.0.1.9:8000"])   # 与现有相同
    events = EventRecorder()
    flow, _host, client, _docker = build_update_flow(
        handlers=_update_handlers(), sftp=sftp, config=cfg, events=events)
    result = flow.run()
    assert result.ok, result.message
    assert events.step_message("targets") == "无新增采集目标"
    assert "/data/obs/prometheus.yml" not in sftp.files      # 未重写
    assert any("up -d --force-recreate --no-deps prometheus" in c
               for c in client.commands)
    assert not any(" restart prometheus" in c for c in client.commands)
    refreshed = json.loads(sftp.files["/data/obs/.ucmobs-deploy.json"].decode("utf-8"))
    assert refreshed["vllm_targets"] == ["10.0.1.9:8000"]


def test_update_dashboards_only_no_prometheus_restart(tmp_path):
    """只加面板: 上传到 dashboards/ 即可 (provider 自动加载), 不动 prometheus."""
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=[],
                       custom_dashboards=[write_custom_dashboard(tmp_path)])
    flow, _host, client, _docker = build_update_flow(
        handlers=_update_handlers(), sftp=sftp, config=cfg)
    result = flow.run()
    assert result.ok, result.message
    assert "/data/obs/dashboards/custom.json" in sftp.files
    assert "/data/obs/prometheus.yml" not in sftp.files
    assert not any("restart" in c for c in client.commands)


def test_update_rejects_directory_without_deployment(tmp_path):
    """目录不是已部署的监控栈 (无 compose): check 步失败, 其后跳过."""
    handlers = _update_handlers()
    handlers["cat /data/obs/docker-compose.yaml"] = FakeExec(code=1,
                                                            err="No such file")
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=["10.0.3.9:8000"])
    events = EventRecorder()
    flow, _h, _c, _d = build_update_flow(handlers=handlers, config=cfg,
                                         events=events)
    result = flow.run()
    assert not result.ok
    assert "不是已部署的监控栈" in result.message
    assert events.status_of("check") == "error"
    assert events.status_of("targets") == "skip"


def test_update_builds_marker_for_legacy_deployment(tmp_path):
    """旧部署 (无标记文件): 从远端 compose 补建标记, 探测/卸载有据可查."""
    sftp = FakeSFTP()
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=["10.0.3.9:8000"])
    flow, _h, _c, _d = build_update_flow(
        handlers=_update_handlers(compose_text=_remote_compose_yml(
            prometheus_port=19090, grafana_port=13000,
            prom_container="obs2-prometheus", graf_container="obs2-grafana")),
        sftp=sftp, config=cfg)
    result = flow.run()
    assert result.ok, result.message
    marker = json.loads(sftp.files["/data/obs/.ucmobs-deploy.json"].decode("utf-8"))
    assert marker["schema"] == "ucmobs-deploy/1"
    assert marker["images"] == {"prometheus": "prom/prometheus:v2.53.0",
                                "grafana": "grafana/grafana:11.6.0"}
    assert marker["containers"] == {"prometheus": "obs2-prometheus",
                                    "grafana": "obs2-grafana"}
    assert marker["ports"] == {"prometheus": 19090, "grafana": 13000}
    assert marker["vllm_targets"] == ["10.0.1.9:8000", "10.0.3.9:8000"]
    # URL 用从 compose 解析出的端口 (旧部署端口可能非默认)
    assert result.grafana_url == "http://10.0.0.5:13000"


def test_update_requires_new_target_or_dashboard():
    """既无新目标也无面板: 校验失败, 不连 SSH."""
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=[])
    flow, _h, client, _d = build_update_flow(config=cfg)
    result = flow.run()
    assert not result.ok
    assert "请先填写" in result.message
    assert client.commands == []


def test_update_rejects_invalid_target():
    """非法目标格式: 校验失败, 不连 SSH."""
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=["not a target"])
    flow, _h, client, _d = build_update_flow(config=cfg)
    result = flow.run()
    assert not result.ok
    assert "格式不正确" in result.message
    assert client.commands == []


def test_update_cancel_before_start_marks_cancelled():
    """开始前取消: 当前步骤报取消, 其后跳过, 结果 cancelled 语义."""
    cfg = DeployConfig(host="10.0.0.5", deploy_dir="/data/obs",
                       vllm_targets=["10.0.3.9:8000"])
    events = EventRecorder()
    flow, _h, _c, _d = build_update_flow(handlers=_update_handlers(),
                                         config=cfg, events=events,
                                         cancel=lambda: True)
    result = flow.run()
    assert not result.ok
    assert result.message == "更新已取消"
    assert events.status_of("connect") == "error"
    assert events.status_of("check") == "skip"
