# Grafana 面板自动部署工具 — 架构设计

> 分支: `feat/grafana-auto-deploy`
> 状态: 设计定稿 (v1)
> 范围: Windows 端一键部署工具的设计、开发、DT 测试与用户文档

## 1. 背景与目标

本仓库提供 vLLM 推理服务的 Prometheus + Grafana 监控栈。此前部署方式:

- Linux 手动部署: 修改 `prometheus_grafana/prometheus.yml` 后在服务器上 `docker compose up -d`;
- main 分支已具备 PyInstaller 打包 + GitHub Actions 手动构建 EXE 产物的工作流。

本分支在空分支上重建部署工具,目标:

1. **集成 main 构建能力**: 保留 workflow 构建 EXE 产物能力,本分支任意时点可通过 Actions 构建出可执行产物;
2. **远端自动部署**: 通过 SSH 连接执行机,自动完成镜像准备(`docker pull` 或本地镜像包上传 + `docker load`)、配置生成、文件上传、`docker compose up`、健康检查;
3. **面板自动导入**: 内置 5 个面板 JSON 自动导入;同时支持用户在界面导入自定义面板 JSON 一并部署;
4. **过程可视化**: 界面步骤面板显示当前步骤/状态,日志区逐步输出进度,用户任何时刻都知道"工具正在做什么";
5. **一键访问**: 部署完成后通过按钮直接打开 Grafana 面板网页。

### 非目标 (v1 不做)

- vLLM 服务本身的部署;
- 多服务器批量部署;
- 面板内容在线编辑(面板仍由 Grafana 负责,本工具只做导入);
- SSH 私钥/证书认证(仅账号密码,与既有工具一致)。

## 2. 总体架构

```
┌─────────────────────────── Windows 执行机 (部署端) ───────────────────────────┐
│                                                                                │
│  deploy_client.pyw (入口, PyInstaller 打包)                                    │
│        │                                                                       │
│        ▼                                                                       │
│  ┌───────────────┐   步骤/进度事件    ┌──────────────────────────────┐          │
│  │ ui.app        │◄───────────────────│ core.deploy (DeployPipeline) │          │
│  │  (tkinter)    │   交互钩子(回调)   │  8 步流水线 + 事件 + 取消     │          │
│  └──────┬────────┘───────────────────►└──────┬───────────┬───────────┘          │
│         │ 读取资源                        依赖 │           │ 依赖                 │
│         ▼                                   ▼           ▼                      │
│  ┌───────────────┐                  ┌────────────┐ ┌──────────────┐            │
│  │ resources     │                  │ core.remote│ │ core.docker  │            │
│  │ (资源配置定位) │                  │ (SSH/SFTP) │ │ (镜像/compose)│            │
│  └───────────────┘                  └─────┬──────┘ └──────┬───────┘            │
│         │                                │               │                    │
│         ▼                                │          ┌────▼───────┐            │
│  ┌────────────────┐                      │          │core.dash-  │            │
│  │ 内置资源        │                      │          │boards(面板)│            │
│  │ compose/prom/  │                      │          └────────────┘            │
│  │ datasource/    │                      │                                    │
│  │ dashboards/*.json                     │                                    │
└──────────────────────────────────────────┼────────────────────────────────────┘
                                           │ SSH / SFTP
                                           ▼
┌─────────────────────────── Linux 执行机 (被部署端) ────────────────────────────┐
│  docker: prom/prometheus + grafana/grafana 镜像 (pull 或 load)                 │
│  ~/ucm-observability/  docker-compose.yaml, prometheus.yml,                    │
│    grafana-datasource.yml, grafana-dashboard-provider.yml, dashboards/*.json   │
│  容器: prometheus_server (9090) + grafana_server (3000), 数据落盘持久化         │
└─────────────────────────────────────────────────────────────────────────────────┘
```

分层原则: **UI 不做业务,core 不依赖 UI**。core 层全部可通过注入假实现进行单元测试(DT),UI 层只做事件呈现与交互回调。

## 3. 模块划分与职责

代码位于 `prometheus_grafana/windows_deploy/`,包名 `ucmobs`:

