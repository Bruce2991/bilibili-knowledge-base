# bilibili-knowledge-base 迁移指南

> 版本：0.5.0（迁移优化版） | 适用：从 OpenClaw / QClaw 迁移到其他 OpenClaw 类产品或全新机器

本次改造聚焦两件事：**代码环境层面的可移植性**、**配置与易用性**。
下面按「迁移前 → 迁移中 → 迁移后」组织，可直接照做。

---

## 一、迁移前：在原机器做脱敏

原 skill 目录里有三样东西**不能带走**，否则在新机器上要么失效、要么泄露密钥：

| 项目 | 为什么不能带走 | 处理 |
|------|----------------|------|
| `config.json` | 含明文 API Key 与本机绝对路径（`C:\Users\<user>\...`） | 不带走；到新机器用 `--init-config` 重新生成 |
| `venv/` | 与创建它的 Python 绝对路径绑定（`pyvenv.cfg` 里写死了原机器路径），跨机必然失效 | 不带走；到新机器重建 |
| `bilibili_kb.db` | 0 字节残留（旧版默认 `data_root=CWD` 导致污染 skill 目录） | 已移入 `tools/legacy/`，可忽略 |

**迁移前自检**（确认没有密钥残留）：

```bash
grep -rn "sk-" --include="*.json" --include="*.py" . | grep -v config.json
```

> 建议：以后把 API Key 放进环境变量 `BILIKB_LLM_API_KEY`，`config.json` 里留空。
> 仓库已附 `.gitignore`，会自动排除 `config.json` / `venv/` / `*.db` / `*cookies*.txt`。

---

## 二、本次改了什么（v0.4.2 → v0.5.0）

### 2.1 代码环境层面（可移植性）

| # | 问题 | 修复 |
|---|------|------|
| 1 | **顶层 `import whisper`** —— 目标机没装 torch/whisper 时，连 `--queue-status` 都直接 ImportError 崩溃 | 改为**按需延迟导入**。`whisper` / `torch` / `requests` / `bilibili_api` 只在真正用到时才加载，缺依赖时给出可执行的安装提示而非崩溃 |
| 2 | 硬编码 `C:\Users\<user>\AppData\...\Python39\Scripts\yt-dlp.exe` | 删除，改为跨平台探测 |
| 3 | 硬编码 `C:\Users\<user>\.qclaw\skills\...`、路径写死某产品的 skill 根 | 删除，改为**相对 skill 目录自动探测兄弟 skill**（与具体产品无关） |
| 4 | FFmpeg 只探测 Windows Winget 路径，macOS/Linux 完全没覆盖 | 新增 `find_executable()`：配置项 → 环境变量 → PATH → 平台常见目录 → 兄弟 skill 的 ffmpeg-static |
| 5 | yt-dlp 找不到就放弃 | 新增回退 `python -m yt_dlp`（pip 装在 venv 里时 `which` 常常找不到，但模块一定能导入） |
| 6 | 硬编码调用 `node`，依赖另一 skill 的绝对路径 | 新增 `resolve_node_cmd()` 自动探测；字幕改为进程内调用（`bilibili-content-processor` 已并入 `engine/`），不再依赖任何兄弟 skill |
| 7 | 中文输出在 Windows 控制台/cron 下因 GBK 编码抛 `UnicodeEncodeError` 静默失败 | 启动时强制 stdout/stderr 为 UTF-8（`errors=replace`） |
| 8 | **`config.json` 不存在时 `file_config` 未定义 → NameError** | 修复：默认值完整声明 + 配置文件搜索失败时安全降级 |
| 9 | 无日志，cron 场景无法排错 | 新增日志双写：`<data_root>/logs/YYYY-MM-DD.log`（`--no-log-file` 可关） |
| 10 | 默认 `data_root=os.getcwd()`，会在 skill 安装目录里生成垃圾 db | 改为默认用户数据目录，不再污染 skill 本身 |

### 2.2 易用性（配置与命令）

| 新增 | 说明 |
|------|------|
| `--doctor` | **环境自检**：一次性列出 Python/平台、配置文件、data_root 可写性、ffmpeg/yt-dlp/node/CP 探测结果、可选依赖、cookies 有效期、数据库状态，并把问题分成「阻断」和「警告」 |
| `--json` | **结构化输出**：agent 层可直接 `json.loads(stdout)`，不必再从 stderr 里 grep `error_type`；同时带退出码（0=成功 / 1=失败） |
| `--init-config` | 派生一份脱敏的 `config.yaml`（完整保留中文注释，`--force` 覆盖） |
| `--dry-run` | 只打印将执行的操作与生效配置，不下载、不写库 |
| `--no-log-file` | 关闭日志文件 |
| 全量环境变量 | 任何配置都可用 `BILIKB_*` 覆盖，密钥无需落盘 |
| 密钥脱敏 | `--doctor` 中 API Key 显示为 `sk-c********7z9E` |
| `ffmpeg_path` / `yt_dlp_path` / `node_path` | 三个外部工具支持显式指定，兜底自动探测 |
| 依赖分级 | 拆成 `requirements-core.txt`（<5MB）与 `requirements-ml.txt`（~800MB），新机器可先装核心 |
| `setup.sh` / `setup.ps1` | 一键安装 + 工具检测 + 生成配置 + 自检 |

