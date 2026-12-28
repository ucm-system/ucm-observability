# -*- coding: utf-8 -*-
"""DT 测试: ucmobs.core.docker (镜像/导入/compose/端口/健康检查)."""

import pytest

from ucmobs.core.docker import (DockerError, DockerOps, LineDeduper,
                                excerpt, human_size, normalize_image)
from ucmobs.core.remote import RemoteHost

from fakes import FakeExec, FakeSSHClient, FakeSFTP


def make_docker(execs=None, sftp=None, handlers=None, log=None, cancelled=None):
    client = FakeSSHClient(execs=execs, sftp=sftp, handlers=handlers)
    host = RemoteHost(client_factory=lambda *args: client)
    host.connect("fake-host", 22, "root", "pw")
    docker = DockerOps(host, log=log, cancelled=cancelled)
    return docker, client


# ------------------------------------------------------------ 工具函数


@pytest.mark.parametrize("raw,expected", [
    ("prom/prometheus", "prom/prometheus:latest"),
    ("prom/prometheus:latest", "prom/prometheus:latest"),
    ("grafana/grafana:10.2.0", "grafana/grafana:10.2.0"),
    ("registry:5000/xy/prom", "registry:5000/xy/prom:latest"),
    ("registry:5000/xy/prom:v2", "registry:5000/xy/prom:v2"),
    ("  ", ""),
    ("", ""),
])
def test_normalize_image(raw, expected):
    assert normalize_image(raw) == expected


def test_human_size():
    assert human_size(512) == "512 B"
    assert human_size(4096) == "4.0 KB"
    assert human_size(266 * 1024 * 1024) == "266.0 MB"


def test_excerpt_truncates_tail():
    text = "x" * 1000
    result = excerpt(text, limit=100)
    assert result.startswith("...")
    assert len(result) == 103
    assert result.endswith("x" * 100)


def test_line_deduper():
    seen = []
    dedupe = LineDeduper(seen.append)
    for line in ["a", "a", "a", "b", "a"]:
        dedupe(line)
    assert seen == ["a", "b", "a"]


# ------------------------------------------------------------ 环境检查


def test_check_docker_ok():
    docker, _ = make_docker(handlers={"docker --version": FakeExec(out="Docker version 27.0.3, build abc\n")})
    assert "27.0.3" in docker.check_docker()


def test_check_docker_missing():
    docker, _ = make_docker(handlers={"docker --version": FakeExec(code=127, err="command not found")})
    with pytest.raises(DockerError, match="未安装 docker"):
        docker.check_docker()


def test_ensure_compose_v2():
    docker, _ = make_docker(handlers={"docker compose version": FakeExec(out="Docker Compose version v2.29.1\n")})
    assert docker.ensure_compose() == "docker compose"


def test_ensure_compose_v1_fallback():
    docker, _ = make_docker(execs=[
        FakeExec(code=1, err="unknown"),                      # docker compose version
        FakeExec(out="docker-compose version 1.29.2\n"),      # docker-compose --version
    ])
    assert docker.ensure_compose() == "docker-compose"


def test_ensure_compose_missing():
    docker, _ = make_docker(execs=[
        FakeExec(code=1),  # docker compose version
        FakeExec(code=1),  # docker-compose --version
    ])
    with pytest.raises(DockerError, match="未安装 docker compose"):
        docker.ensure_compose()


# ------------------------------------------------------------ 镜像


def test_image_exists_true():
    docker, client = make_docker(handlers={"docker images": FakeExec(out="prom/prometheus:latest\n")})
    assert docker.image_exists("prom/prometheus:latest") is True
    assert "reference=prom/prometheus:latest" in client.commands[0]


def test_image_exists_false_on_empty():
    docker, _ = make_docker(handlers={"docker images": FakeExec(out="")})
    assert docker.image_exists("prom/prometheus") is False


def test_image_arch_parses_inspect_output():
    docker, client = make_docker(
        handlers={"docker image inspect": FakeExec(out="linux/arm64\n")})
    assert docker.image_arch("grafana/grafana:latest") == "arm64"
    assert "docker image inspect --format" in client.commands[0]


def test_image_arch_normalizes_and_handles_failure():
    # uname 写法 (aarch64) 归一化为 arm64
    docker, _ = make_docker(
        handlers={"docker image inspect": FakeExec(out="linux/aarch64\n")})
    assert docker.image_arch("x") == "arm64"
    # inspect 失败 / 输出为空 -> None (上层跳过校验)
    docker, _ = make_docker(
        handlers={"docker image inspect": FakeExec(code=1, err="No such image")})
    assert docker.image_arch("x") is None
    docker, _ = make_docker(handlers={"docker image inspect": FakeExec(out="")})
    assert docker.image_arch("x") is None


