# 常见问题

## 连接测试失败

- 确认主机 IP、SSH 端口、用户名、密码正确，执行机 sshd 允许登录
- 确认 Windows 电脑可以访问执行机的 SSH 端口
- 查看右侧日志中的具体报错；必要时点击 **导出日志…**

## 提示缺少 Docker 或 Docker Compose

工具优先使用 Docker；没有 Docker 时会自动改用 containerd/nerdctl。先确认执行机已安装下列任一运行时：

- Docker Engine 与 Docker Compose（工具自动探测 `docker compose` 插件或独立 `docker-compose`）
- containerd + `nerdctl`（含 `nerdctl compose` 和 CNI 插件），见 [配置说明中的 containerd 说明](configuration.md#containerd)

## 端口被占用

- 默认使用 `9090` / `3000`；可在界面的 **端口** 输入框修改
- 同机部署第二套监控栈时，必须同时修改：**容器名、端口、部署目录**
- 工具在环境检查阶段会提示端口冲突，可选择换端口或确认继续

## 看板没有数据 {#no-dashboard-data}

1. 确认 vLLM 已启动且执行机可访问 `http://<vLLM地址>/metrics`
2. 地址使用 **执行机视角**：同机可用 `host.docker.internal:8000` 或宿主机内网 IP，**不要填 `127.0.0.1:8000`**
3. **刷新 Grafana 页面**；在 `vLLM (UCM Metrics)` 顶部把 `job` 设为 `All`，再选择正确的 `instance` / `model_name`
4. 在 Prometheus → **Status → Targets** 确认 job（如 `vllm`、`vllm-2`）为 `UP`
5. 若刚用过 **增量更新**，确认工具已完成重建 Prometheus（日志会显示“prometheus 已重建”）

## 镜像拉取失败或很慢

- 检查执行机能否访问 Docker Hub / 镜像仓库
- 改用 **离线: 导入本地镜像包**：从 [grafana-prom-images](https://github.com/ucm-system/grafana-prom-images/releases) 下载对应架构 tar
- 或改用 **执行机: 使用已有镜像**

## 如何选择镜像架构？

在执行机执行 `uname -m`：

| 输出 | 选择 |
|------|------|
| `x86_64` | `amd64` |
| `aarch64` / `arm64` | `arm64` |

架构不匹配的镜像通常启动即失败。联网拉取和镜像包导入路径均会校验并提示。

## 部署目录可以放在 NFS 吗？

不建议。Prometheus 不支持 NFS 存储 TSDB，Grafana 在 NFS 上也可能启动卡住或崩溃。请选择本地磁盘目录。工具检测到 NFS 时会弹窗警告。

## 部署后可以改配置吗？

可以：修改界面配置后重新点击 **开始部署**，工具会更新配置文件并强制重建容器（已存在的数据保留）。

- 仅追加 vLLM 地址或自定义面板：使用 **增量更新…**
- 查看/清理已有部署：使用 **查看已部署…**

## 还有问题？

点击 **导出日志…** 保存完整日志，并附上操作系统、容器运行时版本（Docker 或 nerdctl/containerd）、部署目录与复现步骤反馈。