---

## 三、迁移步骤

### 3.1 拷贝文件

只拷这些（其余不要带）：

```
bilibili-knowledge-base/
├── SKILL.md
├── INSTALL.md
├── CONFIG_GUIDE.md
├── CHANGELOG.md
├── MIGRATION.md          ← 新增
├── config.example.yaml
├── requirements.txt      ← 改为引用下面两个文件
├── requirements-core.txt ← 新增
├── requirements-ml.txt   ← 新增
├── .gitignore            ← 新增
├── setup.sh              ← 新增 (macOS/Linux)
├── setup.ps1             ← 新增 (Windows)
└── scripts/
    └── bilibili_knowledge_base.py
```

### 3.2 安装

```bash
# macOS / Linux
bash setup.sh              # 只装核心依赖
bash setup.sh --with-ml    # 需要 Whisper 语音转写时

# Windows (PowerShell)
powershell -ExecutionPolicy Bypass -File setup.ps1
powershell -ExecutionPolicy Bypass -File setup.ps1 -WithMl
```

手动安装等价命令：

```bash
pip install -r requirements-core.txt
pip install -r requirements-ml.txt    # 可选
```

### 3.3 配置

```bash
python scripts/run.py --init-config
# 然后编辑 config.yaml: data_root / cookies_file
```

或完全不改文件，用环境变量：

```bash
export BILIKB_DATA_ROOT="D:/B站知识库"
export BILIKB_COOKIES_FILE="D:/cookies/bilibili.txt"
export BILIKB_LLM_API_KEY="sk-xxx"     # 推荐，避免密钥落盘
```

### 3.4 自检与试运行

```bash
python scripts/run.py --doctor
python scripts/run.py BV1xx411c7mD --download-only --dry-run
```

---

## 四、配置文件查找顺序

从高到低，找到第一个存在即停止：

1. `--config <path>`
2. `$BILIKB_CONFIG`
3. 当前工作目录（先找 `./config.yaml`，再找 `./config.json`）
4. 从 `scripts/` 向上逐级查找（最多 4 层）—— **兼容 skill 被平铺或嵌套安装**
5. 用户配置目录：
   - Windows：`%APPDATA%\bilibili-knowledge-base\config.yaml`
   - macOS：`~/Library/Application Support/bilibili-knowledge-base/config.yaml`
   - Linux：`$XDG_CONFIG_HOME` 或 `~/.config/bilibili-knowledge-base/config.yaml`

**单个字段的优先级**：命令行参数 > `BILIKB_*` 环境变量 > `config.yaml` > 默认值

---

## 五、环境变量对照表

规则：`BILIKB_` + 配置字段名的大写下划线形式。

| 环境变量 | 对应配置 | 类型 |
|----------|----------|------|
| `BILIKB_CONFIG` | — | 配置文件路径 |
| `BILIKB_DATA_ROOT` | `data_root` | 路径 |
| `BILIKB_DOWNLOAD_DIR` | `download_dir` | 路径 |
| `BILIKB_AUDIO_DIR` | `audio_dir` | 路径 |
| `BILIKB_TRANSCRIPT_DIR` | `transcript_dir` | 路径 |
| `BILIKB_SUMMARY_DIR` | `summary_dir` | 路径 |
| `BILIKB_KNOWLEDGE_BASE_DIR` | `knowledge_base_dir` | 路径 |
| `BILIKB_DATABASE_PATH` | `database_path` | 路径 |
| `BILIKB_COOKIES_FILE` | `cookies_file` | 路径 |
| `BILIKB_FFMPEG_PATH` | `ffmpeg_path` | 路径 |
| `BILIKB_YT_DLP_PATH` | `yt_dlp_path` | 路径 |
| `BILIKB_NODE_PATH` | `node_path` | 路径 |
| `BILIKB_WHISPER_MODEL` | `whisper_model` | 字符串 |
| `BILIKB_WHISPER_DEVICE` | `whisper_device` | 字符串 |
| `BILIKB_LLM_API_KEY` | `llm_api_key` | 字符串（**推荐**） |
| `BILIKB_LLM_API_BASE` | `llm_api_base` | 字符串 |
| `BILIKB_LLM_MODEL` | `llm_model` | 字符串 |
| `BILIKB_KEEP_VIDEO` | `keep_video` | 布尔（1/true/yes/on） |
| `BILIKB_USE_EXTERNAL_LLM` | `use_external_llm` | 布尔 |
| `BILIKB_CHECK_CREATOR_INTERVAL` | `check_creator_interval` | 数字 |

