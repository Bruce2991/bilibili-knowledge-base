---
name: bilibili-knowledge-base
description: 自动构建 B 站视频个人知识库。输入 B 站视频链接/BV号/博主UID，自动下载视频或音频流、Whisper 语音转文字、LLM 生成结构化总结，存入 SQLite 知识库。支持 UP 主批量爬取与订阅更新、处理队列、yt-dlp 断点续传 fallback、412 限流退避。跨平台可移植（Windows/macOS/Linux），依赖按需加载，未装 torch/whisper 时下载与查询类命令仍可用。Use when 用户需要处理 B 站视频、下载 B 站视频/字幕、整理 B 站内容为笔记或知识库、订阅 B 站 UP 主更新、把视频转成文字稿。触发条件：B 站链接、BV 号、space.bilibili.com 主页、"下载这个视频"、"整理这个视频"、"提取字幕"、"订阅这个 UP 主"、"建知识库"等。
version: 0.7.3
---

# Bilibili Knowledge Base Skill

自动爬取 B 站视频，构建个人可搜索的知识库。支持由当前对话 LLM 直接生成总结，无需额外配置 API Key。

> ⚡ **所有命令统一走这个入口**（会自动建虚拟环境、装依赖）：
> `python scripts/run.py <命令>`
> 直接调用 `scripts/bilibili_knowledge_base.py` 也可以，但首次使用建议用 `run.py`。
>
> 📦 **字幕引擎已内置在本 skill 里**（`engine/`），取字幕、下载、转写、总结全部在本 skill 内完成。
> **不要调用 `bilibili-content-processor` 或任何其它外部技能**——它已整包并入本 skill 并被删除，
> 去调它只会得到"技能不存在"，或者把流程走成另一条路。

---

## 首次使用：AI 引导式初始化

**如果你是 AI助手，用户第一次使用本 skill，请按下面的流程走，不要让用户自己去敲命令。**

### 第 1 步：跑环境自检

```bash
python scripts/run.py --doctor --json
```

解析返回的 JSON：

| 字段 | 含义 | 你的动作 |
|------|------|----------|
| `ok` | 环境是否就绪 | `false` 时先看 `issues` |
| `issues` | **阻断问题**，不修不能用 | 逐条向用户说明并协助修复（最常见：缺 ffmpeg） |
| `warnings` | 不影响主流程 | 告知用户即可，不必阻塞 |
| `config.path` | 配置文件位置 | 为 `(未找到)` 走第 2 步 |
| `cookies.expires_in_days` | SESSDATA 剩余天数 | ≤3 天提醒重新导出；≤0 必须重新导出 |

> 自检**不会**修改任何东西，可安全重复执行。

### 第 2 步：生成配置文件

```bash
python scripts/run.py --init-config
```

这会在 skill 根目录生成 `config.yaml`，**完整保留中文注释**，用户只需填三项。
生成后告诉用户"配置文件已生成"，并直接问用户要填什么（见第 3 步）。

### 第 3 步：向用户收集必填项（对话进行）

用自然语言问用户，**不要让用户自己打开文件编辑**：

1. **数据存哪里？** —— 例如 `D:/B站知识库`。建议放在空间充足的盘。
2. **B 站 Cookies 文件在哪？** —— 用于获取 UP 主视频列表。
   用户还没有的话，说明获取方式：浏览器装插件 **"Get cookies.txt LOCALLY"** →
   登录 bilibili.com → 导出为 txt。**只下载单个视频时可以跳过这项。**
3. **要不要自动生成总结？** —— 需要 LLM API Key。
   - 要：问用户提供 Key，**建议用环境变量注入而非写进文件**
   - 不要：保持默认，脚本只生成 prompt 文件，由你（当前对话的 AI）来整理总结

### 第 4 步：写入配置（用 --config-set，不要让 AI 手写 YAML）

```bash
python scripts/run.py --config-set data_root="D:/B站知识库" cookies_file="D:/cookies/bili.txt"
python scripts/run.py --config-set keep_video=false whisper_model=base
```

- 支持的类型自动识别：`true/false` → 布尔，纯数字 → int/float，其余 → 字符串
- **会保留原文件的中文注释**，只改目标行
- 密钥推荐走环境变量，不落盘：`BILIKB_LLM_API_KEY`

修改后复核：

```bash
python scripts/run.py --config-get data_root
python scripts/run.py --doctor
```

### 第 5 步：正式使用

先用 `--dry-run` 确认参数无误，再实际执行。

---

## AI 使用约定（重要）