| 模块 | 文件 | 职责 | 关键点 |
|------|------|------|--------|
| 入口 | `deploy_client.pyw` | 启动 GUI | 保持 main 分支入口路径不变 → workflow 无需修改即可构建 |
| 资源 | `ucmobs/resources.py` | 资源定位(源码/冻结两种模式);解析 compose 默认值(镜像、端口) | `sys._MEIPASS` / 相对仓库目录 |
| 远程执行 | `ucmobs/core/remote.py` | `RemoteHost`: SSH 连接、命令执行(阻塞/流式)、SFTP 上传(文件/目录,带进度回调)、远端目录列表/创建 | 构造器注入 `client_factory` 便于测试;流式输出供 pull/load 实时日志 |
| Docker 操作 | `ucmobs/core/docker.py` | `DockerOps`: docker/compose 检测、镜像存在性/ID、pull、tar 上传+load、compose up/ps/down/logs、端口占用(own_dir 豁免收窄)、已部署探测(compose 标签+标记文件)、Grafana 健康轮询 | 只依赖 `run`/`run_stream`/`upload_file` 抽象,DT 用 FakeRemote |
| 面板 | `ucmobs/core/dashboards.py` | 面板 JSON 校验/归一化(解包 export 包装)/收集(内置+自定义)/写出、文件名去重 | 选择时即时校验 + 部署时防御性再校验 |
| 部署流水线 | `ucmobs/core/deploy.py` | `DeployPipeline`: 8 步编排、步骤事件、交互钩子、取消、结果对象;配置暂存目录生成 | 纯编排,不含 SSH 细节 |
| 步骤面板 | `ucmobs/ui/steps.py` | `StepPanel` ttk 组件: 步骤行(序号/标题/状态图标/详情) + 总进度条 | 独立组件便于复用与冒烟测试 |
| 主窗口 | `ucmobs/ui/app.py` | 连接区/配置区/步骤面板/日志区/操作按钮;线程安全的日志与交互;连接信息持久化 | 部署在工作线程执行,`after()` 编组 UI 更新 |
| 远端目录浏览 | `ucmobs/ui/browse.py` | `RemoteDirBrowser` 对话框: 子目录列表/双击进入/路径跳转/上级/新建文件夹, 供部署目录选择 | 只依赖 `remote.list_dir`/`make_dir`; 确定回调回填绝对路径 |

## 4. 核心接口定义

### 4.1 远程执行 (`core/remote.py`)

```python
class CommandResult(NamedTuple):
    code: int          # 退出码; 连接级异常由 raise 表达
    out: str           # stdout (utf-8, replace)
    err: str           # stderr

class RemoteHost:
    def __init__(self, client_factory=None): ...
    def connect(self, host, port, username, password, timeout=15): ...
    def is_connected(self) -> bool
    def close(self)
    def run(self, command, timeout=180) -> CommandResult
    def run_stream(self, command, timeout=600, on_line=None,
                   on_idle=None, idle_interval=10.0) -> CommandResult
        # 合并 stdout+stderr, 逐行回调(实时); 兼容 \r 进度行(docker pull)
        # on_idle(elapsed): 静默 idle_interval 秒时周期回调 (心跳/取消);
        # 回调抛出的异常先关闭通道再向上传播 (取消立即生效)
    def upload_file(self, local_path, remote_path, progress=None, timeout=600)
        # progress(transferred, total) — SFTP callback, 内部节流由调用方决定
    def upload_dir(self, local_dir, remote_dir, file_progress=None)
        # 递归上传, 自动 mkdir -p
    def list_dir(self, path, timeout=30) -> list[str]
        # ls -1p, 只返回子目录名 (过滤文件); 失败抛 RemoteError (供 UI 目录浏览器展示原因)
    def make_dir(self, path, timeout=30)
        # mkdir -p 创建远端目录 (已存在不报错); 失败抛 RemoteError
```

### 4.2 Docker 操作 (`core/docker.py`)

