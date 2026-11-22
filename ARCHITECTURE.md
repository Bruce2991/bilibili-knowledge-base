# 架构与业务流程分析

> 基于 `scripts/bilibili_knowledge_base.py`（v0.6.0）实际代码逻辑梳理，**不是**设计稿。
> 所有图均为 Mermaid 源码，可直接粘贴到任意支持 Mermaid 的渲染器查看。

---

## 0. 一句话定位

**把 B 站视频低成本地转成"可检索的文字资产"**——输入端是视频链接/UP 主，输出端是
`transcripts/` + `summaries/` + `knowledge_base/` + SQLite 索引。
真正的业务难点不在下载，而在**成本控制**（如何少花算力拿到文字）和**可靠性**（如何不被 B 站限流打断）。

---

## 1. 业务能力地图

```mermaid
flowchart TB
    subgraph L1["① 内容获取层 · 决定'处理什么'"]
        A1["单视频 / 多视频<br/>BV号、视频链接"]
        A2["UP主批量爬取<br/>UID、space 主页"]
        A3["UP主订阅 + 增量检查<br/>incremental / latest / recent"]
    end

    subgraph L2["② 媒体处理层 · 决定'下什么'"]
        B1["DASH 视频流下载<br/>优先 1080p"]
        B2["音频流直下<br/>省带宽与磁盘"]
        B3["FFmpeg 合并音视频<br/>提取 MP3 音轨"]
        B4["yt-dlp 兜底下载<br/>带 cookies 断点续传"]
    end

    subgraph L3["③ 文字化层 · 决定'怎么拿到文字'"]
        C1["CP 字幕通道<br/>快 · 准 · 零算力"]
        C2["Whisper 转写通道<br/>慢 · 重 · 通用兜底"]
    end

    subgraph L4["④ 知识加工层 · 决定'产出什么'"]
        D1["LLM 纠错<br/>修 ASR 识别错误"]
        D2["LLM 结构化总结<br/>核心观点/知识点/受众"]
        D3["知识库归档<br/>JSON 条目 + DB 索引"]
    end

    subgraph L5["⑤ 调度运维层 · 决定'何时跑、怎么跑'"]
        E1["处理队列<br/>one-shot / drain"]
        E2["失败退避重试<br/>3次 30s/60s/300s"]
        E3["环境自检 doctor"]
        E4["YAML 配置 + 环境变量"]
    end

    subgraph L6["⑥ 对外契约层 · 决定'谁能接'"]
        F1["JSON 输出 + 退出码 0/1"]
        F2["日志双写 终端 + 文件"]
        F3["密钥脱敏"]
    end

    L1 --> L2 --> L3 --> L4 --> L5
    L5 -.-> L6
    L2 -.->|"下载失败"| B4
    L3 -.->|"CP 拿不到字幕"| C2
```

### 能力 × 成本矩阵

| 模式 | 触发方式 | 带宽 | CPU/GPU | LLM 费用 | 产出 | 典型耗时 |
|---|---|---|---|---|---|---|
| `download_only` | `--download-only` / 入队指定 | 高 | 低（ffmpeg） | 无 | 视频/音频文件 | 分钟级 |
| `subtitle_only` | `--subtitle-only` / 入队指定 | 极低 | 无（走 CP） | 无 | 字幕 md/srt | 秒~分钟级 |
| `full` | 默认全流程 | 高 | **高**（Whisper） | **有** | 字幕+总结+知识条目 | 10~30 分钟级 |

> 这是本 skill 最重要的一张表：**同一个视频，三种成本档位**。
> 业务上推荐"先批量 `download_only` 囤料 → 挑重点的再 `full`"，而不是上来就全流程。

---

## 2. 总体业务流程（主链路）