| 场景 | 推荐做法 |
|------|----------|
| 想读取/修改配置 | 用 `--config-get` / `--config-set`，**不要手写 YAML 文件** |
| 需要判断成功与否 | 加 `--json`，配合**退出码**（0 成功 / 1 失败） |
| 想确认将要做什么 | 加 `--dry-run`，不下载不写库 |
| 不知道缺什么依赖 | `--doctor --json` 的 `optional_deps[].hint` 有现成安装命令 |
| 判断 `--check-updates` 的结果 | 看 JSON 的 **`checked_ok`**：为 `false` 说明有博主没查成功（依赖缺失/限流），**不能当成"确实没更新"**，此时 `errors` 会列出是哪几位 |
| 不确定该怎么处理 | 见下方「交互规则」章节的确认流程 |

> 所有结构化命令（`--doctor` / `--config-get` / `--config-set` / `--dry-run`）
> 即使不加 `--json` 也输出 JSON，方便直接解析。

## 功能

- **多视频队列处理**：支持一次性输入多个视频链接，自动逐个处理
- **三种处理方式**：`--mode subtitle` 只取字幕 / `--mode video` 只下视频 / `--mode full` 字幕+总结（默认）
- **字幕优先**：先走官方字幕接口（内置引擎 `engine/`，进程内调用，不依赖任何外部技能）；只有「确实没字幕」才自动转写兜底。
  **Cookie 失效或限流不会偷偷转写**，而是停下来要你决定（换 Cookie / 延后 / 加 `--allow-guest`）
- **音频流模式**：支持 `--stream-type audio` 直接下载音频流，不下载视频，节省磁盘和带宽
- **单视频全流程**：输入视频链接/BV号，一键完成下载 → 提取音频 → 转文字 → LLM优化+总结 → 存储
- **UP主批量处理**：输入博主UID/主页，批量爬取该博主视频
- **合集（播放合集）批量处理**：输入合集链接（`collectiondetail?sid=xxx` / `list/<mid>?sid=xxx`）
  一次处理整个合集；传入合集里某个 BV 时，加 `--season-all` 才扩展成整个合集
- **订阅更新**：订阅博主，支持检查/处理分离，支持 cron 定时触发
- **订阅按合集补齐**：发现的新视频属于某个合集时，自动把该合集里还没处理过的视频一起入队
  （`fill_season: false` 可关）
- **处理队列**：发现新视频自动入队，队列处理支持 one-shot / drain 两种模式
- **超时预估**：根据视频时长估算 Whisper 处理时间，设置合理的超时保护
- **B站限流保护**：412 限流自动重试（指数退避），避免单次失败中断流程
- **yt-dlp 自动 fallback**：requests 下载重试耗尽或停滞（180s < 50%）时，自动切换 yt-dlp（带 cookies）继续下载，支持断点续传
- **文本优化**：自动添加标点、划分段落、修正识别错误
- **结构化总结**：生成核心观点、关键知识点、适合受众、推荐指数
- **节省空间**：默认处理完删除原视频，可通过参数控制保留
- **LLM 集成**：默认使用当前对话模型生成总结，也可配置 OpenAI API
- **二次处理支持**：数据库记录每个视频的处理类型（none / download_only / subtitle_only / full），已处理步骤自动跳过，同一视频可在 `subtitle_only` 状态下再下载视频

## 使用方式

### 交互规则

**整体流程**：
1. 获取用户需求后，必须先区分需求类型，完成确认后再执行
2. 优先判断：需求是处理**单视频/视频队列**，还是**爬取博主发布的视频**

#### 情况一：单视频 / 视频队列
需要做两方面确认：
1. **确认视频信息**（必须）：获取每个视频的信息，跟用户确认
   - 视频名称
   - 发布时间
   - 视频时长
   - 发布作者
2. **确认处理逻辑**：
   - 如果用户已明确（只下载 / 走完全流程 / 需要总结回复）：该部分确认跳过
   - 如果用户对处理需求未明确：增加确认，询问用户想要哪种处理方式

#### 情况二：爬取博主视频
需要分三步确认：
1. **确认任务类型**：判断是「新增博主爬取任务」，还是「增量更新已订阅博主」
2. **确认爬取要求**：跟用户确认
   - 排序方式：按最新时间 / 最多播放
   - 爬取视频数量：前 n 条
   - 关键词过滤：是否按关键词搜索筛选
3. **确认全部信息**：展示给用户确认
   - 博主基础信息：名称、粉丝数、发布视频总量
   - 任务信息：任务类型 + 爬取要求（排序、数量、关键词）
   - 额外展示：爬取任务的前十条视频名称

**输出总结**：
- 处理完成后必须输出任务总结：
  - 单个视频：返回视频基础信息 + 处理耗时 + 结果存储目录
  - 博主批量处理/订阅：返回实际处理视频数量 + 总耗时 + 存储目录

### 命令行使用

