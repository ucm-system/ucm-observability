# UCM Observability 一键部署工具 — 用户使用手册

本工具是一个 Windows 图形界面程序, 用于把 **Prometheus + Grafana** 监控栈一键部署到远程执行机 (Linux 服务器), 并自动导入 vLLM 监控面板。

- 无需在服务器上手工安装任何监控组件, 部署工具通过 SSH + Docker 完成 everything;
- 部署过程分为 **8 个步骤**, 每一步的进度和日志都实时显示在界面上, 全程可见;
- 内置 5 个 vLLM 监控面板自动导入, 也支持导入用户自己的 Grafana 面板 JSON;
- 执行机无法访问外网时, 可上传本地离线镜像包导入;
- 部署成功后一键打开 Grafana 网页。

相关文档: [架构设计](design.md) | [DT 测试报告](dt-test-report.md) | [构建指南](../prometheus_grafana/windows_deploy/Readme.md)

---

## 1. 环境要求

| 角色 | 要求 |
|------|------|
| 本机 (操作机) | Windows 10/11, 可联网或离线 (exe 版无需安装 Python) |
| 执行机 (服务器) | Linux + 已安装 `docker` 和 `docker compose`; 开放 SSH 登录; 部署目录所在磁盘建议预留 2GB+ |
| 被监控服务 | 已启动的 vLLM 推理服务 (暴露 `/metrics` 指标端口) |

> 执行机只需 docker, 不需要预装 Prometheus / Grafana / Node exporter 等任何监控组件。

镜像获取 (二选一):
- 联网: 工具自动 `docker pull` `prom/prometheus:latest` 与 `grafana/grafana:latest`;
- 离线: 从以下地址提前下载镜像包到本机, 部署时选择上传:
  - [Grafana 镜像包](https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Grafana)
  - [Prometheus 镜像包](https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Prometheus)

## 2. 获取与启动工具

### 方式 A: 下载 exe (推荐)