def test_image_id_returns_first():
    docker, _ = make_docker(handlers={"docker images": FakeExec(out="sha256:abcd1234\n")})
    assert docker.image_id("grafana/grafana") == "sha256:abcd1234"


def test_image_id_none_when_absent():
    docker, _ = make_docker(handlers={"docker images": FakeExec(out="")})
    assert docker.image_id("grafana/grafana") is None


def test_list_images_sorted_and_skips_dangling():
    docker, client = make_docker(handlers={
        "docker images": FakeExec(out="redis:7\n<none>:<none>\n"
                                     "grafana/grafana:11.6.0\n"
                                     "prom/prometheus:v3.13.0\n")})
    assert docker.list_images() == ["grafana/grafana:11.6.0",
                                    "prom/prometheus:v3.13.0", "redis:7"]
    assert "docker images --format" in client.commands[0]


def test_list_images_error_raises():
    docker, _ = make_docker(handlers={
        "docker images": FakeExec(code=1, err="docker daemon down")})
    with pytest.raises(DockerError, match="无法列出执行机镜像"):
        docker.list_images()


def test_image_kind_by_entrypoint_cmd_keywords():
    """用途识别依据 entrypoint/cmd 关键字 (重打标签的自建镜像同样可识别)."""
    cases = [
        ("[/bin/prometheus] []\n", "prometheus"),
        ("[] [/usr/share/grafana/bin/grafana server]\n", "grafana"),
        ("[/bin/prometheus] [--web.external-url=/grafana]\n", "unknown"),
        ("[/app/server] []\n", "unknown"),
    ]
    for output, expected in cases:
        docker, _ = make_docker(
            handlers={"Config.Entrypoint": FakeExec(out=output)})
        assert docker.image_kind("myrepo/renamed:latest") == expected, output


def test_image_kind_inspect_failure_returns_none():
    docker, _ = make_docker(
        handlers={"docker image inspect": FakeExec(code=1, err="No such image")})
    assert docker.image_kind("x") is None
    docker, _ = make_docker(
        handlers={"docker image inspect": FakeExec(out="")})
    assert docker.image_kind("x") is None


def test_pull_image_success_streams_lines():
    docker, client = make_docker(handlers={
        "docker pull": FakeExec(out="Pulling from library/prometheus\nStatus: Downloaded\n", code=0)
    })
    lines = []
    result = docker.pull_image("prom/prometheus", on_line=lines.append)
    assert result.code == 0
    assert lines == ["Pulling from library/prometheus", "Status: Downloaded"]
    assert "docker pull" in client.commands[0]
    assert "prom/prometheus:latest" in client.commands[0]


def test_pull_image_failure_reports_code():
    docker, _ = make_docker(handlers={
        "docker pull": FakeExec(out="Error response from daemon: pull access denied\n", code=1)
    })
    result = docker.pull_image("no/suchimage", on_line=None)
    assert result.code == 1


def test_pull_image_timeout_converts_to_failed_result():
    """远端长时间无响应 (run_stream 超时) 转为退出码 1 的友好结果, 不抛异常."""
    from ucmobs.core.remote import CommandResult, RemoteError

    docker, _ = make_docker()

    def _raise_stream(command, timeout=None, on_line=None,
                      on_idle=None, idle_interval=None):
        raise RemoteError("命令执行超时 (1800s): docker pull grafana/grafana")

    docker.host.run_stream = _raise_stream
    result = docker.pull_image("grafana/grafana")
    assert result.code == 1
    assert "超时" in result.out
    assert "网络" in result.out


def test_pull_image_passes_idle_callback_to_stream():
    from ucmobs.core.remote import CommandResult

    docker, _ = make_docker()
    captured = {}

    def _fake_stream(command, timeout=None, on_line=None,
                     on_idle=None, idle_interval=None):
        captured.update(on_line=on_line, on_idle=on_idle,
                        idle_interval=idle_interval, timeout=timeout)
        return CommandResult(0, "Status: Downloaded\n", "")

    docker.host.run_stream = _fake_stream
    on_line = lambda line: None  # noqa: E731
    on_idle = lambda elapsed: None  # noqa: E731
    docker.pull_image("prom/prometheus", on_line=on_line, on_idle=on_idle)
    assert captured["on_line"] is on_line
    assert captured["on_idle"] is on_idle
    assert captured["idle_interval"] == 5.0
    assert captured["timeout"] == 1800


# ------------------------------------------------------------ load_tar


def _write_tar(tmp_path, name="pkg.tar", size=128):
    path = tmp_path / name
    path.write_bytes(b"\0" * size)
    return str(path)