```python
class DockerError(RuntimeError): ...

# 模块级工具: 镜像包元信息
def peek_tar(local_tar) -> TarPeekInfo(repo_tag, architecture, image_id)
    # 读 manifest.json + config; 非 tar 包抛 DockerError (上传前拦截);
    # 无 manifest 的老格式返回 (None, None, None) 不阻断;
    # image_id 从 manifest 的 Config 字段名提取 (老格式 <hex>.json /
    # OCI blobs/sha256/<hex>), 供与执行机同名镜像做内容比对
def normalize_arch(arch) -> str|None  # x86_64->amd64, aarch64->arm64 ...
def same_image_id(a, b) -> bool       # 镜像 ID 等价判定 (容忍 sha256: 前缀 / 短 ID 截断)
def short_image_id(v) -> str          # 日志展示用短 ID

class DockerOps:
    def __init__(self, host, log=None, cancelled=None): ...
    # host 只要求实现 run/run_stream/upload_file (协议由测试替身满足)
    def check_docker(self) -> str                  # 版本串, 失败 raise DockerError
    def ensure_compose(self) -> str                # "docker compose" | "docker-compose"
    def remote_arch(self) -> str | None            # uname -m 归一化; 失败 None (跳过检查)
    def image_exists(self, image) -> bool
    def image_id(self, image) -> str | None
    def image_arch(self, image) -> str | None      # docker image inspect 实际架构; 失败 None
    def list_images(self) -> list                  # docker images --format, 过滤 <none>, 排序; 失败 raise
    def image_kind(self, image) -> str | None      # entrypoint/cmd 关键字识别 "prometheus"/"grafana"/"unknown"; inspect 失败 None
    def pull_image(self, image, on_line=None, on_idle=None,
                   idle_interval=5.0) -> CommandResult   # 退出码 0 为成功
        # 流式输出 + 静默心跳; 远端超时(RemoteError)转为退出码 1 的友好结果(网络不可达提示)
    def load_tar(self, svc, local_tar, image, remote_dir, on_progress=None) -> str
        # 上传 tar -> docker load (失败时 docker 原始报错直接透传)
        # -> 判定顺序按"包说了算": 包内 tag == 目标名 -> 目标名 (load 已把
        #    名字指向包内镜像); 包内为其它名字 -> 包内名 (上层改写 compose,
        #    绝不因目标名已存在而沿用执行机旧镜像); 包内只有 ID -> docker tag
        #    重打标签; 输出无法解析时才退回 image_exists 校验; 不做 sha256
        #    一致性校验 (镜像包可能更新)
    def compose_up(self, remote_dir, on_line=None) -> CommandResult
    def compose_ps(self, remote_dir) -> CommandResult
    def compose_down(self, remote_dir) -> CommandResult
    def compose_logs(self, remote_dir, tail=200) -> CommandResult
    def compose_restart(self, remote_dir, service, on_line=None) -> CommandResult
        # 通用单服务重启入口 (按服务名, 与容器名无关)
    def compose_recreate_service(self, remote_dir, service, on_line=None) -> CommandResult
        # up -d --force-recreate --no-deps <service>: 重新挂载并加载单文件 bind mount
        # 的新配置 (增量更新使用; 不重建其它服务, 数据卷保留)
    def listening_ports(self) -> set[int]          # ss/netstat 解析
    def published_ports(self, own_dir=None) -> set[int]
        # docker ps 端口解析; own_dir 指定时 --filter label=
        # com.docker.compose.project.working_dir=<dir>, 只统计本部署目录容器
    def port_conflicts(self, ports, own_dir=None) -> list[int]
        # 冲突 = 端口在监听 且 不在本部署目录容器的发布端口中。
        # own_dir 收窄豁免: 同机第二套监控栈占的端口必须算冲突
        # (否则放行到 compose up 才报 port is already allocated);
        # 不带 own_dir 时豁免所有 docker 容器端口 (兼容旧语义)
    def wait_grafana_ready(self, port, timeout=300, interval=3, on_poll=None) -> bool
        # 远端 curl /api/health 轮询; curl 缺失则回退 compose ps 状态

# 已部署服务探测 (find_deployments)
DEPLOYMENT_MARKER = ".ucmobs-deploy.json"   # 部署目录中的部署标记文件名
SERVICE_CONTAINERS = ("prometheus_server", "grafana_server")   # 内置默认容器名

    def read_deploy_marker(remote_dir) -> dict | None
        # cat 部署标记文件并解析 JSON; 无/损坏/非对象返回 None
    def find_deployments(extra_dirs=()) -> list[dict]
        # 探测执行机上由本工具部署的监控栈 (容器名已可自定义, 不依赖容器名):
        # ① docker ps -a --filter label=com.docker.compose.project 只列
        #    compose 容器 (手动 docker run 的天然排除), 逐个 inspect 读
        #    com.docker.compose.project.working_dir 标签定位部署目录;
        # ② 每个目录读部署标记文件: 有标记 -> 本工具部署 (容器名无论是否
        #    自定义都能识别); 无标记但容器名是内置默认 -> 旧版本部署;
        #    两者皆无 -> 他人 compose 项目, 不列出;
        # ③ extra_dirs (如界面当前配置的目录) 探查容器已删但目录/数据残留;
        # 返回 [{dir: str|None, services: {名: {image, status}}, marker: dict|None}]
        # 按目录排序; dir=None 表示容器缺 compose 标签 (不可经本工具卸载);
        # docker 不可用时返回 [] 不报错
```

### 4.3 面板 (`core/dashboards.py`)

```python
class DashboardError(ValueError): ...

def load_dashboard_file(path) -> dict
    # JSON 解析 + 归一化: {"dashboard": {...}, "meta": ...} → 解包; 校验 title/panels
def validate_dashboard_file(path) -> (ok, title, error)
def collect_dashboards(builtin_dir, custom_paths, log=None) -> list[DashboardFile]
    # DashboardFile(filename, title, source, data); 同名冲突自动加后缀
    # builtin_dir=None: 显式不收集内置面板 (增量更新只上传用户新增面板)
def write_dashboards(items, target_dir) -> list[str]   # 返回写出的文件名
```

### 4.4 部署流水线 (`core/deploy.py`)

