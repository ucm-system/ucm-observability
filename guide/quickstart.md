# 快速开始

第一次使用只需要 6 步。请先在 Windows 电脑上准备工具，并确认执行机可以 SSH 登录。

## 1. 下载并启动工具

从 [GitHub Releases](https://github.com/ucm-system/ucm-observability/releases) 下载 `UCMObsDeploy.exe`，双击运行。Windows SmartScreen 可能需要手动确认。

工具启动后默认处于 **联网: 自动拉取镜像** 模式。`UCMObsDeploy.exe` 是独立可执行文件，不需要安装 Python。

> 也可以从源码运行：在 `prometheus_grafana/windows_deploy/` 下执行 `pythonw deploy_client.pyw`（需要 Python 3.11+）。

## 2. 连接执行机

在左上角 **SSH 连接 (执行机)** 中填写：

- **主机**：执行机的 IP 或域名
- **端口**：SSH 端口，默认 `22`
- **用户名 / 密码**：执行机的 SSH 登录凭据

点击 **连接测试**。成功后右侧显示 `已连接 用户@主机`，日志显示容器运行时版本（Docker 或 nerdctl/containerd）与执行机 CPU 架构。

![SSH 连接示例](assets/screenshots/step-01-connect.png)

!!! tip
    主机地址支持域名和 IP；密码输入框默认用 `*` 显示，可勾选“显示密码”核对。

## 3. 选择镜像获取方式

在 **镜像获取方式** 中按执行机网络情况选择：

| 选项 | 适用场景 |
|------|----------|
| **联网: 自动拉取镜像** | 执行机能访问镜像仓库，工具自动拉取 |
| **离线: 导入本地镜像包** | 执行机无法联网，提前下载 `.tar` 后上传导入 |
| **执行机: 使用已有镜像** | 执行机已经 pull 或导入过所需镜像 |

联网模式下可修改 **Prometheus 镜像 / Grafana 镜像** 名称与端口。没有特殊需求时保持默认：

![联网镜像方式](assets/screenshots/step-02-image-online.png)

离线与执行机模式见 [配置说明](configuration.md#image-modes)。

> 执行机没有 Docker、只有 containerd？安装 nerdctl 后工具会自动切换运行时，见 [配置说明中的 containerd 说明](configuration.md#containerd)。

## 4. 设置部署目录和 vLLM 服务地址

**部署目录** 默认是 `~/ucm-observability`，可手输绝对路径，也可点击 **浏览…** 在执行机上选择目录。建议放在数据盘，例如 `/data/ucm-observability`。

![部署目录与磁盘空间](assets/screenshots/step-03-deploy-dir.png)

在 **vLLM 服务地址** 中填写要监控的服务：

- 推荐格式：`ip:port`，例如 `10.0.1.9:8000`
- 多个服务：点击 **+ 添加服务**，每行一个地址
- 地址要填写 **执行机视角可达** 的地址；若 vLLM 与执行机同机，可用 `host.docker.internal:8000` 或宿主机内网 IP，不要填 `127.0.0.1:8000`

![填写多个 vLLM 地址](assets/screenshots/step-04-vllm-targets.png)

## 5. 开始部署

点击左下角 **开始部署**。右侧会显示 8 个步骤的进度和实时日志：

1. 连接执行机
2. 检查环境
3. 准备镜像
4. 生成配置
5. 上传文件
6. 启动服务
7. 健康检查
8. 部署完成

![部署进行中](assets/screenshots/step-05-progress.png)

部署过程中可点击 **取消** 中止。遇到错误或长时间等待时，可点击 **导出日志…** 保存现场。

## 6. 完成部署并打开 Grafana

8 个步骤全部变为绿色勾选、状态显示 **部署成功** 后，点击 **打开 Grafana 面板**（工具通常会尝试自动打开浏览器），或手动访问：

```text
http://<执行机IP>:3000
```

![部署完成](assets/screenshots/step-06-complete.png)

默认账号密码为 `admin / admin`，首次登录后请修改密码。面板位于 Grafana 的 **AI Monitoring** 文件夹。

!!! question "看板没有数据？"
    1. 确认执行机能访问 `<vLLM地址>/metrics`；
    2. 刷新 Grafana 页面；在 `vLLM (UCM Metrics)` 顶部把 `job` 设为 `All`，并选择对应的 `instance` / `model_name`；
    3. 详见 [常见问题](faq.md#no-dashboard-data)。

## 下一步

- 需要离线部署或使用已有镜像：[配置说明](configuration.md#image-modes)
- 之后新增 vLLM 服务：[增量更新](incremental-update.md)
- 查找或删除已有部署：[查看与卸载](manage.md)
