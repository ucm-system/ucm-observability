# 没有 Docker：使用 containerd 部署

执行机没有 Docker、只有 containerd 时，**不需要手工执行部署命令**。工具连接执行机后会自动选择容器运行时：Docker 不可用但 `nerdctl` 可用时，自动切换到 containerd/nerdctl，继续通过同一个 Windows 界面完成一键部署、增量更新、查看和卸载。

!!! info "运行时选择规则"
    - Docker 和 Docker Compose 可用：使用 Docker（优先）
    - 没有 Docker，但 containerd + `nerdctl` 可用：自动使用 containerd/nerdctl
    - 两者都不可用：界面报错并提示安装

## 执行机准备

需要 Linux 执行机上有可用的 containerd 和 `nerdctl`：

- containerd 正在运行
- 已安装 `nerdctl`，并带有 `nerdctl compose` 与 CNI 插件
- SSH 登录用户能直接运行 `nerdctl`（常见为 root，或已配置好 containerd 访问权限）

如果还没有 `nerdctl`，从 [nerdctl Releases](https://github.com/containerd/nerdctl/releases) 下载 `nerdctl-full-<版本>-linux-<架构>.tar.gz`（完整包包含 nerdctl、runc 和 CNI 插件），解压到 `/usr/local` 后确认：

```bash
sudo systemctl enable --now containerd
sudo tar -C /usr/local -xzf nerdctl-full-*.tar.gz
sudo nerdctl info
sudo nerdctl compose version
```

`nerdctl info` 能显示 containerd 信息、`nerdctl compose version` 有版本输出，即可回到 Windows 工具操作。

## 在工具中部署

使用方式与 Docker 环境完全相同，仍按 [快速开始](quickstart.md) 的 6 个界面步骤操作。

1. 点击 **连接测试**。日志确认 `containerd / nerdctl` 可用，状态栏显示 `nerdctl version ...`。
2. 选择镜像获取方式：
   - **联网: 自动拉取镜像**：工具执行 `nerdctl pull`
   - **离线: 导入本地镜像包**：上传镜像包后执行 `nerdctl load -i`
   - **执行机: 使用已有镜像**：工具通过 `nerdctl images` 列出并选择本机镜像
3. 填写部署目录、vLLM 地址、端口等配置，点击 **开始部署**。
4. 工具自动生成 `docker-compose.yaml`（文件名与 Docker 模式相同）并执行 `nerdctl compose up -d --force-recreate`，随后仍进行容器状态和 Grafana 健康检查。
5. 部署完成后同样点击 **打开 Grafana 面板**，默认账号密码仍为 `admin / admin`。

同一个界面的 **增量更新…**、**查看已部署…**、**卸载…** 也支持 containerd：

- 增量更新 vLLM 地址时，工具通过 `nerdctl compose up -d --force-recreate prometheus` 重建 Prometheus
- 仅上传面板时同样利用 Grafana file provider 自动加载
- 查看已部署服务和卸载会按 nerdctl compose 项目定位部署目录

> 如果 vLLM 和执行机在同一台机器，界面默认的 `host.docker.internal:8000` 在 containerd 模式下也可以直接使用；工具会自动在生成的 Compose 配置中映射 `host.docker.internal` 到宿主机。

## 可选：手动检查

以下命令仅用于排查问题，正常部署不需要手工执行：

```bash
sudo nerdctl ps
sudo nerdctl compose -f /data/ucm-observability/docker-compose.yaml ps
curl http://127.0.0.1:3000/api/health
curl http://127.0.0.1:9090/-/ready
```

## 常见问题

- **提示“未检测到可用的容器运行时”**：执行机需要安装 Docker + Docker Compose，或 containerd + `nerdctl`（含 `nerdctl compose`）。
- **`nerdctl` 已安装但提示无法连接 containerd**：检查 `sudo systemctl status containerd`，确认 `sudo nerdctl info` 正常。
- **提示 `nerdctl compose` 不可用**：确认安装的是包含 Compose 的 nerdctl 版本（推荐 `nerdctl-full`）。
- **容器起来了但无法访问端口**：确认 nerdctl 的 CNI 插件已安装（使用 `nerdctl-full` 完整包）。
- **同时安装 Docker 和 nerdctl 时**：工具优先使用 Docker；只有 Docker 不可用时才自动切换到 containerd/nerdctl。