```bash
python scripts/run.py <输入...> [选项]

参数:
  input               B 站视频URL/BV号、博主UID或主页URL、合集链接（支持多个，队列逐个处理）
  --limit N           数量上限：博主=最多爬多少个（默认 20）；合集=最多处理前几个（默认全部）
  --season-all         输入的 BV 属于某个合集时，顺带把整个合集都处理一遍
                       （默认只处理这一个；直接传合集链接则总是整包处理）
  --check-updates      检查所有订阅博主的更新（新视频自动入队，不直接处理）
  --subscribe          订阅博主（仅对博主输入有效）
  --update-frequency SEC  订阅更新频率（秒），默认 86400 = 1天
  --mode M             处理方式：subtitle=只取字幕 / video=只下视频 / full=字幕+总结（默认）
                       订阅时指定会记为该博主的默认方式，后续新视频沿用
  --subtitle           等价于 --mode subtitle（简写）
  --video              等价于 --mode video（简写）
  --download-only      [兼容别名] 等价于 --mode video
  --subtitle-only      [兼容别名] 等价于 --mode subtitle
  --allow-guest        Cookie 失效时改用游客身份继续（默认停下来问用户）
  --stream-type        指定流类型：video=下载视频后提取音频(默认)，audio=直接下载音频流
  --output-summary     处理完成后直接输出总结内容（用于IM返回）
  --keep-video         处理完成后保留原视频文件（覆盖默认配置）
  --no-keep-video      处理完成后删除原视频文件（覆盖默认配置）
  --process-queue      处理队列中的所有待处理任务（drain 模式）
  --queue-one-shot     从队列取1个任务处理后退出（适合 cron 每次触发一个）
  --queue-status       查看当前队列状态
  --retry-failed       把队列中 permanent_failed 的任务重置为 pending（后面可跟 BV 号限定范围）
  --retry-limit N      --retry-failed 时最多重置多少个（默认 0 = 不限）
  --enqueue <BV号>     将指定 BV 号加入处理队列（可配合 --mode；不给则沿用该博主订阅方式）
  --output-root <路径>  指定该次入队的输出根目录（优先级高于配置文件）
  --uid <UID>          指定博主 UID（可重复，用于 --check-updates 过滤）
  --check-mode         检查模式：incremental=仅新于上次 / latest=最新N条 / recent=近N小时内（默认 recent）
  --check-limit N      每个博主最多检查的视频数（默认 0=不限，仅 latest/recent 有效）
  --check-hours N      recent 模式的时间窗口（小时，默认 24）
  --config <路径>      指定配置文件路径（默认按查找顺序自动定位 config.yaml）
  --data-root <路径>   覆盖数据存储根目录（优先级高于配置文件）
  --doctor             环境自检：检查 Python/FFmpeg/yt-dlp/node/依赖/cookies/数据库，输出阻断问题与警告
  --json               以 JSON 输出结果（供 agent 解析，配合退出码 0/1 判断成败）
  --init-config        生成一份可编辑的 config.yaml（完整保留中文注释；--force 覆盖已有）
  --print-template     输出带中文注释的配置模板原文，供 AI 直接参考
  --config-get [KEY]   读取配置（省略 KEY 输出全部），JSON 格式，密钥自动脱敏
  --config-set K=V     逐项写入配置（保留注释），如 data_root=D:/B站知识库 keep_video=true
  --dry-run            只打印生效配置与将要执行的操作，不下载不写库
  --no-log-file        不写日志文件（默认写入 <data_root>/logs/YYYY-MM-DD.log）
```

### 运维与排查命令

| 目的 | 命令 |
|------|------|
| 新机器环境自检 | `--doctor` |
| 生成配置文件 | `--init-config` |
| 读取某项配置 | `--config-get data_root` |
| 修改某项配置 | `--config-set data_root=D:/B站知识库` |
| 查看配置模板 | `--print-template` |
| 确认将要做什么 | `--dry-run` |
| 重试永久失败的任务 | `--retry-failed`（先加 `--dry-run` 预览会重置哪些） |
| 跑一遍自测 | `python tests/smoke.py`（隔离临时目录，不碰真实数据） |
| 给 agent / 脚本消费 | `--json`（stdout 是纯净 JSON，退出码 0=成功 1=失败） |

### 触发方式（多种）

| 方式 | 命令 | 说明 |
|------|------|------|
| 处理整个合集 | `python scripts/run.py "https://space.bilibili.com/UID/channel/collectiondetail?sid=SID"` | 按合集顺序逐个处理 |
| 从 BV 扩展到合集 | `python scripts/run.py <BV号> --season-all` | 该 BV 属于合集时才扩展，否则按单视频处理 |
| 只处理合集中前 N 个 | 加 `--limit N` | 顺着合集排序，不是按发布时间 |
| 手动订阅博主 | `--subscribe` | 添加博主到订阅列表 |
| 手动检查全量博主 | `--check-updates` | 快速发现新视频入队列 |
| 手动检查指定博主 | `--check-updates --uid 123456 --uid 789012` | 只检查指定博主 |
| 手动处理队列 | `--process-queue` | drain 模式处理所有 pending |
| 手动处理队列1个 | `--queue-one-shot` | 每次只处理 1 个任务 |
| 查看队列状态 | `--queue-status` | 查看 pending/running/completed/failed |
| OpenClaw cron | 定时调用 | 定时检查 + 处理队列 |

