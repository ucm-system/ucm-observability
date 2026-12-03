# 批次 1：部署客户端代码缺陷与交互缺陷修复（设计与验证）

> 对应 issue：代码 bug 类 5 个 + 交互 bug 类 5 个（见仓库 issue 列表标题前缀 `[代码bug]` / `[交互bug]`）
> 影响文件：`prometheus_grafana/windows_deploy/deploy_client.pyw`

## 1. 背景与范围

部署客户端在 SSH 通道封装、依赖自动安装、以及后台线程与 Tk 主线程的协作上存在若干缺陷，
轻则造成误判与体验问题，重则导致部署中断、远程残留半部署状态。本批次集中修复其中
10 个（代码 bug ×5、交互 bug ×5），不引入新功能，不改变部署产物格式。

## 2. 设计方案

### 2.1 stdout / stderr 严格分离（修复镜像误判）

- `RemoteHost.run()` 返回值从 `(code, out+err)` 改为 `(code, out, err)` 三元组；
- 新增模块级辅助 `merge_output(out, err)`，仅在**需要展示**时合并两路输出；
- 判定性调用（镜像存在性 `docker images --filter`、镜像集合前后对比、`docker ps` 解析、
  `compose ps` 容器状态解析）一律只读 stdout；stderr 中出现的 daemon 告警以 `[警告]`
  级别单独输出，不再参与逻辑判断；
- `run()` 在连接未建立时抛出带中文提示的 `RuntimeError`，替代裸
  `'NoneType' object has no attribute 'exec_command'`。

### 2.2 依赖自动安装后台化与回填

- `__init__` 中 `after(500, ...)` 不再直接执行依赖安装，而是经
  `_start_dependency_check()` 在 **daemon 线程** 中执行 `_ensure_dependencies()`，
  pip 期间 Tk 主循环不被阻塞（修复"未响应"）；
- `on_deploy()` 移除主线程同步 `pip install`：依赖未就绪时弹窗提示等待后台安装完成，
  安装失败时提示手动命令；
- 新增 `_deps_ready` 状态：安装流程结束（无论成败）后置位，用于区分
  "正在安装"与"安装失败"两种提示；
- 依赖就绪后，若启动时因 `yaml` 缺失导致 `_load_images_from_compose()` 静默失败
  （镜像输入框为空），自动重新读取 `docker-compose.yaml` 回填镜像名与端口。

### 2.3 连接生命周期与按钮状态机

- `RemoteHost.connect()` 前置 `self.close()`：重复"连接测试"不再泄漏旧 SSH 连接，
  避免触发服务器 sshd `MaxStartups` 拒绝；
- "连接测试"增加 `_connecting` 防重入标志：测试期间按钮禁用、文字切换为"测试中..."，
  结束后恢复（按钮级反馈）；
- 新增 `_set_busy(busy)`：部署/卸载/探测等后台流程进行期间，统一禁用
  "开始部署 / 卸载 / 断开 / 连接测试"，结束统一恢复，替代原先分散的、
  不一致的按钮置位代码（原代码部署时仅禁用"开始部署"，"断开"仍可点）；
- "断开"增加 `deploying` 保护：忙时弹窗告知不可断开（防止一键打断部署线程）；
- 关闭窗口（`_on_close`）增加确认：部署中关闭会硬杀 daemon worker、远程可能残留
  半部署状态，必须二次确认；
- "卸载选中"增加 SSH 连接检查：断开/掉线后列表残留条目时给出
  "请先重新连接"的友好提示，worker 内异常也因 2.1 的 RuntimeError 改进而可读。

### 2.4 杂项

- `_pip_install()` 的 `subprocess.run` 显式 `encoding="utf-8", errors="replace"`：
  修复中文 Windows（locale=cp936）解码 pip UTF-8 输出导致的乱码 / `UnicodeDecodeError`；
- `ask_openfile()` 的 filetypes 通配符由分号分隔改为**空格分隔**
  （`"*.tar *.tar.gz *.tgz"`）：tkinter filedialog 的多模式必须空格分隔，
  原写法导致离线导镜像时文件过滤器失效、看不到 tar 包。

## 3. 验证记录

- **语法检查**：`python -m py_compile deploy_client.pyw` 通过；
- **单元级 smoke 测试**（`importlib` 加载模块，不启动 GUI）：
  - `merge_output()` 四种组合（双非空 / 仅 stdout / 仅 stderr / 双空）符合预期；
  - `RemoteHost.run()` 在未连接时抛出中文 `RuntimeError`（而非 NoneType AttributeError）；
  - `_extract_host_port()` 对 2 段式 / 3 段式 / dict 形式端口映射解析正确；
  - `_verify_containers()` 对 Up / Exited 状态判定正确；
- **人工路径走查**：
  - 部署中点击"断开"→ 弹窗拦截 ✓（代码走查）
  - 部署中关闭窗口 → 弹出二次确认 ✓（代码走查）
  - 连接测试期间按钮显示"测试中..."并禁用 ✓（代码走查）
  - 依赖未就绪点击"开始部署"→ 提示"依赖正在后台自动安装" ✓（代码走查）
- **回归确认**：全部 24 处 `run()` 调用点已同步适配三元组返回值
  （`grep -c "remote.run"` 复核）。

## 4. 已知残留 / 后续批次

- 部署产物（compose / prometheus 配置）层面的使用逻辑问题在批次 2 处理；
- 配置持久化、日志导出等易用性增强在批次 3 处理。
