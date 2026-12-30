# 构建与部署指南

[源码运行](../README.md#本地运行) · [语义索引](#使用现有索引) · [Docker 自托管](#docker-自托管) · [管理后台与认证](#管理后台与认证) · [Windows 打包](#windows-打包) · [常见问题](#常见问题)

## 使用现有索引

「描述找 CG」 使用单独安装的 CG 库，共用下方的语义密钥和查询配置。使用现成的 CG 包无需安装抽帧或标注工具。自行建库时参阅[CG 建库与验收](data-maintenance.md#cg-建库与验收)。

只用关键词和随机剧情时，可以跳过本节。使用「描述找剧情」时，先确认数据包含完整索引，再在「语义密钥」中配置查询服务。

- 密钥保存在当前浏览器的 `localStorage`。默认接口优先由浏览器直连硅基流动，直连失败时，浏览器会把密钥交给本站服务端代发该次查询。
- 自定义接口只从浏览器直连。填写兼容 OpenAI Embeddings 的基础地址或 `/embeddings` 地址，服务须允许页面来源和 `Authorization`、`Content-Type` 请求头。
- 查询模型、维度、前缀及额外参数要与索引匹配。常用数据包采用 `BAAI/bge-m3`、1024 维、空前缀。换服务时核对请求里的模型名和返回的 `data[].embedding`，再用已知剧情试搜。不同模型即使维度相同也需要重建索引。

接口和用量可查阅[硅基流动价格](https://www.siliconflow.cn/pricing)、[Cloudflare 兼容接口](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/)和[计费说明](https://developers.cloudflare.com/workers-ai/platform/pricing/)。服务使用不同模型名时，需要兼容网关做名称映射，或用目标模型重新建库。

## 本地重建索引

先按 [README](../README.md#本地运行) 安装依赖、构建网页。测试新模型时，可在仓库根目录用独立数据目录启动，保留原实例。

```powershell
$Lab = Join-Path (Get-Location).Path ("build/model-" + [guid]::NewGuid().ToString('N'))
.\.venv\Scripts\python.exe launcher.py --data-dir "$Lab"
```

1. 在「管理 → 数据与更新」安装标准数据包或导入原始数据。已有密钥时，导入原始数据会自动建立索引。
2. 在「管理 → 搜索 API」填写服务地址、模型和密钥，按需配置前缀及额外参数。维度留空可自动检测。使用现有索引时可选「采用数据包的模型参数」。**额外模型参数会随索引共享，密钥只填在专用栏。**
3. 点击「保存并测试连接」，核对输出维度。若需重建，先核对服务额度、批次和并发，再在同一页选择「建立 / 更新语义索引」。未命中缓存的剧情片段会发送给配置的服务。
4. 在「后台任务」查看进度。完成后检查索引条数与剧情片段总数一致，用人物和情节搜索并打开上下文。需要分发时，在「数据与更新」选择「导出当前数据包」。

## Docker 自托管

仓库的 [Compose 配置](../compose.yaml) 将宿主机 `./data` 挂载到容器 `/data`，默认监听 `127.0.0.1:8765`。服务器版首页没有本地「管理」按钮。首次部署可直接用标准数据包初始化，已有实例更新见[数据维护流程](data-maintenance.md)。

在 Linux 主机的仓库根目录创建 `.env`。以下是独立口令模式，启动前将占位值换成至少 12 位的随机管理员口令。`HSR_ACCESS_CODE` 留空允许公开只读检索，设置时至少 8 位。仓库的 `.env.example` 用于[统一后台的 Cloudflare Access 模式](#管理后台与认证)。

```dotenv
HSR_ADMIN_AUTH=code
HSR_ADMIN_CODE=replace-with-a-random-admin-code
HSR_ACCESS_CODE=
HSR_PUBLIC_PREFIX=/
```

以下命令用于**新的空目录**。把标准数据包放在仓库外，替换 `PACKAGE` 路径。程序会校验清单、大小、SHA-256 和数据库结构，保留已有索引。

```sh
set -e
PACKAGE=/absolute/path/hsr-data-snapshot.zip
test -f "$PACKAGE"
chmod 600 .env
mkdir data
sudo chown 10001:10001 data
docker compose build
docker compose run --rm --no-deps -T -v "$PACKAGE:/tmp/hsr.zip:ro" story-search python - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from backend.runtime import Runtime

root = Path("/data")
if any(root.iterdir()):
    raise SystemExit("Expected an empty data directory")
with TemporaryDirectory() as tmp:
    service = Runtime(root, "server")
    try:
        print(service.install_package(Path("/tmp/hsr.zip"), Path(tmp) / "unpacked"))
    finally:
        service.close()
PY
docker compose up -d
docker compose ps
```

已有实例保留原来的 `data` 挂载和配置，更新程序用 `docker compose up -d --build`。通过 HTTPS 反向代理提供访问。挂在子路径时，将 `HSR_PUBLIC_PREFIX` 和 `location` 同时改为对应路径，例如 `/tools/hsr/`，保留 `proxy_pass` 的末尾斜杠。

```nginx
location / {
    proxy_pass http://127.0.0.1:8765/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 300;
    proxy_request_buffering off;
    client_max_body_size 16m;
}
```

## 管理后台与认证

本地启动器通过一次性令牌建立管理会话。服务器版首页只提供检索，独立口令模式通过管理 API 操作。`HSR_ACCESS_CODE` 单独控制读者访问，留空时公开只读。

接入已有统一后台时，参照 [.env.example](../.env.example) 设置 `HSR_ADMIN_AUTH=cloudflare`、团队域名、应用受众和邮箱白名单。`HSR_PUBLIC_PREFIX` 与实际访问路径保持一致，首尾都要有斜杠。此模式关闭管理员口令登录。代理须传递 Access 令牌，后端会校验签名、签发者、受众、时效和身份，单独的邮箱头无法认证。

将管理页面、静态资源及管理 API 全部纳入访问控制，避免公开代理绕过认证直接访问源站。后台响应禁用共享缓存。部署后验证未登录、无权限和管理员三种访问结果，再检查上传与[候选审核](data-maintenance.md#启用与回滚)。

[认证实现](../backend/cloudflare_access.py) · [身份校验测试](../tests/test_access.py) · [Cloudflare 令牌验证文档](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)

## Windows 打包

使用 Windows x64、Python 3.12 x64 和 Node.js 24。先完成 [README 的依赖安装与网页构建](../README.md#本地运行)，再在仓库根目录的同一 PowerShell 会话中执行。外部命令失败时先处理错误。

```powershell
$Python = '.\.venv\Scripts\python.exe'
$BuildRoot = Join-Path (Get-Location).Path ("build/windows-" + [guid]::NewGuid().ToString('N'))
$Bundle = Join-Path $BuildRoot 'dist/StorySearch'
$Exe = Join-Path $Bundle 'StorySearch.exe'
if (!(Test-Path -LiteralPath frontend/dist/index.html)) { throw '请先构建网页' }
& $Python -m PyInstaller StorySearch.spec --distpath "$BuildRoot/dist" --workpath "$BuildRoot/work"
if ($LASTEXITCODE -ne 0) { throw '打包失败' }
& $Exe --self-test
if ($LASTEXITCODE -ne 0) { throw '程序自检失败' }
```

[打包配置](../StorySearch.spec) 收集网页、元数据、向量扩展与许可文件。`SELF_TEST_OK` 表示网页入口、版本元数据、SQLite FTS5、向量扩展和后端加载均通过自检。程序默认不含剧情，用户可在首次运行时安装数据包。

### 随程序附带剧情（可选）

用已核对来源的标准 ZIP 初始化新目录。只复制指针和本次快照，避免把日常使用的密钥、配置、历史任务和反馈打进压缩包。

```powershell
$DataPackage = (Resolve-Path -LiteralPath 'C:\Downloads\hsr-data-snapshot.zip').Path
Get-FileHash -LiteralPath $DataPackage -Algorithm SHA256
@'
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil
import sys
from backend.runtime import Runtime

package, bundle = map(Path, sys.argv[1:])
target = bundle / "data"
if target.exists() or not (bundle / "StorySearch.exe").is_file():
    raise SystemExit("Expected a fresh StorySearch bundle")
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    service = Runtime(root / "data", "local")
    try:
        snapshot = service.install_package(package, root / "unpacked")
        relative = Path("snapshots") / snapshot
        shutil.copytree(service.root / relative, target / relative)
        shutil.copy2(service.root / "current.json", target / "current.json")
    finally:
        service.close()
'@ | & $Python - "$DataPackage" "$Bundle"
if ($LASTEXITCODE -ne 0) { throw '安装数据包失败' }
```

### 压缩与验收

```powershell
$Zip = Join-Path $BuildRoot 'StorySearch-Windows-x64.zip'
Compress-Archive -LiteralPath $Bundle -DestinationPath $Zip -ErrorAction Stop
Get-FileHash -LiteralPath $Zip -Algorithm SHA256
Expand-Archive -LiteralPath $Zip -DestinationPath "$BuildRoot/verify" -ErrorAction Stop
$Verify = Join-Path $BuildRoot 'verify/StorySearch/StorySearch.exe'
& $Verify --self-test
if ($LASTEXITCODE -ne 0) { throw '解压副本自检失败' }
& $Verify --data-dir "$BuildRoot/verify/StorySearch/data"
```

用解压副本验证启动、导入、搜索、上下文和重启。记录源码版本、数据来源、ZIP 哈希及实际验证结果。分发时保留整个 `StorySearch` 目录（含 `_internal`），并遵循[许可](../LICENSE)和[第三方声明](../THIRD_PARTY_NOTICES.md)。

## 常见问题

| 现象 | 检查 |
| --- | --- |
| 本地会话失效或端口被占用 | 重新启动并使用自动打开的页面。默认端口被占用时启动器会改用空闲端口 |
| 启动后没有剧情 | 检查 `--data-dir`、`HSR_DATA_DIR` 和默认 `data` 目录，按此优先级查找 `current.json` 和对应快照 |
| 关键词正常，描述搜索不可用 | 核对索引完整性、模型参数、密钥和自定义接口的跨域设置 |
| 双击闪退或扩展加载失败 | 在 PowerShell 执行 `.\StorySearch.exe --self-test`，检查 `_internal`、Python 架构和打包日志 |