```python
@dataclass
class DeployConfig:
    host: str; port: int; username: str; password: str
    prometheus_image: str; grafana_image: str
    prometheus_port: int = 9090; grafana_port: int = 3000
    prometheus_container: str = "prometheus_server"   # 容器名 (docker 全主机唯一);
    grafana_container: str = "grafana_server"          # 同机第二套栈必须改名+换端口
    vllm_targets: list = field(default_factory=list)   # host:port
    deploy_dir: str = "~/ucm-observability"
    custom_dashboards: list = field(default_factory=list)  # 本地路径
    image_mode: str = "online"       # online=联网 pull / offline=离线导入包 / host=执行机已有镜像
                                     # (兼容旧布尔 offline_mode; offline_mode/host_mode 为只读属性)
    offline_tars: dict = field(default_factory=dict)   # {"prometheus"/"grafana": tar 路径}

@dataclass
class StepInfo:
    key: str; title: str; index: int; total: int

@dataclass
class DeployResult:
    ok: bool; grafana_url: str; prometheus_url: str
    username: str; password: str; remote_dir: str; message: str

class Interaction(协议, UI 实现亦可为测试替身):
    def confirm(self, title, message) -> bool
    def choose_image_source(self, svc, image, reason) -> "pull"|"tar"|"abort"
    def pick_tar_file(self, svc) -> str | None        # None = 放弃

class DeployEvents(协议):
    def on_step_start(self, step: StepInfo)
    def on_step_end(self, step: StepInfo, ok: bool, message: str)
    def on_progress(self, step: StepInfo, message: str)  # 步内细粒度进度
    def on_log(self, message: str, level="info")

class DeployPipeline:
    STEPS = [
        ("connect", "连接执行机"), ("env", "检查环境"), ("images", "准备镜像"),
        ("config", "生成配置"), ("upload", "上传文件"), ("start", "启动服务"),
        ("health", "健康检查"), ("done", "部署完成"),
    ]
    def __init__(self, remote, docker, config, interaction, events, cancel=None)
    def run(self) -> DeployResult     # 单线程同步执行; UI 在工作线程调用

# 模块级帮助函数 (部署与增量更新共用)
def _prometheus_config_text(targets) -> str
    # 按目标列表生成 prometheus.yml 文本 (job: vllm, vllm-2, ...)
def _targets_from_prometheus_config(data) -> list[str]
    # 从 prometheus.yml 数据结构提取全部 static_configs 目标 (保序去重)
    # — 增量更新读回执行机现有采集目标用

class UninstallFlow:
    STEPS = [("stop", "停止服务"), ("clean", "清理文件")]
    def __init__(self, docker, remote_dir, events, remove_data=False, cancel=None)
    def run(self) -> bool             # compose down + 按需删目录

class UpdateFlow:
    """在已有部署上增量更新: 追加 vLLM 采集目标 + 上传自定义面板.

    不动镜像与容器编排 (与重新部署的区别):
    - 面板上传到部署目录 dashboards/, Grafana 文件 provider 周期扫描
      (默认 10s) 自动加载, 无需重启;
    - 采集目标有变化时重写 prometheus.yml (现有关联读回合并, 保序去重)
      并强制重建 prometheus 容器 (--no-deps, 不动 Grafana): prometheus.yml
      是单文件 bind mount, 只 restart 不会重新挂载新 inode; 历史数据在
      prom-data 持久化卷, 重建不丢;
    - 部署标记文件同步刷新 (旧部署无标记时从远端 compose 解析补建).
    """
    STEPS = [
        ("connect", "连接执行机"), ("check", "检查现有部署"),
        ("targets", "合并采集目标"), ("dashboards", "上传面板"),
        ("apply", "应用配置"),
    ]
    def __init__(self, remote, docker, config, events, cancel=None)
    def run(self) -> DeployResult     # 校验失败/失败均返回结果对象, 不抛异常
        # check: 部署目录须确有部署 (cat docker-compose.yaml/prometheus.yml),
        #        读回现有目标 + 标记文件; 无部署明确报错 (不误当新目录)
        # targets: 新目标并入现有 (已存在的跳过并告警; 无新增则不重写文件, 但提交了目标仍会重建 prometheus 应用)
        # dashboards: collect_dashboards(None, custom) 只收集新增面板并上传
        # apply: 目标有变化才重写 prometheus.yml; 只要本次提交了 vLLM 目标就
        #        compose up -d --force-recreate --no-deps prometheus (即使目标
        #        已在文件中, 也重建以修复之前仅 restart 的旧部署); 仅上传面板不动;
        #        标记文件刷新 (vllm_targets/updated_at; 旧部署从 compose 补建)
        # 结果 URL 的端口以部署为准 (标记/远端 compose), 不采信界面输入
```

### 4.5 镜像获取策略 (步骤 3 内部,逐服务)