```mermaid
flowchart TD
    IN["用户输入<br/>BV号 / 视频链接 / UP主主页"] --> PARSE{"parse_bilibili_url"}

    PARSE -->|"无法识别"| ERR["报错 · 退出码 1"]
    PARSE -->|"video"| VINFO["get_video_info<br/>标题/时长/UP主/发布时间"]
    PARSE -->|"creator"| SUB["add_creator_subscription<br/>写入 creators 表"]
    SUB --> CLIST["get_creator_videos<br/>主:WBI 签名 / 备:直连 arc/search"]

    VINFO --> VDB[("videos 表<br/>INSERT OR IGNORE")]
    CLIST --> VDB

    VDB --> MODE{"处理模式分流"}

    MODE -->|"download_only"| DL["下载视频/音频流"]
    MODE -->|"subtitle_only"| CP["CP 字幕通道"]
    MODE -->|"full 默认"| DL

    DL --> MERGE["FFmpeg 合并 / 提取音轨"]
    MERGE --> WHISPER["Whisper 转写<br/>language=zh"]
    WHISPER --> RAW[("transcripts/xx_raw.md")]

    CP -->|"成功"| ARCH["archive_subtitle 归档"]
    CP -->|"失败 · 非 subtitle_empty"| ASK{"Agent 层询问用户<br/>是否改用 Whisper?"}
    ASK -->|"是"| MERGE
    ASK -->|"否"| STOP["跳过该视频"]

    RAW --> FIX["LLM 纠错<br/>修 ASR 错误 · 加标点分段"]
    FIX --> ORG["LLM 结构化整理<br/>核心观点/知识点/受众/推荐指数"]
    ORG --> SUM[("summaries/xx.md")]
    ARCH --> SUM

    SUM --> KB["save_to_knowledge_base"]
    KB --> KBJSON[("knowledge_base/xx.json")]
    KB --> KBDB[("knowledge_entries 表")]

    KBJSON --> DONE["更新 processing_type = full<br/>videos.status = completed"]
    KBDB --> DONE

    DONE --> OUT{"--output-summary?"}
    OUT -->|"是"| IM["打印总结正文<br/>可直接发 IM"]
    OUT -->|"否"| JSONOUT["输出 JSON + 退出码 0"]
```

---

## 3. 命令路由（main 的分发顺序）

代码里分支是**有优先级**的，靠前的命中就 return，理解这个顺序才能预测行为。

```mermaid
flowchart TD
    S["scripts/run.py 入口<br/>自举建 venv + 装依赖"] --> M["main() 解析参数"]

    M --> P0["--print-template<br/>输出配置模板原文"]
    M --> P1["--init-config<br/>生成 config.yaml"]

    M --> CFG["load_config<br/>命令行 > BILIKB_* 环境变量 > config.yaml > 默认值"]

    CFG --> P2["--config-get / --config-set<br/>AI 对话式读写配置"]
    CFG --> P3["--doctor<br/>环境自检 · 不建库不建目录"]
    CFG --> P4["--dry-run<br/>只预览不落盘"]
    CFG --> P5["--queue-status<br/>看队列计数"]
    CFG --> P6["--enqueue BV号<br/>入队 · 可带 process_mode/output_root"]
    CFG --> P7["--process-queue<br/>drain 模式清空队列"]
    CFG --> P8["--queue-one-shot<br/>每次只处理 1 个 · cron 友好"]
    CFG --> P9["--check-updates<br/>只发现新视频并入队"]
    CFG --> P10["--subscribe<br/>订阅 UP 主"]

    CFG --> P11{"逐个处理 args.input"}
    P11 -->|"--download-only"| D1["download_video<br/>标记 download_only"]
    P11 -->|"--mode subtitle"| D2["Pipeline 步骤1-3<br/>内置引擎取字幕 · source=cp"]
    P11 -->|"默认"| D3["process_input<br/>走完整流程"]

    D1 --> R["汇总 results"]
    D2 --> R
    D3 --> R
    R --> FIN["finish()<br/>恢复 stdout · 输出 JSON · 返回退出码"]
```

**关键设计**：`--json` 模式下会把过程性 `print` 收进 `io.StringIO` 缓冲区，
最后只吐一份干净 JSON——所以脚本既能给人看，也能给程序解析。

---

## 4. 单视频处理全流程（含幂等判断）

这是 `process_single_video()` 的真实逻辑，**每一步都先查"产物是否已存在"**。

