# UCM Prometheus + Grafana 部署工具

## 前置准备工作
- 远程服务器已安装 docker、docker compose，下载：
    - [`docker`](https://docs.docker.com/engine/install/)
    - [`docker compose`](https://docs.docker.com/compose/install/linux/#install-using-the-repository)
- 已启动 vllm 推理服务
- 部署 Prometheus + Grafana 服务需要的镜像（与 docker-compose.yaml 中一致）：
    - Prometheus: `prom/prometheus:latest`
    - Grafana: `grafana/grafana:latest`
  如果服务器上未找到镜像，部署工具会尝试 `docker pull` 下载，也可以从以下地址下载镜像包并导入服务器:
  - [Grafana 镜像包下载](https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Grafana)（对应镜像 `grafana/grafana:latest`）
  - [Prometheus 镜像包下载](https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Prometheus)（对应镜像 `prom/prometheus:latest`）
  - 也可在部署工具界面预选本地镜像包（`.tar` / `.tar.gz`），部署时自动上传并 `docker load` 导入，无需服务器连接外网（上传前逐层校验包数据完整性，坏包不会白传）


## 一键部署（for Windows PC）

一键将 Prometheus + Grafana 监控栈部署到远程服务器。
<img width="622" height="522" alt="image" src="https://github.com/user-attachments/assets/2c7825d7-c4ce-4524-ba8c-c43b21aa12bb" />

### 安装
请到发布页面下载对应的安装包：[Release page](https://github.com/ucm-system/ucm-observability/releases)

### 一键部署 Grafana + Prometheus 可视化界面

在 windows pc 上打开 `dist/UCMObsDeploy.exe`，连接到远程服务器，并填写关键信息，一键部署
- 填写远程服务器 SSH 连接信息 (主机、端口、用户名、密码；密码框旁可勾选"显示密码"，在任意 SSH 输入框按回车即可触发"连接测试")
- 点击 "连接测试" 确认连接正常（连接信息会在连接成功后自动保存到本地，下次启动自动回填；密码不会保存）
- 确认容器镜像名称是否正确 (自动从 `docker-compose.yaml` 读取)
- 服务器无法连外网时，可在 "容器镜像与端口" 区预选本地镜像包 ("Prometheus 包..." / "Grafana 包...")，部署时自动上传导入；选择时即校验包内容
- 按需修改部署目录 (默认 `~/ucm-observability`，支持 `~` 前缀)
- 填写 vllm 服务地址 (每行一个, `host:port` 格式，支持 `[IPv6]:port`；输入时自动校验格式并即时提示)
- 点击 "开始部署"
- 部署过程中会从服务器侧探测各 vLLM 地址的可达性，不可达时会给出警告与常见原因，可选择继续或中止
- 部署成功后会自动显示 Grafana 访问地址，账号密码，并自动打开浏览器



### 访问
打开网页浏览器，输入 Grafana 访问地址（登录提示修改密码），运行推理测试后等待几分钟，即可查看指标

> 说明：vLLM 与监控栈部署在同一台服务器时，默认地址 `host.docker.internal:8000` 即可访问宿主机上的 vLLM
> (docker-compose.yaml 已配置 `extra_hosts: host.docker.internal:host-gateway`)。
> 若 vLLM 部署在其他机器，请填写该机器的 `IP:端口`。

### 数据持久化
- Prometheus 历史指标保存在部署目录的 `prom-data/` 下
- Grafana 的用户、密码修改与看板调整保存在 `grafana-data/` 下
- `docker compose down` 或服务器重启后数据不丢失；容器配置了 `restart: unless-stopped`，服务器重启后监控栈自动恢复
- 卸载时会询问是否同时删除数据目录，默认保留



## 部署（for linux）

修改配置文件 `prometheus_grafana/prometheus.yml` 的 vllm 推理服务地址为实际部署的ip和端口号
(vLLM 与监控栈同机时可用默认的 `host.docker.internal:8000`，多实例参考文件内注释示例)。

启动 Prometheus + Grafana 服务
```sh
cd prometheus_grafana
docker compose up -d
```

停止服务
```sh
cd prometheus_grafana
docker compose down
```

> `prom-data/` 与 `grafana-data/` 会在首次启动时自动创建，用于保存历史指标与 Grafana 配置；
> 完全清理时请手动删除这两个目录。
