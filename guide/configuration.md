# 配置说明

本页说明部署界面中的各项配置。所有截图均为示例值。

## 容器运行时：Docker / containerd {#containerd}

执行机可以使用 Docker，也可以使用 containerd + `nerdctl`。连接或部署时工具会自动选择，不需要手动切换：

- Docker 可用：优先使用 Docker
- Docker 不可用（未安装或 daemon 无法连接），但 `nerdctl` 可用：自动切换到 containerd/nerdctl
- 两者都不可用：提示安装运行时

同一个界面的部署、三种镜像获取方式、健康检查、增量更新、查看已部署和卸载都支持 containerd。联网、离线、已有镜像模式分别通过 `nerdctl pull`、`nerdctl load`、`nerdctl images` 完成；启动服务使用 `nerdctl compose up -d --force-recreate`。

![containerd / nerdctl 自动检测](assets/screenshots/containerd-detected.png)

执行机需要正在运行的 containerd，以及可用的 `nerdctl`（含 `nerdctl compose` 和 CNI 插件）。如果还没有 `nerdctl`，从 [nerdctl Releases](https://github.com/containerd/nerdctl/releases) 下载 `nerdctl-full-<版本>-linux-<架构>.tar.gz`，解压到 `/usr/local` 后确认：

```bash
sudo systemctl enable --now containerd
sudo tar -C /usr/local -xzf nerdctl-full-*.tar.gz
sudo nerdctl info
sudo nerdctl compose version
```

`nerdctl info` 能显示 containerd 信息、`nerdctl compose version` 有版本输出即可回到 Windows 工具按正常步骤部署。如果 vLLM 和执行机在同一台机器，工具会自动把默认的 `host.docker.internal` 映射到宿主机。同时安装 Docker 和 nerdctl 时优先使用 Docker。

## 镜像获取方式 {#image-modes}

### 联网: 自动拉取镜像

默认方式。执行机可以访问镜像仓库时，工具会拉取 Prometheus 和 Grafana 镜像（Docker 用 `docker pull`，containerd 用 `nerdctl pull`）；已存在的镜像会跳过。可修改镜像名（建议使用固定版本 tag）和端口。

![联网模式](assets/screenshots/step-02-image-online.png)

### 离线: 导入本地镜像包

执行机不能联网时使用：

1. 从 [grafana-prom-images](https://github.com/ucm-system/grafana-prom-images/releases) 下载与执行机架构一致的镜像 tar：
   - x86_64 服务器选择 `amd64`
   - ARM64 服务器选择 `arm64`
2. 选择单选项 **离线: 导入本地镜像包**
3. 分别点击 **浏览…** 选择 Prometheus 和 Grafana 镜像包（路径也可以手输）

![离线模式](assets/screenshots/mode-offline.png)

选好包后界面会显示文件大小、包内镜像和 CPU 架构。无效的镜像包会被提前拒绝，架构与执行机不一致时会弹窗确认。

### 执行机: 使用已有镜像

执行机上已经拉取/导入过镜像时：

1. 选择 **执行机: 使用已有镜像**
2. 点击 **选择执行机镜像…**
3. 在列表中选择与执行机架构一致的官方镜像

![执行机已有镜像模式](assets/screenshots/mode-host.png)

工具会校验镜像用途（Prometheus / Grafana）和架构，不会 pull 或上传镜像包。

## 部署目录

- 默认 `~/ucm-observability`；会解析为执行机用户名主目录下的绝对路径
- 可输入绝对路径（推荐数据盘），也可点 **浏览…** 打开远端目录浏览器
- 点击 **浏览…** 后可按目录浏览、跳转、返回上级或新建文件夹

![远端目录浏览器](assets/screenshots/dir-browser.png)

部署目录用于保存：

- `docker-compose.yaml`、`prometheus.yml`、面板 JSON 与部署标记
- Prometheus 数据 `prom-data/`、Grafana 数据 `grafana-data/`
- 离线镜像包在上传导入后会自动删除

> Prometheus 不支持 NFS 存储 TSDB，Grafana 在 NFS 上也可能启动缓慢或崩溃；工具检测到 NFS 时会提示，建议选择本地磁盘。

## vLLM 服务地址

- 推荐格式 `ip:port`，例如 `10.0.1.9:8000`
- 也支持 `http://10.0.1.9:8000`、`http://10.0.1.9:8000/v1`，工具自动归一化
- 多个服务：点击 **+ 添加服务**，每个服务一行
- 指标固定从 `http://<地址>/metrics` 采集，不需要填写 `/metrics` 或 `/v1`
- 地址必须是 **执行机视角可达** 的地址；`127.0.0.1` 在容器内指向容器自身，不能代表宿主机上的 vLLM

## 自定义面板（可选）

点击 **添加文件…** 选择一个或多个 Grafana 面板 JSON：

- 文件必须包含非空 `title`
- 数据源名称应为内置的 `Prometheus`
- 同一 `uid` 的自定义面板会覆盖内置面板
- 面板上传到 `<部署目录>/dashboards/`，Grafana file provider 会在大约 10 秒内自动加载，无需重启

## 端口与容器名（高级）

- 默认端口：Prometheus `9090`、Grafana `3000`
- 端口被占用时可修改；同机部署多套监控栈时，每套要使用不同的端口和容器名
- 默认容器名：`prometheus_server`、`grafana_server`
- 自定义容器名须以字母或数字开头，仅包含字母、数字、`_`、`.`、`-`
- Prometheus 指标默认保留 **15 天或 10GB**（先到为准）

## 日志

- 右侧日志区实时显示每一步输出；**导出日志…** 可保存完整日志，**清空日志** 可清理界面显示
- 部署中超过 5 秒没有新输出会出现心跳提示，说明操作仍在进行
