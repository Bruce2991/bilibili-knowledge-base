# 配置文件字段详解（config.yaml）

> 版本：0.5.0 | 适用：bilibili-knowledge-base
> 本文档详细解释每个配置项的含义、默认值、推荐值

---

## 一、文件位置

**查找顺序**（从高到低，找到第一个存在即用）：

1. `--config /path/to/config.yaml` 显式指定
2. 环境变量 `$BILIKB_CONFIG`
3. 当前工作目录（先找 `./config.yaml`，再找 `./config.json`）
4. 从 `scripts/` 向上逐级查找（最多 4 层）—— 兼容 skill 被平铺或嵌套安装
5. 用户配置目录：
   - Windows：`%APPDATA%\bilibili-knowledge-base\config.yaml`
   - macOS：`~/Library/Application Support/bilibili-knowledge-base/config.yaml`
   - Linux：`$XDG_CONFIG_HOME` 或 `~/.config/bilibili-knowledge-base/config.yaml`

**首次使用**（推荐，会自动脱敏派生模板）：

```bash
python scripts/run.py --init-config
# 覆盖已有文件: --init-config --force
```

也可以直接复制 `config.example.yaml` → `config.yaml` 再改。

---

## 二、三种配置方式（优先级从高到低）

| 方式 | 适用场景 | 示例 |
|------|----------|------|
| **命令行参数** | 临时覆盖 | `--data-root D:/tmp` |
| **环境变量** | **密钥不落盘**、多 agent 各自配置、CI/cron | `BILIKB_LLM_API_KEY=sk-xxx` |
| **config.yaml** | 长期固定配置 | 编辑文件，或用 `--config-set` 改单项 |

> 🔐 强烈建议 API Key 走环境变量，避免 `config.yaml` 被误提交或随 skill 分发时泄露。

### 环境变量命名规则

`BILIKB_` + 字段名的大写下划线形式：

| 环境变量 | 对应字段 |
|----------|----------|
| `BILIKB_DATA_ROOT` | `data_root` |
| `BILIKB_COOKIES_FILE` | `cookies_file` |
| `BILIKB_LLM_API_KEY` | `llm_api_key` |
| `BILIKB_WHISPER_MODEL` | `whisper_model` |
| `BILIKB_KEEP_VIDEO` | `keep_video`（1/true/yes/on） |
| `BILIKB_FFMPEG_PATH` | `ffmpeg_path` |
| `BILIKB_YT_DLP_PATH` | `yt_dlp_path` |
| `BILIKB_NODE_PATH` | `node_path` |

