# 描述找 CG

打开星轨档案，选「描述找 CG」，输入角色、画面细节或有顺序的动作，也可以只按角色、版本或剧情筛选直接浏览。按原片分组，每页最多返回 24 段素材，每组展示最相关的截图，可展开另外两个时间点或打开「关键帧时间轴」浏览附近镜头。点截图放大，用「复制文件名」「复制时间」「复制素材信息」回素材库定位。时间戳对应代表帧，动作范围表示首尾证据帧之间的区间。页面不提供原片播放或下载。

- 搜「丹恒」可匹配带形态标注的丹恒。搜「饮月」时匹配该形态的镜头优先，角色筛选也支持常见形态简称与外号。
- 公开只读 MCP 额外提供 `search_cg`（支持按画面/角色/版本检索及按 `mission_id` 从剧情反查，无访客密钥及向量时按关键词检索）、`get_cg_context`（查看指定时间前后镜头描述）、`get_cg_frames`（分页读取帧列表或用 `image_key` 精确取帧，传 `include_images=true` 可附带最多 2 张原生 WebP 截图）、`get_cg_story`（查看截图关联的剧情上下文）。
- 「查看剧情」在视频编号和任务归属唯一且当前快照可核对原句时显示：
  - 整段字幕与剧情库完全一致、且截图落在单条字幕内时，直接定位到对应字幕句。
  - 其余已确认归属的镜头（包括无字幕 CG、字幕间隙帧或字幕未逐句对齐的片段），会沿着任务脚本里的视频播放位置回退到所属任务的最近前后对白或字幕起点，并提示「跳至 CG 所在的剧情上下文」。
  - 点击后可返回原搜索位置；无法唯一确认归属的镜头（如角色/时装展示、合集或多任务重复播放片段）不显示按钮，但仍可搜到。