```mermaid
flowchart TD
    START["process_single_video bvid"] --> T0{"读 processing_type"}

    T0 -->|"full"| SKIP["全部跳过 · 直接返回 True"]
    T0 -->|"none/download_only/subtitle_only"| MK["确保 downloads/audio/transcripts/... 目录存在"]

    MK --> PM{"process_mode ?"}

    PM -->|"download_only"| DLA["下载视频流 或 音频流"]
    DLA --> DLB["提取音轨<br/>优先复用 DASH 的 audio_temp"]
    DLB --> DLC["标记 download_only"]
    DLC --> DLD{"keep_video?"}
    DLD -->|"否"| DLE["删除原视频省空间"]
    DLD -->|"是"| DLF["保留"]
    DLE --> DONE1["返回 True"]
    DLF --> DONE1

    PM -->|"subtitle_only"| SA{"音频已存在?"}
    SA -->|"是"| SB["复用"]
    SA -->|"否"| SC{"视频已存在?"}
    SC -->|"是"| SD["从视频提取音轨"]
    SC -->|"否"| SE["无法执行 · 返回 False"]
    SB --> SF["Whisper 转写"]
    SD --> SF

    PM -->|"full / None"| FA{"stream_type?"}
    FA -->|"audio"| FB["download_audio_stream"]
    FA -->|"video"| FC{"视频已存在?"}
    FC -->|"是"| FD["跳过下载"]
    FC -->|"否"| FE["download_video"]
    FE --> FG{"音频已存在?"}
    FD --> FG
    FG -->|"是"| FH["跳过提取"]
    FG -->|"否"| FI["FFmpeg 提取音轨"]
    FB --> FJ
    FH --> FJ["Whisper 转写<br/>若字幕已存在则跳过"]
    FI --> FJ

    SF --> TS["更新 processing_type"]
    FJ --> TS
    TS --> LLM1{"总结已存在?"}
    LLM1 -->|"是"| LLM2["跳过 · 读库取路径"]
    LLM1 -->|"否"| LLM3["LLM 纠错 → 结构化整理"]
    LLM2 --> KBS
    LLM3 --> KBS["save_to_knowledge_base"]

    KBS --> CLEAN{"stream_type=video<br/>且 keep_video=false?"}
    CLEAN -->|"是"| C1["删除原视频 · 清空 download_path"]
    CLEAN -->|"否"| C2["保留"]
    C1 --> FTYPE{"最终 processing_type"}
    C2 --> FTYPE

    FTYPE -->|"有总结"| F1["full"]
    FTYPE -->|"有字幕"| F2["subtitle_only"]
    FTYPE -->|"有视频/音频"| F3["download_only"]
    FTYPE -->|"都没有"| F4["none"]

    F1 --> OK["videos.status = completed"]
    F2 --> OK
    F3 --> OK
    F4 --> OK

    SE --> FAIL["videos.status = failed"]
```

**幂等性来源**：`_video_exists` / `_audio_exists` / `_transcript_exists` / `_summary_exists`
四个存在性检查 + `processing_type` 状态。重复运行同一视频不会重复烧算力。

---

## 5. 处理类型状态机

```mermaid
stateDiagram-v2
    [*] --> none : 新视频入库

    none --> download_only : download_only 模式 · 下载并提取音轨
    none --> subtitle_only : subtitle_only 模式 · CP 拿到字幕
    none --> full : 全流程一次跑通

    download_only --> subtitle_only : 补做字幕/转写
    subtitle_only --> full : 补做 LLM 总结
    download_only --> full : 下载+转写+总结补齐

    subtitle_only --> download_only : 反向补下载视频 · 保留已有字幕

    full --> [*] : 终态 · 所有步骤跳过

    note right of download_only
        可囤料：批量只下载
        之后再决定哪些值得转写
    end note

    note right of full
        终态。已处理步骤自动跳过
        重复运行安全
    end note
```

**最终状态不是写死的，而是反推出来的**：

```
有 summary      → full
有 transcript   → subtitle_only
有 video/audio  → download_only
都没有          → none
```

这个反推设计让"历史脏数据"能自我收敛——即使 `processing_type` 字段错标，
跑一遍就会按实际产物修正回正确状态。

---

## 6. 检查与处理分离（核心架构决策）