完整对照表见 [MIGRATION.md](MIGRATION.md#五环境变量对照表)。
另有无前缀别名：`OPENAI_API_KEY`、`MINIMAX_API_KEY`、`DEEPSEEK_API_KEY`、`MOONSHOT_API_KEY`。

### 路径写法

`data_root` 等路径字段支持四种写法，都会自动展开并归一化：

```json
"data_root": "D:/B站知识库"                        // 正斜杠（推荐，不用转义）
"data_root": "D:\\B站知识库"                       // 反斜杠（JSON 需双写）
"data_root": "~/bilibili-knowledge-base"           // 家目录
"data_root": "%USERPROFILE%/bilibili-knowledge-base"  // 环境变量（Windows）
"data_root": "$HOME/bilibili-knowledge-base"          // 环境变量（macOS/Linux）
```

---

## 二·补、字段分类速查

| 分类 | 字段数 | 是否必填 |
|------|--------|----------|
| 路径配置 | 7 | data_root 必填，其余可空 |
| 下载行为 | 3 | 否 |
| Whisper 转录 | 3 | 否（有默认值） |
| 任务调度 | 1 | 否 |
| 视频清理 | 1 | 否 |
| LLM 调用 | 6 | llm_api_key 必填（建议用环境变量） |
| B站认证 | 1 | cookies_file 必填 |
| **外部工具** | **3** | **否（留空自动探测）** |
| **内容处理器** | **1** | **否（留空自动探测）** |
| 高级配置（嵌套） | 3 | 否 |

### 外部工具字段（v0.5.0 新增）

| 字段 | 说明 | 留空时行为 |
|------|------|------------|
| `ffmpeg_path` | FFmpeg 可执行文件绝对路径 | 依次探测：PATH → 平台常见安装位置 → 兄弟 skill 的 ffmpeg-static |
| `yt_dlp_path` | yt-dlp 路径 | 探测 PATH；找不到时回退 `python -m yt_dlp` |
| `node_path` | Node.js 路径（仅下载 fallback 需要；取字幕已改为进程内调用，不再经 node） | 探测 PATH |

> **字幕引擎不再需要配置路径**：`bilibili-content-processor` 已整包并入本 skill 的 `engine/`，
> 走进程内调用。旧的 `content_processor_dir` / `BILIKB_CP_DIR` / `BILIKB_SKILLS_DIR`
> 已在 0.7.0 移除，写进配置也会被忽略。
>
> 探测不到时的表现：ffmpeg 缺失会被 `--doctor` 标记为**阻断问题**；
> yt-dlp / node 缺失只影响 fallback 下载，标记为**警告**。

---

## 三、字段详解

### 3.1 路径配置

#### `data_root`（必填）
- **类型**：字符串（绝对路径）
- **示例**：`"D:\\B站知识库"`（Windows）/ `"/Users/xxx/BilibiliKB"`（macOS/Linux）
- **说明**：所有数据（视频、音频、文本、数据库）都存在这下面
- **注意**：路径分隔符在 JSON 中要转义成 `\\`

#### `download_dir`、`audio_dir`、`transcript_dir`、`summary_dir`
- **类型**：字符串 或 `null`
- **默认值**：`null` → 自动用 `<data_root>/<子目录名>`
- **子目录名对应**：
  - `download_dir` → `downloads/`
  - `audio_dir` → `audio/`
  - `transcript_dir` → `transcripts/`
  - `summary_dir` → `summaries/`

#### `database_path`
- **类型**：字符串 或 `null`
- **默认值**：`null` → 自动用 `<data_root>/bilibili_kb.db`
- **说明**：SQLite 数据库文件，存视频元数据、处理状态、订阅等

---

### 3.2 下载行为

#### `max_downloads_per_session`
- **类型**：整数
- **默认值**：`20`
- **说明**：单次处理最多下载几个视频
- **建议**：
  - 订阅博主批量：`5-10`（避免被 412 限流）
  - 单个处理：`1` 即可

#### `download_delay`
- **类型**：整数（秒）
- **默认值**：`5`
- **说明**：两个下载请求之间的强制等待时间
- **建议**：B 站风控时建议调到 `10-15`

---

### 3.3 Whisper 转录（核心）

#### `whisper_model`
- **类型**：字符串
- **可选值**：`tiny` / `base` / `small` / `medium` / `large-v3`
- **默认值**：`base`
- **大小与精度**：

| 模型 | 大小 | 中文准确率 | 速度（10分钟视频） |
|------|------|------------|---------------------|
| tiny | 40MB | ⭐⭐ | 1-2 分钟（GPU）/ 8 分钟（CPU） |
| base | 150MB | ⭐⭐⭐ | 6 分钟（GPU）/ 45 分钟（CPU） |
| small | 500MB | ⭐⭐⭐⭐ | 12 分钟（GPU）/ 90 分钟（CPU） |
| medium | 1.5GB | ⭐⭐⭐⭐⭐ | 25 分钟（GPU）/ 3 小时（CPU） |
| large-v3 | 3GB | ⭐⭐⭐⭐⭐ | 45 分钟（GPU）/ 5 小时+（CPU） |

- **推荐**：`base` 起步，CPU 用户建议 `tiny` 或 `base`

#### `whisper_device`
- **类型**：字符串
- **可选值**：`""`（空，自动检测）/ `"cuda"` / `"cpu"`
- **默认值**：`""`（自动检测）
- **自动检测逻辑**：
  - 有 NVIDIA GPU + CUDA 驱动 → 用 `cuda`
  - 否则 → 用 `cpu`
- **注意**：Apple Silicon Mac 会被识别为 CPU 模式，但因 ARM 性能强，实际速度比 Intel Mac 快 3-5 倍

#### `whisper_compute_type`
- **类型**：字符串
- **可选值**：`float16` / `int8`
- **默认值**：`float16`
- **说明**：
  - `float16`：GPU 加速模式（NVIDIA GPU 才有效）
  - `int8`：低精度 CPU 模式，节省内存约 50%
- **建议**：CPU 用户用 `int8`，GPU 用户用 `float16`

---

### 3.4 任务调度

#### `default_update_frequency`
- **类型**：整数（秒）
- **默认值**：`86400`（24 小时）
- **说明**：检查订阅博主更新的默认频率
- **常用值**：
  - `3600` = 1 小时（高频）
  - `86400` = 24 小时（推荐）
  - `604800` = 7 天（低频）

---

### 3.5 视频清理

#### `keep_video`
- **类型**：布尔值
- **可选值**：`true` / `false`
- **默认值**：`false`
- **说明**：处理完是否保留原视频文件
- **建议**：`false`（视频文件大，但已转录成文字，删了省空间）
- **覆盖**：可用 CLI 参数 `--keep-video` / `--no-keep-video` 临时覆盖

---

### 3.6 LLM 调用

#### `use_external_llm`
- **类型**：布尔值
- **默认值**：`false`
- **说明**：是否调用外部 LLM API 自动整理文本
- **模式对比**：
  - `true`：转录完成后自动调用 LLM 做"修正错字+标点+分段+总结"
  - `false`：只生成转录文本（不调用 LLM），需手动处理

#### `llm_provider`
- **类型**：字符串
- **可选值**：`minimax` / `openai`
- **说明**：LLM 服务商标识
- **注意**：所有 OpenAI 兼容格式的 API（DeepSeek、月之暗面、智谱等）都用 `openai` + 自定义 `llm_api_base`

#### `llm_api_base`
- **类型**：字符串（URL）
- **默认值**：`"https://api.minimax.chat/v1"`
- **说明**：API 基础地址（OpenAI 兼容格式）

#### `llm_api_key`（敏感）
- **类型**：字符串
- **说明**：LLM 服务的 API Key
- **安全**：
  - ⚠️ 不要提交到 git
  - ⚠️ 不要发给别人
  - ⚠️ 不要放在公开文档示例中
- **存储建议**：也可改用环境变量 `BILIKB_LLM_API_KEY`（需代码支持，未来版本会加）

#### `llm_model`
- **类型**：字符串
- **示例**：
  - minimax：`"MiniMax-Text-01"` / `"MiniMax-M2.7"`
  - openai：`"gpt-3.5-turbo"` / `"gpt-4o"`

#### `openai_api_key`（敏感）
- **类型**：字符串
- **说明**：当 `llm_provider=openai` 时使用，可选

#### `openai_model`
- **类型**：字符串
- **默认值**：`"gpt-3.5-turbo"`
- **说明**：当 `llm_provider=openai` 时使用

---

### 3.7 B 站认证

#### `cookies_file`（必填）
- **类型**：字符串（绝对路径）
- **说明**：B 站登录 cookies 文件（Netscape 格式）
- **用途**：获取 UP 主视频列表、登录后可见的视频等
- **获取方式**：浏览器安装 "Get cookies.txt LOCALLY" 扩展 → 登录 bilibili.com → 导出
- **注意**：
  - 过期时间约 1 个月
  - 内含 SESSDATA 等敏感信息，**绝对不要发给任何人**

---

### 3.8 高级配置（嵌套对象）

#### `download` 块
```json
{
    "max_concurrent": 2,
    "global_interval": 1.0,
    "per_creator_interval": 3.0
}
```

| 字段 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `max_concurrent` | 整数 | 2 | 同时下载任务数。建议 1-3 |
| `global_interval` | 浮点(秒) | 1.0 | 全局请求间隔 |
| `per_creator_interval` | 浮点(秒) | 3.0 | 单个博主间隔 |

#### `processing` 块
```json
{
    "timeout_multiplier": 1.5,
    "default_timeout": 900,
    "min_timeout": 300,
    "max_timeout": 1800
}
```

- **超时计算公式**：`实际超时 = 视频时长 × timeout_multiplier`
- **范围限制**：结果会被夹在 `[min_timeout, max_timeout]` 之间
- **示例**：10 分钟视频，超时 = 600 × 1.5 = 900 秒（恰好 default_timeout）

#### `file_naming` 块
```json
{
    "video": "{safe_title}_{bvid}.mp4",
    "audio_extracted": "{safe_title}_{bvid}.mp3",
    "audio_stream": "{safe_title}_{bvid}.{ext}",
    "transcript_raw": "{safe_title}_{bvid}_raw.md",
    "summary": "{safe_title}_{bvid}.md",
    "knowledge_entry": "{bvid}.json"
}
```

- **可用变量**：
  - `{bvid}` - 视频 BV 号（必填，**强烈建议保留**）
  - `{safe_title}` - 清理非法字符后的标题（默认截断到 20 字）
  - `{creator_name}` - UP 主名
  - `{publish_date}` - 发布日期（YYYYMMDD 格式）
  - `{ext}` - 文件扩展名（m4a/mp3 等）
- **注意**：变量必须用大括号包裹；非变量字符会原样输出
- **升级提示**：0.7.0 之前音频/文字稿是 `{bvid}.mp3` / `{bvid}_raw.md`（不带标题）。
  老名字仍会被探测识别，不会重下；想统一命名见 `scripts/migrate_part_titles.py`

#### `file_layout` 块
```json
{
    "organize_by_creator": true,
    "organize_by_season": true
}
```

| 字段 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `organize_by_creator` | 布尔 | `true` | 产物按博主名再分一层：`downloads/某UP主/标题_BV.mp4` |
| `organize_by_season` | 布尔 | `true` | 视频属于播放合集时再分一层合集名：`downloads/某UP主/合集名/标题_BV.mp4` |

- 层次顺序固定 `博主 / 合集 / 多P汇总`，三个开关都不区分触发方式（订阅、单视频、合集一致）
- 关掉也只是**不再新分目录**：现有子目录里的文件照样能被递归探测到，不会重下

#### `fill_season`
- **类型**：布尔值
- **默认值**：`true`
- **说明**：订阅检查发现新视频属于某个播放合集时，是否把该合集里还没处理过的视频一起入队
- **跳过规则**：已在 `processing_jobs` 里（跑过 / 跑挂 / 正在跑）的一律不重复入队
- **关掉的影响**：只处理新视频本身（产物照样进合集目录），合集里的历史视频不会自动补齐

---

## 四、典型配置示例

### 4.1 Windows + NVIDIA GPU
```json
{
    "data_root": "D:\\B站知识库",
    "whisper_model": "small",
    "whisper_device": "cuda",
    "whisper_compute_type": "float16",
    "llm_api_key": "sk-xxxxxx",
    "cookies_file": "D:\\cookies.txt",
    "keep_video": false
}
```

### 4.2 macOS Apple Silicon
```json
{
    "data_root": "/Users/xxx/BilibiliKB",
    "whisper_model": "base",
    "whisper_device": "",
    "whisper_compute_type": "int8",
    "llm_api_key": "sk-xxxxxx",
    "cookies_file": "/Users/xxx/cookies.txt",
    "keep_video": false
}
```

### 4.3 Linux 服务器（无 GPU）
```json
{
    "data_root": "/data/bilikb",
    "whisper_model": "tiny",
    "whisper_device": "cpu",
    "whisper_compute_type": "int8",
    "llm_api_key": "sk-xxxxxx",
    "cookies_file": "/etc/bilikb/cookies.txt",
    "keep_video": false
}
```

---

## 五、调试小贴士

**Q: 改了 config.yaml 不生效？**
A: 重启脚本即可，配置是启动时一次性加载的。

**Q: 怎么确认当前生效的配置？**
A: 用 `--config-get <键名>` 读取单项，或 `--config-get` 输出全部；`--doctor` 也会显示当前加载的是哪个配置文件。

**Q: 字段名写错会怎样？**
A: 会被静默忽略，使用默认值。建议改完用 `--config-get <键名>` 复核是否真的写进去了。

**Q: 路径中的反斜杠怎么写？**
A: YAML 中推荐直接写正斜杠 `C:/Users/xxx`，无需转义；也可以写单引号包裹的 `'C:\Users\xxx'`。
**不要**用双引号包裹含反斜杠的路径，那会被当成转义字符导致解析失败。
