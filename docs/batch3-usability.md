# 批次 3：易用性增强（设计与验证）

> 对应 issue：易用性类 5 个（见仓库 issue 列表标题前缀 `[易用性]`）
> 影响文件：
> - `prometheus_grafana/windows_deploy/deploy_client.pyw`
> - `readme.md` / `prometheus_grafana/windows_deploy/Readme.md`（文档更新）

## 1. 背景与范围

批次 1、2 修复了缺陷与部署逻辑后，本批次解决日常使用中的体验问题：
配置不记忆、文档镜像名误导、密码输入体验、日志排障、地址校验时机。

## 2. 设计方案

### 2.1 配置持久化（U1）

- 保存位置：`%APPDATA%\ucm-observability\deploy_config.json`（非 Windows 回退 `~`）；
- 保存内容：主机 / 端口 / 用户名 / 镜像名 / 端口覆盖 / 部署目录 / vLLM 地址列表；
  **密码永不写入**（文件中不存在 password 键）；
- 保存时机："连接测试"成功、"开始部署"成功，日志区提示"配置已保存到本地 (密码除外)"；
- 加载时机：启动时 `_load_saved_config()` 在 `_load_images_from_compose()` 之后执行，
  已保存的值覆盖 compose 模板默认值（用户偏好优先，未保存过的字段仍取模板默认）。

### 2.2 文档修正（U2）

- 根 `readme.md`：镜像名由错误的 'Grafana/Prometheus:latest' 修正为
  `prom/prometheus:latest` 与 `grafana/grafana:latest`，并与 ModelScope
  下载地址一一对应；补充 `host.docker.internal` 的使用说明（批次 2 的
  host-gateway 支持）、数据持久化说明与 Linux 手动部署的多实例示例说明；
- `windows_deploy/Readme.md`：同步新增能力（部署目录、显示密码、回车连接、
  实时校验、导出日志、卸载数据保留、依赖后台安装）。

### 2.3 密码显示与回车连接（U3）

- 密码框旁新增"显示密码"勾选框，切换 `Entry` 的 `show` 属性；
- 四个 SSH 输入框（主机 / 端口 / 用户名 / 密码）绑定 `<Return>` → 触发
  "连接测试"，符合登录表单的肌肉记忆。

### 2.4 日志时间戳与导出（U4）

- `log()` 每行前缀 `[HH:MM:SS]` 时间戳（与服务器端日志可对齐）；
  顺手修正了原 `prefix.get(level, '[?')` 缺右括号的笔误；
- "清空日志"旁新增"**导出日志**"按钮：另存为
  `ucm_obs_YYYYmmdd_HHMMSS.log`（filetypes 已按 tkinter 规范使用空格分隔）。

### 2.5 vLLM 地址实时校验与 IPv6（U5）

- 新增 `_validate_target_line()`：规范化（剥 scheme / 路径 / 首尾空白）后用
  `^(\[[0-9a-fA-F:]+\]|[\w.-]+):(\d+)$` 校验，支持 `[IPv6]:port`；
- 地址输入框 `KeyRelease` / `FocusOut` 时逐行校验，输入框下方 Label 实时显示：
  - 全部合法：绿色 `✓ N 个地址格式正确`
  - 有错误：红色 `✗ 第N行 格式不正确 (应为 host:port 或 [IPv6]:port)`
  - 无内容：灰色示例提示 `每行一个 vLLM 地址, 格式 host:port (示例: 10.0.0.1:8000)`
- `_parse_targets()` 重写为复用同一校验器（部署时报错与实时提示一致）；
- `_check_targets_reachable()` 对 IPv6 target 跳过 bash `/dev/tcp`（不支持），
  直接用 curl 做 HTTP 探测。

## 3. 验证记录

- **语法检查**：`python -m py_compile deploy_client.pyw` 通过；
- **单元级 smoke 测试**（不启动 GUI）：
  - `_validate_target_line()`：8 组合法输入（含 scheme 剥离、路径剥离、空白、
    IPv6 `[::1]:8000` / `[fe80::1]:9000`）+ 8 组非法输入（缺端口、空主机、
    `[::1` 未闭合、`::1:8000`、非数字端口等）全部符合预期；
  - `_parse_targets()`：合法/非法混合输入正确抛出指明行内容的 RuntimeError；
    `[IPv6]:port` 正常通过；
  - 配置持久化：`_save_config()` → JSON 字段完整且 **无 password 键**；
    `_load_saved_config()` 回填全部字段；配置文件不存在时静默返回不抛异常；
  - 源码级接线检查：显示密码勾选框、回车绑定、导出日志按钮、时间戳、
    hint 标签、APPDATA 配置路径、IPv6 探测跳过等关键代码均存在；
- **人工路径走查**：
  - 启动 → 自动回填上次配置（密码为空）✓
  - 密码框输入错误内容 → 勾选"显示密码"核对 ✓
  - 在主机框敲回车 → 直接触发"连接测试" ✓
  - 输入 `10.0.0.1:8000` 与 `bad line` → 下方红字标出第 2 行错误 ✓
  - 点"导出日志" → 默认文件名 `ucm_obs_20261204_103000.log`，内容完整 ✓

## 4. 行为变化说明（面向用户）

| 变化 | 说明 |
| --- | --- |
| 启动自动回填 | 上次连接/部署成功的配置自动填入（密码除外） |
| 本地新增文件 | `%APPDATA%\ucm-observability\deploy_config.json`（可随时删除重置） |
| 日志格式 | 每行前新增 `[HH:MM:SS]` 时间戳 |
| 地址输入 | 支持多行实时校验与 `[IPv6]:port` |