- 参考图、抽帧缓存、原始标注、原片路径与密钥留在维护端。CG 包含经审核的缩略图、文件名、时间、描述、角色、对应字幕、剧情定位和索引。只在获得相应素材使用授权的范围内分发。
- 「离线建库」指预生成索引。标注时，登录的 Antigravity CLI 会处理入选截图、候选角色参考图和任务提示。建向量时，当前嵌入服务处理描述文本。搜索时只需要查询文本向量，不再调用 Neon。密钥和请求路径遵循[语义搜索设置](build-guide.md#使用现有索引)。无可用密钥或模型不兼容时，退回关键词检索。

## MCP 搜索与额度

剧情和 CG 都用同一个 Streamable HTTP 连接。搜索栏下方的「✦ AI 接入」提供两种配置模式：默认「省事配置」可在用户本机已填硅基流动密钥时自动带入请求头 `X-HSR-Embedding-Key` 一键发给信任的 AI 配好（页面预览默认脱敏，本站不长期保存密钥）；同时保留「手动填密钥（最安全）」模式，提示词与模板绝不含真实密钥，由用户在客户端配置或安全输入框中自行填写。不支持 MCP 的助手会按 `llms.txt` 调用公开 HTTP 接口；站点的 `mcp-guide` 同时提供手动配置示例。

- `search_story` 和 `search_cg` 的 `mode=auto` 优先使用真实 `query_vector`，再使用本次请求的 `X-HSR-Embedding-Key`（兼容 `X-Embedding-Key`，仅传一个）。使用 HTTPS 和客户端的受保护配置，不要把密钥放在工具参数、聊天、网址或版本库中。本站会接收该请求头，向量服务固定为硅基流动。只想给本站向量时请在客户端完成向量化。
- `mode=text`、空描述筛选及无凭据查询不请求向量。访客密钥调用失败或索引不可用时返回关键词结果。以 `search_mode` 和 `notice` 为准。向量错误会返回参数错误。沿用查询、凭据、会话、快照和 CG 版本翻页可复用内存中的向量，最多 64 项、有效期 5 分钟。
- 公开匿名 HTTP 检索和 MCP 均不使用站长密钥。MCP 始终按匿名访客处理，即使附带管理员 Cookie。管理端和本地版仍可用自己配置的服务密钥。部署后如需验证代理转发，请用测试访客凭据确认两种工具返回 hybrid，勿将请求头写入代理日志。

## 维护端准备

在仓库根目录的 PowerShell 中执行。需准备已导入的剧情快照、匹配的游戏数据源、FFmpeg 和 ffprobe。生成新标注时使用已登录且可选择 `gemini-4-neon-medium` 的 `agy`。本轮使用现有 BAAI/bge-m3 1024 维配置。订阅用量由反重力管理，命令失败时会停止。嵌入服务单独计量，维护端和搜索端共用每日调用限制。

~~~powershell
$py = '.\.venv\Scripts\python.exe'
$tool = 'scripts/data_tools.py'
$work = 'data/cg/work'
$videos = '<本地 CG 原片目录>'
$source = 'data/maintenance/4.8-release-1d1c113/source'
$pilot = "$work/pilot.json"
$run = 'data/maintenance/cg-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
~~~

已有验收库可直接使用。重新扫描会更新工作目录下的全库清单。扫描只读原片，按内容哈希合并重复文件。抽帧、关联、标注和建库命令都应指定所选清单，**省略 `--inventory` 会使用完整扫描结果**。

~~~powershell
& $py $tool cg scan --source $videos
& $py $tool cg references
~~~

`pilot.json` 是从 `scan.json` 选出的完整记录数组。本次在本机保留了 10 条样片清单、`pilot-context.json` 和 `pilot-queries.json`。新环境可按选定的文件名生成独立样片清单。游戏数据源应包含 `ExcelOutput/VideoConfig.json`。参考图来自[官方角色页](https://sr.mihoyo.com/main?nav=character)，缓存头像和立绘，每批最多用五张候选参考图。

~~~powershell
& $py $tool cg --inventory $pilot extract --source $videos --workers 4
& $py $tool cg --inventory $pilot audit-frames
& $py $tool cg --inventory $pilot link --source $source
& $py $tool cg --inventory $pilot describe --context "$work/pilot-context.json" --batch-size 12 --cached-only
~~~

- `extract` 支持 `--workers 1..8` 并行抽帧，并按内容哈希复用缓存；全库抽帧完成后可用 `audit-frames` 离线核查所有时间戳、JPEG/WebP 完整性和字幕结构，确认无误后再投入标注额度。
- 标注按时间排列，每批重叠两帧。换机位后可依据相同主体和物件关联连续动作。当前不能保证覆盖未抽到的瞬间或跨越多个批次的长动作。
- `--context` 可省略，此时使用关联阶段提取的候选信息。传入的 JSON 以视频内容哈希为键，值如 `{"names":["风堇","白厄"],"mission":"任务名"}`。候选只帮助辨认角色，不参与剧情跳转判定。
- `--cached-only` 只合并并校验已完成的批次。需要补标时，核对清单、上下文和模型后移除此参数。请求按模型、提示、结构和图像内容缓存，失败后可重跑。无效标注保留为 `*.review.json`。请勿同时处理同一个视频。
- 模型、维度、前缀和向量签名必须与剧情索引兼容。相同描述的向量从 `text-vectors.sqlite` 复用。只测关键词时可在 `index` 和 `evaluate` 命令末尾都加 `--lexical`。

## 验收

~~~powershell
& $py $tool --report "$run/build.json" cg --inventory $pilot index --output "$run/candidate"
& $py $tool cg audit --candidate "$run/candidate"
& $py $tool --report "$run/quality.json" cg evaluate --candidate "$run/candidate" --queries "$work/pilot-queries.json"
~~~

每一步确认退出码为 0 再继续。报告和候选目录不会覆盖已有文件。验收题由查看样片的人独立编写，每题包含 `query`、`category`、`video_id`、`start_ms`、`end_ms`（盲测集还可附带 `keys` 以按真实关键帧区间计算距离）。评估报告除精确区间前五命中 `top5` 外，按镜头级验收标准统计 `clip.near5`（前 5 条内落在目标附近 10 秒）、`clip.near10`（前 10 条内落在目标附近 10 秒）和 `clip.video20`（前 20 条内找到目标 CG），目标阈值分别为 65% / 75% / 85%，并要求所有预设剧情定位均可核验。另计第一组第一图命中数。增加视频后要再次验收。

## 本地安装与回退

仅操作本机的 `data/cg`。候选、压缩包、安装目录、当前指针彼此独立，安装后需要显式切换。以下命令不会发布到服务器。

~~~powershell
& $py $tool cg package --candidate "$run/candidate" --output "$run/cg.zip"
& $py $tool cg install --archive "$run/cg.zip"
$revision = (Get-Content "$run/build.json" -Raw | ConvertFrom-Json).revision
& $py $tool cg activate --revision $revision
& $py launcher.py
~~~

需要回退时执行 `& $py $tool cg rollback` 并刷新页面。首次启用没有上一版时，回退会关闭 CG 索引。更换剧情快照后，失效的关联将隐藏，可重新执行关联、建库和验收。

## Muse 离线交接与验收

使用独立目录交换 ZIP。默认位置为 `data/cg/work/muse-exchange`，不主动联网。仅在确认共享范围后才把 `--exchange` 指向同步盘的专用子目录。不要同步整个项目、data、剧情数据库或账户配置。同步盘应保证需要处理的文件在本机可读。

~~~powershell
$py = ".\.venv\Scripts\python.exe"
$tool = "scripts/data_tools.py"
$exchange = "data/cg/work/muse-exchange"
& $py $tool cg muse-pack --exchange $exchange --limit 1
& $py $tool cg muse-collect --exchange $exchange
~~~

- 默认仅打包尚无本地标注和批次缓存、当前目录未排队、未生成待验收副本的素材。指定 `--video-id` 可复测已有视频，`--context` 可传按视频编号组织的提示文件，`--extra 阿兰` 可重复指定候选。手动切换交换目录前先核对另一端待处理任务。
- 每条 CG 一个输入 ZIP。只将 inbox 中的 ZIP 交给 Muse，按包内 README 顺序标注并回查，结果写入 outbox。以 manifest.json 指定的结果名去重，已交付的任务不重复领取。输入与回执使用一致的任务标识，回执用于发现错包，不能证明标注正确。旧版两轮实验包不含回执，无法直接投入新队列。
- 回收默认扫描一次。加 `--watch-seconds 3600` 可在当前终端内每 15 秒检查一次变化，持续一小时，未创建后台计划任务。遇到同步未完成、文件缺失、帧号异常或回执不匹配，保留原包供下次重新扫描。
- 本地 `work/muse/<任务编号>/<结果摘要>/` 中保存原始分批 raw.json、合并稿 candidate.json 和 review.json。重叠帧先取第一份，人物冲突进入复核，完全相同的动作去重。复核需结合原图确认身份与跨镜头动作。结果修订后按内容保留新版本。此流程不会覆盖 labels.json、请求向量、建正式索引或上线。
- 新增物体别名在重新构建候选索引时进入全文检索和向量输入。原画面描述保留原文。

### Dropbox 插件交接

1. Codex 只查 `/hsr-cg-annotation/inbox` 与 `/hsr-cg-annotation/outbox` 的直接子项。按名称和大小对照本地待发 ZIP，避免重复派发。浏览器登录和插件可用性分别检查。未取得插件访问时不要把空清单当成云端无文件。
2. 按任务编号在 CG 旁聊派发。Muse 先查 outbox，已存在同号结果就跳过。中断时在项目工作目录续跑。只按明确指定的编号取包和回传，不动主聊或全局任务。若连接器要求写入审批，在原任务上完成后继续，避免重做标注。
3. 两目录各调用一次 list_folder，recursive=false，有分页时合并全部页。使用 inbox 和 outbox 两个键，各自保存 entries 与 has_more=false。每项只保留 name、object_type、path_display、file.size。将这份快照存放在本机 `data/cg/work/muse/dropbox-list.json`，不保留下载链接和凭据。
4. 使用下方命令核对。awaiting_result 表示云端有输入，download 表示结果待下载。将同号结果通过连接器临时下载到本地 outbox，核对文件名和大小，禁止覆盖不同内容。运行收集命令后再核对状态。pending_review 表示当前本地 ZIP 的内容摘要与已通过校验的版本一致，仍需人工验收。云端文件的同名同大小比较不能证明内容一致，修订时需重新取回核对。
5. 只在本次任务中执行以上步骤。快照不会自行更新，watch 只监测本地文件变化。插件不会因安装而自动运行后台任务。

~~~powershell
& $py $tool cg muse-status --cloud-list data/cg/work/muse/dropbox-list.json
& $py $tool cg muse-collect
& $py $tool cg muse-status --cloud-list data/cg/work/muse/dropbox-list.json
~~~

### 限定批次无人值守测试

每轮使用本地独立目录保存 jobs.json 和 report.json。jobs.json 是打包结果数组，每条需要 task_id、video_id、filename、frames。以本地白名单为准，禁止从云端追加编号。Muse 在项目旁聊按一次性定时任务串行领取，每条成功后立即回传，已有结果跳过。定时任务必须设置截止时间，禁止扩大到正式库。

本地执行 `.\.venv\Scripts\python.exe -X utf8 -m backend.cg_muse_run data/cg/work/muse/trial-05` 即可重建本轮报告。下载时在该命令后加 `--receive TASK SIZE HASH`，参数分别为清单中的编号、插件返回的字节数和 Dropbox 内容摘要。临时地址只通过隐藏输入提供，不写入命令行或快照。逐包串行执行，下载后校验内容摘要、回执、输入帧和标注结构。相同编号不同内容需单独复核，禁止覆盖旧结果。

本地报告中的 received 统计通过结构检查并生成候选稿的任务。它不表示已经验收视觉质量。回收过程不触发向量生成和上线。设备端定时检查依赖 Codex 运行、Dropbox 可用和本地项目可访问。
