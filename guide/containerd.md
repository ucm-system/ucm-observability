# 没有 Docker：用 containerd 部署

当前 Windows 工具的一键部署依赖 Docker / Docker Compose。如果执行机只有 **containerd**，可以在执行机上按本页用 **nerdctl compose** 手动部署同一套 Prometheus + Grafana，并导入仓库内置的 vLLM 面板。

!!! info "为什么使用 nerdctl"
    nerdctl 是 containerd 的命令行客户端，直接连接 containerd，不需要 Docker 引擎。原生 `ctr` 也能运行容器，但需要自行处理 CNI 网络、端口映射、DNS 和重启策略；nerdctl 兼容 Compose，可以直接复用本仓库的配置。

    本页以 rootful containerd、部署目录 `/data/ucm-observability`、端口 `9090` / `3000` 为例。

## 1. 准备 nerdctl

确认 containerd 正在运行。如果系统还没有 `nerdctl`，从 [nerdctl Releases](https://github.com/containerd/nerdctl/releases) 下载与执行机 CPU 架构匹配的 `nerdctl-full-<版本>-linux-<架构>.tar.gz`，解压到 `/usr/local`。完整包自带 nerdctl 和 CNI 插件：

```bash
sudo tar -C /usr/local -xzf nerdctl-full-*.tar.gz
sudo systemctl enable --now containerd
sudo nerdctl info
```

`nerdctl info` 能显示 Server Version 即表示已连接 containerd。若提示找不到 CNI 插件，请确认安装的是包含 CNI 插件的 `nerdctl-full` 包。

## 2. 准备部署文件

从仓库复制配置、面板和 containerd 专用 Compose 文件：

```bash
git clone --depth 1 https://github.com/ucm-system/ucm-observability.git /tmp/ucm-observability
sudo mkdir -p /data/ucm-observability/prom-data /data/ucm-observability/grafana-data
sudo cp -a /tmp/ucm-observability/prometheus_grafana/. /data/ucm-observability/
sudo cp /tmp/ucm-observability/deploy/containerd/compose.yaml /data/ucm-observability/compose.containerd.yaml
cd /data/ucm-observability
```

编辑 `prometheus.yml`，把 `targets` 改成执行机视角可达的 vLLM 地址（`ip:port`）：

```yaml
scrape_configs:
  - job_name: vllm
    static_configs:
      - targets:
          - 10.0.1.9:8000
  - job_name: vllm-2
    static_configs:
      - targets:
          - 10.0.1.10:8000
```

模板里的 `host.docker.internal` 是 Docker 的地址映射，containerd 场景请改成实际 IP；如果 vLLM 和执行机在同一台机器，请填写宿主机内网 IP，不要填 `127.0.0.1`。

设置数据目录权限，避免 Prometheus / Grafana 因无写入权限反复重启：

```bash
sudo chown -R 65534:65534 /data/ucm-observability/prom-data
sudo chown -R 472:472 /data/ucm-observability/grafana-data
```

## 3. 准备镜像

联网时直接拉取固定版本：

```bash
sudo nerdctl pull prom/prometheus:v3.17.0
sudo nerdctl pull grafana/grafana:13.4.0
```

离线时从 [grafana-prom-images](https://github.com/ucm-system/grafana-prom-images/releases) 下载与执行机架构一致的 tar 包，再导入 containerd。x86_64 用 `amd64`，ARM64 用 `arm64`：

```bash
sudo nerdctl load -i prometheus-v3.17.0-<arch>.tar
sudo nerdctl load -i grafana-13.4.0-<arch>.tar
sudo nerdctl images | grep -E 'prometheus|grafana'
```

如果使用其他版本，请同时修改 `compose.containerd.yaml` 中的 `image`，确保与已导入的镜像 tag 一致。

## 4. 启动并验证

```bash
sudo nerdctl compose -f compose.containerd.yaml up -d
sudo nerdctl compose -f compose.containerd.yaml ps
curl http://127.0.0.1:3000/api/health
curl http://127.0.0.1:9090/-/ready
```

两个服务启动后，打开 `http://<执行机IP>:3000`。默认账号密码为 `admin / admin`，面板位于 Grafana 的 **AI Monitoring** 文件夹；Prometheus 地址为 `http://<执行机IP>:9090`。

`compose.containerd.yaml` 中 Grafana 通过 Compose 服务名 `prometheus:9090` 访问 Prometheus；如果 9090 是容器端口而非宿主机端口，请不要修改数据源地址。宿主机端口冲突时，只改 `ports` 左侧即可，例如 `"9091:9090"`。

## 5. 日常维护

修改 `prometheus.yml` 后重建 Prometheus 使配置生效：

```bash
sudo nerdctl compose -f compose.containerd.yaml up -d --force-recreate prometheus
```

自定义面板 JSON 放入 `/data/ucm-observability/dashboards/` 后，Grafana file provider 会在大约 10 秒内自动加载，无需重启。查看日志和停止服务：

```bash
sudo nerdctl compose -f compose.containerd.yaml logs -f grafana
sudo nerdctl compose -f compose.containerd.yaml down
```

`down` 不会删除 `prom-data/`、`grafana-data/` 中的数据。当前 Windows 工具的一键部署、增量更新和卸载仍只面向 Docker 环境；在 containerd 环境中请使用本页的 `nerdctl compose` 命令管理。
