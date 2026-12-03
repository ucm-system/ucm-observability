# 批次 2：部署使用逻辑修复（设计与验证）

> 对应 issue：使用逻辑类 5 个（见仓库 issue 列表标题前缀 `[使用逻辑]`）
> 影响文件：
> - `prometheus_grafana/docker-compose.yaml`
> - `prometheus_grafana/prometheus.yml`
> - `prometheus_grafana/windows_deploy/deploy_client.pyw`
> - `readme.md` / `prometheus_grafana/windows_deploy/Readme.md`（文档同步）

## 1. 背景与范围

批次 1 修复了部署客户端自身的缺陷后，本批次处理**部署产物与部署流程**层面的使用逻辑问题：
默认配置在 Linux 上开箱不可用、部署阶段缺少对 vLLM 目标的可达性反馈、
远端配置被整体覆盖、部署目录不可配、监控栈无持久化与自启。

## 2. 设计方案

### 2.1 默认 vLLM 地址在 Linux 上开箱可用（host-gateway）

问题：默认 target `host.docker.internal:8000` 在 Linux Docker 中不可解析，
部署"成功"但所有面板无数据（vLLM 与监控栈同机是最常见拓扑）。

方案：`docker-compose.yaml` 为 prometheus 服务添加：

```yaml
extra_hosts:
  - "host.docker.internal:host-gateway"
```

同时将 volume 挂载从 `${PWD}/...` 改为 `./...`（相对 compose 文件解析，
不依赖执行 shell 是否导出 `PWD`，对非交互 SSH 执行更稳健）。

### 2.2 部署流程探测 vLLM target 可达性

`_run_deploy()` 在解析 targets 之后、上传文件之前新增第 5.5 步
`_check_targets_reachable(targets)`：

- 每个 target 先用 `bash /dev/tcp/<host>/<port>` 做 TCP 探测（不依赖服务器装 curl）；
- TCP 失败再用 `curl http://<target>/metrics` 做 HTTP 探测兜底（命中 2xx/3xx 视为可达）；
- 不可达的 target 汇总后弹窗告知常见原因（vLLM 未启动 / 地址端口错误 / 防火墙），
  用户可选择**继续部署**（vLLM 稍后启动的场景）或中止。

### 2.3 远端 prometheus.yml 只重建 vllm 系列 job

`_stage_files()` 原先 `data.pop("scrape_configs")` 后整体重建，模板中手工添加的
其他 job（自监控、node-exporter 等）被静默丢弃。现改为：

```python
existing = [c for c in scrape_configs if not c["job_name"].startswith("vllm")]
scrape_configs = existing + [vllm_job_1, vllm_job_2, ...]
```

模板 `prometheus.yml` 同步调整为：单个 vllm job + 注释形式的多实例示例
（原先两个默认 job 指向同一地址，手动部署用户会得到一个永远 DOWN 的 target）。

### 2.4 部署目录可配置、卸载入口统一

- 界面"容器镜像与端口"区新增**部署目录**输入框（默认 `~/ucm-observability`，
  支持 `~` 前缀与相对路径），`_resolve_remote_dir()` 统一解析为绝对路径；
- 部署、卸载、离线镜像上传（`images/` 子目录）全部使用该目录；
- 底部"卸载"按钮逻辑重写，与"卸载选中"入口统一：
  1. 优先对配置目录执行 `compose down`；
  2. 目录不可用（从未部署/部署在别处）时，回退为**探测服务器上已有面板服务并逐一卸载**
     （基于容器 label 的 working_dir，非 compose 容器 `docker rm -f`）；
  3. 两者都失败才报"未发现可卸载的面板服务"。

### 2.5 数据持久化与自启

`docker-compose.yaml`：

- prometheus：`./prom-data:/prometheus` TSDB 卷 + `restart: unless-stopped`；
- grafana：`./grafana-data:/var/lib/grafana` 数据卷（用户、看板修改在 compose down 后保留）
  + `restart: unless-stopped`；
- 卸载流程在 `compose down` 成功后新增 `_ask_remove_data_dir()`：
  询问是否同时删除 `prom-data/`、`grafana-data/`，**默认保留**，下次部署历史数据可继续使用。

## 3. 验证记录

- **语法检查**：`python -m py_compile deploy_client.pyw` 通过；
- **单元级 smoke 测试**（不启动 GUI）：
  - `_resolve_remote_dir()`：`~` 展开 / 绝对路径 / 相对路径 / 空值默认 / 尾斜杠剔除 共 6 例全过；
  - `_stage_files()`（monkeypatch 模板路径后全流程跑通）：
    - 模板中自定义 `node-exporter` job 在产物中保留（vllm job 重建、其余不动）；
    - vllm / vllm-2 两个 job 分别指向两个 target；
    - global 段（scrape_interval 等）保留；
    - 镜像名与端口映射正确写入 staging compose；
    - extra_hosts / 数据卷 / restart 在 staging 产物中保留；
    - datasource / provider / 5 个 dashboard JSON 全部拷贝；
  - compose 模板语义（safe_load 断言）：extra_hosts 值、两个服务的 restart 策略、
    grafana-data 卷存在、无 `${PWD}` 残留；
- **人工路径走查**：
  - 部署不可达 target → 弹窗列出不可达地址与常见原因，可选继续/中止 ✓；
  - 卸载（配置目录存在）→ down 成功 → 询问是否删数据目录，默认保留 ✓；
  - 卸载（配置目录不存在）→ 探测已有面板服务 → 逐一卸载 ✓。

## 4. 兼容性说明

- 已有部署升级：再次部署时 compose 新增的 volume/restart/extra_hosts 生效
  （`docker compose up -d` 自动重建变更的服务）；已有无数据卷部署的历史指标不会迁移，
  从部署完成时起开始持久化；
- 老版本 GUI 生成的远端 `prometheus.yml`（仅含 vllm job）再次部署时行为不变。