def test_load_tar_success(tmp_path):
    tar = _write_tar(tmp_path)
    sftp = FakeSFTP()
    docker, client = make_docker(execs=[
        FakeExec(code=0),                                        # mkdir -p images dir
        FakeExec(out="Loaded image: prom/prometheus:latest\n"),  # docker load
        FakeExec(code=0),                                        # rm -f remote tar
    ], sftp=sftp)
    effective = docker.load_tar("prometheus", tar, "prom/prometheus:latest",
                                "/home/root/ucm-observability/images")
    assert effective == "prom/prometheus:latest"
    assert sftp.puts[0][1] == "/home/root/ucm-observability/images/pkg.tar"
    assert "docker load -i" in client.commands[1]
    assert "rm -f" in client.commands[2]
    # 不再做 sha256 一致性校验 (镜像包可能更新, 无需与历史哈希一致)
    assert not any("sha256sum" in cmd for cmd in client.commands)


def test_load_tar_local_missing(tmp_path):
    docker, _ = make_docker()
    with pytest.raises(DockerError, match="本地镜像包不存在"):
        docker.load_tar("prom", str(tmp_path / "nope.tar"), "prom/prometheus", "/remote/images")


def test_load_tar_load_failure(tmp_path):
    tar = _write_tar(tmp_path)
    docker, _ = make_docker(execs=[
        FakeExec(code=0),
        FakeExec(err="invalid tar", code=1),
        FakeExec(code=0),  # rm
    ])
    with pytest.raises(DockerError, match="docker load 失败"):
        docker.load_tar("prom", tar, "prom/prometheus", "/remote/images")


def test_load_tar_package_has_different_name(tmp_path):
    tar = _write_tar(tmp_path, "prom-offline.tar")
    docker, _ = make_docker(execs=[
        FakeExec(code=0),                                            # mkdir
        FakeExec(out="Loaded image: prom/prometheus:v2.53.0\n"),     # load
        FakeExec(code=0),                                            # rm
    ])
    effective = docker.load_tar("prometheus", tar, "prom/prometheus:latest",
                                "/remote/images")
    assert effective == "prom/prometheus:v2.53.0"


def test_load_tar_image_id_only_gets_tagged(tmp_path):
    tar = _write_tar(tmp_path)
    docker, client = make_docker(execs=[
        FakeExec(code=0),                                   # mkdir
        FakeExec(out="Loaded image ID: sha256:deadbeef\n"),  # load
        FakeExec(code=0),                                   # rm
        FakeExec(code=0),                                   # docker tag
    ])
    effective = docker.load_tar("grafana", tar, "grafana/grafana:latest", "/remote/images")
    assert effective == "grafana/grafana:latest"
    assert "docker tag sha256:deadbeef" in client.commands[3]


def test_load_tar_package_name_wins_over_existing_target(tmp_path):
    """包内 tag 与目标名不同时必须用包内名: 目标名可能仍指向执行机旧镜像.

    (旧逻辑 "image in names or image_exists(image)" 会因目标名存在而返回
    目标名 -> compose 继续用旧镜像, 用户上传的包形同虚设.)
    """
    tar = _write_tar(tmp_path, "off.tar")
    docker, client = make_docker(execs=[
        FakeExec(code=0),                                         # mkdir
        FakeExec(out="Loaded image: prom/prometheus:v2.53.0\n"),  # load
        FakeExec(code=0),                                         # rm
    ])
    effective = docker.load_tar("prometheus", tar, "prom/prometheus:latest",
                               "/remote/images")
    assert effective == "prom/prometheus:v2.53.0"
    # 不查目标名存在性来短路 (那条路径会沿用旧镜像)
    assert not any("{{.Repository}}" in cmd for cmd in client.commands)


def test_load_tar_progress_callback_forwarded(tmp_path):
    tar = _write_tar(tmp_path, size=2048)
    sftp = FakeSFTP()
    docker, _ = make_docker(execs=[
        FakeExec(code=0),
        FakeExec(out="Loaded image: grafana/grafana:latest\n"),
        FakeExec(code=0),
    ], sftp=sftp)
    seen = []
    docker.load_tar("grafana", tar, "grafana/grafana:latest", "/remote/images",
                    on_progress=lambda done, total: seen.append((done, total)))
    assert seen == [(2048, 2048)]


# ------------------------------------------------------------ 镜像包元信息与架构


def _docker_save_tar(tmp_path, name="img.tar", tag="prom/prometheus:latest",
                     arch="amd64", layer_bytes=1024, config_name="cfg.json"):
    """构造 docker save 形状的镜像包 (manifest.json + config)."""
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
        layer = io.BytesIO(b"\0" * layer_bytes)
        info = tarfile.TarInfo("layer.bin")
        info.size = layer.getbuffer().nbytes
        tar.addfile(info, layer)
    return str(path)


