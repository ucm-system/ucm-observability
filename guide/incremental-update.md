# 增量更新

已有监控栈要 **新增 vLLM 服务** 或 **补充自定义面板** 时，使用 **增量更新…**，不需要重新部署。

![增量更新完成示例](assets/screenshots/incremental-update.png)

## 操作步骤

1. 填写 SSH 信息，确认 **部署目录** 是已部署的目录。不确定时先点 **查看已部署…**，再用 **目录载入到界面** 自动填入。
2. 在 **vLLM 服务地址** 中只填写要新增的地址；已有地址无需重填，工具会读回现有 `prometheus.yml` 并去重合并。
3. 如需新增面板，在 **自定义面板 JSON** 区域点击 **添加文件…** 选择文件。
4. 点击 **增量更新…**，确认弹窗列出的追加内容，然后等待 5 个步骤完成。

## 更新后会发生什么

- **提交了 vLLM 目标**：合并后重写 `prometheus.yml`，并**只强制重建 Prometheus 容器**，让它重新挂载并加载配置。Grafana 不受影响，Prometheus 历史数据保留，通常数秒中断。
- **目标已存在**：不会重复添加；但仍然会重建 Prometheus 重新应用配置，可用于修复“配置已写入但采集未生效”的旧部署。
- **只新增面板**：上传 JSON 到 `<部署目录>/dashboards/`，Grafana 约 10 秒内自动加载，**不会改动 Prometheus**。

!!! warning "只加面板时请清空 vLLM 地址行"
    界面预填的 `host.docker.internal:8000` 也会被当作本次提交的目标。如果只想新增面板，请先清空 **vLLM 服务地址** 的所有行，否则工具会额外新增该采集目标并重建 Prometheus（面板仍会正常生效）。

## 在 Grafana 查看新增服务

1. **刷新已打开的 Grafana 页面**（看板变量在页面加载时刷新）
2. 在 `vLLM (UCM Metrics)` 顶部选择：
   - `job`：`All` 或新增的 job（如 `vllm-2`）
   - `instance` / `model_name`：选择新增的目标
3. `vLLM - 服务状态`、`vLLM - Numeric Summary` 默认聚合所有实例

如果仍无数据，打开 Prometheus 的 **Targets** 页面，确认新增 job（如 `vllm-2`）状态为 `UP`，并确认执行机可以访问该地址的 `/metrics`。

## 删除或减少目标

增量更新只负责**追加** vLLM 地址和面板，不会删除已有目标。要彻底调整目标或端口，请修改配置后重新部署，或在执行机上修改 `prometheus.yml` 并重建 Prometheus。
