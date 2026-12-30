# 剧情数据维护

日常导入见 [README](../README.md#本地运行)。要更新上游数据、修复归属或发布到服务器时，先生成独立候选库，与目标实例的当前快照比较。**不要直接修改正在使用的 `story.db`。**

| 目标 | 从这里开始 |
| --- | --- |
| 为剧情 CG 建索引、验证截图与跳转 | [CG 样片维护](cg-search.md) |
| 核对当前数据、准备基线 | [准备工作目录](#准备工作目录) |
| 更新剧情、修复漏句或分支 | [从固定提交重建](#从固定提交重建) |
| 只补版本、改排序或标注出处 | [局部修复](#局部修复) |
| 核验差异、更新索引 | [验收候选](#验收候选) |
| 发布、恢复旧数据 | [启用与回滚](#启用与回滚) |

## 准备工作目录

按 [README](../README.md#本地运行) 安装开发依赖。在仓库根目录的同一 PowerShell 会话执行以下命令。`$Data` 应指向待维护实例的数据目录。远程实例可使用对应快照的一致副本。

```powershell
$Python = '.\.venv\Scripts\python.exe'
$Data = Join-Path (Get-Location).Path 'data'
$Case = Join-Path (Get-Location).Path ("data/maintenance/" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Case -ErrorAction Stop | Out-Null
$Candidate = Join-Path $Case 'candidate.db'
$Baseline = $null
if (Test-Path -LiteralPath "$Data/current.json") {
    $Current = Get-Content -LiteralPath "$Data/current.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    $Baseline = (Resolve-Path -LiteralPath "$Data/snapshots/$($Current.snapshot)/story.db" -ErrorAction Stop).Path
    & $Python scripts/data_tools.py --report "$Case/baseline.json" audit --database "$Baseline"
    if ($LASTEXITCODE -ne 0) { throw '请检查基线报告' }
}
```

`--report` 放在子命令前。报告、候选库和导出包需使用新路径。命令退出码非零时先看错误和已生成的报告，重试时换一个工作目录或文件名。只检查当前数据时到这里即可。

## 从固定提交重建

默认读取 [TurnBasedGameData](https://github.com/DimbreathBot/TurnBasedGameData) 的最新提交。复现历史问题时，在 `upstream` 后加 `--commit` 和完整 40 位 SHA。先核对仓库、提交标题和目标版本，再按记录的 SHA 下载。

```powershell
& $Python scripts/data_tools.py --report "$Case/upstream.json" upstream
if ($LASTEXITCODE -ne 0) { throw '获取来源失败' }
$Upstream = Get-Content -LiteralPath "$Case/upstream.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$Upstream
```

`game_version` 表示这份数据覆盖的游戏版本。标题无法识别时可留空，手工补填需同时提供 HTTPS 依据 `game_version_source`。任务首次开放版本需逐项核验。

```powershell
$Source = Join-Path $Case 'source'
$Url = "https://codeload.github.com/$($Upstream.repository)/zip/$($Upstream.commit)"
Invoke-WebRequest -Uri $Url -OutFile "$Case/source.zip" -ErrorAction Stop
Get-FileHash -LiteralPath "$Case/source.zip" -Algorithm SHA256
Expand-Archive -LiteralPath "$Case/source.zip" -DestinationPath $Source -ErrorAction Stop
```

已有同一提交的解压目录时，可直接将 `$Source` 指向该目录。确认 `Config` 和 `Story` 中有剧情脚本，`ExcelOutput` 中有 `MainMission.json` 和 `TalkSentenceConfig.json`，`TextMap` 中有 `TextMapCHS.json` 或 `TextMapMainCHS.json`。

```powershell
$Options = @()
if ($Baseline) { $Options = @('--baseline', $Baseline) }
& $Python scripts/data_tools.py --report "$Case/build.json" build --source "$Source" --output "$Candidate" --provenance "$Case/upstream.json" @Options
if ($LASTEXITCODE -ne 0) { throw '请检查构建报告' }
```

`build` 已执行原始数据预检、计算输入指纹并审计新库。提供基线时，报告还包含 `comparison`。只做预检可用 `inspect-source --source "$Source"`。新库已有全文索引，向量索引需另外构建。

### 动画字幕缺失时的处理

优先使用 `VideoConfig.json` 指向的原始字幕文件。文件缺失时，导入器按完整路径和 VideoID 查询 [字幕映射](../backend/resources/video_captions.json)，从当前中文文本表依次取回每条原文。全部存在且以换行拼接后的 UTF-8 内容通过 SHA-256 校验才补录。

检查构建报告中 `source_quality_audit.caption_stats` 的回退数量和警告。原文件和映射都不存在时计入 `missing_caption_file`。有映射但视频编号不符、原文缺失或整段校验失败时计入 `fallback_mismatch`，整段跳过。4.7 互动演出 Act105470317 通过面板和三个视频编号识别，在脚本中无法唯一定位时报告 `qte_unrecognized`。两类警告都可在 `caption_issues` 中查到脚本和原因。若上游改文案，先重新核对整段，再更新映射。

4.7 基线为 `2c8a218502ebfccaf6e01675b0bdf6948d723bbb`。标为 `srt` 的记录按本地简中轨时间码排列，保留原文中的性别变量、注音和双语换行。第五章 Act170 的第八句在文本表中排在末尾，需按视频移回第八位。标为 `textmap` 的六组没有原片，第三章 Act131、151、331、401、411 根据相邻旧版字幕与重演脚本交叉核对，保留 Act401 的新增注音。第五章 Act230 位于 Act210 和 Act240 之间，任务 1054210 的 G37 顺序为演出 11、12、99。以上六组仅恢复文本，拿到原片后应复核顺序。

补录后按任务脚本核对首尾句、跨脚本排序和分支。战斗引用需从 StageWin 追到 StageBgTalk 和对应 BattlePlayVideo。第五章 Act111 与 Act115 分别出现在 `LimaoNewsPost.json` 的广告和动画宣传帖中，Act3040 属于短信视频 150421，SkinShow 1141501 为换装展示。这四组不插入任务。有简中原片的三组保留映射，缺原片且无任务触发的 Act115 只保留候选文本。具体核验材料保存在本地 `data/maintenance/2026-12-13-cg-audit`。

## 局部修复

以下操作按问题选用。读取基线的命令需要已有快照。

| 问题 | 核对和处理 |
| --- | --- |
| 漏句、错任务或错分支 | 从原文、台词 ID、完整脚本路径和任务触发关系确定归属。核对同名任务、复用对白、配音和过场字幕。修复 `backend/data.py` 后用相同来源重建，并在 `tests/test_data.py` 加最小回归样本 |
| 跨版本场景混入旧任务 | 在 `backend/resources/scene_contexts.json` 记录证据、路径和脚本 SHA-256，再重建。指向已有任务时核对名称、地区和版本 |
| 同一句有多个出处 | 在 `backend/resources/dialogue_origins.json` 记录脚本路径、台词 ID 和各处引用。仅更新出处无需重建索引 |
| 阅读顺序错误 | 检查 `backend/mission_order.py`。`update-order --database "$Candidate" --source "$Source"` 会原地写入排序表，只在候选库或 SQLite 备份副本上执行，来源可用原始目录或 ZIP |
| 缺少首次版本 | 核对任务 ID、名称、章节、地区和类型，以及 [BWIKI](https://wiki.biligame.com/sr/) 或其他可追溯依据。独立场景按专属对白首次出现的版本记录，共用台词不能单独定年。证据不足保留 `unknown` |

仅补版本时，先更新 `backend/resources/mission_versions.json`。`scripts/sync_versions.py` 默认写回该文件。试同步时可先复制现有文件并指定 `--output`，让同步工具保留身份仍匹配的人工证据。`--offline` 只读取本地缓存。

```powershell
$Metadata = Join-Path $Case 'versions.json'
Copy-Item -LiteralPath backend/resources/mission_versions.json -Destination $Metadata -ErrorAction Stop
& $Python scripts/sync_versions.py --database "$Baseline" --output "$Metadata" --offline
if ($LASTEXITCODE -ne 0) { throw '版本同步失败' }
```

审阅差异后，用已核验的元数据生成副本。只填身份一致且版本未知的任务，保留已有标注与索引。修正已核验的错误版本时需更正来源并重建，或通过后台手工标注。

```powershell
& $Python scripts/data_tools.py --report "$Case/repair.json" repair-metadata --database "$Baseline" --metadata "$Metadata" --output "$Candidate"
if ($LASTEXITCODE -ne 0) { throw '版本修复失败' }
```

## 验收候选

新建库可直接查看构建报告。局部修复、重排或补索引后，重新审计并比较。

```powershell
& $Python scripts/data_tools.py --report "$Case/audit.json" audit --database "$Candidate"
if ($LASTEXITCODE -ne 0) { throw '候选审计失败' }
if ($Baseline) {
    & $Python scripts/data_tools.py --report "$Case/comparison.json" compare --baseline "$Baseline" --candidate "$Candidate"
    if ($LASTEXITCODE -ne 0) { throw '候选比较失败' }
}
```

| 报告字段 | 怎么判断 |
| --- | --- |
| `errors`、`warnings` | 先解决完整性、关联或索引错误。逐项解释警告。刚重建时 `no_vector_index` 表示尚未生成语义索引 |
| `missing_sentence_ids`、`missing_sentences_by_mission` | 定位全库消失的旧台词。行 ID 受脚本位置影响，重排后还要核对台词 ID |
| `changed_lines`、`sentence_mission_changes` | 区分正文、说话人、分支变化和单纯改归属。后一项只比较两库中均有唯一归属的台词 |
| `unknown_missions`、`source_quality_audit.zero_line_timeline_missions` | 核对版本依据及有演出却没有对白的任务，避免重复补录 |
| `reusable_chunks`、`embedding.complete` | 前者只统计输入哈希匹配的块。实际复用还取决于旧向量、缓存和模型参数，后者用于核对索引覆盖 |

用目标场景验证关键词搜索、命中跳转、前后文、玩家选项和版本筛选。改动公共解析规则时，另抽查其他版本的相似场景。语义检索需使用真实查询向量验证。

## 启用与回滚

```powershell
& $Python scripts/data_tools.py --report "$Case/package.json" package --database "$Candidate" --output "$Case/hsr-data-candidate.zip"
if ($LASTEXITCODE -ne 0) { throw '打包失败' }
```

- **本地试用**　运行 `& $Python launcher.py --data-dir "$Case/preview"`，在「管理 → 数据与更新」安装标准包。确认后再向目标实例安装。需要语义搜索时，按[索引指南](build-guide.md#本地重建索引)补齐并导出含索引的数据包。
- **统一后台**　上传标准包生成候选，核对线上基线与差异。需要补索引时先确认模型、缓存和预计调用量。基线变化后重新生成候选。明确接受仅关键词检索时才选择跳过索引。
- **发布后**　核对活动快照、索引及同一组搜索和阅读结果。将来源 SHA、下载哈希、代码提交、解析器修订、差异报告、抽查结果及前后快照编号保存在本次维护目录。

`current.json` 中的 `snapshot` 指向当前库，`previous` 指向上一版。后台任务进入「正在提交数据」后无法暂停或取消。已启用的数据可通过「恢复上一份快照」切回。保留旧快照供原分享链接访问。

保存手工版本标注时会复制数据库，需预留一份副本的空间。标注随 `mission_overrides` 一起写入指针，回滚快照后仍保留，未来导入会重新应用。如需撤销标注，请单独更正。备份时保存指针、相关快照和旧实例的 `mission-overrides.json`。