def test_peek_tar_reads_repo_tag_and_arch(tmp_path):
    from ucmobs.core.docker import peek_tar
    tar = _docker_save_tar(tmp_path, "g.tar",
                           tag="grafana/grafana:latest", arch="aarch64")
    info = peek_tar(tar)
    assert info.repo_tag == "grafana/grafana:latest"
    assert info.architecture == "arm64"  # uname 写法归一化
    assert info.image_id is None         # 非哈希命名的 config 读不出 ID


def test_peek_tar_reads_image_id(tmp_path):
    """manifest 的 Config 字段名即镜像 ID: 老格式 <hex>.json / OCI blobs/sha256/<hex>."""
    from ucmobs.core.docker import peek_tar
    hex_id = "ab12cd34ef56" * 5 + "aabb"   # 64 位十六进制
    legacy = _docker_save_tar(tmp_path, "legacy.tar",
                              config_name="%s.json" % hex_id)
    assert peek_tar(legacy).image_id == "sha256:" + hex_id
    oci = _docker_save_tar(tmp_path, "oci.tar",
                           config_name="blobs/sha256/%s" % hex_id.upper())
    assert peek_tar(oci).image_id == "sha256:" + hex_id  # 大写哈希归一化


def test_same_image_id_variants():
    from ucmobs.core.docker import same_image_id, short_image_id
    full = "sha256:" + "ab12cd34ef56" * 4 + "aabb"
    assert same_image_id(full, full)
    assert same_image_id(full, full[len("sha256:"):])          # 无前缀
    assert same_image_id(full, "ab12cd34ef56")                 # 短 ID 截断
    assert same_image_id("AB12CD34EF56", full)                 # 大小写
    assert not same_image_id(full, "sha256:" + "ff" * 32)
    assert not same_image_id(None, full)
    assert not same_image_id("", full)
    assert not same_image_id("abc", "abd")                     # 短且不同
    assert short_image_id(full) == "ab12cd34ef56"
    assert short_image_id(None) == "未知"


def test_peek_tar_rejects_non_tar(tmp_path):
    from ucmobs.core.docker import peek_tar
    path = tmp_path / "garbage.tar"
    path.write_bytes(b"this is not a tarball" * 100)
    with pytest.raises(DockerError, match="无法读取"):
        peek_tar(str(path))


def test_peek_tar_tolerates_tar_without_manifest(tmp_path):
    """老格式/无 manifest 的 tar 不阻断: 返回 (None, None)."""
    import io
    import tarfile
    from ucmobs.core.docker import peek_tar
    path = tmp_path / "legacy.tar"
    with tarfile.open(str(path), "w") as tar:
        info = tarfile.TarInfo("some-layer")
        data = b"\0" * 512
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    assert peek_tar(str(path)) == (None, None, None)


def test_normalize_arch_variants():
    from ucmobs.core.docker import normalize_arch
    assert normalize_arch("x86_64") == "amd64"
    assert normalize_arch("AMD64") == "amd64"
    assert normalize_arch("aarch64") == "arm64"
    assert normalize_arch("arm64") == "arm64"
    assert normalize_arch("") is None
    assert normalize_arch("riscv64") == "riscv64"  # 未知架构原样保留


def test_remote_arch_reports_normalized_value():
    docker, _ = make_docker(handlers={"uname": FakeExec(out="x86_64\n")})
    assert docker.remote_arch() == "amd64"


def test_remote_arch_unavailable_returns_none():
    docker, _ = make_docker(handlers={"uname": FakeExec(out="", code=127)})
    assert docker.remote_arch() is None


def test_load_tar_diffid_error_passed_through(tmp_path):
    """真实案例: invalid diffID for layer ... — docker 原始报错直接透传 (不翻译)."""
    tar = _write_tar(tmp_path)
    docker, _ = make_docker(execs=[
        FakeExec(code=0),
        FakeExec(err='Error response from daemon: invalid diffID for layer 0: '
                     'expected "sha256:aaa", got "sha256:bbb"', code=1),
        FakeExec(code=0),
    ])
    with pytest.raises(DockerError, match="invalid diffID for layer 0") as excinfo:
        docker.load_tar("grafana", tar, "grafana/grafana", "/remote/images")
    assert "docker load 失败" in str(excinfo.value)


# ------------------------------------------------------------ 已部署服务探测