### 示例

```bash
# 处理单个视频（全流程）
python scripts/run.py https://www.bilibili.com/video/BV1xx411c7mD

# 多个视频，全流程处理完成后输出总结（可直接复制到IM）
python scripts/run.py BV1xx411c7mD BV2xx411c8mE --output-summary

# 多个视频，只下载不处理
python scripts/run.py https://www.bilibili.com/video/BV1xx411c7mD https://www.bilibili.com/video/BV2xx411c8mE --mode video

# 只获取字幕（走内置字幕引擎，已有字幕时自动跳过）
python scripts/run.py BV1xx411c7mD --mode subtitle

# 处理整个合集（链接里的 sid 就是合集号）
python scripts/run.py "https://space.bilibili.com/312249633/channel/collectiondetail?sid=8719249" --mode subtitle

# 从合集里的某个视频出发，扩展成整个合集
python scripts/run.py BV1TDGT6vEqC --season-all

# 合集里只处理前 5 个（顺着 UP 排的顺序）
python scripts/run.py "https://www.bilibili.com/list/312249633?sid=8719249" --limit 5

# 订阅博主，每天检查更新
python scripts/run.py https://space.bilibili.com/123456 --subscribe --update-frequency 86400

# 手动检查指定博主的新视频（不处理，只入队）
python scripts/run.py --check-updates --uid 123456

# 手动处理队列中的 1 个任务（适合 cron 每次触发）
python scripts/run.py --queue-one-shot

# 手动处理所有队列任务
python scripts/run.py --process-queue

# 查看队列状态
python scripts/run.py --queue-status

# 预览有哪些永久失败的任务（只读，不改数据）
python scripts/run.py --retry-failed --dry-run

# 重试全部永久失败的任务（重置为 pending，等下次队列处理）
python scripts/run.py --retry-failed

# 只重试指定的几个视频
python scripts/run.py --retry-failed BV1xx411c7mD BV2xx411c8mE

# 将指定视频加入处理队列（全流程，使用全局 data_root）
python scripts/run.py --enqueue BV1xx411c7mD

# 下载任务，存到指定目录
python scripts/run.py --enqueue BV1xx411c7mD --mode video --output-root "D:\\B站下载"

# 字幕任务，存到指定目录
python scripts/run.py --enqueue BV1xx411c7mD --mode subtitle --output-root "E:\\字幕工作区"
```

## 依赖安装

依赖按体积拆成两组，**按需安装**（新机器可先只装核心依赖）：

```bash
# 核心依赖（< 5MB）—— 下载、队列、订阅、字幕通道够用了
pip install -r requirements-core.txt

# 语音转写依赖（~800MB）—— 只有需要 Whisper 转写时才装
pip install -r requirements-ml.txt

# 或者一次性装全（等同旧行为）
pip install -r requirements.txt
```

一键安装（推荐新机器直接用）：

```bash
# macOS / Linux
bash setup.sh              # 需要 Whisper: bash setup.sh --with-ml

# Windows PowerShell
powershell -ExecutionPolicy Bypass -File setup.ps1
powershell -ExecutionPolicy Bypass -File setup.ps1 -WithMl
```

> ⚠️ **未安装 torch/whisper 也能用**：脚本的这些依赖是**按需加载**的，
> `--queue-status` / `--mode video` / `--check-updates` / `--doctor` 等命令
> 在纯核心依赖环境下正常运行，只在真正调用 Whisper 时才提示安装。

### FFmpeg 配置

脚本按以下顺序自动探测，**无需手动配置**：
配置项 `ffmpeg_path` → 环境变量 `BILIKB_FFMPEG_PATH` → `PATH` → 平台常见安装位置 → 兄弟 skill 的 ffmpeg-static

| 平台 | 安装方式 | 自动探测位置 |
|------|----------|--------------|
| Windows | `winget install Gyan.FFmpeg` | WinGet 包目录、Chocolatey、Scoop、Program Files |
| macOS | `brew install ffmpeg` | `/opt/homebrew/bin`、`/usr/local/bin` |
| Linux | `sudo apt install ffmpeg` | `/usr/local/bin`、`/usr/bin`、`/snap/bin` |

装了但探测不到时，显式指定：
```bash
export BILIKB_FFMPEG_PATH="/opt/homebrew/bin/ffmpeg"
# 或在 config.yaml 写 ffmpeg_path: "/opt/homebrew/bin/ffmpeg"
```

### B站 Cookies 配置

博主视频列表接口需要登录凭证。将浏览器登录后的 Cookies 导出为 Netscape 格式（可用 GetCookieTxt 等插件），在 `config.yaml` 中配置：

```yaml
cookies_file: "D:/cookies/www.bilibili.com_cookies.txt"
```

