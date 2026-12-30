# 星轨档案 · StarRail Story Archive

[在线检索](https://jahsehxx.dpdns.org/tools/hsr/) · [剧情目录](https://jahsehxx.dpdns.org/tools/hsr/browse/) · [MCP 接入](https://jahsehxx.dpdns.org/tools/hsr/mcp-guide) · [本地运行](#本地运行) · [Docker 自托管](docs/build-guide.md#docker-自托管) · [数据维护](docs/data-maintenance.md)

检索《崩坏：星穹铁道》的中文剧情和台词。点击结果可跳到原句，查看前后对白、切换玩家选项，或分享当前分支。

## 怎么找剧情

| 你记得什么 | 选择 | 试着输入 |
| --- | --- | --- |
| 原句、任务名或角色外号 | 精准关键词 | `老杨`、`三月七 星穹列车` |
| 人物和情节 | 描述找剧情 | `流萤带开拓者逛游乐园` |
| CG 画面或连续动作 | [描述找 CG](docs/cg-search.md) | `风堇举起白金方盒`、`姬子先闭眼再抬头` |
| 想随便读一段 | 随机剧情 | 可先选世界、版本、任务类型或角色 |

「描述找剧情」需要语义索引和可用密钥。「描述找 CG」需要独立的 CG 数据包，复用现有语义密钥，语义不可用时可按关键词匹配。使用前请了解[密钥保存位置与请求方式](docs/build-guide.md#使用现有索引)。

- **筛选**　角色条件匹配整个片段，命中台词可能由同场其他人说出。搜索完整任务名可从「同名任务直达」进入。
- **版本**　按任务首次开放或场景组首次出现的版本筛选。后续追加的单句可能更晚，缺少依据的条目显示「待核实」。
- **收藏与分享**　收藏保存在当前浏览器。分享链接包含快照和台词定位信息，接收方需要能访问对应快照。
- **目录与 AI 接入**　在线版提供按世界、版本、任务类型和角色生成的[剧情目录](https://jahsehxx.dpdns.org/tools/hsr/browse/)与自动同步的网站地图；同时开放免密钥只读 [AI 检索接口](https://jahsehxx.dpdns.org/tools/hsr/llms.txt)与 [MCP 服务](https://jahsehxx.dpdns.org/tools/hsr/mcp-guide)。

### AI 如何接入

支持远程 MCP 的客户端可添加站点下的 `/mcp`（Streamable HTTP，保留站点路径前缀），也可直接点击搜索栏下方的「✦ AI 接入」复制接入提示词发给 AI：支持 MCP 会自动配置 MCP，不支持 MCP 会改用公开网页 API。只想让 AI 浏览资料时，可发给它站点的 `llms.txt`。

当前源码中，`search_story` 和 `search_cg` 默认免密钥可用；推荐在配置 MCP 时一并带上个人硅基流动密钥（请求头 `X-HSR-Embedding-Key`，HTTPS 传输、本站不长期保存）以开启混合语义搜索（尤其是按画面找 CG）。弹窗默认提供「省事配置」（自动带入本机浏览器保存的密钥，仅发给信任的 AI 客户端），并保留不含密钥的「手动填密钥（最安全）」模式，也支持调用方自带 `query_vector`。未提供凭据或调用失败时不使用站长额度。参阅[接入与额度说明](docs/cg-search.md#mcp-搜索与额度)。

## 本地运行

Windows 开发环境使用 Python 3.12 和 Node.js 24。在仓库根目录打开 PowerShell，首次运行先安装依赖并构建网页。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
npm --prefix frontend ci
npm --prefix frontend run build
```

以后启动只需执行下面的命令。启动器会在本机打开带一次性登录令牌的浏览器页面，按 Ctrl+C 停止服务。

```powershell
.\.venv\Scripts\python.exe launcher.py
```

首次启动时，打开「管理 → 数据与更新」，选择一种数据来源。

| 数据来源 | 操作 |
| --- | --- |
| [社区原始数据](https://github.com/DimbreathBot/TurnBasedGameData) | 导入包含 `Config`、`ExcelOutput`、`Story`、`TextMap` 的目录或 ZIP，也可以从社区仓库拉取 |
| 已有数据包 | 如已有通过本工具导出的 `hsr-data-*.zip`，可在「预处理数据包」中直接安装恢复 |

原始数据导入时，如果已配置嵌入模型和密钥，程序会自动发送剧情片段并计算缺失向量，可能产生费用。只用关键词搜索时可先留空密钥。

Windows 便携版已停止主动维护。离线使用可按[构建指南](docs/build-guide.md#windows-打包)自行打包。

## 开发与验证

| 修改范围 | 主要入口 | 针对性检查 |
| --- | --- | --- |
| 剧情导入、任务排序 | `backend/data.py`、`backend/mission_order.py` | `tests/test_data.py`、`tests/test_data_tools.py` |
| 检索与随机剧情 | `backend/search.py`、`backend/app.py` | `tests/test_public_search.py`、`tests/test_random.py` |
| CG 标注、索引与检索 | `scripts/data_tools.py cg`、`backend/cg_search.py`、`frontend/src/CgResults.tsx` | `tests/test_cg_*.py`、`frontend/tests/cg.test.ts`、[样片验收](docs/cg-search.md#验收) |
| 剧情目录、AI 接口与 MCP | `backend/public_ai.py`、`backend/public_index.py`、`backend/public_mcp.py` | `tests/test_ai_friendly.py`、`tests/test_public_index.py`、`tests/test_public_mcp.py` |
| 快照、候选发布和索引 | `backend/runtime.py` | `tests/test_runtime.py`、`tests/test_candidates.py`、`tests/test_portability.py` |
| 阅读器、分支和分享 | `frontend/src/Reader.tsx`、`frontend/src/story.ts` | `frontend/tests/story.test.ts`、`frontend/tests/route.test.ts` |

```powershell
.\.venv\Scripts\python.exe -m pytest -q
npm --prefix frontend test
npm --prefix frontend run typecheck
```

可在 `pytest -q` 后指定测试文件。修改网页后运行 `npm --prefix frontend run build` 更新 `frontend/dist`。涉及剧情时，用同一句台词验证搜索、定位、上下文和分支。

调整关键词搜索前后，可用同一个剧情库对比结果、顺序和台词定位。两次运行分别指定新的输出文件，第二次传入首次生成的基线。

```powershell
$snapshot = (Get-Content data/current.json -Raw -Encoding utf8 | ConvertFrom-Json).snapshot
$db = "data/snapshots/$snapshot/story.db"
.\.venv\Scripts\python.exe -m scripts.check_search $db --output data/search-before.json
.\.venv\Scripts\python.exe -m scripts.check_search $db --baseline data/search-before.json --output data/search-after.json
```

[构建与部署](docs/build-guide.md) · [更新剧情数据](docs/data-maintenance.md) · [管理后台与认证](docs/admin-security.md)

## 开源许可与声明

Copyright (C) 2026 JahsehXL。

- 本项目原创程序代码采用 **GNU Affero General Public License v3.0 (`AGPL-3.0-only`)** 授权，完整条款见许可文件。程序按“现状”提供，适用协议中的无担保与责任限制条款。[LICENSE](LICENSE)
- 第三方任务版本元数据、游戏文本、字体（Archivo，SIL Open Font License）与运行依赖的授权说明见第三方声明。原始剧情文本与游戏相关素材的著作权归米哈游（miHoYo / HoYoverse）及相关权利人所有。[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