def test_find_deployments_from_container_labels():
    """compose 容器 + working_dir 标签定位部署目录与容器状态.

    ps 命令带 --filter label=com.docker.compose.project: 非 compose 容器
    (如手动 docker run 的 nginx) 不会出现在输出里, 这里只模拟 compose 容器.
    """
    handlers = {
        "docker ps -a": FakeExec(out=(
            "prometheus_server|prom/prometheus:v3.13.0|Up 2 hours\n"
            "grafana_server|grafana/grafana:11.6.0|Up 2 hours\n")),
        "docker inspect": FakeExec(out=(
            "map[com.docker.compose.project:ucm-observability "
            "com.docker.compose.project.working_dir:/data/ucm-observability]\n")),
    }
    docker, client = make_docker(handlers=handlers)
    items = docker.find_deployments()
    assert len(items) == 1
    item = items[0]
    assert item["dir"] == "/data/ucm-observability"
    assert set(item["services"]) == {"prometheus_server", "grafana_server"}
    assert item["services"]["grafana_server"]["image"] == "grafana/grafana:11.6.0"
    assert item["services"]["prometheus_server"]["status"] == "Up 2 hours"
    # 每个 compose 容器各 inspect 一次取 working_dir
    assert sum(1 for c in client.commands if c.startswith("docker inspect")) == 2


def test_find_deployments_custom_container_names():
    """容器名自定义 (同机多套栈): 凭标记文件识别, 不依赖容器名."""
    import json as _json
    marker = {"schema": "ucmobs-deploy/1", "deployed_at": "2026-12-11 09:00:00",
              "containers": {"prometheus": "ucmobs2-prometheus",
                             "grafana": "ucmobs2-grafana"}}
    handlers = {
        "docker ps -a": FakeExec(out=(
            "ucmobs2-prometheus|prom/prometheus:v3.13.0|Up 2 hours\n"
            "ucmobs2-grafana|grafana/grafana:11.6.0|Up 2 hours\n")),
        "docker inspect": FakeExec(out=(
            "map[com.docker.compose.project.working_dir:/data/stack2]\n")),
        "cat /data/stack2/.ucmobs-deploy.json": FakeExec(out=_json.dumps(marker)),
    }
    docker, _ = make_docker(handlers=handlers)
    items = docker.find_deployments()
    assert len(items) == 1
    assert items[0]["dir"] == "/data/stack2"
    assert items[0]["marker"] == marker
    assert set(items[0]["services"]) == {"ucmobs2-prometheus", "ucmobs2-grafana"}


def test_find_deployments_foreign_compose_project_not_listed():
    """别人的 compose 项目 (无标记文件, 容器名也非内置默认): 不列出."""
    handlers = {
        "docker ps -a": FakeExec(out=(
            "my-app-web|nginx:latest|Up 2 hours\n"
            "my-app-db|postgres:16|Up 2 hours\n")),
        "docker inspect": FakeExec(out=(
            "map[com.docker.compose.project.working_dir:/opt/my-app]\n")),
        "cat /opt/my-app/.ucmobs-deploy.json": FakeExec(code=1),
    }
    docker, _ = make_docker(handlers=handlers)
    assert docker.find_deployments() == []


def test_find_deployments_marker_and_extra_dirs():
    """标记文件补充部署信息; extra_dirs 探查目录残留 (无容器也列出)."""
    import json as _json
    marker = {"schema": "ucmobs-deploy/1", "deployed_at": "2026-12-10 10:00:00",
              "images": {"prometheus": "prom/prometheus:v3.13.0"},
              "ports": {"prometheus": 9090, "grafana": 3000},
              "vllm_targets": ["10.0.1.9:8000"]}
    handlers = {
        "docker ps -a": FakeExec(out=""),   # 容器已被删
        "cat /data/ucm-observability/.ucmobs-deploy.json":
            FakeExec(out=_json.dumps(marker)),
        "cat /root/ucm-observability/.ucmobs-deploy.json":
            FakeExec(code=1, err="No such file or directory"),
    }
    docker, _ = make_docker(handlers=handlers)
    items = docker.find_deployments(
        extra_dirs=["/data/ucm-observability", "/root/ucm-observability",
                     "/data/ucm-observability/"])   # 尾斜杠与重复都应去重
    dirs = [i["dir"] for i in items]
    assert dirs == ["/data/ucm-observability"]   # 无容器无标记的目录不列出
    assert items[0]["marker"] == marker
    assert items[0]["services"] == {}


def test_find_deployments_tolerates_docker_failure():
    handlers = {"docker ps -a": FakeExec(code=1, err="Cannot connect to the Docker daemon")}
    docker, _ = make_docker(handlers=handlers)
    assert docker.find_deployments() == []


def test_find_deployments_container_without_label_dir_unknown():
    """容器缺 compose 标签 (手 docker run 起的): 列出但目录未知, 不可卸载."""
    handlers = {
        "docker ps -a": FakeExec(out="prometheus_server|prom/prometheus:latest|Restarting (139)\n"),
        "docker inspect": FakeExec(out="map[]\n"),
    }
    docker, _ = make_docker(handlers=handlers)
    items = docker.find_deployments()
    assert len(items) == 1
    assert items[0]["dir"] is None
    assert "prometheus_server" in items[0]["services"]