**通用别名**（无 `BILIKB_` 前缀，仅在显式配置为空时兜底）：

| 环境变量 | 写入字段 |
|----------|----------|
| `OPENAI_API_KEY` | `openai_api_key` |
| `MINIMAX_API_KEY` / `DEEPSEEK_API_KEY` / `MOONSHOT_API_KEY` | `llm_api_key` |

---

## 六、路径写法（不再被反斜杠折磨）

`data_root` 等路径字段现在支持四种写法，会自动展开与归一化：

```json
{
  "data_root": "D:/B站知识库",
  "data_root": "D:\\B站知识库",
  "data_root": "~/bilibili-knowledge-base",
  "data_root": "%USERPROFILE%/bilibili-knowledge-base",
  "data_root": "$HOME/bilibili-knowledge-base"
}
```

---

## 七、迁移后常见问题

**Q：`--doctor` 报「未找到 ffmpeg」**
A：必需项。Windows `winget install Gyan.FFmpeg`；macOS `brew install ffmpeg`；Linux `sudo apt install ffmpeg`。
装了但不在 PATH 时，用 `BILIKB_FFMPEG_PATH` 或 `config.yaml` 的 `ffmpeg_path` 直接指到可执行文件。

**Q：`--doctor` 报 whisper / torch 缺失，但我只想下载视频**
A：可以忽略。只有走「语音转写」全流程才需要。需要时再 `pip install -r requirements-ml.txt`。

**Q：还需要另外安装 bilibili-content-processor 吗？**
A：不需要。该 skill 已整包并入本 skill 的 `engine/`，取字幕走进程内调用，
`--mode subtitle` 直接可用；也没有任何需要配置的路径项。

**Q：Cookies 提示已过期**
A：`SESSDATA` 通常 1 个月过期，`--doctor` 会显示剩余天数。重新从浏览器导出覆盖即可。

**Q：cron 定时任务里中文输出报错**
A：已修复（启动即强制 UTF-8）。日志同时写入 `<data_root>/logs/YYYY-MM-DD.log`，排查看那里。

**Q：不想把 API Key 写进文件**
A：留空 `llm_api_key`，改用环境变量 `BILIKB_LLM_API_KEY`。`--doctor` 里也会脱敏显示。

---

## 八、兼容性说明

- **Python**：3.9+（推荐 3.10+）。已在 Windows / macOS / Linux 的路径处理上做统一适配。
- **破坏性变更**：
  - `data_root` 默认值从「当前工作目录」改为「用户数据目录」。若你原先依赖 CWD 行为，请在 `config.json` 显式指定 `data_root`。
  - `main()` 现在返回退出码并且 `__main__` 使用 `sys.exit()`。cron 中可直接用退出码判断成败。
- **向后兼容**：所有原有命令行参数与 `config.json` 字段均保持不变，旧配置文件可直接继续使用。

---

## 九、从 0.6.x 升级到 0.7.x

这一版有两条会影响你**磁盘上已有文件**的改动，都做了兼容处理，升级不会重下任何东西。

### 9.1 文件名变了

产物从 `{BV}_raw.md` 变成 `{标题前20字}_{BV}_raw.md`（视频/音频/文字稿/总结四类都一样），
多 P 视频的产物从 `P2.mp4` 变成 `{标题前20字}_{BV}_P2.mp4`。

探测规则**同时认新旧两种名字**，所以升级后老文件照样算"已存在"，不会重下、不会重转写。
如果想把老文件也统一成新名字（纯粹为了可读性），跑一次迁移：

```bash
python scripts/migrate_part_titles.py --data-root /你的/数据目录 --dry-run   # 先看会改什么
python scripts/migrate_part_titles.py --data-root /你的/数据目录             # 真改
```

脚本会：改名前自动备份数据库 → 把 `P{n}.*` 改名成新形式 → 更新数据库里的路径列
→ 顺手补上分P 标题与 `cid`。目标文件已存在时跳过，用户自己改过的名字不碰。
**不跑也不影响使用**，老名字会一直能被识别。

### 9.2 产物多了一层目录

开启 `file_layout.organize_by_creator`（默认开）后，产物会多一层博主目录：

```
downloads/某UP主/标题前20字_BV.mp4
downloads/某UP主/标题前20字_BV/标题前20字_BV_P2.mp4   # 多P
```

探测是递归扫描的，老的平铺文件照样能找到。不想要这一层就在配置里关掉：

```yaml
file_layout:
  organize_by_creator: false
```

### 9.3 数据库自动升级

首次运行会自动建 `video_parts` 表、给 `knowledge_entries` 加 `page` 列，
老数据原样保留。`video_parts` 是新增的，没有历史数据要迁。

---

*生成时间：2026-10-09*