> 💡 路径支持 `D:/xxx`、`D:\\xxx`、`~/xxx`、`%ENV%/xxx` 四种写法，会自动展开。
> 也可以用环境变量 `BILIKB_COOKIES_FILE` 指定，不必写进文件。

**所需字段**：Netscape 格式中必须包含 `SESSDATA`（核心，用于 WBI 签名认证）、`bili_jct`（CSRF token）、`buvid3`（设备 ID）。

**有效期**：`SESSDATA` 有过期时间（通常 1 个月），过期后需重新导出。

### 配置文件（YAML）

配置文件是 **`config.yaml`**（YAML 格式，注释和配置项写在一起，直接看文件就知道每项干什么）。

快速生成：`python scripts/run.py --init-config` —— 会复制带完整中文注释的模板。
修改某一项：`python scripts/run.py --config-set data_root="D:/B站知识库"` —— 保留注释，不破坏格式。

**查找顺序**（找到第一个即用）：
`--config` → `$BILIKB_CONFIG` → 当前目录 → 从 `scripts/` 向上 4 层 → 用户配置目录
（Windows `%APPDATA%\bilibili-knowledge-base\` / macOS `~/Library/Application Support/` / Linux `~/.config/`）
同目录下 `config.yaml` 优先于 `config.json`，**旧的 JSON 配置仍可继续使用**。

**字段优先级**：命令行参数 > `BILIKB_*` 环境变量 > `config.yaml` > 默认值

```yaml
# ---- 只有这三项需要你填 ----
data_root: D:/B站知识库                      # 下载/音频/转录/总结/知识库/数据库都放这下面
cookies_file: "D:/cookies/bili.txt"          # UP主列表需要登录态；只下载单视频可留空
llm_api_key: ""                              # 建议留空，改用环境变量 BILIKB_LLM_API_KEY

# ---- 其余保持默认即可 ----
keep_video: false                            # false=处理完删视频，只留音频和文字
whisper_model: base                          # tiny/base/small/medium/large-v3
whisper_device: ""                           # 留空=自动检测；cuda / cpu
whisper_compute_type: float16                # float16(GPU) / int8(CPU)
use_external_llm: false                      # false=只生成 prompt，交给对话里的 AI 整理
llm_provider: minimax                        # minimax / openai（兼容 DeepSeek、Moonshot）
llm_api_base: https://api.minimax.chat/v1
llm_model: MiniMax-Text-01

max_downloads_per_session: 20                # 订阅博主时建议调小到 5
download_delay: 5                            # 两次下载间隔（秒），防 412
check_creator_interval: 2

# 外部工具：留空=自动探测，一般不用管
ffmpeg_path: ""
yt_dlp_path: ""
node_path: ""

download:
  max_concurrent: 1
  global_interval: 1.0
  per_creator_interval: 3.0

processing:
  timeout_multiplier: 1.5
  default_timeout: 900
  min_timeout: 300
  max_timeout: 1800

file_naming:
  video: "{safe_title}_{bvid}.mp4"
  audio_extracted: "{bvid}.mp3"
  summary: "{safe_title}_{bvid}.md"