- 发布页下载: [Release page](https://github.com/ucm-system/ucm-observability/releases)
- 或在 GitHub Actions 手动触发 `Build EXE` 工作流构建任意分支, 从 Artifacts 下载 `UCMObsDeploy-<分支>.exe`

双击 `UCMObsDeploy.exe` 打开界面。

### 方式 B: 源码运行

```bash
cd prometheus_grafana/windows_deploy
pip install -r requirements.txt
pythonw deploy_client.pyw     # 或双击 deploy_client.pyw
```

## 3. 界面总览

界面自上而下分为 5 个区域:

```
┌─ 左列 (可滚动) ──────────────┬─ 右列 ────────────────────────┐
│ SSH 连接 (执行机)            │ 部署进度                       │
│  主机 / 端口 / 用户名 / 密码  │  8 个步骤的状态图标 + 详情      │
│ 部署配置                     │  + 总进度条                    │
│  镜像获取方式 (联网/离线)     │ 日志                           │
│  镜像名(联网)或镜像包(离线)   │  彩色滚动日志:                 │
│  vLLM 服务地址 (一框一服务)   │  info 黑 / 成功绿 /            │
│  自定义面板 JSON 列表         │  警告橙 / 错误红               │
│  (窗口不够高时鼠标滚轮滑动)   │                               │
├──────────────────────────────┴───────────────────────────────┤
│ [开始部署] [取消] [打开 Grafana 面板] [卸载…]  [导出日志] [清空] │
└──────────────────────────────────────────────────────────────┘
```

- 主机、端口、用户名、vLLM 地址、镜像名、端口、部署目录和自定义面板列表会在部署/连接成功后保存到 `~/.ucmobs_deploy.json`, 下次打开自动回填; **密码不会保存**。
- `连接测试` 成功后会同时探测执行机 docker 版本并显示在状态栏, 并显示部署目录的实际绝对路径与所在磁盘剩余空间。
- 部署目录可手输, 也可点输入框旁的 **浏览…** 打开远端目录浏览器, 在执行机目录树中选择或新建目录 (未连接时会先用当前填写的凭据自动连接)。

## 4. 快速上手

1. 填写 SSH 连接信息 (主机 / 端口 / 用户名 / 密码);
2. 点击 **连接测试**, 确认提示 "SSH 连接成功" 且 docker 版本正常;
3. **选择镜像获取方式** (按执行机网络环境二选一, 见 §6):
   - **联网**: 确认镜像名与端口 (已自动填入 `prom/prometheus:latest` / `grafana/grafana:latest` 与 9090 / 3000, 按需修改);
   - **离线**: 点击 "选择 …/镜像包…" 选好两个镜像包 (下载地址可点击), 端口可改;
4. 选择部署目录 (默认 `~/ucm-observability`): 存放编排/配置/面板与监控数据, 支持绝对路径, 建议放在数据盘并预留 2GB 以上 (如 `/data/ucm-observability`); 可直接手输, 也可点 **浏览…** 在执行机目录树中选择/新建目录, 详见 §10;
5. 在 "vLLM 服务地址" 输入框填写要监控的服务, **一个服务一个输入框**, 点 "+ 添加服务" 增加框、"✕" 删除框;
   推荐格式 `ip:port` (例如 `10.0.1.9:8000`); 也兼容 `http://ip:port` 与 `http://ip:port/v1`, 工具会自动归一化为 `ip:port`;
   无需填写 `/metrics` 或 `/v1` —— 监控指标固定从服务的 `/metrics` 端点采集 (`/v1` 是 OpenAI API 路径, 不是指标路径);
6. (可选) 添加自定义面板 JSON, 见后文;
7. 点击 **开始部署**;
8. 观察步骤面板与日志, 全部 8 步变绿后自动打开浏览器进入 Grafana (账号 `admin`, 密码 `admin`, 首次登录会要求改密码)。

## 5. 部署流程详解 (8 步)

| # | 步骤 | 做什么 | 失败时 |
|---|------|--------|--------|
| 1 | 连接执行机 | 建立 SSH 连接 | 检查地址/端口/账号密码; 端口是否被防火墙拦截 |
| 2 | 检查环境 | 检查 docker / compose 版本, 解析部署目录, 检查部署目录磁盘剩余空间, 检查部署目录文件系统类型 (NFS 时弹窗警告), 检查 9090/3000 端口占用 | 未装 docker 需先安装; 端口被占用时可改端口或选择"仍然继续"; 磁盘剩余不足 2GB 时弹窗提示确认; **部署目录在 NFS 上时强烈建议改用本地磁盘** (Prometheus 不支持 NFS 存数据, 有损坏风险; Grafana 首次建库可能卡死或直接段错误崩溃) |
| 3 | 准备镜像 | 见 §6 "镜像获取方式" (联网 pull / 离线导入) | 联网: 可重试 pull / 换离线包 / 终止; 离线: 检查是否已选镜像包; 两条路径都会校验**镜像架构与执行机 CPU 是否一致**, 不符时弹窗确认 (架构不符的镜像启动即崩) |
| 4 | 生成配置 | 按填写的 vLLM 地址生成 `prometheus.yml`, 按镜像/端口改写 `docker-compose.yaml` (含数据保留上限), 收集内置+自定义面板 | 一般为面板 JSON 无效, 按日志提示修改文件 |
| 5 | 上传文件 | 把配置/面板/编排文件上传到执行机部署目录 | 检查磁盘空间与目录权限 |
| 6 | 启动服务 | 远程执行 `docker compose up -d --force-recreate`(强制重建容器, 新配置立即生效) | 日志会附上 `docker compose logs` 输出, 定位失败原因 |
| 7 | 健康检查 | 确认容器全部运行, 轮询 Grafana `/api/health` 直到就绪 (默认最长 300s) | 超时后日志会区分"容器在运行但启动慢"与"容器已崩溃"并附 grafana 专属日志; 首次启动建库慢常见于 NFS/慢磁盘部署目录 |
| 8 | 部署完成 | 输出访问地址汇总, 自动打开浏览器 | — |

任一步失败时, 该步标红并停止, 后续步骤标记 "已跳过"; 可修改配置后重新点击 "开始部署" (已存在的镜像与数据目录会被复用, 不会重复下载)。

## 6. 镜像获取方式 (联网 / 离线二选一)

界面顶部有 **镜像获取方式** 单选, 按执行机网络环境显式选择:

- **联网: 自动 docker pull** — 显示 Prometheus/Grafana 镜像名输入框 (默认从模板回填, 可改), 镜像不存在时自动拉取;
- **离线: 导入本地镜像包** — 隐藏镜像名输入, 显示两个镜像包选择按钮与**可点击的下载地址**; 选包时即做预检: 读取包内镜像名与 **CPU 架构** 并显示 (如 `xxx.tar (225.5 MB, arm64 架构)`), 无效的包当场拒绝; 部署时上传所选包并 `docker load` (显示上传百分比), 全程不会尝试 docker pull; 执行机 CPU 架构与包不匹配时弹窗警告 (架构不符的镜像通常起不来).

> 镜像包**不做 sha256 一致性校验** — 镜像包可能随下载站更新, 无需与历史哈希保持一致; `docker load` 失败时 docker 的原始报错会直接显示在日志中。

### 6.1 如何制作离线镜像包

**方式 A — 有 Docker 的机器** (任意架构均可, 注意按执行机架构选择平台):

```bash
docker pull --platform linux/arm64 grafana/grafana:11.6.0
docker save grafana/grafana:11.6.0 -o grafana-11.6.0-arm64.tar
```

**方式 B — 没装 Docker 的机器** (Windows/Mac/Linux 均可, 仅需 Python 3):

```bash
python tools/fetch_image_tar.py grafana/grafana:11.6.0 --arch arm64
```

该脚本通过 Registry API 直接下载指定平台的镜像并组装成 `docker save` 格式的 tar (多镜像源自动回退、断点续传、逐层 sha256 校验), 产物与方式 A 等价 — `docker load -i` 或本工具的离线模式均可导入。

> Docker Hub 在国内网络下常被重置/限流, 脚本内置了若干公共加速器; 若执行机 pull 报 `toomanyrequests` 或超时, 也应改用离线包路径。

第 3 步 (准备镜像) 的内部逻辑, 对 Prometheus 和 Grafana 分别执行:

1. 镜像在执行机上 **已存在** → 跳过 (两种模式相同);
2. **离线模式**: 使用所选镜像包上传导入; 未选包且执行机无镜像 → 直接报错提示选包或切换联网模式, **不会去 pull**;
3. **联网模式**: 自动 `docker pull` — 拉取过程实时可见 (关键节点进主日志, 重复进度行节流; 5 秒无输出出现心跳提示并可随时取消); 若包内镜像名与配置不一致会自动改用包内名/重打标签; 远端长时间无响应 (超时) 转为友好失败提示;
4. 联网模式 pull 失败 → 弹窗询问: **重试 docker pull** / **选择本地镜像包** (上传导入, 弹窗附下载地址) / **终止部署**。

> 模式与所选镜像包路径会随界面配置保存, 下次打开自动回填。

## 7. 自定义面板导入

- 点击 **添加文件…** 选择一个或多个 Grafana 面板 JSON;
- 支持 Grafana 网页 "Share → Export → Save JSON" 的导出格式 (`{"dashboard": {...}}` 包装会自动解包);
- 文件必须含非空 `title` 字段, 否则添加时会提示无效;
- 同一 `uid` 的自定义面板会 **覆盖** 内置面板 (相当于更新内置面板), 日志中会给出提示;
- 文件名冲突自动加序号, 不会互相覆盖;
- 面板通过 Grafana **文件式 provisioning** 导入 (远端 `dashboards/` 目录), 重启容器也不会丢。

> 自定义面板数据源须使用内置的 `Prometheus` 数据源名才能正常查询。

## 8. 卸载

点击 **卸载…** (需先连接测试):
1. 确认提示: 停止并移除监控栈容器 (compose down; 工具会自动探测执行机上可用的形式 — 插件版 `docker compose` 或独立版 `docker-compose`);
2. 选择是否删除部署目录与历史数据 (Prometheus 指标、Grafana 配置与已导入面板); 弹窗中会显示**实际解析的部署目录绝对路径** (而非默认目录)。

选择保留数据时, 下次重新部署会沿用原有数据。

## 9. 常见问题 (FAQ)

**Q: SSH 连接失败?**
确认地址/端口/用户名/密码; 执行机 `sshd` 是否允许密码登录 (`PasswordAuthentication yes`); 本机到执行机 22 端口网络是否可达。

**Q: 提示 docker 不存在?**
在执行机上安装: [docker](https://docs.docker.com/engine/install/) + [docker compose](https://docs.docker.com/compose/install/linux/#install-using-the-repository)。

**Q: 端口被占用?**
第 2 步会检测 9090 / 3000 端口。若被本部署之外的进程占用, 弹窗确认; 建议直接改 "部署配置" 里的端口再部署。已部署容器自身占用的端口不算冲突。

**Q: docker pull 很慢或失败?**
联网拉取全程可见: 关键节点 (`Pulling from` / `Digest` / `Status: Downloaded`) 与进度都会写入主日志, 重复进度行按 5 秒节流; **超过 5 秒没有新输出**时日志会出现心跳提示 (下载较慢或网络不可达), 此时可以放心等待或点 **取消** 立即中止 (拉取中随时可取消)。确认网络不通就改用离线镜像包: 下载 `Grafana/Prometheus` 镜像 tar, 切换为离线模式后在镜像包选择处预选, 或在失败弹窗里选择 "选择本地镜像包"。

**Q: 镜像包架构与执行机不一致会怎样?**
选包时界面会显示包内镜像的架构 (amd64/arm64); 部署前会与执行机 CPU 架构 (`uname -m`) 比对, 不一致时弹窗警告 — 架构不符的镜像通常无法运行 (例如 x86 机器导入 arm64 包)。确认继续也会照常导入, 但建议按执行机架构下载对应包。联网 pull 同样校验: 拉取后/已存在的镜像会用 `docker image inspect` 读取实际架构与 CPU 比对 (镜像源/代理偶尔会给错架构, 表现通常是容器启动即崩且无日志)。

**Q: 部署目录在 NFS 上会有什么问题?**
第 2 步会探测部署目录的文件系统类型 (`stat -f`), 在 NFS 上会弹窗警告并建议改用本地磁盘。原因: Prometheus 官方**不支持 NFS** 存储监控数据 (有数据损坏风险, 日志会告警 `fs_type=NFS_SUPER_MAGIC`); Grafana 首次启动要在数据目录创建 sqlite 数据库, 在 NFS 上可能极慢、卡死, 甚至**启动即段错误** (`Restarting (139)`, 且日志一行都没有 — sqlite 的 mmap 在 NFS + aarch64 64K 页组合上是已知坑)。选择继续也能部署, 但强烈建议把部署目录改到本地盘 (如 `/data/ucm-observability`)。

**Q: `docker compose` 和 `docker-compose` 是一回事吗?**
是同一个工具的两种发行形态: Docker 插件形式是 `docker compose` (空格), 独立二进制是 `docker-compose` (连字符)。**本工具会自动探测并使用执行机上可用的那种**, 无需关心; 手动在执行机上排障时, 若 `docker compose ps` 报 `'compose' is not a docker command`, 换成 `docker-compose ps` 即可, 或直接用 `docker ps -a` / `docker logs <容器名>` 绕开 compose。

**Q: 健康检查超时 (Grafana 未就绪)?**
工具会先确认容器都在运行, 再轮询 Grafana `/api/health` (默认最长 300 秒)。超时后日志会区分两种情况:

- **容器均在运行但 Grafana 尚未应答** — 多半是首次启动建库慢: Grafana 第一次启动要在数据目录创建 sqlite 数据库并跑迁移, 部署目录在 **NFS/慢磁盘** 上可能需要数分钟 (Prometheus 日志里的 `fs_type=NFS_SUPER_MAGIC` 告警即此情况)。通常稍候即可, 在执行机上验证:

  ```bash
  curl -s -o /dev/null -w '%{http_code}\n' --max-time 5 http://127.0.0.1:3000/api/health
  docker compose logs --tail=50 grafana
  ```

  返回 `200` 即已就绪, 直接访问面板即可;

  > 若 `docker ps -a` 显示容器在 **`Restarting (139)`** 且 `docker logs` **一行都没有**: 这不是慢, 是**启动即段错误** (NFS 上 sqlite 初始化的已知表现, 64K 页的 aarch64 尤甚)。改用本地磁盘部署目录即可解决, 无需等待;
- **容器已退出或重启中** — 疑似崩溃 (镜像架构不符、端口冲突等), 查看日志里的 `docker compose logs` 与 grafana 专属日志输出。

> 注意: Prometheus 官方**不支持 NFS** 存储 TSDB (有数据损坏风险), 建议把部署目录改到本地盘 (如 `/data/ucm-observability`) 后重新部署。

**Q: 容器反复重启, 日志里有 permission denied?**
数据目录 `prom-data`/`grafana-data` 是 bind mount, 必须允许**容器内用户**写入: Prometheus 官方镜像内是 `nobody` (uid 65534), Grafana 官方镜像内是 `grafana` (uid 472), 与 SSH 登录用户 (通常 root) 不同。部署工具已在上传步骤自动 `chown` 放行; 若是手工部署或旧版本部署的残留, 在执行机上执行:

```bash
cd <部署目录>            # 例 ~/ucm-observability
docker compose down
chown -R 65534:65534 prom-data     # Prometheus 容器内用户 nobody
chown -R 472:472 grafana-data      # Grafana 容器内用户 grafana
docker compose up -d
```

无 root 权限时可改用 `chmod -R a+rwX prom-data grafana-data`。

**Q: 部署目录默认在 ~ 下, 会不会把磁盘写满?**
默认目录是主目录下的**单一子目录** `~/ucm-observability`, 所有文件都在这个子目录里, 不会向主目录散落文件。会增长的是监控数据, 工具已做封顶: Prometheus 指标保留 **15 天或 10GB (先到为准)**, Grafana 数据通常不足 100MB, 离线镜像包导入后立即删除; 连接与部署前都会检查磁盘剩余空间, 不足 2GB 时弹窗提示确认。若主目录所在分区空间紧张, 建议把部署目录改到数据盘 (如 `/data/ucm-observability`)。参见 §10。

**Q: vLLM 服务地址该填什么格式?**
推荐 `ip:port` (例 `10.0.1.9:8000`)。也兼容 `http://ip:port`、`http://ip:port/v1` 等 URL 写法, 工具会自动去掉 `http://` 前缀和路径, 归一化为 `ip:port`。不需要填 `/metrics` 或 `/v1`: 监控指标固定从 `http://<ip:port>/metrics` 采集, `/v1` 是 OpenAI 推理 API 路径, 与指标无关。输入框失焦时会即时校验, 格式错误会标红并提示。

**Q: Grafana 打开了但看不到 vLLM 指标?**
- 确认 vLLM 服务已启动且 `/metrics` 可访问;
- vLLM 地址填写的是 **执行机视角** 可达的地址: 若 vLLM 就跑在执行机本机, 填 `host.docker.internal:8000` (容器内访问宿主机) 或宿主机内网 IP, 不要填 `127.0.0.1:8000`;
- 部署多个 vLLM 实例时每个实例一个输入框, 会生成多个 scrape job。

**Q: 想换端口/换镜像重新部署?**
直接修改配置再点 "开始部署", 会重新生成配置并 `docker compose up -d --force-recreate` 强制重建容器 (新的采集目标/端口/镜像立即生效), 已存在的镜像不会重新下载。

**Q: 需要协助排查?**
点击 **导出日志…** 保存完整日志, 反馈给维护者。

## 10. 部署目录与磁盘占用

部署目录**由用户在界面上自行配置** (默认 `~/ucm-observability`), 支持三种写法:

- `~` 开头: 相对于登录用户主目录 (如 `~/ucm-observability` —— 主目录下的一个**子目录**, 不会向主目录散落文件);
- 绝对路径: 推荐放在数据盘 (如 `/data/ucm-observability`);
- 相对路径: 相对于主目录解析。

目录既可手输, 也可点击部署目录输入框旁的 **浏览…** 按钮打开**远端目录浏览器**直接在执行机上选择:

- 列表显示当前目录的子目录 (文件不显示), 双击或回车进入;
- 路径栏可手输跳转 (`~` 与相对路径按登录用户主目录解析; 目标不存在时提示原因并还原为当前目录);
- "上级 ↑" 返回父目录; **新建文件夹…** 在当前目录下创建子目录 (`mkdir -p`) 并直接进入;
- **确定 (使用此目录)** 把当前目录回填为部署目录 (绝对路径); 取消不改任何状态;
- 未连接时点浏览会先用当前填写的 SSH 凭据自动连接; 初始目录优先定位到当前输入值, 不存在时自动回退到最近的可列出祖先目录。

目录内容与磁盘占用 (连接成功后界面会显示实际路径与剩余空间, 部署第 2 步再次检查):

| 位置 | 内容 | 占用 |
|------|------|------|
| 本机 `~/.ucmobs_deploy.json` | 界面配置回填 (不含密码) | KB 级 |
| `<部署目录>/` | docker-compose.yaml / prometheus.yml / 面板 JSON | KB 级 |
| `<部署目录>/prom-data/` | Prometheus 指标 (TSDB) | **自动封顶: 保留 15 天或 10GB, 先到为准** |
| `<部署目录>/grafana-data/` | Grafana 配置/面板/账号 (SQLite) | 通常 <100MB |
| `<部署目录>/images/` | 离线镜像包临时文件 | 导入后立即自动删除 |

> 容器镜像本身存储在执行机的 docker 数据根目录 (通常 `/var/lib/docker`), 不占部署目录空间; 卸载时如选择删除数据目录, 上表执行机侧内容会一并清理。