```
image_mode == "host" (执行机镜像模式)?
├─ 是 ──► 镜像存在于服务器?
│         ├─ 否 ──► 失败: 提示从执行机镜像列表选取或切换模式 (绝不 pull/上传)
│         └─ 是 ──► 用途校验 (docker.image_kind: entrypoint/cmd 关键字)
│                   ├─ 与服务不匹配 ──► 失败 (确定性错误, 如拿 Grafana 镜像当 Prometheus 用)
│                   ├─ 识别不出 (自建镜像) ──► 警告后继续
│                   └─ inspect 失败 ──► 跳过校验
│                   → 架构比对 (镜像 vs 执行机, 不符弹窗确认) → 直接使用
└─ 否 ──► 镜像已存在于服务器?
          ├─ 是 ──► 提供了镜像包 (离线/预选)?
          │         ├─ 否 ──► 跳过 (日志: 镜像已存在)
          │         └─ 是 ──► 镜像 ID 比对: 包内 manifest 的 Config 哈希
          │                   vs 执行机 `docker images --format {{.ID}}`
          │                   (same_image_id 容忍 sha256: 前缀与短 ID 截断)
          │                   ├─ 一致 ──► 日志告知, 直接复用执行机镜像 (不上传不导入)
          │                   └─ 不一致/无法比对 ──► 日志说明差异,
          │                         按镜像包重新导入 (load 把同名标签指向包内
          │                         镜像, 旧镜像转为悬空 <none>)
          └─ 否 ──► offline_mode (离线模式)?
                    ├─ 是 ──► offline_tars[svc] 已选?
                    │         ├─ 是 ──► peek_tar 预检 (无效包立即失败, 不上传)
                    │         │        → 架构比对 (包 vs 执行机 uname -m, 不符弹窗确认)
                    │         │        → 上传 tar (进度) → docker load
                    │         │        → 校验镜像出现 → 完成 (绝不 pull)
                    │         └─ 否 ──► 失败: 提示选择镜像包或切换联网模式
                    └─ 否 ──► 界面是否预选本地镜像包 (offline_tars[svc], 兼容旧配置)?
                              ├─ 是 ──► 上传 tar (进度) → docker load → 校验镜像出现 → 完成
                              └─ 否 ──► 自动 docker pull (流式日志)
                                        ├─ 成功 ──► 完成
                                        └─ 失败 ──► 交互钩子 choose_image_source:
                                                    ├─ "pull": 重试 pull
                                                    ├─ "tar":  pick_tar_file → 上传+load 流程
                                                    └─ "abort": 终止部署
```

## 5. 部署步骤流设计 (8 步)

| # | key | 标题 | 主要动作 | 用户可见输出示例 |
|---|-----|------|----------|------------------|
| 1 | connect | 连接执行机 | SSH 连接 + 系统信息 | `正在连接 root@10.0.0.5:22 ...`、`SSH 连接成功` |
| 2 | env | 检查环境 | docker 版本、compose 检测、CPU 架构(uname -m, 供镜像包比对)、部署目录解析、磁盘剩余空间检查(不足 2GB 需确认)、部署目录文件系统检查(stat -f -c %T; NFS 需确认 — Prometheus 不支持 NFS 存 TSDB, Grafana 建库在 NFS 上可能卡死)、端口占用检测(冲突需确认; **豁免仅限本部署目录容器的端口** — own_dir 收窄, 同机另一套栈占用会在此拦截) | `docker 27.0.3 已安装`、`执行机 CPU 架构: amd64`、`部署目录所在磁盘剩余 78.1GB`、`部署目录文件系统: ext4`、`端口 9090/3000 空闲` |
| 3 | images | 准备镜像 | 逐服务: 执行机镜像模式=镜像须在执行机上且用途匹配(不 pull 不上传); 已存在且无镜像包则跳过, **有镜像包时比对镜像 ID — 一致才复用执行机镜像(日志告知), 不一致重新导入包覆盖同名标签, 无法比对保守导入**; 离线模式用所选包导入(缺包报错, 不 pull); 联网模式预选包兼容导入 / 自动 pull / 失败交互。**架构校验**: 三种路径全覆盖 — 执行机模式与在线路径(已存在/pull 后)用 `docker image inspect` 读镜像实际架构比对, 离线包导入前读包内清单比对, 不符弹窗确认。**用途校验**(执行机模式): `image_kind` 依据 entrypoint/cmd 关键字识别 Prometheus/Grafana, 不匹配直接终止。pull 可见性: 里程碑行进主日志、噪音进度行 5s 节流、静默 5s 心跳提示、行级+静默期取消 | `使用执行机已有镜像: prom/prometheus:v3.13.0`、`[prometheus] 镜像用途校验通过: ...`、`[grafana] 执行机已有镜像与镜像包不一致 (执行机 ab12cd34ef56, 镜像包 1234567890ab), 将重新导入镜像包覆盖同名标签`、`[prometheus] 执行机已有镜像与镜像包内容一致 (ID ab12cd34ef56), 直接使用执行机已有镜像, 跳过导入`、`离线模式: 使用本地镜像包 ...`、`prom/prometheus:latest 不存在,开始 docker pull...`、`docker pull 无新输出 15s (下载较慢或网络不可达), 可点 "取消" 中止 ...`、`上传镜像包 45% (120MB/266MB)`、`[grafana] 镜像架构匹配: grafana/grafana:latest (arm64)` |
| 4 | config | 生成配置 | 本地暂存: 按目标生成 prometheus.yml、改写 compose(镜像/端口/**容器名**/持久化/自启/指标保留上限)、收集面板(内置+自定义)、**写部署标记文件 `.ucmobs-deploy.json`** (部署信息: 时间/版本/镜像/容器名/端口/目标, 不含密码 — 供日后探测/查看/卸载) | `生成 prometheus.yml: 2 个采集目标`、`面板 7 个: 内置 5 + 自定义 2` |
| 5 | upload | 上传文件 | 创建并放行数据目录写权限 (chown 给镜像容器内用户, 非 root 登录回退 chmod), SFTP 上传暂存目录(逐文件进度) | `放行数据目录写权限 ...`、`上传 dashboards/grafana_vllm.json` |
| 6 | start | 启动服务 | `docker compose up -d --force-recreate`(流式输出; 重新部署也强制重建容器 — 应用新上传的 prometheus.yml, 并避开旧容器约 60s 的重启退避窗口) | compose 输出逐行入日志 |
| 7 | health | 健康检查 | compose ps 校验 + Grafana `/api/health` 轮询(默认 300s, NFS/慢磁盘首次启动留足时间); 超时后复查 ps 区分"启动慢"与"崩溃"并加抓 grafana 专属日志 | `等待 Grafana 就绪 (3/100)...`、`Grafana 已就绪` |
| 8 | done | 部署完成 | 汇总: URL、账号、目录 | `Grafana: http://10.0.0.5:3000  账号 admin/admin` |