```

> 📖 每一项的详细说明都在 `config.example.yaml` 里，带中文注释。
> 需要看某个键当前的值：`--config-get data_root`

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| `data_root` | **数据存储根目录** | 用户数据目录（Windows `%USERPROFILE%` / macOS `~/Documents` / Linux `~/.local/share` 下的 `bilibili-knowledge-base`） |
| `download_dir` | 下载视频存放目录 | `{data_root}/downloads` |
| `cookies_file` | B站 Netscape 格式 Cookies 文件路径 | 空（游客模式） |
| `check_creator_interval` | 检查博主间间隔（秒），防 412 限流 | `2` |
| `ffmpeg_path` | FFmpeg 可执行文件路径 | 空（自动探测） |
| `yt_dlp_path` | yt-dlp 路径 | 空（自动探测，回退 `python -m yt_dlp`） |
| `node_path` | Node.js 可执行文件路径 | 空（自动探测） |
| `download.max_concurrent` | 最大并发下载数（当前强制串行，调大不生效） | `1` |
| `download.global_interval` | 全局下载请求间隔（秒） | `1.0` |
| `processing.timeout_multiplier` | 超时阈值 = 估算时间 × 此系数 | `1.5` |
| `processing.min_timeout` | 最小超时秒数 | `300`（5分钟） |
| `processing.max_timeout` | 最大超时秒数 | `1800`（30分钟） |

> 📌 **LLM API 配置**：`use_external_llm=true` 时，优先使用 `llm_api_key`/`llm_api_base`/`llm_model`；未配置则 fallback 到 `openai_api_key`。留空则输出 prompt 文件，由当前对话 LLM 处理。
>
> 🔐 **密钥安全**：建议 `config.yaml` 里 `llm_api_key` 留空，改用环境变量 `BILIKB_LLM_API_KEY` 注入。
> `--doctor` 中密钥会自动脱敏显示为 `sk-c********7z9E`。完整变量表见 [MIGRATION.md](MIGRATION.md#五环境变量对照表)。

## 架构优化点

| 优化 | 说明 |
|------|------|
| **检查与处理分离** | `check_creator_updates` 只发现新视频入队，不直接触发 Whisper 处理 |
| **发现双逻辑（主/备）** | 主逻辑 `bilibili_api`(WBI) 失败/超时/返空时，自动切换备选直连 `x/space/arc/search` |
| **412 指数退避** | 两条逻辑都失败才按 3s → 6s → 12s 退避重试，避免单次失败中断 |
| **处理队列化** | 队列任务独立管理，支持 one-shot / drain，cron 友好 |
| **超时预估** | 按视频时长估算 Whisper 时间，设置合理超时，不卡队列 |
| **延迟加载 Whisper** | `--mode video` 不加载 Whisper，节省内存和启动时间 |
| **绝对路径** | 数据目录基于当前工作目录，可通过环境变量覆盖 |
| **FFmpeg 跨平台自适应** | Windows/macOS/Linux 多路径探测，支持配置项与环境变量显式指定 |
| **空间优化** | 默认处理完删除原视频，节省磁盘空间 |
| **幂等设计** | 已处理视频自动跳过，重复运行安全 |
| **依赖按需加载** | whisper/torch/requests 延迟导入，无 ML 依赖时查询与下载命令照常可用 |
| **零硬编码路径** | 不含任何用户目录或产品专属路径，可整体拷贝到任意机器 |
| **UTF-8 输出保护** | 启动时强制 UTF-8，中文环境 cron/管道下不会因 GBK 编码崩溃 |
| **日志双写** | 同时输出到终端与 `<data_root>/logs/YYYY-MM-DD.log`，便于排查定时任务 |
| **结构化输出** | `--json` 输出纯净 JSON + 退出码，agent 无需再 grep 日志 |
| **密钥脱敏** | 自检输出中 API Key 自动打码，支持环境变量注入避免落盘 |

## 处理流程

```
【检查阶段】（毫秒级，纯查询）
--check-updates [--uid xxx]
  ├── 指定博主 or 全量遍历订阅博主
  ├── 间隔 2s 防 412 限流
  ├── get_creator_videos() 获取视频列表（主: bilibili_api WBI 签名 / 备: 直连 arc/search）
  ├── 比对数据库找出新视频（status=pending）
  └── enqueue_video() 入 processing_jobs 表

【处理阶段】（分钟级，队列化）
--process-queue / --queue-one-shot
  ├── get_next_job() 取 pending 任务（按 priority + created_at）
  ├── 读取预估时间，设置超时
  └── process_single_video() 全流程处理
       ├── 下载 → 音频提取 → Whisper 转写
       ├── LLM 修正 + 结构化整理
       └── 更新 videos + processing_jobs 表状态

【单视频直接处理】（不走队列）
process_input(BV号)
  └── process_single_video() 直接全流程
```

## 数据库结构

- `creators`: 博主订阅表（uid, name, homepage_url, description, avatar_url, last_crawled_at, update_frequency, created_at）
- `videos`: 视频表（bvid, uid, title, description, publish_time, duration, 统计数据, status, 文件路径, **processing_type**, **subtitle_source**）
- `knowledge_entries`: 知识库条目表（id, bvid, content_type, content, embedding）
- `processing_jobs`: 处理队列表（id, bvid, uid, status, priority, estimated_seconds, actual_seconds, error_message, retry_count, **process_mode**, **output_root**, created_at）

### videos 表扩展字段

| 字段 | 类型 | 说明 |
|------|------|------|
| `processing_type` | TEXT | 视频处理类型枚举：<br>`none`（从未处理）<br>`download_only`（只下载了视频/音频）<br>`subtitle_only`（已获取字幕）<br>`full`（完整流程）|
| `subtitle_source` | TEXT | 字幕来源：<br>`none`（无字幕）<br>`cp`（内置字幕引擎抓到的官方/AI 字幕）<br>`whisper`（Whisper 音频识别）<br>`manual`（手动导入）|
| `process_mode` | TEXT | 队列任务的处理模式：<br>`download_only` / `subtitle_only` / `full`（默认 `full`）|
| `output_root` | TEXT | 该任务的输出根目录，`NULL` 时使用全局 `data_root` |
| `season_id` | TEXT | 所属合集号。`NULL` = 还没查过；空串 = 查过、该视频不属于任何合集（两者必须能区分，否则每次运行都要多问一次接口）|
| `season_title` | TEXT | 合集名（已去掉 `合集·` 前缀）。产物目录的合集层就是它；离线也能算路径 |

### 处理类型状态机（仅用于展示，不控制流程）

```
none ──download──→ download_only ──transcribe──→ subtitle_only ──summarize──→ full
                     ↑                                    │
                     └─────────── download ───────────────┘