```mermaid
sequenceDiagram
    autonumber
    participant Cron as 定时任务 / 用户
    participant Check as check_creator_updates
    participant API as B站 WBI 接口
    participant DB as SQLite
    participant Queue as process_queue
    participant Pipe as 处理管线

    Cron->>Check: --check-updates（毫秒级 · 纯查询）
    loop 每个订阅博主
        Check->>DB: 读 last_crawled_at / update_frequency
        alt 未到检查时间
            Check-->>Check: 跳过该博主
        else 到点了
            Check->>API: get_creator_videos（主 WBI / 备直连 · 412 退避）
            API-->>Check: 最新视频列表
            Check->>DB: 过滤：已在 processing_jobs 的跳过
            Check->>DB: 按模式过滤 incremental / latest / recent
            Check->>DB: enqueue_video（status=pending）
            Check->>DB: 更新 last_crawled_at / latest_publish_time
        end
        Check-->>Check: sleep check_creator_interval（2s 防限流）
    end
    Check-->>Cron: 返回新视频数量（不处理）

    Note over Cron,Pipe: ===== 以上毫秒级，以下分钟级 =====

    Cron->>Queue: --queue-one-shot / --process-queue
    Queue->>DB: get_next_job（priority DESC, created_at ASC）
    Queue->>DB: status = running
    Queue->>Pipe: process_single_video（带超时保护）
    alt 成功
        Pipe-->>Queue: True
        Queue->>DB: status = completed · 记录 actual_seconds
    else 失败 且 retry_count <= 3
        Pipe-->>Queue: False
        Queue->>DB: status 回退 pending · retry_count+1
        Queue-->>Queue: sleep 30s / 60s / 300s
    else 失败 且 retry_count > 3
        Queue->>DB: status = permanent_failed
    end
```

**为什么要分离**：

- 检查是**毫秒级**的纯查询，可以高频跑（甚至每 10 分钟一次）而不怕超时；
- 处理是**分钟级**的重活（Whisper + LLM），必须限流、可中断、可重试；
- 两者用 `processing_jobs` 表解耦后，cron 可以"高频发现、低频处理"，互不阻塞。

---

## 7. 队列任务状态机

```mermaid
stateDiagram-v2
    [*] --> pending : enqueue_video · 同 bvid 已 pending/running 则跳过

    pending --> running : get_next_job · priority DESC + created_at ASC

    running --> completed : 处理成功 · 记录 actual_seconds
    running --> pending : 失败 retry 1 · sleep 30s
    pending --> running : 重试
    running --> pending : 失败 retry 2 · sleep 60s
    running --> pending : 失败 retry 3 · sleep 300s
    running --> permanent_failed : 第 4 次仍失败

    completed --> [*]
    permanent_failed --> [*]

    note right of running
        超时 = estimated_seconds × 1.5
        钳制在 300s ~ 1800s
    end note

    note right of permanent_failed
        终态，不会自动重跑
        需人工 --enqueue 重新入队
    end note
```

**耗时预估公式**（`estimate_processing_time`）：

```
预估 = 下载 120s + 提取音轨 20s + Whisper(时长 × 1.2) + LLM纠错 150s + LLM整理 180s + 开销 30s
```

超时 = 预估 × 1.5，钳制在 `[300s, 1800s]`。

---

## 8. 下载容错链路

B 站限流是这套系统最大的外部不确定性，代码里做了**三层防御**。

```mermaid
flowchart TD
    A["_download_file 取流地址"] --> B["HTTP GET · stream"]

    B --> C{"状态码 200?"}
    C -->|"否"| D["sleep 2×attempt 后重试"]
    D --> B
    C -->|"是"| E["边下边写 · 8192 字节分片"]

    E --> F{"停滞检测<br/>180s 且进度 < 50%"}
    F -->|"停滞 · 疑似限流"| G["抛 TimeoutError"]
    F -->|"正常"| H["下载完成"]

    E --> I{"异常?"}
    I -->|"是"| J{"attempt < 3?"}
    J -->|"是"| K["删半成品 · sleep 2×attempt"]
    K --> B
    J -->|"否 · 重试耗尽"| L{"有 fallback_url?"}

    G --> L
    L -->|"否"| M["返回 False"]
    L -->|"是"| N["_download_with_ytdlp 兜底"]

    N --> O{"找到 yt-dlp?"}
    O -->|"否"| P["打印安装指引<br/>pip install -U yt-dlp"]
    O -->|"是"| Q["组命令 -f 格式串"]
    Q --> R["附加 --cookies<br/>附加 Referer 头"]
    R --> S["subprocess 执行 · timeout 600s"]
    S --> T{"产物存在?"}
    T -->|"是"| U["成功"]
    T -->|"否"| V["按 mp4/m4a/webm/mkv/mp3<br/>逐个探测并改名"]
    V --> W{"找到?"}
    W -->|"是"| U
    W -->|"否"| M

    H --> U
```

**发现层的双逻辑 + 412 退避**（`get_creator_videos`）独立于此：