失败处理: 任一步骤异常 → 该步骤标记失败(✗ + 错误摘要),后续步骤标记跳过,日志输出完整错误;`start`/`health` 失败时自动附带 `compose logs` 尾部输出辅助排障。取消: 每步开始与长操作内部检查 `cancel` 事件。

### 配置生成细节

- `prometheus.yml`: 保留 `global`,重建 `scrape_configs`,每个 vLLM 地址一个 job (`vllm`, `vllm-2`, ...);
- `docker-compose.yaml`: 服务镜像替换为用户填写值,端口映射 `"{host}:{container}"`,**容器名改写为用户配置值 (docker 容器名全主机唯一 — 同机部署第二套监控栈时改容器名避开冲突, 空值回退内置默认 prometheus_server/grafana_server)**,追加数据持久化卷 `${PWD}/prom-data:/prometheus`、`${PWD}/grafana-data:/var/lib/grafana` 与 `restart: unless-stopped`(服务器重启后自动恢复,历史数据不丢);prometheus 服务显式设置启动参数并限制指标保留(`--storage.tsdb.retention.time=15d` + `--storage.tsdb.retention.size=10GB`,先到为准),防止监控数据无限增长写满磁盘;
- 数据目录权限: bind-mount 目录归 SSH 登录用户所有, 而官方镜像容器内用户不同 (`prom/prometheus` -> `nobody:65534`, `grafana/grafana` -> `grafana:472`); upload 步骤对两个数据目录 `chown` 给容器内用户, 非 root 登录无权 chown 时回退 `chmod -R a+rwX`, 两者均失败则上传步骤直接报错 — 否则容器启动后写数据目录 permission denied, 无限崩溃重启;
- 部署目录由用户配置(`resolve_deploy_dir` 解析 `~`/相对/绝对路径),env 步骤经 `df -Pm` 检查其所在磁盘剩余空间,低于 2GB(MIN_FREE_MB_WARN)时交互确认;
- `grafana-datasource.yml`、`grafana-dashboard-provider.yml` 原样上传(provider 面板目录 `/var/lib/grafana/dashboards` 会加载目录下全部 JSON,即自动导入通道);
- 面板: 内置 5 个 + 用户自定义,统一写入 `dashboards/`,重名自动加序号后缀;
- 部署标记文件: config 步骤在暂存目录写 `.ucmobs-deploy.json`(schema `ucmobs-deploy/1`, 记录工具版本/部署时间/host/目录/镜像模式/镜像/**容器名**/端口/vLLM 目标/自定义面板数 — 绝不含密码), 随 upload 步骤进部署目录; `DockerOps.find_deployments` 读它展示部署详情与识别自定义容器名的部署, 老部署(无标记)凭内置默认容器名识别。

## 6. UI 设计 (`ui/app.py`)

- **整体布局**: 两列 — 左列 (SSH 连接区 + 部署配置区) 放入 Canvas + 垂直滚动条的滚动容器, 小屏幕下内容放不下时鼠标滚轮滑动 (指针在左列区域内才接管滚轮, 不干扰日志区); 右列为步骤面板 + 日志区; 操作按钮横跨底部; 初始窗口 1080x760, 最小 980x620 (左列列宽下限 560 — 配置输入行在更窄的列里会横向溢出被裁);

