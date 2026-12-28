# DT 测试报告 — Grafana 一键部署工具 (feat/grafana-auto-deploy)

- 测试日期: 2026-12-11
- 分支/提交: `feat/grafana-auto-deploy` (见提交历史)
- 测试环境: Windows 11 / Python 3.11.13 / pytest 9.x (paramiko, PyYAML 已安装)
- 结论: **307 个用例全部通过 (307 passed)**, 覆盖 6 个测试模块, 无跳过 (有显示环境)

## 1. 测试对象

被测对象为部署工具的全部核心模块与 UI 组件:

| 模块 | 职责 |
|------|------|
| `ucmobs/core/remote.py` | SSH 连接 / 命令执行 / 流式输出 / SFTP 上传 |
| `ucmobs/core/docker.py` | docker 版本与 compose 探测 / 镜像查询/pull/load / compose 编排 / 端口冲突 / 健康检查 |
| `ucmobs/core/dashboards.py` | 面板 JSON 校验 / Grafana 导出格式解包 / 收集去重 / 写出 |
| `ucmobs/core/deploy.py` | 8 步部署流水线 / 事件 / 交互钩子 / 取消 / 卸载流程 |
| `ucmobs/resources.py` | 资源定位 (源码 & 冻结模式) / compose 默认值 |
| `ucmobs/ui/{app,steps}.py` | 主窗口 / 步骤指示面板 / 事件线程投递 |

## 2. 测试方法 (DT)

- **SSH 层打桩**: `tests/fakes.py` 提供 `FakeSSHClient / FakeExec / FakeSFTP / RecordingFactory`, 可按命令模式返回预置响应 (`handlers` 字典) 或 FIFO 队列 (`execs`), 记录全部执行的命令与上传的文件。核心模块不感知真假, 与生产路径完全一致;
- **事件/交互钩子打桩**: `EventRecorder` (记录步骤开始/结束/进度/日志) 与 `ScriptedInteraction` (脚本化 confirm / 镜像来源选择 / 离线包路径), 验证流水线对 UI 的全部驱动行为;
- **产物断言**: 直接解析 Fake SFTP 捕获的远端文件内容 (YAML/JSON), 验证生成的 `prometheus.yml`、`docker-compose.yaml` 与面板文件;
- **UI 冒烟**: 真实 tkinter 构建 `DeployApp`, 断言控件/默认值/事件投递/按钮状态; 无显示环境自动 skip;
- 不依赖真实服务器、docker 或网络, 可在任何开发机与 CI 上重复执行。

## 3. 用例分布与结果

| 测试文件 | 用例数 | 结果 |
|----------|-------:|------|
| `tests/test_remote.py` | 27 | 全部通过 |
| `tests/test_docker.py` | 86 | 全部通过 |
| `tests/test_dashboards.py` | 22 | 全部通过 |
| `tests/test_deploy.py` | 91 | 全部通过 |
| `tests/test_resources.py` | 6 | 全部通过 |
| `tests/test_ui_smoke.py` | 75 | 全部通过 |
| **合计** | **307** | **307 passed** |

复现命令 (仓库根目录):

```bash
pip install -r prometheus_grafana/windows_deploy/requirements.txt pytest
python -m pytest tests/ -q
```

CI 同样用例矩阵在 `windows-latest` 与 `ubuntu-latest`(xvfb) 上执行 (`.github/workflows/run-tests.yml`)。

## 4. 各模块覆盖要点

### 4.1 remote (27)
连接成功/失败与复用、`is_connected`、命令执行 stdout/stderr/退出码合并、流式输出按 `\n`/`\r` 切分与末尾不完整行、**静默心跳 `on_idle` 周期回调 (无输出期间触发, HangingChannel 模拟无输出命令)、on_idle 抛异常先关通道再传播 (取消立即生效)、有输出时不触发心跳**、SFTP 目录上传(递归/单文件/进度回调/路径拼接)、错误传播、**远端目录浏览: `list_dir` 子目录过滤(带 `/` 后缀)/空目录/失败报错含原因、`make_dir` mkdir -p/失败/空路径拒绝**。