```
每轮尝试：
  1. 主逻辑  bilibili_api User.get_videos（WBI 签名）
     ├─ 成功且非空 → 直接返回
     └─ 异常 / 超时 / 返回空 → 打印 [主逻辑] 并落到备选
  2. 备选    _get_creator_videos_direct（直连 x/space/arc/search，非 WBI，20s 超时）
     ├─ 成功 → 打印 [备选arc/search] 并返回
     └─ 失败（code≠0 / 网络异常）→ 返回空，进入退避

退避（两条逻辑都失败时才触发）：
attempt 0 失败 → sleep 3s
attempt 1 失败 → sleep 6s
attempt 2 失败 → sleep 12s
3 次后放弃，返回空列表（博主本轮跳过，不中断整体）
```

---

## 9. 字幕双通道决策

```mermaid
flowchart TD
    A["需要文字稿"] --> B{"_transcript_exists?<br/>已有字幕"}
    B -->|"是"| C["直接跳过 · 零成本"]

    B -->|"否"| D{"用户指定通道?"}
    D -->|"--subtitle-only"| E["CP 字幕通道"]
    D -->|"默认全流程"| F["Whisper 通道"]
    D -->|"CP 失败后同意降级"| F

    E --> G{"CP 目录探测<br/>config → BILIKB_CP_DIR → 同级 skill"}
    G -->|"未找到 cp_not_found"| H["error_type=cp_not_found"]
    G -->|"找到"| I{"CP 形态?"}

    I -->|"新版 v1.0.0+ 纯 Python"| J["run.cmd/run.sh process bvid --json"]
    I -->|"旧版 Node"| K["node scripts/process.js bvid"]

    J --> L["对齐环境变量<br/>OUTPUT_DIR → 本 skill transcript_dir<br/>COOKIE_FILE → 本 skill cookies"]
    K --> M["关键字判断 · 兼容保留"]

    L --> N{"JSON 契约 ok + result.success"}
    N -->|"成功"| O["archive_subtitle 归档<br/>按本 skill 命名规则"]
    O --> P["_set_subtitle_source cp<br/>processing_type = subtitle_only"]

    N -->|"失败"| Q{"error_type"}
    M --> Q

    Q -->|"subtitle_empty"| R["真的没字幕 · 跳过不打扰用户"]
    Q -->|"cookie_expired"| S["询问用户是否转 Whisper"]
    Q -->|"timeout"| S
    Q -->|"cp_not_found"| S
    Q -->|"其他"| S

    S -->|"用户同意"| F
    S -->|"用户拒绝"| T["跳过"]

    F --> U["Whisper transcribe language=zh<br/>fp16 自动按 CUDA 可用性决定"]
    U --> V["_set_subtitle_source whisper"]
```

**业务含义**：CP 通道拿的是 B 站**官方字幕**（准确、秒级、零算力），
Whisper 通道是**音频识别**（准确率高但慢、吃 GPU）。两者成本差约两个数量级，
所以策略是"CP 优先、Whisper 兜底"，且失败原因要细分——
`subtitle_empty` 是"这视频本来就没字幕"，不该拿去打扰用户。

---

## 10. 数据与存储结构

```mermaid
erDiagram
    creators ||--o{ videos : "发布"
    videos ||--o| knowledge_entries : "生成摘要"
    videos ||--o{ processing_jobs : "排队处理"

    creators {
        TEXT uid PK
        TEXT name
        TEXT homepage_url
        TEXT last_crawled_at
        INT update_frequency
        TEXT latest_publish_time
    }

    videos {
        TEXT bvid PK
        TEXT uid FK
        TEXT title
        INT duration
        TEXT status
        TEXT processing_type "none/download_only/subtitle_only/full"
        TEXT subtitle_source "none/cp/whisper/manual"
        TEXT download_path
        TEXT audio_path
        TEXT transcript_path
        TEXT summary_path
    }

    knowledge_entries {
        INT id PK
        TEXT bvid FK
        TEXT content_type
        TEXT content "JSON 全文"
    }

    processing_jobs {
        INT id PK
        TEXT bvid FK
        TEXT status "pending/running/completed/permanent_failed"
        INT priority
        INT estimated_seconds
        INT actual_seconds
        INT retry_count
        TEXT process_mode "download_only/subtitle_only/full"
        TEXT output_root "per-job 覆盖全局 data_root"
    }
```