```

**二次处理规则（产物存在即跳过，与顺序无关）：**
- 只下过视频 → 之后跑 `--mode subtitle` 会补字幕，不重复下视频
- 只取过字幕 → 之后跑 `--mode video` 会补视频，不动已有字幕
- 任意状态 → 跑 `--mode full` 只补缺的步骤（已有文字稿就直接进总结）
- 判断依据是**产物文件是否真的存在**（先查数据库路径，再用命名规则扫目录），
  旧的状态标签只作展示，不再决定流程

### --mode subtitle 失败时的 Agent 层处理

合并后失败分流**在流水线内部完成**，agent 不再需要自己判断要不要转 Whisper：

| `error_code` | 含义 | 流水线行为 | Agent 层该做什么 |
|---|---|---|---|
| `no_subtitle` / `subtitle_empty` | 确实没有官方字幕 | **自动转写兜底**，继续执行 | 无需干预 |
| `subtitle_anomaly` / `subtitle_duration_mismatch` | 字幕质量不合格（串轨等） | **自动转写兜底** | 无需干预 |
| `cookie_expired` | Cookie 失效（调引擎前已用 nav 接口验过登录态） | **停下，不转写**，`needs_user=true` | 问用户：换 Cookie / 稍后再试 / 加 `--allow-guest` |
| `rate_limited` | 触发 412/429 限流 | **停下，不转写**，`needs_user=true` | 建议延后处理 |
| `video_not_found` | 视频不存在/已删 | 直接失败（转写也没意义） | 告知用户，不要重试 |
| `media_error` | 下载失败 | 失败 | 多为网络/风控，可重试 |
| `summary_error` | 总结失败 | 失败 | 常见原因是 `llm_api_key` 未配置 |

JSON 输出里对应的字段：

```json
{"status": "failed", "mode": "subtitle", "error_code": "cookie_expired",
 "needs_user": true, "steps": ["[1]字幕:failed"], "source": "none"}
```

`source` 取值：`existing`（产物本来就有）/ `engine`（内置字幕引擎抓到的官方或 AI 字幕）/
`whisper`（语音转写兜底）/ `none`。

多 P 视频的结果里还会多两个字段：`pages_total` / `pages_ok`，以及逐 P 明细 `parts`：

```json
{"status": "success", "pages_total": 3, "pages_ok": 3,
 "parts": [{"page": 1, "title": "0-Introduction 介绍", "status": "success",
            "processing_type": "full", "artifacts": {...}},
           {"page": 2, "title": "1-为什么AI智能体需要记忆", "status": "success",
            "processing_type": "full", "artifacts": {...}}]}
```

`requires_review=true` 表示字幕**已采用**但关键词匹配度低，需要你复核文字稿质量，不要跳过。

**合集**的结果是一份合集级汇总（每个视频仍带自己的 bvid 与状态）：

```json
{"input_type": "season", "season_id": "8719249", "title": "【从零开始的 AI 学习】",
 "total": 29, "processed": 3, "success_count": 2, "failed_count": 1, "status": "partial",
 "videos": [{"bvid": "BV1TDGT6vEqC", "title": "【Re:从零开始的AI学习】AI 这三年发生了什么？",
             "status": "success", "processing_type": "subtitle_only"},
            {"bvid": "BV1xx411c7mD", "status": "failed", "error_code": "subtitle_error"}]}
