# 批次 4：预选本地镜像包部署 + 报错详细化（设计与验证）

> 对应 issue：#22（功能增强类）
> 影响文件：
> - `prometheus_grafana/windows_deploy/deploy_client.pyw`
> - `prometheus_grafana/windows_deploy/Readme.md`、`readme.md`（文档同步）

## 1. 背景与范围

真实部署中遇到两个问题：

1. 服务器无法连接 Docker Hub（`registry-1.docker.io` 解析被污染，`docker compose up`
   拉镜像 `i/o timeout`）时，镜像包只能在**部署中途的"镜像不存在"弹窗里被动选择**，
   流程被打断；若误选 "尝试 docker pull" 只能等失败后重来；
2. 失败提示只有 `docker compose up 失败, 详见日志`，**具体原因不直接可见**，
   排障时必须翻日志。

本批次集中解决这两点，不改变部署产物与其他既有行为。

## 2. 设计方案

### 2.1 界面预选离线镜像包（新 UI 行）

- "容器镜像与端口" 区新增一行 **离线镜像包**：
  `Prometheus 包...` / `Grafana 包...` 两个选择按钮 + 文件名标签 + `清除` 按钮；
- 选择时调用 `_inspect_image_tar(path)` **立即校验**并展示：
  - 有效：显示 `文件名 (含 <镜像名> ✓)`；包内镜像名与所需不一致时，
    显示 `文件名 (含 xxx, 部署时自动 tag 为 <所需镜像>)`；
  - 无效：红色 `无效镜像包 (原因见日志)` + 弹窗给出具体原因，
    选择被丢弃，**不会上传一个注定失败的文件**。

### 2.2 镜像包本地校验 `_inspect_image_tar(path)`

- `tarfile.open(path, "r:*")` 自动识别 tar / tar.gz / tgz；
- 定位归档内 `manifest.json`（docker save 的标准清单），读取其中的
  `RepoTags` 作为包内镜像名；
- 失败时返回**面向用户的具体原因**：
  - 非 tar 归档 → `文件不是有效的 tar / tar.gz / tgz 归档: <tarfile 原因>`；
  - 无 manifest.json → `不是 docker save 导出的镜像包: 未找到 manifest.json (包内条目: ...)`;
  - manifest 损坏 → `manifest.json 内容异常: <原因>`;
  - RepoTags 为空 → `镜像包内没有带名称的镜像 (请用 docker save <镜像名:tag> 重新导出)`。

### 2.3 部署时自动导入预选镜像包

`_run_deploy()` 第 4 步检查镜像存在性后：

- **服务器缺镜像 + 预选包**（且文件仍在）→ 日志
  `服务 [X] 镜像不存在, 使用预选本地镜像包导入: <文件名>`，
  自动执行 上传 → `docker load` →（需要时）`docker tag`，**全程无弹窗**；
- 预选文件被移动/删除 → 日志警告并回退到原交互式弹窗；
- 无预选包 → 保持原有三选项弹窗（pull / 上传镜像包 / 取消），行为不变。

### 2.4 服务器已有镜像 + 预选包：image ID 一致性比较

用户在服务器已有镜像的情况下仍传了镜像包时，调用 `_sync_preselected_package(svc, required, pkg)`：

1. 先本地校验包内容（坏包直接失败，不上传）；
2. 读取包内镜像的 **image ID**（`manifest.json` 首条目的 `Config` 字段，即 config 层摘要，
   去 `.json` 后缀、小写化成 `sha256:<hex>`）；
3. 在服务器执行 `docker inspect --format '{{.Id}}' <镜像名>` 获取服务器镜像 ID；
4. **两者一致** → 日志 `预选镜像包与服务器镜像内容一致 (image ID ...), 不上传, 直接使用服务器上的镜像`，
   **0 次上传、不执行 docker load**，省去几百 MB 传输；
5. **不一致 / 无法取包 ID / inspect 失败** → 保守处理为不一致，导入预选包
   （`docker load` 会把同名 tag 更新为包内内容），日志说明两侧 ID 差异。

image ID 与镜像名不同：tag 可以被随意打到不同内容上，**image ID（config 摘要）才是镜像内容
的唯一标识**，因此比较 ID 而不是比较名字。

### 2.5 `_load_image_from_tar` 重构：返回 `(ok, detail)`

- 新签名 `_load_image_from_tar(svc, required_image, tar_path=None)`，
  `tar_path=None` 时保持原有弹窗选择；
- 上传前先做 2.2 的本地校验（坏包在**上传前**即失败，不浪费几百 MB 流量）；
- 上传前还会做**逐层数据摘要校验**（`_verify_layer_digests`，与 `docker load`
  的 diffID 校验同一标准）：读取包内 config JSON 的 `rootfs.diff_ids`，逐层
  流式计算 SHA-256（gzip 层按解压后内容计算）比对。**下载不完整的坏包**
  （真实案例：1 GB 的 grafana 包传完后 `docker load` 报 `invalid diffID`）
  会在**上传前**被拦截，并指明第几层、期望/实际摘要各是什么；
- 各失败路径的 `detail` 均携带具体原因：
  - `镜像包文件不存在或已被移动: <路径>`
  - `镜像包校验失败: <具体原因>`
  - `镜像包内容校验失败: 第 N 层数据校验失败: 期望 sha256:..., 实际 sha256:...
    镜像包很可能下载不完整或已损坏, 请删除后重新下载; ...`
  - `镜像包上传失败: <异常>`
  - `docker load 退出码 <N>: <错误输出片段> (镜像包已通过本地逐层校验,
    若仍失败请检查服务器磁盘空间 df -h 与 docker 状态)`
  - `docker tag <a> -> <b> 失败: <错误输出片段>`
  - `导入后未发现所需镜像 <X> (docker load 后镜像列表无新增; 包内容: ...)`

