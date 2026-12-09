# Changelog

所有版本更新记录，格式参考 [Keep a Changelog](https://keepachangelog.com/)。

---

## [0.9.2] - 2026-12-09 — 下载限流退避 + yt-dlp fallback 真正可用

> 起因：0.9.1 首次真实执行 `tests/acceptance.py`，`M3 只下视频` 与 `F1 全流程` 失败（视频流 HTTP 403）。定位为 B 站瞬时限流，但暴露出两个真缺陷。

### 修复
- **限流退避从秒级改为指数级**：403 / 412 / 429 / 567 现在按 **15s → 45s → 90s** 等待（原来 2s/4s/6s，三次重试全撞在同一个限流窗口内）。常量放在 `core/bili_http.py`（`RATE_LIMIT_STATUS` / `RATE_LIMIT_DELAYS`），主脚本引用。
- **退避耗尽后必定尝试 yt-dlp fallback**：原实现只在「异常」分支才 fallback，状态码全部不符时直接返回 False，设计中的保险丝实际上不起作用。现在循环结束后统一转 fallback。
- **响应对象正确释放**：失败/限流分支先 `close()` 再重试，避免连接泄漏。
- **yt-dlp 变为核心依赖**：`requirements-core.txt` 新增 `yt-dlp>=2025.1.1`。此前它只作为「外部可选工具」写在注释里，实际未安装，fallback 是断的。

### 新增测试
- `tests/pipeline/test_download_backoff.py`：3 个离线用例——限流走 15/45 秒退避后成功、三次限流耗尽转 yt-dlp、非限流状态码仍走短退避。

### 验证记录
- `tests/acceptance.py`（联网，实际下载）：**15 通过 / 0 失败 / 0 跳过**，耗时 266s（修复前 892s，且 13/2）。
- 修复前的两个失败 `M3 只下视频` / `F1 全流程` 已转 PASS；`I1` 随之恢复。
- yt-dlp fallback 函数级验证：修复前 `HTTP 567 ... Giving up after 10 retries`；修复后 70.1 MB 成功下载。

### 测试
- `pytest tests/pipeline`：**180 passed**（原 177 + 新增 3）。
- `tests/acceptance.py`（联网）：见下方验证记录。

---

## [0.9.1] - 2026-12-09 — 清理两处小债（路径展开唯一化 / 删除死引用）

### 修复
- **路径展开只剩一份实现**：`_expand` 原本在 `core/config.py` 与 `core/exe.py` 各一份（逐字相同）。现统一到 `core/paths.py` 的 `expand_path()`，两处改为 import，保留 `_expand` 别名以兼容旧调用点。
  - 业务影响：`~/`、`%ENV%/`、相对路径的展开规则不会再出现「同一份配置、两处理解不同」的隐惠。
- **删除从未使用的 `ThreadPoolExecutor` 引用**（import 1 次、使用 0 次）。
  - 业务影响：不再让人误以为下载支持并发；`download.max_concurrent` 配置的「调大不生效」已在文档注明。

### 文档
- `SKILL.md` 自测章节新增硬规则：**发布/交付前必须跑一次 `tests/acceptance.py`（联网）**，并说明为什么离线测试不够、以及 `--skip-network` 的用途。

### 测试
- `pytest tests/pipeline`：177 passed。
- `tests/smoke.py`：18 通过 / 0 失败。
- 额外抽查：`core.config._expand`、`core.exe._expand` 与 `core.paths.expand_path` 为同一对象；`~/`、`%TEMP%/` 展开行为正常。

---

## [0.9.0] - 2026-12-09 — 阶段三：拆出底层模块（对外 API 不变）

单文件主脚本 4762 行 → **3642 行**（-23.5%），底层能力拆为 4 个模块：

| 新模块 | 行数 | 职责 |
|---|---|---|
| `core/config.py` | 755 | 配置加载/解析/写回、迷你 YAML 解析器、`init_config` / `config-get/set` |
| `core/exe.py` | 145 | 外部可执行探测（`find_executable` / `ensure_on_path`），全仓唯一实现 |
| `core/llm.py` | 232 | 提示词生成、LLM 端点构建与调用、错误友好化 |
| `core/bili_http.py` | 170 | 依赖守卫、`_http_get`、接口数据归一化（pages/season/日期/分P 参数） |

### 改动
- 均为**搬运式重构**：函数签名、默认值、报错文案、端点顺序、超时、重试次数全部不变。
- 主脚本保留同名 re-export（含下划线私有名），`tests/` 与 `scripts/` 的引用**一行未改**。
- `core/llm.call_llm` 为纯函数，实例状态（`last_llm_error`）仍留在类里，通过回调写出，行为与旧实现一致。
- 消除上一轮遗留的可执行探测副本重复，`find_executable` 全仓现在**只有 1 份**。

### 新增测试
- `tests/pipeline/test_config_module.py`、`test_llm_module.py`、`test_bili_http_module.py`：守护 re-export 一致性与「不反向依赖主脚本」。

### 测试
- `pytest tests/pipeline`：**177 passed**（0.8.0 时 167）。
- `tests/smoke.py`：18 通过 / 0 失败。

> 未拆的部分：类方法（下载/B站业务 API）与 CLI 层（`build_parser` / `cmd_*`）仍在主脚本内，属于下一阶段可选项。

---

## [0.8.0] - 2026-12-08 — 交付复用硬化（阶段一 + 阶段二）

### 修复（阶段一）
- **任务认领原子化（T-1）**：`get_next_job` 改为单条 `UPDATE ... RETURNING` 一次完成「选中 + 置为 running」，SQLite < 3.35 时退回 `BEGIN IMMEDIATE` 事务。`process_queue` 删除重复的「标记运行中」二次写。
  - 影响：两个 worker（cron `--queue-one-shot` 与手动 `--process-queue`）并发时不再重复处理同一条任务，避免重复下载 / 重复转写 / 重复调 LLM。
- **路径超长（T-2）**：`core/paths.py` 的 `safe_dirname` 由不截断改为截断到 40 字（`SEASON_LIMIT`）；`artifact_path` / `part_path` 建目录失败不再静默吞掉，打印目录与异常；完整路径超过 255 时告警。
- **子进程中文乱码（T-3）**：新增 `_decode_subprocess_output()`，yt-dlp / ffmpeg 合并 / 提取音频三处改为先取 bytes，再按「系统编码 → UTF-8 → GBK」解码。以前强制 UTF-8 导致中文报错全变乱码。

### 改动（阶段二，交付复用）
- `SKILL.md` 的 `description` 从 773 字节压到 **152 字节**（规则上限 160）；触发词移到正文首段，不再因超长被截断而“装了不触发”。
- `INSTALL.md`：版本号与日期更新到 0.8.0 / 2026-12-08；修正重复的章节编号（2.2 → 2.3）；Python 要求改为 3.10+（实测 3.12）；补充 `venv/` 与 `python-env.txt` 绑定本机、拿到别人的包需删除重建的说明；「分享给朋友」章节补上必须先删的本机专属内容清单。

### 新增
- `tests/pipeline/test_reliability.py`：5 个回归用例（原子认领不重复、空队列返回 None、长博主名截断、长路径不超 260、GBK 输出不乱码）。

### 测试
- `pytest tests/pipeline`：167 passed / 0 failed（原 162 + 新增 5）。
- `tests/smoke.py`：18 通过 / 0 失败。

---

## [0.7.4] - 2026-12-08 — 可靠性修复（队列分流 / SQLite 并发 / 子进程超时）

### 修复
- **队列不再把「需要用户介入」当临时失败重试**（`scripts/bilibili_knowledge_base.py` `process_queue`）：
  - 失败分支现在读取 `_last_pipeline_result` 的 `error_code` / `needs_user`。
  - `cookie_expired` / `rate_limited`（`NEEDS_USER_CODES`）→ 任务置 `needs_user`，**不 sleep、不增加 retry_count**，避免在已被风控时重复打接口。
  - `video_not_found` 等（`FATAL_CODES`）→ 直接 `permanent_failed`，不再白等 390 秒。
  - 只有真正的临时失败才走原有 3 次退避重试。
  - 每轮处理前复位 `_last_pipeline_result`，避免读到上一个任务的残留结果。
- **SQLite 并发写不再静默失败**：
  - `core/store.py` 的 `_connect()` 改为 `timeout=30` + `PRAGMA journal_mode=WAL` + `PRAGMA busy_timeout=30000`。
  - 主脚本新增 `_connect_db()` 统一连接入口，队列/任务表相关 11 处调用点全部改用它（`get_next_job`、`process_queue` 三处、`get_queue_status`、`retry_failed_jobs`、`enqueue_video`、`preview_retry_failed`、`_ensure_video_row`、`check_creator_updates`、`_season_fill_candidates`）。
  - `update_video` / `update_part` / `ensure_part_row` / `sync_video_status` 的 `except sqlite3.Error` 增加中文告警日志，返回值契约不变。
- **ffmpeg 子进程不会再无限挂起**：`_merge_with_ffmpeg` 与 `extract_audio` 的 `subprocess.run` 加 `timeout=1800`，并新增 `subprocess.TimeoutExpired` 处理（打印文件名与超时秒数，分别返回 `False` / `None`）。
- 删除 `process_queue` 中计算后从未被使用的 `timeout` 变量，原处留注释说明超时已下沉到各函数。

### 新增
- `tests/pipeline/test_queue_retry.py`：3 个队列回归用例（needs_user 不重试 / 致命错误不重试 / 临时错误才重试）。此前队列重试分支零覆盖，159 个既有用例无法拦截上述缺陷。

### 测试
- `pytest tests/pipeline`：162 passed / 0 failed（原 159 + 新增 3）。
- `tests/smoke.py`：18 通过 / 0 失败。

---

## [0.7.3] - 2026-11-30 — 补 QClaw 期演进史

### 新增
- `docs/04-QClaw期演进史.md`：2026-04 ~ 2026-11 的形成过程（CP 拆分 → CP Python 重写 → 2026-11-19 并入本 skill）、
  6 条仍然有效的设计决策（状态机只做展示、已存在即跳过、CP 失败不自动转 Whisper、NULL vs 空串语义、多存储目录、审计看汇总对明细），
  4 条踩坑教训（跨 skill subprocess 接口断链、建表漏字段、可移植化四原则、cwd 解析相对路径）。
- `SKILL.md`「架构优化点」增加指向该文档的入口。

### 改动
- 无代码改动；仅文档与版本号。

---

## [0.7.2] - 2026-11-23 — 合集（播放合集）支持

两个需求：**能下载整个合集**、**订阅时按合集分文件夹并整包补齐**。

### 新增
- **合集下载**：直接传合集链接即可整包处理
  - 支持 `space.bilibili.com/<mid>/channel/collectiondetail?sid=xxx`
  - 支持 `bilibili.com/list/<mid>?sid=xxx`
  - 支持 `medialist/play/<mid>?business=space_collection&business_id=xxx`
  - 合集列表走 `x/polymer/web-space/seasons_archives_list`，自动翻页（30/页），
    **mid 可省略**，合集链接里没 mid 也能取
- **`--season-all`**：传入的 BV 属于某个合集时，顺带把整个合集处理一遍。
  默认仍只处理这一个视频——一个 BV 突然拉 29 个视频太意外
- **产物按合集分文件夹**：`<博主>/<合集名>/<标题_BV>.mp4`，
  多 P 视频仍是 `<博主>/<合集名>/<标题_BV>/<标题_BV>_P2.mp4`。
  开关 `file_layout.organize_by_season`（默认开）
- **订阅整包补齐**：`--check-updates` 发现新视频属于合集时，把该合集里
  还没入队/没处理过的视频一起入队（开关 `fill_season`，默认开）。
  已在 `processing_jobs` 里的（跑过、跑挂、正在跑）一律跳过
- `videos` 新增 `season_id` / `season_title`：**NULL = 还没查过，空串 = 查过但没有合集**。
  这个区分是必要的，否则每个视频每次运行都要多打一次详情接口
- 合集级 JSON：`input_type=season`，带 `total / processed / success_count /
  failed_count / videos[]`；`check-updates` 增加 `season_filled_total`

### 修复
- **字幕归档漏了合集层**：下载/总结的路径由主脚本算（带合集层），
  字幕归档由 `core/pipeline.py` 自己拼（没带），导致同一个视频的四类产物分家。
  实测发现后统一到 `core.store.season_dir_for()` 一处解析
- **`--limit` 默认 20 会截断合集**：29 集的合集只处理前 20 个且没有任何提示。
  现在 `--limit` 默认不设值：博主仍是 20，合集默认全部

### 变更
- `--limit` 的帮助文案区分两种语义（博主=爬多少，合集=最多处理前几个）
- 合集名自动去掉 `合集·` 前缀，目录名超过 40 字截断（避免 Windows 路径过长）
- 合集内视频的文件名仍用**视频自己的标题**，不用合集的 EP 标题（`S1-0 引言…`）

---

## [0.7.1] - 2026-11-23 — 分P 产物带标题（可读性收尾）

修 0.7.0 遗留下来的「文件认不出是谁」问题：多 P 产物叫 `P2.mp4`，数据库里
`video_parts.title` 一直是空，磁盘上一排 P2、P3 完全看不出是哪一集。

### 修复
- **分P 文件名带上视频标题**：`P2.mp4` → `{标题前20字}_{BV}_P2.mp4`，
  文字稿/总结/音频同理（`..._P2_raw.md` / `..._P2.md`）。老名字仍会被探测识别，
  **不迁移也不会重下**，改名纯粹是为了「看得出是哪个视频的哪一集」
- **`artifact_path` 自动建父目录**：产物现在可能落在 `博主/标题_BV/` 这种原本
  不存在的层级，ffmpeg 不会自己建目录，漏了会静默失败（临时文件留下、成品没生成）。
  这是实测踩到的真 bug，三个写盘点都补了空路径保护
- **`video_parts` 记下分P 标题与 cid**：以前只写 P 序号，事后没人知道 P3 是哪集
- **视频级状态会被收敛**：分P 只写 `video_parts` 时，`videos.status` 会永远停在
  `pending`——一个 18 P 全做完的视频在库里看着像"还没处理"。现在每跑完一 P 就按
  各 P 实际结果汇总一次（`needs_user` > 未完成 > `completed`），`processing_type`
  也一并汇总（各 P 一致取该值，混合过记 `full`）

### 新增
- **`scripts/migrate_part_titles.py`**：把 0.7.0 的 `P{n}.*` 老产物改成新命名，
  并补全 `title` / `cid`。支持 `--dry-run`（只看会改什么）、`--no-rename`
  （只补数据库），改名前自动备份数据库，目标已存在时绝不覆盖
  _（一次性迁移工具，已从 skill 移除；老命名仍被探测识别，不迁移也能用。见 MIGRATION.md）_
- 日志与 JSON 里带出分P 标题：`处理结果: 标题 BV… P2(1-为什么AI智能体需要记忆)`
- `parts[]` 每项新增 `title`

### 变更
- **文档清理**：`SKILL.md` / `CONFIG_GUIDE.md` / `MIGRATION.md` / `ARCHITECTURE.md`
  里所有「调用 bilibili-content-processor」的残留说明全部移除。实测中曾出现流程跳过
  本 skill 直接去调那个已被删除的外部技能的情况，根因就是文档还在教这条路
- JSON 契约里 `source` 的取值从 `content-processor` 改为 `engine`

---

## [0.7.0] - 2026-11-22 — 合并字幕引擎 + 分P 支持

把原先独立的 `bilibili-content-processor` 整包并入本 skill（`engine/`），
从此取字幕不再依赖外部技能；同时补上分P（多 P 视频）与订阅增量两个硬需求。

### 新增
- **`core/paths.py`：路径与文件名的唯一来源**。`safe_title` 原来散在 5 处、
  各写各的截断长度，探测侧又按模板重新拼一遍模式，两边一旦不一致就会
  「明明下过却又下一遍」。现在命名、目录、探测模式全部从这里出
- **产物统一命名**：`{标题前20字}_{BV}.mp4` / `_raw.md` / `.md`，任何产物都能
  一眼看出是哪个视频。**探测同时认老命名**（`{BV}_raw.md` 等），升级后已有产物
  不会被判成缺失重跑
- **博主目录分层**：订阅与新产物可按 UP 主名再分一层，开关 `file_layout.organize_by_creator`
  （默认开）。单视频与订阅走同一套规则——否则同一个视频会在两个地方各存一份
- **分P 支持**：
  - 引擎侧 `get_video_info(bvid, page)` 按 P 取 `cid`/时长/分P标题，字幕按 cid 抓
  - 新增 `video_parts` 表（`bvid + page` 为主键），每 P 一行；`knowledge_entries`
    增加 `page` 列
  - 每 P 独立走完五步，各自一份文字稿/总结/条目，互不覆盖
  - `--pages 1,3-5` 可只跑指定分P；默认全跑
  - JSON 输出 `pages_total` / `pages_ok` / `parts[]`
- **订阅增量**：`--since YYYY-MM-DD`（含当天）与 `--after-bvid BV号`（严格在其之后），
  两者同时给时取更严的那个；日期格式不对直接报错，不静默忽略

### 变更
- 字幕引擎改为进程内调用（`core/engine_bridge.py`），不再依赖
  `BILIKB_CP_DIR` / `BILIKB_SKILLS_DIR` 两个环境变量
- JSON 契约新增 `title` 字段；`source` 取值表：`existing` / `engine` / `whisper` / `none`

---

## [0.6.4] - 2026-10-11 — 视频发现双逻辑（主/备自动切换）

修复"博主视频发现"被 B 站风控单点卡死的问题。原先只走 `bilibili_api` 的 WBI 签名
接口，一旦该接口被 WAF 拦 412，本轮该博主就完全发现不到新视频，只能等下个周期。

### 新增
- **`get_creator_videos` 改为"主逻辑 + 备选逻辑"前后备选**：
  - **主逻辑**：`bilibili_api` 的 `User.get_videos`（WBI 签名，官方结构化接口），
    绝大多数博主走这条
  - **备选逻辑**：新增 `_get_creator_videos_direct`，直连非 WBI 接口
    `x/space/arc/search`（urllib + cookies，20s 超时）。实战中在主逻辑被 412
    拦截时，该接口仍能正常返回视频列表
  - 主逻辑**异常 / 超时 / 返回空**时自动换备选；任一逻辑成功即返回
  - 两条都失败才按 `3s → 6s → 12s` 指数退避重试（最多 3 次），最终返回空列表
- 两条逻辑返回的视频字典结构完全一致（`bvid` / `title` / `description` /
  `publish_time` / `duration` / `view_count` / `uid` / `author`），下游入队无差别
- 关键路径带 `[主逻辑]` / `[备选arc/search]` 前缀日志，便于判断实际走的是哪条路

### 说明
- 本次只影响"发现"这一步，**未改动**队列、字幕、下载等既有逻辑
- 备选逻辑仅用标准库 `urllib`，不新增任何依赖

---

## [0.6.3] - 2026-10-10 — 环境引导加固（镜像回退 + torch 复用）

这一版只动 `scripts/run.py`（引导器），不影响业务逻辑，目标是让"装环境"这一步
在**网络受限**和**已有 CUDA torch** 的机器上都能一次成功。

### 新增
- **pip 镜像源回退链**：`run.py` 装依赖时不再死磕单一源。顺序为
  `BILIKB_PIP_INDEX`（环境变量覆盖）→ 用户 pip 配置 → 内置回退列表
  （官方 PyPI / 阿里云 / 腾讯云）。前一个源失败自动换下一个，
  成功时打印 `installed via <url>` 便于排查
- **`--reuse-system-packages`**：显式要求复用系统解释器里已装的包
- **`--install-ml` 自动找 torch**：若当前基础解释器没有 torch，
  会自动在常见位置搜索"装了 torch 的解释器"（`find_python_with_torch`），
  找到就地复用，避免重复下载数 GB 的 CUDA 轮子

### 修复
- **基础解释器本身在 venv 目录内会被误删**：rebuild venv 时若 `base_python`
  指向 venv 自己，会把自己删掉。现已加守卫，自动回退到 `sys.executable`
- **venv 与基础解释器大版本不一致时无法复用二进制包**：例如 venv 是
  Python 3.13（cp313）而系统 torch 是 cp312，二进制包**不能跨版本共享**，
  强行复用会 `ImportError`。现在检测到版本不一致时改为直接使用基础解释器，
  并把该路径记入 `python-env.txt`，后续调用统一走它
- **`ensure_venv` 在可复用时仍触发重建**：旧逻辑一旦版本不匹配就重建 venv，
  而重建要删掉上千个文件（会被安全删除策略拦下）。现在优先尝试
  `.pth` 桥接（`_bridge_system_packages`），成功即不再重建

---

## [0.6.2] - 2026-10-10 — 冒烟测试 + 失败任务重试

### 新增
- **`tests/smoke.py` 冒烟测试**：19 个用例，覆盖 YAML 解析（两条路径）、标量序列化、
  配置读写往返、建库建表、入队去重、失败任务重试、字幕归档、退出码契约、
  `--dry-run` 无副作用、依赖缺失提示等。
  **全程使用临时目录**，不碰真实配置与数据；纯标准库，不联网也能跑：
  `python tests/smoke.py`（`-v` 打印断言，`-k 关键字` 过滤）
- **`--retry-failed` / `--retry-limit`**：把队列中 `permanent_failed` 的任务重置为
  `pending`（清空 `retry_count` / `error_message` / 时间字段），使其重新可被处理。
  可跟 BV 号限定范围，配合 `--dry-run` 只预览不改库

### 修复
- **FFmpeg 装好了却探测不到**（重要）：winget 安装的实际层级是
  `WinGet\Packages\<包名>\<ffmpeg-版本>\bin\ffmpeg.exe`（两层），
  而探测只匹配一层，也没覆盖 winget 建的 `WinGet\Links` shim 目录，
  导致 `winget install Gyan.FFmpeg` 之后 `--doctor` 仍报"未找到 ffmpeg"
- **`--queue-status` 的 `failed` 漏统计 `permanent_failed`**：队列里明明躺着 12 条
  永久失败任务，却显示 `failed=0`。现在 `failed` 计入两者，并额外暴露
  `permanent_failed` 字段
- **CRLF 配置文件写回时丢失 `\r`**：`--config-set` 在 CRLF 文件上会把被改的那一行
  变成 LF，造成同一文件换行风格混杂
- **`run.py --print-python` 输出不纯净**：该参数承诺"只输出解释器路径供 agent 解析"，
  但 bootstrap 失败时会往 stdout 混入多行日志。现在细节改走 stderr，stdout 恒为一行

---

## [0.6.1] - 2026-10-10 — 全量回归测试后的修复

对 v0.6.0 做了一轮命令级实测（环境自检、配置读写、入队、检查更新、队列处理、
URL 解析、退出码、数据完整性），修掉测出的 5 个问题。

### 修复
- **`--config-set` 会吞掉行尾注释**（重要）：形如
  `download_dir: null        # 视频下载目录` 的行，写入新值后注释消失。
  原因是替换正则只捕获到 `#` 之前的整段。现在把行尾空格与注释一起保留，
  嵌套键（如 `download.max_concurrent`）同样适用
- **`--config-set` / `--init-config` 会改写整个文件的换行符**（重要）：
  在 Windows 上写回后，原本 LF 的文件会整份变成 CRLF，
  导致 git diff 显示全文件变更。现在用 `newline=""` 读写，沿用原文件换行风格
- **`--config-set` 给所有字符串加引号**：`whisper_model: base` 被写成
  `whisper_model: 'base'`，与手写模板风格不一致、反复修改越来越乱。
  现在只在**确有必要**时加引号（YAML 指示符开头、含 `: ` 或 ` #`、
  会被隐式解析成布尔/数字的字面量）；路径类值仍恒加引号以求稳

### 改进
- **缺少 `bilibili_api` 时的提示不可执行**：只说
  `No module named 'bilibili_api'`，用户不知道要装什么。现已改用 `require()`
  给出 `pip install bilibili-api-python`
- **`--check-updates` 把"检查失败"说成"没有发现新视频"**：依赖缺失或接口限流时
  一个视频都抓不到，却回报"没有发现新视频"，用户会误以为博主真的没更新。
  现在会区分两种情况并在输出中体现：
  - 人读输出：单独列出检查失败的博主
  - JSON 输出：新增 `checked_ok` 字段（`false` 表示结果不可信）与 `errors` 数组

### 文档
- `SKILL.md`「已知限制」第 4 条不再写死本机数据量（原写"原有 171 条视频"），
  改为对升级场景的通用描述
- `INSTALL.md` / `MIGRATION.md` 的示例命令统一改为 `scripts/run.py`
  （原先直接调 `bilibili_knowledge_base.py`，会跳过自动建环境这一步）；
  示例 UID 换为占位符 `123456`
- `SKILL.md` 中 agent 参考代码改用 `scripts/run.py --json`

---

## [0.6.0] - 2026-10-10 — YAML 配置 + 对话式安装

面向「由 AI 在对话中完成安装与配置」的改造。详见 [README.md](README.md) 与
[SKILL.md](SKILL.md#首次使用ai-引导式初始化)。

### 新增
- **配置改为 YAML**：`config.yaml` / `config.example.yaml`，中文注释与配置项写在一起。
  旧的 `config.json` 仍可继续读取（自动兼容），同目录下 YAML 优先
- **内置极简 YAML 解析器**：未安装 PyYAML 的机器也能正常读取配置；
  装了 PyYAML 时自动优先使用（两条路径均已验证）
- **`scripts/run.py` 自举入口**：自动选择/创建 `venv`、自动安装 `requirements-core.txt`、
  自动转发命令与退出码。AI 与用户均只需一条命令
  - `--install-ml` 安装语音转写依赖；`--print-python` 输出解释器路径；
    `--no-bootstrap` 跳过环境准备
  - 能识别"从别的机器拷来的坏 venv"（探活失败自动重建）
- **`--config-get` / `--config-set`**：让 AI 安全地逐项读写配置，不必手写 YAML；
  写入时保留原文件注释，支持自动类型识别与密钥脱敏
- **`--print-template`**：输出带中文注释的配置模板原文
- `requirements` 拆分的 install 说明确移到 `README.md` / `INSTALL.md`

### 修复
- **`--subtitle-only` 字幕通道失效**（重要）：`bilibili-content-processor` 自 v1.0.0 起
  已从 Node 重构为纯 Python，`process.js` 被移除，导致字幕通道完全不可用。
  现在会自动探测 CP 形态并选用正确入口：`scripts/run.cmd|run.sh` >
  `python -m bilibili_processor` > 旧版 `node process.js`；
  结果按 CP 的 JSON 契约判断（`ok` / `result.success`），不再解析 emoji 与中文关键字
- **Windows 路径序列化产生非法 YAML 转义**：`normpath` 后的 `D:\我的B站库`
  用双引号包裹会让 PyYAML 直接报错。改为统一正斜杠 + 单引号
- `requirements-*.txt` 改为 ASCII-only：中文 Windows 下 pip 用 GBK 解码
  requirements 文件，中文注释会导致 pip 崩溃
- `--doctor` 中"未找到 config.json"的提示文案更新为 config.yaml

### 适配
- 对齐 WorkBuddy skill 规范（`name` / `description` / `user-invocable` / `version`），
  已实测安装于 `<skills 目录>/bilibili-knowledge-base` 并可用
- `python-env.txt` 改为运行时由 `run.py` 自动生成，不再预置（避免带入本机路径）

---

## [0.5.0] - 2026-10-09 — 跨环境迁移优化

面向「从 QClaw/OpenClaw 迁移到其他 OpenClaw 类产品或新机器」的专项改造。
详见 [MIGRATION.md](MIGRATION.md)。

### 新增
- **`--doctor` 环境自检**：一次性报告 Python/平台、配置文件位置、data_root 可写性、
  ffmpeg/yt-dlp/node/CP 探测结果、可选依赖、cookies 剩余有效期、数据库状态，
  并把问题区分为「阻断问题」与「警告」两类
- **`--json` 结构化输出**：stdout 输出纯净 JSON + 退出码（0 成功 / 1 失败），
  agent 层无需再从 stderr grep `error_type`
- **`--init-config`**：派生脱敏的 `config.yaml`（完整保留中文注释，`--force` 覆盖）
- **`--dry-run`**：只打印生效配置与将执行的操作，不下载不写库
- **`--no-log-file`**：关闭日志双写
- **全量环境变量支持**：任何字段都可用 `BILIKB_*` 覆盖；新增 `OPENAI_API_KEY` /
  `MINIMAX_API_KEY` / `DEEPSEEK_API_KEY` / `MOONSHOT_API_KEY` 通用别名
- **密钥脱敏**：`--doctor` 中 API Key 显示为 `sk-c********7z9E`
- **日志双写**：终端 + `<data_root>/logs/YYYY-MM-DD.log`，便于排查 cron 任务
- 新增 `ffmpeg_path` / `yt_dlp_path` / `node_path` 三个外部工具配置项
- 新增 `requirements-core.txt`（<5MB）与 `requirements-ml.txt`（~800MB）依赖分级
- 新增 `setup.sh` / `setup.ps1` 一键安装脚本、`MIGRATION.md` 迁移指南、`.gitignore`

### 修复（可移植性）
- **顶层 `import whisper` 导致无 ML 依赖环境全线崩溃** —— 改为按需延迟导入，
  `whisper`/`torch`/`requests`/`bilibili_api` 仅在真正使用时加载，
  缺失时返回可执行的安装提示而非 ImportError
- 移除硬编码 `C:\Users\<user>\AppData\...\Python39\Scripts\yt-dlp.exe`
- 移除硬编码 `C:\Users\<user>\.qclaw\...` 与 `~/.qclaw/...` 产品专属 skill 路径，
  改为相对 skill 目录自动探测兄弟 skill
- FFmpeg 探测覆盖 macOS（`/opt/homebrew/bin`）与 Linux（`/usr/bin` 等），
  此前仅覆盖 Windows Winget
- yt-dlp 新增 `python -m yt_dlp` 回退（pip 装到 venv 时 `which` 常找不到）
- **Windows 中文环境 GBK 编码导致 `UnicodeEncodeError` 静默失败** —— 启动即强制 UTF-8
- **`config.json` 不存在时 `file_config` 未定义触发 NameError** —— 默认值完整声明 + 安全降级
- `data_root` 默认从「当前工作目录」改为用户数据目录，
  修复旧版在 skill 安装目录生成 0 字节 `bilibili_kb.db` 的污染问题
- 修复 `main()` 内局部 `import sys` 遮蔽全局 `sys` 导致的 `UnboundLocalError`
- `main()` 现在返回退出码，`__main__` 使用 `sys.exit()`

### 变更（破坏性）
- `data_root` 默认值由 `os.getcwd()` 改为用户数据目录。
  若依赖旧的 CWD 行为，请在 `config.json` 显式指定 `data_root`
- `main()` 返回值语义变化（0=成功 / 1=失败），cron 可直接用退出码判断

### 向后兼容
- 所有原有命令行参数与 `config.json` 字段保持不变，旧配置文件可直接继续使用

---

## [0.4.2] - 2026-08-28

### 修复
- `parse_bilibili_url()` 不识别裸 BV 号（如 `BV1oX876REZK`），`--subtitle-only/--download-only BV号` 直接报"无法识别的输入格式"。已增加裸 BV 号正则识别（`^BV[A-Za-z0-9]{10}$`），与 SKILL.md 声明的"视频URL/BV号"输入格式一致

---

## [0.4.1] - 2026-08-28

### 新增
- **yt-dlp 自动 fallback**：`_download_file` 重试耗尽或停滞检测（180s 进度 < 50%）时，自动调用 yt-dlp（带 cookies + 断点续传）下载，绕过 B 站 412 限流/CDN 断连
- 新增 `_download_with_ytdlp()` 方法：按 mode（video/audio/full）选流，产物扩展名修正，yt-dlp 路径自动探测（PATH + 常见安装位置）

### 代码改动（bilibili_knowledge_base.py）
- `_download_file()`：签名增加 `fallback_url`、`fallback_mode` 参数；新增停滞检测逻辑
- `download_video()` / `download_audio_stream()`：三处 `_download_file` 调用点接入 fallback_url（`https://www.bilibili.com/video/{bvid}`）

### 测试
- audio fallback / full fallback / `_download_file` 坏 URL 自动切换 3 项集成测试通过
- E2E：`process_single_video` download_only 全链路通过（下载→合并→DASH 音频→标记状态）

---

## [0.4.0] - 2026-08-27

### 新增
- **队列 per-job 输出目录**：新增 `--output-root` 参数，入队时可指定该任务的输出根目录
- **队列 per-job 处理模式**：`processing_jobs` 表新增 `process_mode` 字段，入队时根据 `--download-only` / `--subtitle-only` 自动记录

### 数据库迁移
- `videos` 表新增 `processing_type TEXT DEFAULT 'none'`、`subtitle_source TEXT DEFAULT 'none'`（已通过 ALTER TABLE 补建）
- `processing_jobs` 表新增 `process_mode TEXT DEFAULT 'full'`、`output_root TEXT DEFAULT NULL`

### 代码改动（bilibili_knowledge_base.py）
- `init_database()`：建表语句增加 4 列
- `enqueue_video()`：签名增加 `process_mode`、`output_root` 参数
- `get_next_job()`：SELECT 和返回值增加 `process_mode`、`output_root`
- `process_queue()`：取到 job 后动态覆盖 `self.config` 所有子目录路径，finally 块恢复原始 config
- `main()`：增加 `--output-root` 参数；`--enqueue` 时自动根据 `--download-only` / `--subtitle-only` 推算 `process_mode`

---

## [0.3.0] - 2026-08-27

### 新增

- **`processing_type` 字段**（`videos` 表）：记录视频处理类型，支持 `none` / `download_only` / `subtitle_only` / `full`，实现二次处理支持
- **`subtitle_source` 字段**（`videos` 表）：记录字幕来源，支持 `none` / `cp` / `whisper` / `manual`
- **`--subtitle-only` 已有字幕时自动跳过**：重复调用不再重复处理，直接返回 `source=existing`
- **`--download-only` 已有视频时自动跳过**：幂等设计，重复调用安全
- **全流程 `process_single_video` 支持 existence check**：视频/音频/字幕/总结文件已存在时对应步骤自动跳过
- **Agent 层 CP 失败处理说明**：SKILL.md 新增 `error_type` 决策表，指导 agent 判断是否询问用户转 Whisper

### 改动

- **`--subtitle-only` 成功时写数据库**：`processing_type='subtitle_only'`, `subtitle_source='cp'`
- **`--download-only` 成功后写数据库**：`processing_type='download_only'`
- **`process_single_video` 重构**：新增 8 个辅助方法（`_get_processing_type` / `_set_processing_type` / `_set_subtitle_source` / `_video_exists` / `_audio_exists` / `_transcript_exists` / `_summary_exists` / `_get_audio_path` / `_update_paths`），支持幂等二次处理

### 数据库迁移

- `videos` 表新增 `processing_type TEXT DEFAULT 'none'`
- `videos` 表新增 `subtitle_source TEXT DEFAULT 'none'`
- 迁移脚本：`~/.qclaw/files/scripts/skill_db_migrate.py`

---

## [0.2.0] - 2026-06-14

### 新增

- 完整视频下载 → 音频提取 → Whisper 转写 → LLM 总结全流程
- `config.json` 配置文件支持（`data_root` / `cookies_file` / `whisper_model` 等）
- `BilibiliKnowledgeBase` 类封装，CLI + Python API 双接口
- 数据库 `videos` / `creators` / `knowledge_entries` / `processing_jobs` 四表结构
- `BilibiliKnowledgeBase` 支持多 agent 共享配置（通过 `--config` 指定配置文件）
- B站 WBI 签名认证支持
- 412 限流指数退避重试
- Whisper 音频提取超时保护

### 已知问题

- `processing_jobs` 表列名 `job_id` 与代码中 `id` 不一致（实际列名是 `id`）