```

`status` 三态：`success`（全部成功）/ `partial`（成功一部分）/ `failed`（一个都没成）。
`skipped` 只在遇 Cookie 失效这类全局问题时出现，表示剩余视频被主动跳过。

## 输出目录结构

**所有产物文件名 = 标题前 20 字 + BV 号**，光看文件名就能认出是哪个视频。

```
DATA_ROOT/
├── downloads/          # 视频
│   └── 某UP主/         # 按博主分层（file_layout.organize_by_creator，默认开）
│       ├── 标题前20字_BV1xx411c7mD.mp4            # 单P 视频
│       ├── 【合集名】/                             # 属于合集时多一层（organize_by_season，默认开）
│       │   ├── 标题前20字_BV2xx411c8mE.mp4        # 合集里的单P 视频
│       │   └── 标题前20字_BV3xx411c9mF/           # 合集里的多P 视频：还是自己一个文件夹
│       │       └── 标题前20字_BV3xx411c9mF_P2.mp4
│       └── 标题前20字_BV1xx411c7mD/               # 多P 视频：一个视频一个文件夹
│           ├── 标题前20字_BV1xx411c7mD_P1.mp4
│           └── 标题前20字_BV1xx411c7mD_P2.mp4
├── audio/              # 音频（同结构）
├── transcripts/        # 文字稿：标题前20字_BV_raw.md / …_P2_raw.md
├── summaries/          # 总结：标题前20字_BV.md / …_P2.md
└── bilibili_kb.db      # SQLite 数据库（视频/分P/知识条目/队列，唯一真源）
```

- 层次顺序固定 `博主 / 合集 / 多P汇总`。三层的开关都是一刀切的：订阅、单视频、合集，
  同一个视频永远落在同一个目录里，不会因为触发方式不同而两处各存一份。
- 合集目录名取「合集名」（自动去掉 `合集·` 前缀），超过 40 字会截断，避免路径过长。
  视频文件名用的仍是**视频自己的标题**——合集里的 EP 标题（如 `S1-0 引言…`）不参与命名。

- 升级前的旧文件（如 `BV1xx411c7mD_raw.md`、`P2.mp4`）**仍被识别为已存在**，不会重下一遍。
  想统一成新命名就按顺序跑一次迁移（每个都可以先 `--dry-run` 看会改哪些，都会先备份数据库）：

  ```bash
  # 1) 分P 文件改名 + 补 video_parts.title/cid（0.7.0 → 0.7.1 命名）
  python scripts/migrate_part_titles.py --data-root DATA_ROOT --dry-run

  # 2) 产物搬进「博主/合集/多P汇总」层（老平铺目录 → 当前布局）
  python scripts/migrate_layout.py --data-root DATA_ROOT --dry-run

  # 3) 标题为空的记录从文件名反推补上（推不出的再 --from-api 问接口）
  python scripts/backfill_titles.py --dry-run

  # 4) 清根目录垃圾 / 归档重复副本 / 给纯 BV 文件名补标题
  python scripts/cleanup_library.py --steps a,b,c --dry-run
  ```

  迁移脚本的共同约定：**只归档不删除**（全进 `<data_root>/.kb-archive/<时间戳>/`
  并写 `manifest.json`）、目标已存在绝不覆盖、改文件必同步改库里的路径列。
  合并过多份老库、或者目录里出现 `subtitles/` `Video/` `_merge_backup_*` 这类
  历史残留时，跑第 4 条即可。
- 多 P 视频每个 P 都是完整的五步流程：独立文字稿、独立总结、独立入库条目（`video_parts` 表）。
  分P 行里会记下这一 P 的标题（如 `1-为什么AI智能体需要记忆`），日志里也一并打出来，
  不用靠 `P7` 这种序号去回忆第 7 集讲了什么。

## 自测

改完代码想确认没弄坏东西，跑这一条即可：

```bash
python -m pytest tests -q        # 全部 206 个单元测试（约 40 秒，离线可跑）
python tests/smoke.py            # 冒烟检查（19 个用例，不需要 venv 里的 pytest）
python tests/acceptance.py --with-llm   # 业务验收，15 个用例（约 4 分钟，需联网）
```

- **全程隔离**：用临时目录当 `data_root` 与临时配置文件，**不会碰真实数据**
- **离线可跑**：`tests/` 与 `smoke.py` 不需要网络；ffmpeg / whisper / bilibili_api 装了就顺带验证，没装也能通过
- `acceptance.py` 会真的连 B 站，`--with-llm` 另外验总结与入库；没有 LLM key 时该用例会标 `[SKIP]` 而不是假通过
- 退出码 0 = 全通过，1 = 有失败

## 已知限制

1. **博主信息接口限流**：`/x/space/acc/info`（获取博主名称/头像）需要登录凭证，失败时会自动用视频列表数据兜底（名称显示为 `UID_xxx`）
2. **B站 412 限流**：WBI 签名接口频繁调用会触发 412。视频发现已改为双逻辑兜底——主逻辑（WBI 签名）被拦截时自动切换备选直连接口 `x/space/arc/search`；两条都失败才按 3s → 6s → 12s 退避重试（最多 3 次）。仍建议两次检查间隔不少于 10 分钟
3. **Cookies 过期**：`SESSDATA` 过期后需重新从浏览器导出并更新 `cookies_file`
4. **任务重试 3 次后进入 permanent_failed**：队列任务失败会按 30s → 60s → 300s 退避重试，
   第 4 次仍失败就标记 `permanent_failed`，`get_next_job` 不会再取到它。想让它们重新排队用
   `--retry-failed`（重置状态与 `retry_count`）。⚠️ 若失败原因是缺 ffmpeg / whisper 这类环境问题，
   **先把环境修好再重试**，否则只是原样再失败一遍。
5. **旧库的 processing_type 可能仍是 none**：从早期版本升级上来时，`processing_type` 字段是后加的，老记录的初始值都是 `none`。不影响使用——`process_single_video` 会把它们当"全新视频"重走一遍 existence check，由于文件实际存在，download/audio/transcript/summary 步骤会逐个跳过，最终按实际产物自动收敛到正确状态（见「处理类型状态机」的反推规则），**不会重复烧算力**。首次 re-run 后状态即正确。