### 2.6 报错详细化 `error_excerpt(out, err)`

- 新增模块级 `error_excerpt()`：从命令输出中优先提取含错误关键词
  （error / failed / timeout / denied / not found / unauthorized / refused …）的行，
  拼接为一段可读摘要；无关键词时退回最后几行；超长截断；
- 各失败点的异常消息不再只写 "详见日志"：

| 失败点 | 新的消息形式 |
| --- | --- |
| `docker compose up` 失败 | `docker compose up 失败: <compose 输出中的错误行>` |
| compose 输出含拉取超时/仓库不可达/认证失败 | 追加 `原因: 服务器无法连接镜像仓库 (Docker Hub)。建议: 在界面预选本地镜像包后重新部署, 程序会自动上传导入。` |
| 容器未正常启动 | `容器未能正常启动: <compose logs 错误行>` |
| `docker rm -f` 失败（两处） | `移除容器 X 失败: <错误行>` |

- 异常消息会同时出现在日志区与失败弹窗（`notify`），完整输出仍在日志区，可用
  "导出日志" 保存。

## 3. 验证记录

- **语法检查**：`python -m py_compile deploy_client.pyw` 通过；
- **单元级 smoke 测试**（`importlib` 加载模块，不启动 GUI），共 **83 项全部通过**：
  - `error_excerpt()`（5 项）：compose 拉取超时输出 → 正确挑出两行 Error、
    排除 Pulling/Interrupted 噪音；无关键词回退末尾行；空输出空串；超长截断带 `...` 前缀；
  - `_inspect_image_tar()`（7 项）：有效 tar / tar.gz（含多 RepoTags）通过；
    无 manifest.json、非归档垃圾文件、manifest JSON 损坏、RepoTags 为空、
    文件不存在 → 均返回**含具体原因**的失败描述；
  - image ID 提取（4 项）：`Config` 字段去 `.json` 后缀 + 小写化；
    无 `.json` 后缀原样保留；manifest 无 `Config` → `image_id=None`；
    多条目 manifest 取首条目；
  - `_verify_layer_digests()`（10 项）：合法多层 tar 通过；gzip 层按**解压后
    内容**校验通过；**损坏的原始层 / 损坏的 gzip 层 → 报第 N 层 + 期望/实际
    摘要 + "重新下载"建议**（真实案例的 `invalid diffID` 场景）；坏 gzip 流 →
    解压失败原因；层数不匹配 / 层文件缺失 / 无 Config → 明确原因；0 层跳过；
  - `_load_image_from_tar()`（FakeApp/FakeRemote 注入，17 项）：
    预选包成功导入并校验上传路径 `<部署目录>/images/`；包内镜像名不同 → 自动
    `docker tag` 补齐（.tar.gz 走 `gunzip -c` 管道）；`docker load` 失败 → detail 含
    退出码与 `i/o timeout` + "本地已校验, 请查服务器磁盘"提示；
    **损坏的包 → 上传前拦截, 0 次远程调用 / 0 次上传**；坏包/缺文件 →
    **0 次远程调用**即失败；弹窗取消 → 明确 detail；上传异常、导入后无新增镜像 →
    detail 均带原因；
  - `_sync_preselected_package()`（15 项）：**ID 一致 → 返回 "consistent"、
    0 次上传、恰好 1 次远程调用（docker inspect）、不执行 docker load/tag**（服务器返回
    大写 ID 也能匹配，验证 lower 处理）；**不一致 → 导入包**（1 次上传 + docker load，
    日志说明两侧 ID）；inspect 失败 → 保守导入；包无 Config → 拒绝（无法校验层）；
    坏包 → `(False, 原因)` 且 0 次远程调用；
  - 源码接线检查（23 项）：UI 行、事件处理、部署自动导入分支位置（先于交互弹窗）、
    一致性比较调用与日志锚点、`docker inspect --format '{{.Id}}'` 命令、
    无法取包 ID 的回退处理、逐层校验方法与调用位置（**先于上传**）、损坏建议文案、
    compose up / verify / docker rm 的详细报错、拉取失败离线建议等
    关键锚点均存在；旧的 "未使用预选镜像包" 提示确认已移除；
- **人工路径走查**（代码走查）：
  - 预选镜像包 → 服务器缺镜像 → 无弹窗自动上传导入 → compose 直接用本地镜像 ✓
  - 服务器已有镜像 + 预选了包 → image ID 一致 → 不上传直接用服务器镜像 ✓
  - 服务器已有镜像 + 预选了包 → image ID 不一致 → 导入预选包覆盖同名 tag ✓
  - 下载损坏的镜像包（invalid diffID 场景）→ 本地逐层校验拦截, 0 次上传 ✓
  - compose 拉取超时 → 弹窗直接显示 `i/o timeout` 原因与离线包建议 ✓

## 4. 行为变化说明（面向用户）

| 变化 | 说明 |
| --- | --- |
| 新增 UI | "容器镜像与端口" 区新增 离线镜像包 预选按钮（可随时"清除"） |
| 离线部署 | 预选包后部署全自动导入，无需在部署中途弹窗选择 |
| 镜像去重 | 服务器已有镜像且与预选包内容一致 (image ID 相同) 时不重复上传，直接使用服务器镜像；不一致时导入包更新 |
| 坏包拦截 | 上传前逐层校验数据摘要 (与 docker load 同一标准)，下载不完整的包在上传前即被拦截并指出第几层不匹配，不再白传几百 MB / 1GB |
| 报错内容 | 失败弹窗/日志直接给出具体原因；拉取超时附离线导入建议 |
| 向后兼容 | 未预选包时行为与之前完全一致（弹窗三选项不变） |