- **SSH 连接区**: 主机/端口/用户名/密码(显示密码切换) + `连接测试`/`断开` + 连接状态;连接成功后保存主机/端口/用户名(密码不保存)到用户目录 JSON,下次自动回填;
- **部署配置区**: 表单式网格四列 — **0=字段标签列 (常驻, 不随模式消失; 宽度锁定为最宽文案 "Prometheus 镜像包:" 的 minsize — 切换模式时输入列起点不左右跳动), 1=输入框列 (weight 伸展, 三种镜像模式互斥共用), 2/3=端口标签与输入 (常显)**; 服务镜像行: **服务名标签常驻标签列, 文案随模式切换 (联网/执行机 "Prometheus 镜像:" ↔ 离线 "Prometheus 镜像包:", `_apply_image_mode` 同步改写 — 离线模式下也能分清哪个框填哪个服务的镜像包)**; 镜像获取方式三选一单选(标签与三个单选钮分两行排布, 联网: 自动 docker pull / 离线: 导入本地镜像包 / 执行机: 使用已有镜像, `_apply_image_mode` 互斥切换;端口常显 — 联网显示镜像名输入框满宽, 执行机显示 **镜像名输入框 + 选择执行机镜像… 按钮同一行 (输入框吃掉剩余宽度)** (与联网共用镜像名变量), 离线显示 **包路径输入框满宽 + 浏览… 按钮与摘要提示行** 与可点击下载链接 IMAGE_DOWNLOAD_URLS 每条一行)、部署目录(用户自配置,附用途说明提示;连接后显示实际绝对路径与磁盘剩余空间,输入框失焦时后台刷新;旁挂 **浏览…** 按钮打开 `RemoteDirBrowser` 远端目录浏览器,未连接时先用当前凭据连接,选择/新建目录后回填并刷新磁盘信息)、**容器名 (高级): 标签列 + 输入列布局, 两个输入框各挂服务名标签 (Prometheus: / Grafana: — 哪个框填哪个服务的容器名一眼可辨), 均分输入列宽度; 默认 prometheus_server / grafana_server 提示独占下一行; 同机部署第二套监控栈时改容器名并换端口 (docker 容器名全主机唯一, 固定名会报 "container name is already in use"); 随配置持久化, 收集时空值回退内置默认**、vLLM 目标输入行(一个服务一个输入框,"+ 添加服务"/"✕" 增删,失焦即时校验并标红;格式提示: 推荐 ip:port,兼容 http://ip:port 与 http://ip:port/v1,统一经 normalize_target 归一化)、自定义面板列表(添加/移除,添加时即时校验并列出标题);长提示文本统一 wraplength 折行 (离线摘要 200px — 不超出输入列宽), 防止横向溢出;模式与镜像包路径持久化到 JSON (image_mode 三态键, 读取时兼容旧布尔 offline_mode 键);选包预检 (`_on_pick_tar`): peek_tar 读包内镜像名+架构并显示、无效包弹窗拒绝 (不做 sha256 一致性校验 — 镜像包可能随下载站更新);镜像包路径输入框可手输/粘贴, 失焦时 `_on_tar_entry_changed` 重新预检并给出 文件不存在/镜像包无效/摘要 反馈;
- **执行机镜像选择 (`ui/browse.py` HostImagePicker)**: `_on_pick_host_image` 后台连接 (复用 `_ensure_connection`) + `docker images --format` 列表 (过滤 `<none>`, 排序) → 主线程 Toplevel 模态列表 (双击=确定); 确定时 SSH 读所选镜像 `image_kind` (entrypoint/cmd 关键字) + `image_arch`: 用途与服务不匹配 → 状态栏拒绝并保留对话框; 识别不出/inspect 失败 → askyesno 由用户决定; 通过则 on_choose(镜像名, 用途, 架构) 回填镜像名输入框并记日志; 执行机无镜像时提示而不开空对话框;
- **远端目录浏览器 (`ui/browse.py`)**: Toplevel 模态对话框 — 子目录列表(双击/回车进入, `return "break"` 阻止事件冒泡)、路径栏跳转(`~`/相对路径基于 home 解析并 normpath, 失败提示并还原)、上级、新建文件夹(`mkdir -p`, 拒绝含 `/`、`.`/`..`、`-` 开头的名字); 初始目录不存在时逐级回退到可列出的祖先; 确定回调返回绝对路径, 取消不改状态;
- **步骤面板**: 8 行步骤,状态图标 `○ 待执行 / ● 进行中 / ✓ 完成 / ✗ 失败 / − 跳过`,当前步骤行显示实时详情文本;底部总进度条;
- **操作区**: `开始部署`、`取消`、`打开 Grafana 面板`(部署/更新成功后启用,`webbrowser.open`)、`增量更新…`、`卸载…`、`查看已部署…`、`清空日志`、`导出日志`;成功后同时自动打开浏览器并记录日志;
- **增量更新 (`_on_update`/`_worker_update`)**: 在已有部署上追加 vLLM 目标 + 上传自定义面板; 提交目标时只强制重建 Prometheus (不动镜像与 Grafana, Grafana provider 自动加载新面板) — 界面上的 vLLM 地址行填**要追加**的地址 (与已有部署中的目标合并, 已存在的跳过), 自定义面板列表选**要新增**的 JSON; 部署目录须是已部署的目录 (可用 `查看已部署…` 载入); 确认弹窗列出追加内容后启动 `UpdateFlow` (5 步: 连接/检查现有部署/合并目标/上传面板/应用配置); 预填的默认目标行 (host.docker.internal:8000) 与末行留空不算要追加的内容; busy 期间按钮禁用;
- **日志区**: 彩色级别标签(`[信息]/[成功]/[警告]/[错误]`),步骤头行 `==== 步骤 3/8: 准备镜像 ====`;
- **已部署服务探测 (`ui/browse.py` DeploymentsDialog)**: `查看已部署…` 后台连接 (复用 `_ensure_connection`) + `DockerOps.find_deployments`(**只查 compose 容器 (label 过滤), working_dir 标签定位目录; 凭标记文件识别自定义容器名的部署, 旧部署凭内置默认容器名; 他人 compose 项目不列出**; 界面当前配置目录作为 extra_dirs 探查残留) → 主线程 Toplevel 对话框: 按目录列出部署 (含运行状态摘要), 选中显示详情 (容器/镜像/状态 + 标记文件的部署信息); `卸载此部署…` 走 `_confirm_and_uninstall(探测到的目录)` — **不依赖界面输入框的目录**; `目录载入到界面` 回填部署目录输入框并刷新磁盘信息; 目录未知 (容器缺 compose 标签) 的条目按钮禁用; 执行机上无部署时提示而不开空对话框; 探测/连接失败弹窗指引核对凭据;
- **线程模型**: 部署/卸载/连接测试/探测在 `threading.Thread` 执行;所有 UI 更新经 `after(0, ...)`;**状态栏只经单层 after 写入** — `set_status` 内部即 post(`var_status.set`), 各 worker 直接调用它; `UiEvents` 早期版本 post(`app.set_status`) 双层排队, 步骤文案的二级入队会晚于 worker 收尾 `set_status("部署成功"/"卸载完成")` 的一级入队, 把最终状态盖回步骤文案 (FIFO 按入队而非发起时间), 已修正;工作线程弹窗用事件同步(与 main 分支既有模式一致)。

## 7. 测试策略 (DT)

| 层次 | 手段 | 覆盖 |
|------|------|------|
| 单元测试 (pytest) | FakeRemote/FakeClient 注入 | remote: run/run_stream 解析、上传进度回调、mkdir 递归、连接失败路径 |
| 单元测试 | FakeHost 记录命令并返回预制输出 | docker: compose 检测(v1/v2/缺失)、image_exists、pull 成败、load_tar 全流程、端口解析、健康轮询 |
| 单元测试 | 临时目录 + 构造 JSON | dashboards: 内置 5 文件全部合法、export 包装解包、非法 JSON、重名去重、收集写出 |
| 集成测试 | 全部假件 + 录制交互脚本 | deploy: 8 步顺序与事件、暂存产物内容(prometheus 目标/compose 改写)、pull 失败回退 tar、取消、端口占用确认、结果 URL、卸载 |
| 冒烟测试 | tkinter 可用时构建窗口即销毁 | ui: 组件创建/重置无异常 (无显示环境自动 skip) |

DT 运行: `python -m pytest tests/ -v`(根目录)。CI: `ci/run-tests.yml` 在 windows/ubuntu 上执行同一套测试。真机端到端(SSH→真实 docker)由人工 DT 按用户文档验收,清单见 `docs/dt-test-report.md`。

## 8. 提交计划 (模块划分)

| # | 类型 | 内容 |
|---|------|------|
| 1 | chore | 空分支集成 main 构建基础 + workflow (已完成) |
| 2 | docs | 本设计文档 |
| 3 | feat(core) | remote 模块 + tests |
| 4 | feat(core) | docker 模块 + tests |
| 5 | feat(core) | dashboards 模块 + tests |
| 6 | feat(core) | deploy 流水线 + tests |
| 7 | feat(ui) | steps + app + 入口替换 |
| 8 | ci/build | CI 测试 workflow、打包校验、构建说明更新 |
| 9 | docs | 用户文档 + DT 测试报告,推送 |

## 9. 风险与约束

- **PyInstaller 资源路径**: 入口与包同目录,PyInstaller 依赖分析自动收录 `ucmobs`;资源仍走 `--add-data`(workflow 不变);
- **`${PWD}` 卷挂载**: 依赖 `cd <dir> && docker compose up` 时 shell 导出 PWD,与 main 分支行为一致;
- **Grafana 就绪时长**: 首次启动数秒~数十秒; 部署目录在 NFS/慢磁盘上首次建库可能超过数分钟, 健康检查默认 300s 超时; 超时后复查 compose ps — 容器仍在运行则判定为启动慢(提示稍候访问), 已退出则判定为崩溃; 无论哪种都附 grafana 专属日志 (`logs --tail=80 grafana`) 辅助排障;
- **大镜像包上传**: SFTP 无断点续传,坏包通过 `docker load` 失败暴露 (docker 原始报错直接透传, 不做 sha256 一致性校验);上传期间可取消(线程级协作式);
- **密码安全**: 仅内存持有,不落盘;日志不输出密码。