### 4.2 docker (84)
- 版本/compose v2/v1 探测, 缺失 docker 报错; **执行机 CPU 架构 `remote_arch` (uname -m 归一化, 失败返回 None)**;
- 镜像: 存在性/ID 查询、**实际架构 `image_arch` (inspect 输出解析/归一化/失败返回 None)**、**本地镜像列表 `list_images` (排序/过滤 `<none>` 悬空镜像/失败 raise)**、**用途识别 `image_kind` (entrypoint/cmd 关键字 → prometheus/grafana/unknown; 同时含两关键字/仅自建命令 → unknown; inspect 失败 → None)**、tag 归一化 (`grafana/grafana` → `:latest`)、pull 流式输出、**pull 超时转友好失败 (网络不可达提示)、on_idle/interval 透传**、离线 tar 上传+load (**成功路径不执行 sha256sum 命令** — 镜像包可能更新, 不做 sha 一致性校验)、包内镜像名与所需不一致时按 ID 重打标签、**包内 tag 与目标名不同时用包内名 — 不因目标名在执行机上已存在而沿用旧镜像 (load_tar 判定顺序回归)**;
- **镜像包元信息: `peek_tar` 读 manifest/config (镜像名+架构+镜像 ID, 非 tar 拒绝、无 manifest 容忍、镜像 ID 从 Config 字段名提取 — 老格式 `<hex>.json` / OCI `blobs/sha256/<hex>`, 大小写归一)**、`normalize_arch` 归一化、**`same_image_id`/`short_image_id` (sha256: 前缀/短 ID 截断/大小写容忍, 空/过短不可判)**、diffID 报错原始透传 (不翻译, docker 报错全文可见)**;
- **已部署服务探测: `find_deployments` 只查 compose 容器 (`--filter label=com.docker.compose.project`, 手动 docker run 的容器天然排除)、working_dir 标签定位目录与状态、**判定"本工具部署": 有标记文件 (容器名可自定义) 或容器名为内置默认 (旧版部署)、他人 compose 项目 (两者皆无) 不列出**、extra_dirs 残留目录 (尾斜杠/重复去重、无容器无标记的目录不列出)、docker 不可用容忍 (返回空)、容器缺标签 → 目录未知条目**;
- compose: up/ps/down/logs 流式, `ps` 状态解析 (Up/Exited/Restarting); `compose_restart` 按服务名重启单个服务 (与容器名无关); **`compose_recreate_service` 强制重建单个服务 (`up -d --force-recreate --no-deps <svc>`, 不重建其它服务 — 增量更新应用新采集目标、重新挂载单文件 prometheus.yml 用; 独立版 docker-compose 拼命令)**;
- 目录创建/删除, `$HOME` 解析;
- 磁盘: `disk_free_mb` 解析 `df -Pm` 输出 (多行取末行、乱码/空输出返回 -1);
- 端口: `ss`/`netstat` 双探测、docker 已发布端口豁免 (**`own_dir` 收窄: 只豁免本部署目录容器的端口, 其它容器 (含同机另一套监控栈) 占用算冲突 — 现场第二套栈放行到 compose up 才报 port already allocated 的回归**; 不带 own_dir 保持旧行为)、冲突列表;
- 健康: curl/wget 双探测 (`%{http_code}`)、Grafana `/api/health` 轮询超时与成功、取消感知。

### 4.3 dashboards (22)
5 个内置真实面板全部可加载且有 title; Grafana 导出包装解包; UTF-8 BOM 容忍; 非法 JSON/缺 title/非对象根/不可读文件的错误; 收集: 内置排序、自定义追加、同 uid 覆盖(更新语义+警告)、文件名冲突加序号、非法字符清洗、自定义文件缺失报错; **`builtin_dir=None` 只收集自定义面板且不告警缺目录 (增量更新: 只上传用户新增面板)**; 写出往返一致。