# ------------------------------------------------------------ compose


PS_OUTPUT = """
NAME                 IMAGE                       STATUS
prometheus_server    prom/prometheus:latest      Up 12 seconds
grafana_server       grafana/grafana:latest      Up 11 seconds (healthy)
""".strip() + "\n"


def test_compose_up_stream_output():
    docker, client = make_docker(handlers={"up -d": FakeExec(out="[+] Running 3/3\n ✔ Container grafana_server Started\n", code=0)})
    lines = []
    result = docker.compose_up("/srv/ucm", on_line=lines.append)
    assert result.code == 0
    assert lines[0].startswith("[+]")
    assert client.commands[0] == "cd /srv/ucm && docker compose up -d --force-recreate"


def test_compose_ps():
    docker, _ = make_docker(handlers={"ps": FakeExec(out=PS_OUTPUT)})
    result = docker.compose_ps("/srv/ucm")
    assert result.code == 0
    assert DockerOps.all_containers_up(result.out) is True


def test_all_containers_up_rejects_exited():
    text = "NAME IMAGE STATUS\nprometheus_server prom/prometheus:latest Exited (1) 5s ago\n"
    assert DockerOps.all_containers_up(text) is False


def test_all_containers_up_rejects_empty():
    assert DockerOps.all_containers_up("") is False
    assert DockerOps.all_containers_up("NAME IMAGE STATUS\n") is False


def test_compose_v1_command_style():
    docker, client = make_docker(execs=[
        FakeExec(code=1),
        FakeExec(out="docker-compose version 1.29\n"),
    ])
    docker.ensure_compose()
    docker.compose_up("/srv/x")
    assert client.commands[-1] == "cd /srv/x && docker-compose up -d --force-recreate"


def test_compose_logs_command():
    docker, client = make_docker(handlers={"logs": FakeExec(out="(no logs)\n")})
    docker.compose_logs("/srv/ucm", tail=50)
    assert "logs --tail=50" in client.commands[0]


def test_compose_logs_service_filter():
    docker, client = make_docker(handlers={"logs": FakeExec(out="(grafana only)\n")})
    docker.compose_logs("/srv/ucm", tail=80, service="grafana")
    assert client.commands[0].endswith("logs --tail=80 grafana")


def test_compose_restart_runs_in_dir_by_service_name():
    """按服务名 (与容器名无关) 重启单个 compose 服务."""
    docker, client = make_docker(handlers={
        "restart prometheus": FakeExec(out="prometheus Restarting\n")})
    result = docker.compose_restart("/data/obs", "prometheus")
    assert result.code == 0
    assert client.commands == ["cd /data/obs && docker compose restart prometheus"]


def test_compose_restart_uses_standalone_compose_binary():
    docker, client = make_docker(handlers={
        "restart prometheus": FakeExec(out="ok\n")})
    docker.compose_cmd = "docker-compose"
    docker.compose_restart("/data/obs", "prometheus")
    assert client.commands[-1] == "cd /data/obs && docker-compose restart prometheus"


def test_compose_recreate_service_force_recreates_only_target():
    """增量更新: 强制重建单个服务以重新挂载单文件配置, --no-deps 不动其它服务."""
    docker, client = make_docker(handlers={
        "up -d --force-recreate --no-deps prometheus": FakeExec(
            out="Container prometheus_server  Recreated\n")})
    result = docker.compose_recreate_service("/data/obs", "prometheus")
    assert result.code == 0
    assert client.commands == [
        "cd /data/obs && docker compose up -d --force-recreate --no-deps prometheus"]


def test_compose_recreate_service_uses_standalone_compose_binary():
    """docker compose v1 (docker-compose) 同样支持强制重建与 --no-deps."""
    docker, client = make_docker(
        execs=[FakeExec(code=1, err="docker: 'compose' is not a docker command"),
               FakeExec(out="Docker Compose version v1.29.2\n")],
        handlers={"up -d --force-recreate --no-deps prometheus": FakeExec(out="ok\n")})
    docker.ensure_compose()
    docker.compose_recreate_service("/data/obs", "prometheus")
    assert client.commands[-1] == (
        "cd /data/obs && docker-compose up -d --force-recreate --no-deps prometheus")


# ------------------------------------------------------------ 目录


def test_make_dirs_failure_raises():
    docker, _ = make_docker(handlers={"mkdir -p": FakeExec(code=1, err="permission denied")})
    with pytest.raises(DockerError, match="创建远端目录失败"):
        docker.make_dirs("/root/no-perm")


def test_grant_dir_write_chowns_to_container_user():
    docker, client = make_docker()
    docker.grant_dir_write("/root/obs/prom-data", "65534:65534")
    assert client.commands[0] == "chown -R 65534:65534 /root/obs/prom-data"
    assert not any(cmd.startswith("chmod") for cmd in client.commands)


