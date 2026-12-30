# UCM Prometheus + Grafana 部署工具

> **在线用户指南（带每步截图）**: [点击阅读](https://ucm-system.github.io/ucm-observability/)
>
> 开发文档: [架构设计](docs/design.md) | [用户使用手册](docs/user-guide.md) | [DT 测试报告](docs/dt-test-report.md) | [构建指南](prometheus_grafana/windows_deploy/Readme.md)

## 前置准备工作
- 远程服务器已安装以下任一容器运行时：
    - Docker + Docker Compose：[`docker`](https://docs.docker.com/engine/install/)、[`docker compose`](https://docs.docker.com/compose/install/linux/#install-using-the-repository)
    - containerd + `nerdctl`（含 `nerdctl compose`）：工具会自动检测并使用，详见 [containerd 说明](https://ucm-system.github.io/ucm-observability/configuration/#containerd)
- 已启动 vllm 推理服务
- 部署 Prometheus + Grafana 服务需要的镜像 'Grafana/Prometheus:latest'，如果未找到，部署工具会自动拉取（Docker/containerd 均可），也可以从以下地址下载并导入镜像至服务器:
- [Grafana 镜像下载](https://github.com/ucm-system/grafana-prom-images)
- [Prometheus 镜像下载](https://github.com/ucm-system/grafana-prom-images)
- 执行机没有 Docker、只有 containerd？工具会自动切换到 containerd/nerdctl，见 [containerd 说明](https://ucm-system.github.io/ucm-observability/configuration/#containerd)


## 一键部署（for Windows PC）

一键将 Prometheus + Grafana 监控栈部署到远程服务器。
<img width="900" alt="UCM Observability 一键部署界面" src="docs/images/ucmobs-deploy-ui.png" />

### 安装
请到发布页面下载对应的安装包：[Release page](https://github.com/ucm-system/ucm-observability/releases)
（也可在 Actions 手动触发 `Build EXE` 工作流从任意分支构建）

### 一键部署 Grafana + Prometheus 可视化界面

在 windows pc 上打开 `dist/UCMObsDeploy.exe`，连接到远程服务器，并填写关键信息，一键部署
- 填写远程服务器 SSH 连接信息 (主机、端口、用户名、密码)
- 点击 "连接测试" 确认连接正常 (连接后显示部署目录实际路径与磁盘剩余空间)
- 选择镜像获取方式: **联网** (自动拉取镜像) 或 **离线** (选择本地镜像包导入, 附可点击下载地址; 选包预检包内镜像与 CPU 架构, 无效包当场拒绝)
- 确认容器镜像名称与端口是否正确 (自动从 `docker-compose.yaml` 读取)
- 选择部署目录 (自配置, 默认 `~/ucm-observability`; 可手输或点 "浏览…" 在远端目录树中选择/新建; 存放配置/面板与监控数据, 建议放数据盘预留 2GB+)
- 填写 vLLM 服务地址 (一个服务一个输入框, "+ 添加服务" 增加框; 推荐 `ip:port` 格式, 兼容 `http://ip:port` / `http://ip:port/v1` 自动归一化)
- (可选) 添加自定义 Grafana 面板 JSON、预选离线镜像包
- 点击 "开始部署"
- 界面逐步显示 8 个部署步骤（连接 → 环境检查(含磁盘空间) → 镜像准备 → 生成配置 → 上传 → 启动 → 健康检查 → 完成）与实时日志
- 部署成功后自动打开 Grafana，账号密码 admin / admin；也可点击 "打开 Grafana 面板" 按钮

镜像获取方式二选一：**联网**时镜像不在服务器上自动拉取（Docker 用 `docker pull`，containerd 用 `nerdctl pull`）；**离线**时上传本地镜像包导入（界面显式选择模式，离线模式附带可点击的离线镜像包下载地址）：
- Grafana 镜像包: https://github.com/ucm-system/grafana-prom-images
- Prometheus 镜像包: https://github.com/ucm-system/grafana-prom-images
还支持部署目录数据持久化（Prometheus 指标保留 15 天 / 10GB 自动封顶，防止写满磁盘）、端口冲突检测、一键卸载（可选保留数据）。

详细操作说明见 [在线用户指南](https://ucm-system.github.io/ucm-observability/)（含每步操作截图）；[仓库详细文本版](docs/user-guide.md)。

### 访问
打开网页浏览器，输入 Grafana 访问地址（登录提示修改密码），运行推理测试后等待几分钟，即可查看指标




## 部署（for linux）

修改配置文件 `prometheus_grafana/prometheus.yml` 的 vllm 推理服务地址为实际部署的ip和端口号。

启动 Prometheus + Grafana 服务
```sh
cd prometheus_grafana
docker compose up
```

停止服务
```sh
cd prometheus_grafana
docker compose down
```

Windows 工具会在没有 Docker 时自动回退到 containerd/nerdctl；执行机安装 `nerdctl`（含 compose）即可，见 [containerd 说明](https://ucm-system.github.io/ucm-observability/configuration/#containerd)。


## 开发与测试

部署工具源码位于 `prometheus_grafana/windows_deploy/` (入口 `deploy_client.pyw`, 实现于 `ucmobs` 包), 模块划分与接口设计见 [docs/design.md](docs/design.md)。

```bash
pip install -r prometheus_grafana/windows_deploy/requirements.txt pytest
python -m pytest tests/ -q    # DT 测试, 无需真实服务器/docker
```

CI 会在 Windows / Ubuntu 上自动执行测试 (`.github/workflows/run-tests.yml`)。