### 4.4 deploy (91)
- happy path: 8 步全绿、步骤顺序、上传文件清单完整 (10 个远端文件, 含部署标记)、日志含步骤头与汇总、事件顺序; **env 步骤汇报执行机架构 (uname)**;
- **部署标记文件: `.ucmobs-deploy.json` 写入部署目录 (schema/目录/host/镜像/**容器名**/端口/vLLM 目标/时间/工具版本, 不含密码等敏感信息)**;
- 暂存产物: `prometheus.yml` 生成多 job (vllm / vllm-2)、compose 改写镜像/端口/**容器名 (可配置, 同机多套栈不冲突)**/持久化卷/重启策略/**prometheus 指标保留上限 (15d/10GB 启动参数)**;
- 自定义面板上传与计数;
- 校验失败返回结果对象 (不抛异常); **容器名格式校验 (非法名拒绝, 不连 SSH; 空值回退内置默认)**;
- 失败路径: SSH 失败后续步骤 skip、docker 缺失、端口冲突拒绝/接受、compose up 失败附日志、容器未运行、Grafana 超时;
- **磁盘空间检查: env 步骤 df 检查并汇报剩余、不足 2GB 弹窗确认 (拒绝终止/同意继续)、df 不可用告警跳过**;
- 镜像策略: pull 失败→tar 回退 (两个服务)、用户终止、预选离线包全自动导入 (无交互)、pull 成功路径; **离线模式: 有包绝不 pull (0 次 pull + 2 次 load)、缺包明确报错不 pull、联网模式残留包路径兼容**; **执行机镜像模式: 已有镜像直接用 (0 pull / 0 load / 0 镜像包上传, 用途+架构校验执行)、镜像不在执行机明确报错不 pull、用途不匹配 (Grafana 镜像配 Prometheus 服务) 终止、自建镜像 unknown 警告继续、架构不匹配弹窗确认; `image_mode` 三态 + 旧布尔兼容 + 非法值拒绝**; **同名镜像 ID 比对: 执行机与包内容一致 → 日志告知直接复用 (不上传不导入)、不一致 → 重新导入覆盖同名标签、包读不出 ID → 保守导入、执行机查不出 ID → 保守导入**;
- **pull 可见性: 里程碑行 (Pulling from/Digest/Status) 进主日志、噪音进度行 (Pulling fs/Downloading/Verifying/Extracting) 5s 节流仅每轮首条进日志**;
- **镜像包预检: 非 tar 坏包上传前失败 (无 SFTP 上传记录)、架构不匹配 (arm64 包 vs x86_64 机) 弹窗确认 (拒绝终止/同意继续完成导入)**;
- 取消: 开始前取消标记 cancelled、**拉取中取消 (首条 pull 输出即中断, 不等命令结束)**;
- 卸载: 停止+删数据 / 目录不存在幂等 / down 失败跳过清理 / 保留数据;
- **增量更新 (`UpdateFlow`, 5 步): happy path 读回现有目标合并 (job 名延续 vllm/vllm-2, 保序去重) + 面板上传 dashboards/ + 仅强制重建 prometheus (不重启且不动 Grafana) + 标记文件刷新 (vllm_targets/updated_at, 其余部署信息保留) + 结果 URL 用部署记录端口 (不采信界面输入框); 全部目标已存在 → 不重写 prometheus.yml, 但仍强制重建 prometheus 重新加载 (修复旧版仅 restart 导致配置已写入但未生效); 只加面板 → 不动 prometheus; 目录无部署 → check 步明确报 "不是已部署的监控栈" 且后续步骤 skip; 旧部署无标记文件 → 从远端 compose 补建 (镜像/容器名/端口, 容器名非默认亦可); 既无目标也无面板 / 目标格式非法 → 校验失败不连 SSH; 开始前取消 → cancelled 语义与步骤 skip**;
- `parse_targets`/`normalize_target`: 基本格式/URL 前缀与路径剥离/IPv6/空白容忍/非法输入;
- `resolve_deploy_dir`: `~`/相对/绝对/尾斜杠/空串各写法; `format_free_mb` MB/GB 换算。

### 4.5 resources (6)
资源目录指向 `prometheus_grafana/`、4 个资源文件存在、compose 双服务、默认镜像与端口 (9090/3000)、prometheus 模板 global/scrape_interval、`_host_port` 各写法。

### 4.6 ui_smoke (75)
入口脚本仅做导入 (不含业务实现); 主窗口构建 + compose 默认值回填 + 8 步面板初始状态 + 部署目录用途提示占位; **两列布局 (左列画布+滚动条, 内容超高时滚轮滚动, minsize 校验: 980x620)**; **排版回归: 部署配置区表单式网格 (标签列常驻 — 服务名标签任何模式都可见, 离线模式文案为 "镜像包"、联网/执行机为 "镜像"; 标签列宽锁定 minsize, 三种模式/容器名/部署目录的输入框共用同一列起点, 切换模式不左右跳动; 执行机模式镜像名输入框与选择按钮同行且输入框吃满剩余宽度; 离线路径输入框撑满输入列、摘要提示位于路径框下一行; 容器名两个输入框各挂服务名标签 (Prometheus:/Grafana), 标签紧贴对应输入框左侧且与变量绑定正确)、左列内容自然宽不超出画布可视宽 (10% 容差吸收环境字体差异)、三个模式单选钮独占一行、下载链接每条一行**; StepPanel 状态流转 (图标/详情/进度条/截断/重置); vLLM 地址行管理 (增/删/末行清空/失焦标红校验/URL 归一化/格式提示标签); 部署目录信息刷新 (解析路径+磁盘剩余、低盘告警、失败提示、`_current_remote_dir` 各写法); **远端目录浏览对话框 (子目录列表、双击进入+回上级、路径跳转、跳转失败还原当前目录、初始目录不存在回退祖先、新建文件夹创建+进入、目录名不合法拒绝、确定归一化 (`~` 基于 home) + 回调、取消不回调; 浏览按钮接线: 选择结果回填输入框/缺主机或用户名拦截/连接失败弹窗通知)**; **镜像获取三模式 (默认联网、联网/离线/执行机互斥切换、离线选包入库与收集、手输路径失焦预检 (文件不存在/坏包/摘要三类反馈)、离线缺包校验、路径填了但文件不存在拒绝启动、模式+路径配置往返、旧布尔 offline_mode 配置键兼容)**; **选包预检 (peek 包内镜像+架构显示、无效包拒绝)**; **容器名 (高级): 输入与持久化往返、收集时空值回退内置默认名**; **执行机镜像选择 (后台列 docker images → 选择器接线与回填、`<none>` 过滤、缺主机/用户名拦截、执行机无镜像提示不开空对话框、HostImagePicker 对话框: 用途匹配通过回调 (带用途+架构)/用途不匹配拒绝并保留/unknown 弹窗确认两分支/未选中提示不发 SSH、执行机模式缺镜像名拒绝启动)**; **已部署服务探测 (查看已部署: 后台容器标签+标记文件 → 打开对话框、缺主机/用户名拦截、执行机无部署提示不开空对话框; DeploymentsDialog 对话框: 列表/状态摘要/详情 (容器+标记文件部署信息)/目录未知条目按钮禁用/卸载与载入回调; 卸载经对话框作用于**探测到的目录**而非界面输入框, 完成后状态栏=卸载完成 (UiEvents 单层 after 修复的回归)、busy 复位; 目录载入回填部署目录输入框)**; 离线镜像包下载链接可见且点击可打开; `_collect_config` 目标解析与非法拒绝 (含第 N 个定位); 自定义面板添加/去重/无效提示; 配置保存与重载往返 (**密码不落盘**); UiEvents → 控件线程投递; busy 按钮状态切换; 打开 Grafana 按钮启用与调用; **增量更新按钮: 确认弹窗列出追加目标与部署目录 → 后台执行 (合并 prometheus.yml 上传/面板上传/按服务名重启) → 完成通知 + 打开按钮启用 + busy 复位; 既无追加目标也无面板 (预填默认目标行不算新增内容) → 拦截且不启动线程; 目录不是已部署的监控栈 → 失败通知 + 状态栏 + busy 复位**。

## 5. 已知限制

- UI 的真实交互弹窗 (镜像来源选择对话框、文件选择器) 与工作线程协作未做自动化端到端覆盖, 由人工验收 + DT 钩子级覆盖替代;
- 真实 SSH/docker 环境的手工验收 (含 Linux 执行机) 不在本自动化范围内, 需按用户手册在测试环境执行一轮冒烟;
- Linux CI 上 UI 用例依赖 xvfb 提供 Tk 显示。

## 6. 结论

6 个模块 307 个 DT 用例全部通过; 核心部署逻辑 (远程执行、docker 操作、面板处理、8 步流水线、失败与取消路径、磁盘空间防护与数据保留上限、**联网/离线/执行机镜像模式与同名镜像 ID 比对、pull 可见性与取消中断、离线包预检与架构比对、远端目录浏览选择部署目录、已部署服务探测/查看/卸载、同机多套栈支持 (容器名可配置+端口豁免收窄+探测凭标记识别)、增量更新 (追加 vLLM 采集目标与面板, 仅强制重建 Prometheus: 读回合并/面板自动加载/重新挂载单文件 prometheus.yml/标记补建与刷新)、部署配置区表单式排版 (服务名标签常驻不随模式消失、容器名输入框分服务标注、三种模式输入列对齐)**) 均有确定性自动化覆盖, 满足合入与发布要求。