def test_grant_dir_write_falls_back_to_chmod_when_chown_denied():
    docker, client = make_docker(
        execs=[FakeExec(code=1, err="Operation not permitted")])
    docker.grant_dir_write("/root/obs/grafana-data", "472:472")
    assert client.commands[0] == "chown -R 472:472 /root/obs/grafana-data"
    assert client.commands[1] == "chmod -R a+rwX /root/obs/grafana-data"


def test_grant_dir_write_failure_raises():
    docker, _ = make_docker(execs=[
        FakeExec(code=1, err="Operation not permitted"),  # chown
        FakeExec(code=1, err="Read-only file system"),     # chmod
    ])
    with pytest.raises(DockerError, match="无法放行容器写权限"):
        docker.grant_dir_write("/root/obs/prom-data", "65534:65534")


def test_remove_dir():
    docker, client = make_docker(handlers={"rm -rf": FakeExec(code=0)})
    docker.remove_dir("/srv/ucm")
    assert "rm -rf -- /srv/ucm" in client.commands[0]


def test_home_dir():
    docker, _ = make_docker(handlers={"echo $HOME": FakeExec(out="/home/ops\n")})
    assert docker.home_dir() == "/home/ops"


def test_home_dir_failure():
    docker, _ = make_docker(handlers={"echo $HOME": FakeExec(code=1)})
    with pytest.raises(DockerError, match="主目录"):
        docker.home_dir()


DF_OUTPUT = (
    "Filesystem 1M-blocks Used Available Use% Mounted on\n"
    "/dev/sda1 100000 20000 80000 21% /\n"
)


def test_disk_free_mb_parses_df_output():
    docker, client = make_docker(handlers={"df -Pm": FakeExec(out=DF_OUTPUT)})
    assert docker.disk_free_mb("/root/ucm-observability") == 80000
    assert "df -Pm /root/ucm-observability" in client.commands[0]


def test_disk_free_mb_handles_multiline_and_garbage():
    # 多行输出取最后一行; 无法解析返回 -1
    docker, _ = make_docker(handlers={
        "df -Pm": FakeExec(out=DF_OUTPUT + "tmpfs 100 1 99 1% /run\n")})
    assert docker.disk_free_mb("/") == 99

    docker, _ = make_docker(handlers={"df -Pm": FakeExec(out="weird output\n")})
    assert docker.disk_free_mb("/data") == -1

    docker, _ = make_docker(handlers={"df -Pm": FakeExec(out="")})
    assert docker.disk_free_mb("/data") == -1


def test_filesystem_type_direct():
    docker, client = make_docker(handlers={"stat -f": FakeExec(out="ext4\n")})
    assert docker.filesystem_type("/root/ucm-observability") == "ext4"
    assert "stat -f -c %T" in client.commands[0]


def test_filesystem_type_falls_back_to_existing_ancestor():
    """目录尚未创建时逐级回退: /data/obs 失败 -> /data 应答 nfs4."""
    docker, client = make_docker(execs=[
        FakeExec(code=1, err="stat: cannot statx '/data/obs': No such file"),
        FakeExec(out="nfs4\n"),
    ])
    assert docker.filesystem_type("/data/obs") == "nfs4"
    assert [c.split("stat -f -c %T ")[-1] for c in client.commands] == [
        "/data/obs", "/data"]


def test_filesystem_type_unavailable_returns_empty():
    """非 GNU stat (BusyBox): 全部失败 -> 空串, 由上层跳过检查."""
    docker, client = make_docker(handlers={"stat -f": FakeExec(code=1)})
    assert docker.filesystem_type("/data/x") == ""
    # /data/x -> /data -> / 三级都试过
    assert len(client.commands) == 3


# ------------------------------------------------------------ 端口


SS_OUTPUT = """
State Recv-Q Send-Q Local Address:Port Peer Address:Port
LISTEN 0      128        0.0.0.0:22         0.0.0.0:*
LISTEN 0      128        0.0.0.0:9090       0.0.0.0:*
LISTEN 0      128           [::]:3000          [::]:*
""".strip() + "\n"


NETSTAT_OUTPUT = """
Proto Recv-Q Send-Q Local Address          Foreign Address        State
tcp        0      0 0.0.0.0:22             0.0.0.0:*              LISTEN
tcp        0      0 0.0.0.0:9090           0.0.0.0:*              LISTEN
""".strip() + "\n"


def test_listening_ports_ss():
    docker, _ = make_docker(handlers={"ss -ltn": FakeExec(out=SS_OUTPUT)})
    assert docker.listening_ports() == {22, 9090, 3000}


