# windows 部署软件编译使用指南

## 源码结构

```
prometheus_grafana/windows_deploy/
├── deploy_client.pyw     # 程序入口 (双击运行 / PyInstaller 打包入口)
├── requirements.txt      # paramiko + PyYAML
└── ucmobs/               # 实际实现
    ├── resources.py      # 资源定位 (compose/面板 JSON, 兼容源码与冻结模式)
    ├── core/
    │   ├── remote.py     # SSH 连接与命令执行 / 文件上传
    │   ├── docker.py     # Docker 镜像/compose/端口/健康检查操作
    │   ├── dashboards.py # 面板 JSON 校验 / 收集 / 去重
    │   └── deploy.py     # 8 步部署流水线 + 卸载流程
    └── ui/
        ├── app.py        # 主窗口 (连接/配置/进度/日志/交互)
        ├── browse.py     # 远端目录浏览对话框 (部署目录选择)
        └── steps.py      # 步骤指示面板组件
```

设计文档见 `docs/design.md`, 用户使用手册见 `docs/user-guide.md`。

## 运行 DT 测试

在仓库根目录执行:

```bash
pip install -r prometheus_grafana/windows_deploy/requirements.txt pytest
python -m pytest tests/ -q
```

测试不需要真实服务器与 Docker (基于 SSH fake 对象), 图形界面测试在无显示环境自动跳过。
CI 会在 Windows / Ubuntu 上自动执行 (见 `.github/workflows/run-tests.yml`)。

## 打包成独立 exe

### 方式一：GitHub Actions (推荐)

手动触发 `Build EXE` 工作流 (Actions -> Build EXE -> Run workflow), 在任意分支构建,
产物为 `UCMObsDeploy-<分支名>.exe` (含 SHA256 校验文件), 见 `.github/workflows/build-exe.yml`。

### 方式二：本地运行编译脚本

```bat
build.bat
```

双击即可自动安装 PyInstaller、探测 conda 的 tcl/tk DLL 并完成编译，输出到项目根目录 `dist/UCMObsDeploy.exe`。

### 方式三：手动执行命令

在**项目根目录** (ucm-observability/) 依次执行：

```bash
# 1. 安装 PyInstaller
pip install pyinstaller

# 2. 编译 (注意各 --add-data / --add-binary 参数)
python -m PyInstaller --noconfirm --onefile --windowed --name UCMObsDeploy ^
    --add-data "prometheus_grafana/prometheus.yml;." ^
    --add-data "prometheus_grafana/docker-compose.yaml;." ^
    --add-data "prometheus_grafana/grafana-datasource.yml;." ^
    --add-data "prometheus_grafana/grafana-dashboard-provider.yml;." ^
    --add-data "prometheus_grafana/dashboards;dashboards" ^
    --add-binary "%CONDA_PREFIX%\Library\bin\tcl86t.dll;." ^
    --add-binary "%CONDA_PREFIX%\Library\bin\tk86t.dll;." ^
    --add-binary "%CONDA_PREFIX%\Library\bin\libcrypto-3-x64.dll;." ^
    --add-binary "%CONDA_PREFIX%\Library\bin\libssl-3-x64.dll;." ^
    --add-binary "%CONDA_PREFIX%\Library\bin\liblzma.dll;." ^
    --add-binary "%CONDA_PREFIX%\Library\bin\libbz2.dll;." ^
    "prometheus_grafana/windows_deploy/deploy_client.pyw"
```

> `%CONDA_PREFIX%` 需替换为实际 conda 环境路径，例如 `C:\ProgramData\anaconda3\envs\ucm`。若使用标准 Python 安装 (非 conda)，tcl/tk DLL 通常位于 `sys.prefix\DLLs` 下且 PyInstaller 能自动解析，可省略 `--add-binary` 中的 tcl/tk 两项。

入口 `deploy_client.pyw` 会导入 `ucmobs` 包 (同目录), PyInstaller 会自动将其打包进 exe;
`--add-data` 指定的资源在运行时位于 exe 解包目录根, 由 `ucmobs/resources.py` 定位。

生成的 exe 位于 `dist/UCMObsDeploy.exe`, 可直接双击运行。

## 软件使用操作步骤

1. 填写远程服务器 SSH 连接信息 (主机、端口、用户名、密码)
2. 点击 "连接测试" 确认连接正常 (连接后显示部署目录实际路径与磁盘剩余空间)
3. 选择镜像获取方式: **联网** (确认镜像名与端口, 自动从 `docker-compose.yaml` 读取, 可修改) 或 **离线** (选择两个镜像包, 界面附可点击下载地址; 部署只导入不 pull; 选包时预检包内镜像名与架构, 上传后远端 sha256 完整性校验)
4. 选择部署目录 (自配置, 默认 `~/ucm-observability`; 可手输或点 "浏览…" 在远端目录树中选择/新建; 存放配置/面板与监控数据, 建议放数据盘预留 2GB+)
5. 填写 vLLM 服务地址 (一个服务一个输入框, "+ 添加服务" 增加框; 推荐 `ip:port` 格式, 兼容 `http://ip:port` / `http://ip:port/v1` 自动归一化)
6. (可选) 添加自定义 Grafana 面板 JSON / 预选离线镜像包 (界面附可点击的下载地址)
7. 点击 "开始部署", 界面逐步显示 8 个步骤的进度与日志
   (连接 → 环境检查(含磁盘空间) → 镜像准备 → 生成配置 → 上传 → 启动 → 健康检查 → 完成)
8. 部署成功后自动打开 Grafana, 也可点击 "打开 Grafana 面板" 按钮
   (默认账号密码 admin / admin)

离线镜像包下载地址 (执行机无法联网时使用):
- Grafana: https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Grafana
- Prometheus: https://modelscope.cn/datasets/keriko/UCM_tools/tree/master/metrics/Prometheus

详细说明 (离线镜像包、端口冲突、卸载、常见问题) 见 `docs/user-guide.md`。

## pyw 图形界面

不打包 exe，直接使用 pyw 图形界面，参考以下步骤。

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 运行

双击 `deploy_client.pyw` 即可打开图形界面 (Python 需正确关联 `.pyw` 文件)。

或者命令行运行: `pythonw deploy_client.pyw`