```mermaid
flowchart LR
    subgraph DSK["DATA_ROOT 目录树"]
        direction TB
        D1["downloads/<br/>视频 · 处理完默认删除"]
        D2["audio/<br/>MP3 / m4a 音轨"]
        D3["transcripts/<br/>_raw.md 原始字幕"]
        D4["summaries/<br/>LLM 结构化总结"]
        D5["knowledge_base/<br/>JSON 条目"]
        D6["logs/<br/>YYYY-MM-DD.log"]
        D7["bilibili_kb.db<br/>SQLite 索引"]
    end

    DSK --> NAMING["file_naming 模板统一命名<br/>creator_name / publish_date<br/>safe_title / bvid"]
```

> **per-job `output_root`**：队列任务可以指定自己的输出根目录，
> 处理时动态覆盖 `download_dir` 等子目录，但 **database_path 保持全局**——
> 否则任务状态会写进另一个库，队列就失联了。这是个容易踩的坑，代码里专门注释了。

---

## 11. 关键设计决策点评

| 决策 | 代码位置 | 解决了什么业务问题 | 代价 |
|---|---|---|---|
| 检查与处理分离 | `check_creator_updates` vs `process_queue` | 高频发现新视频不被重活阻塞 | 需要两张表协同 |
| 幂等 + 状态反推 | 4 个 `_exists` + `processing_type` 反推 | 中断后可安全续跑，脏数据自愈 | 每次要先查库 |
| 三档处理模式 | `process_mode` 字段 | 成本可控，可"囤料后精选" | 状态机变复杂 |
| 官方字幕优先 / Whisper 兜底 | `core.engine_bridge.fetch_subtitle`（内置 `engine/`） | 字幕成本降两个数量级 | 需随 skill 一起分发 `engine/` |
| 发现双逻辑主备 | `get_creator_videos`(主 WBI) / `_get_creator_videos_direct`(备直连) | 主逻辑被 WAF 拦 412 时仍能发现新视频 | 失败时多一次直连请求 |
| 三层下载防御 | 412 退避 / requests 重试 / yt-dlp | 对抗 B 站限流 | 最坏情况耗时变长 |
| 队列指数退避 | `RETRY_DELAYS = 30/60/300` | 瞬时故障自愈 | 重试会让队列回潮 |
| 按需依赖加载 | `require()` | 没装 torch 也能查队列、下载 | 报错时才提示安装 |
| JSON + 退出码 | `finish()` | 可被 AI/脚本可靠消费 | 过程日志要缓冲 |
| UTF-8 强制 | `_force_utf8_streams()` | 中文 Windows cron 不崩 | 需包装 stream |
| 零硬编码路径 | 配置/环境变量全外置 | 整包可拷到任意机器 | 首次需引导配置 |

---

## 12. 当前本机的实际状态与缺口

基于 `bilibili_kb.db` 与 `--doctor` 的实测结果：

| 项目 | 实测值 | 判断 |
|---|---|---|
| 视频记录 | 171 条（`full=2` / `none=169`） | 历史数据 `processing_type` 未回填 |
| 字幕文件 | `transcripts/` 366 个 | 产物比记录多，说明大量视频实际已转写但状态未回写 |
| 订阅博主 | 5 位 | 正常 |
| 队列 | 371 条 / 完成 359 / **permanent_failed 12** | 12 条死任务无自动重试入口 |
| FFmpeg | **未安装** | 唯一阻断项，媒体处理全链路不可用 |
| Cookies | 剩余 40.3 天 | 正常 |

### 三个值得处理的缺口

1. **171 条 `none` 与 366 个字幕文件对不上**
   根因是加字段迁移时没回填。好消息是状态反推机制会自愈——
   首次 re-run 时每个步骤都被 `_exists` 命中而跳过，最终自动收敛到正确状态，
   **不会重复烧算力**。但建议补一个一次性的回填脚本，避免每次都做无用检查。

2. **12 条 `permanent_failed` 是死任务**
   没有 `--retry-failed` 之类的命令，只能人工 `--enqueue` 重新入队，
   而且 `enqueue_video` 只拦 `pending/running`，所以重新入队是能成功的。

3. **FFmpeg 缺失会让 80% 的能力不可用**
   不只是下载——提取音轨、合并音视频都依赖它，等于 Whisper 通道整个断掉。
   只有 CP 字幕通道（`--subtitle-only`）不依赖 FFmpeg，可以先用着。