def test_listening_ports_netstat_fallback():
    docker, _ = make_docker(handlers={"netstat": FakeExec(out=NETSTAT_OUTPUT)})
    assert docker.listening_ports() == {22, 9090}


def test_published_ports():
    docker, _ = make_docker(handlers={"docker ps": FakeExec(
        out="0.0.0.0:9090->9090/tcp, [::]:9090->9090/tcp\n0.0.0.0:3000->3000/tcp\n")})
    assert docker.published_ports() == {9090, 3000}


def test_port_conflicts_ignores_own_containers():
    # 9090 监听且由 docker 容器发布 -> 不算冲突; 3000 监听但非 docker -> 冲突
    docker, _ = make_docker(handlers={
        "ss -ltn": FakeExec(out="LISTEN 0 128 0.0.0.0:9090 0.0.0.0:*\nLISTEN 0 128 [::]:3000 [::]:*\n"),
        "docker ps": FakeExec(out="0.0.0.0:9090->9090/tcp\n"),
    })
    assert docker.port_conflicts([9090, 3000, 8000]) == [3000]


def test_port_conflicts_own_dir_only_exempts_own_containers():
    """own_dir 收窄豁免: 别的目录容器占的端口算冲突, 自己目录的豁免.

    (现场 bug: 同机部署第二套监控栈, 第一套容器占的 9090/3000 被"docker
    端口豁免"放行, 直到 compose up 才报 port is already allocated.)
    """
    docker, _ = make_docker(handlers={
        "ss -ltn": FakeExec(out=(
            "LISTEN 0 128 0.0.0.0:9090 0.0.0.0:*\n"
            "LISTEN 0 128 0.0.0.0:3000 0.0.0.0:*\n")),
        # own_dir 过滤版命令: 只有自己目录 (/data/stack2) 的容器发布 3000
        "label=com.docker.compose.project.working_dir=/data/stack2": FakeExec(
            out="0.0.0.0:3000->3000/tcp\n"),
    })
    # 9090 属另一套栈 (第一套) -> 冲突; 3000 是自己目录容器 -> 豁免
    assert docker.port_conflicts([9090, 3000], own_dir="/data/stack2") == [9090]
    # 不带 own_dir: 全部 docker 容器端口豁免 (兼容旧行为)
    docker2, _ = make_docker(handlers={
        "ss -ltn": FakeExec(out="LISTEN 0 128 0.0.0.0:9090 0.0.0.0:*\n"),
        "docker ps": FakeExec(out="0.0.0.0:9090->9090/tcp\n"),
    })
    assert docker2.port_conflicts([9090]) == []


def test_port_conflicts_none_when_free():
    docker, _ = make_docker(handlers={"ss -ltn": FakeExec(out="LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n")})
    assert docker.port_conflicts([9090, 3000]) == []


# ------------------------------------------------------------ 健康检查


def test_probe_http_ok_with_curl():
    docker, _ = make_docker(handlers={
        "command -v curl": FakeExec(out="yes\n"),
        "curl": FakeExec(out="200"),
    })
    assert docker.probe_http_ok("http://127.0.0.1:3000/api/health") is True


def test_probe_http_not_ready_with_curl():
    docker, _ = make_docker(handlers={
        "command -v curl": FakeExec(out="yes\n"),
        "curl": FakeExec(out="000"),
    })
    assert docker.probe_http_ok("http://127.0.0.1:3000/api/health") is False


def test_probe_http_fallback_wget():
    docker, _ = make_docker(handlers={
        "command -v curl": FakeExec(out="no\n"),
        "wget": FakeExec(code=0),
    })
    assert docker.probe_http_ok("http://127.0.0.1:3000/api/health") is True


def test_wait_grafana_ready_immediate():
    docker, _ = make_docker(handlers={
        "command -v curl": FakeExec(out="yes\n"),
        "curl": FakeExec(out="200"),
    })
    assert docker.wait_grafana_ready(3000, timeout=5, interval=0.05) is True


def test_wait_grafana_ready_timeout():
    docker, _ = make_docker(handlers={
        "command -v curl": FakeExec(out="yes\n"),
        "curl": FakeExec(out="000"),
    })
    polls = []
    result = docker.wait_grafana_ready(3000, timeout=0.3, interval=0.05,
                                       on_poll=lambda n, t: polls.append(n))
    assert result is False
    assert len(polls) >= 2


def test_wait_grafana_ready_cancelled():
    calls = {"n": 0}

    def cancelled():
        calls["n"] += 1
        return calls["n"] > 1  # 第二次轮询时取消

    docker, _ = make_docker(handlers={
        "command -v curl": FakeExec(out="yes\n"),
        "curl": FakeExec(out="000"),
    }, cancelled=cancelled)
    assert docker.wait_grafana_ready(3000, timeout=10, interval=0.01) is False
    assert calls["n"] == 2
