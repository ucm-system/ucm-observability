# UCM Observability 用户指南

**一键把 Prometheus + Grafana 监控栈部署到远程 Linux 服务器，并自动导入 vLLM 监控面板。**

无需登录服务器手工安装。在 Windows 电脑上通过 SSH 连接执行机，填写少量配置，剩下的步骤由工具自动完成。

![UCM Observability 一键部署主界面](assets/screenshots/overview.png)

## 这个工具能做什么

- **一键部署**：自动检查环境、准备镜像、生成配置、上传文件并启动服务
- **多种镜像获取方式**：联网拉取、离线镜像包、执行机已有镜像
- **多个 vLLM 服务**：一个服务一个输入框，统一监控
- **增量更新**：追加 vLLM 地址或自定义面板，不用重新部署
- **可重复管理**：查看已部署监控栈、载入部署目录、卸载（可选保留数据）

## 开始之前

| 项目 | 要求 |
|------|------|
| 操作机 | Windows 10 / 11，能 SSH 连接执行机 |
| 执行机 | Linux，已安装 Docker + Docker Compose，或 containerd + nerdctl（含 nerdctl compose） |
| 被监控服务 | vLLM 已启动，并暴露 `/metrics` |
| 磁盘 | 部署目录所在磁盘建议预留 **2GB 以上** |
| 端口 | 默认 `9090`（Prometheus）和 `3000`（Grafana）未被占用 |

!!! tip "执行机没有 Docker？"
    如果执行机只有 containerd，安装 nerdctl 即可：工具会自动检测并切换到 containerd/nerdctl，继续一键部署。见 [containerd 部署（无 Docker）](containerd.md)。

## 阅读顺序

1. [快速开始](quickstart.md)：按界面步骤完成第一次部署
2. [containerd 部署（无 Docker）](containerd.md)：执行机只有 containerd 时工具自动使用 nerdctl
3. [配置说明](configuration.md)：三种镜像获取方式、部署目录、vLLM 地址说明
4. [增量更新](incremental-update.md)：给已有监控栈追加服务或面板
5. [查看与卸载](manage.md)：查找和清理已部署服务
6. [常见问题](faq.md)：连接、端口、镜像和面板排障

[:material-download: 下载最新版本](https://github.com/ucm-system/ucm-observability/releases){ .md-button .md-button--primary }
[:material-source-repository: 查看源代码](https://github.com/ucm-system/ucm-observability){ .md-button }

!!! note "关于示例截图"
    截图中的主机地址、密码、部署目录与镜像版本均为示例值，请按实际环境填写。
