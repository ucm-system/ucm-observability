# windows 部署软件编译使用指南

## 打包成独立 exe

### 方式一：运行编译脚本 (推荐)

```bat
build.bat
```

双击即可自动安装 PyInstaller、探测 conda 的 tcl/tk DLL 并完成编译，输出到项目根目录 `dist/UCMObsDeploy.exe`。

### 方式二：手动执行命令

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

生成的 exe 位于 `dist/UCMObsDeploy.exe`, 可直接双击运行。

## 软件使用操作步骤

1. 填写远程服务器 SSH 连接信息 (主机、端口、用户名、密码)
   - 密码框旁提供"显示密码"勾选框；在任意 SSH 输入框按 **回车** 即可触发"连接测试"
   - 连接成功后，连接信息 (主机/端口/用户名/镜像/端口/部署目录/vLLM 地址) 会自动保存到本地 (`%APPDATA%\ucm-observability\deploy_config.json`)，下次启动自动回填；**密码不会保存**
2. 点击 "连接测试" 确认连接正常 (测试期间按钮显示"测试中..."并被禁用)；连接成功后会自动探测服务器上已部署的面板服务 (见下方 "管理已部署的服务")
3. 确认容器镜像名称是否正确 (自动从 `docker-compose.yaml` 读取，一般无需修改；可点击 "下载地址" 按钮跳转到镜像包下载页面)
4. 服务器无法连外网时，点击 "Prometheus 包..." / "Grafana 包..." **预选本地镜像包** (见下方 "离线服务器导入镜像")
5. 按需修改部署目录 (默认 `~/ucm-observability`，支持 `~` 前缀与相对路径)
6. 填写 vLLM 服务地址 (每行一个, `host:port` 格式，支持 `[IPv6]:port`)
   - 输入过程中地址格式会**即时校验**，输入框下方实时显示每行的校验结果
7. 点击 "开始部署"
   - 部署前会从服务器侧探测各 vLLM 地址的可达性，不可达时给出警告与常见原因 (可选择继续或中止)
8. 部署成功后会自动在浏览器打开 Grafana 页面，并在日志中显示访问地址
9. 日志区每行带时间戳，点击 "导出日志" 可将全部日志另存为 `.log` 文件，便于排障归档
   - 部署/卸载失败时，错误提示会直接包含具体原因 (如镜像拉取超时会说明"无法连接镜像仓库"并建议预选离线镜像包)

## 离线服务器 (无法连外网) 导入镜像

若目标服务器无法执行 `docker pull`，有两种方式提供镜像：

### 方式一：部署前预选本地镜像包 (推荐)

1. 在有网环境下载镜像包 (可点击界面上的 "下载地址" 按钮跳转下载页)
2. 在 "容器镜像与端口" 区点击 "Prometheus 包..." / "Grafana 包..." 选择本地 `.tar` / `.tar.gz` 文件
3. 选择时程序会**立即校验**镜像包内容 (读取包内 `manifest.json`)，并在界面上显示包内包含的镜像名；
   无效文件会直接弹出具体原因 (非 tar 归档 / 缺少 manifest.json / 无带名称的镜像等)，不会上传
4. 点击 "开始部署" 后，按服务器上的镜像情况自动处理：
   - 上传前程序会**逐层校验**镜像包数据摘要 (与 `docker load` 导入时同一标准)——
     下载不完整的坏包会在上传前被拦截，并指明第几层数据不匹配，避免白传几百 MB
   - **服务器缺镜像** → 程序**自动**上传镜像包到 `<部署目录>/images/` 并执行
     `docker load` 导入，全程无需人工确认；若包内镜像名与所需不同，会自动 `docker tag` 补齐
   - **服务器已有镜像且与预选包内容一致**（比较 image ID）→ 不重复上传，直接使用服务器上的镜像
   - **服务器已有镜像但与预选包内容不一致** → 导入预选包，把该镜像更新为包内版本

> "清除" 按钮可取消预选。

### 方式二：部署中弹窗选择

部署过程中提示镜像不存在时，选择 "上传本地镜像包 (.tar) 并导入"，再选择本地文件，效果相同。

## 管理已部署的服务

- SSH 连接成功后，程序会自动探测服务器上已有的 Grafana 面板服务 (含停止的容器) 并列表展示
- 选中某条记录后可：
  - "打开页面": 在浏览器中打开该面板的访问地址
  - "卸载选中": compose 部署的项目整体下线 (`docker compose down`)，非 compose 容器则直接 `docker rm -f` 移除
- 底部 "卸载" 按钮与 "卸载选中" 行为一致：优先在部署目录执行 `compose down`，
  目录不可用时自动探测并卸载服务器上已有的面板服务
- 卸载完成后会询问是否同时删除数据目录 (`prom-data/`、`grafana-data/`)，默认保留，下次部署时历史数据可继续使用
- 因此即使关闭程序后重新打开，只要重新连接服务器，即可再次发现并管理/卸载之前部署的服务

## pyw 图形界面
不打包 exe，直接使用 pyw 图形界面，参考以下步骤。
### 1. 安装依赖

```bash
pip install -r requirements.txt
```

> 双击运行或脚本启动时若检测到缺少依赖，会自动在后台执行 `pip install -r requirements.txt`，
> 期间界面保持可用，安装完成后自动回填镜像信息。

### 2. 运行

双击 `deploy_client.pyw` 即可打开图形界面 (Python 需正确关联 `.pyw` 文件)。

或者命令行运行: `pythonw deploy_client.pyw`
