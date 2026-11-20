---
name: bilibili-content-processor
description: B站视频字幕处理工具：单视频+批量下载字幕，多轨道候选轮换（串轨自动换下一轨道），支持三层校验（异常/比例时长/关键词）、Cookie 管理、三种字幕格式复选、环境依赖自检、临时目录原子保存、指数退避重试、关键词匹配度低时标记需人工确认、SDK 模式调用；免安装脚本入口 + JSON 输出，可直接复制到其他 openclaw/agent 平台迁移复用。触发条件：B站链接、BV号、"处理B站视频"、"提取字幕"、"下载B站字幕"、"批量下载字幕"等请求。
user-invocable: true
version: 1.4.1
---

# Bilibili Content Processor

B 站视频字幕处理工具，Python 重构版（v1.0.0 起，当前 v1.4.1）。支持单视频 + 批量处理，提供 SDK 调用模式 + CLI JSON 契约，供其他 skill / agent 集成。

> ⚠️ **命令前缀怎么读**：本文里的 `python -m bilibili_processor ...` 是**等价简写**，仅当已执行过
> `pip install -e .`（方式 C）时才能直接敲。仓库默认形态（方式 A）没有安装包，直接敲会报
> `No module named bilibili_processor`。未安装时请用统一入口 `scripts\run.cmd` / `scripts\run.ps1` /
> `scripts/run.sh`，把同样的参数接在后面即可（实例：`scripts\run.ps1 doctor --json`）。

## 能力一览

| 功能 | 说明 |
|------|------|
| **字幕提取** | **多轨道候选轮换**：按优先级逐轨道下载校验，某轨道串轨自动换下一条（原生中文 > AI中文 > 原生英文 > AI英文 > 其他） |
| **多格式输出** | 支持 SRT / Markdown / TXT 三种字幕格式复选（`to_json_metadata` 保留为元数据导出函数） |
| **字幕三层校验** | 异常检测（换轨道）→ 比例制时长验证（换轨道）→ 关键词匹配（警告） |
| **前置闸门** | 拿不到视频时长直接终止，不冒串轨风险 |
| **Cookie 管理** | 支持 Netscape / JSON / 纯文本三种 Cookie 文件格式 |
| **批量并发** | asyncio + 信号量控制并发，支持进度回调、入参去重、跳过已处理 |
| **健壮性** | 分层异常、tenacity 指数退避、412/429 自动重试、pydantic 配置 schema 校验 |
| **存储** | SQLite 替代 JSON（原子事务 + 索引 + 去重） |
| **SDK 模式** | `process_video` / `BatchProcessor` / `BilibiliAPI` 均可被其他代码 import 调用 |
| **结构化日志** | loguru 支持 console / json 两种格式，可输出到文件 |
| **可迁移 / 免安装** | 整包复制即可用：`scripts/run.*` 直接用系统 Python，只检测不自动装；缺 Python/依赖/冲突时给出结构化诊断与方案，用户对话确认后再显式安装；`scripts/setup.*` 可显式预装 |
| **Agent 集成契约** | 所有 CLI 子命令支持 `--json`，stdout 只输出一个 JSON 对象，日志走 stderr |
| **路径可移植** | 相对路径一律相对配置文件目录解析，不受 cwd 影响；支持环境变量覆盖关键路径 |

---

## 快速开始

### 0. 部署方式选择

| 方式 | 适用场景 | 命令 |
|------|---------|------|
| **A. 直接调用**（推荐，默认） | 直接用**系统 Python**；自动检测环境，缺 Python/依赖/冲突时**只提示、不自动安装**，由用户在对话中确认方案 | Windows: scripts\run.ps1 / scripts\run.cmd；Linux/macOS: scripts\run.sh |
| **B. 显式安装**（确认方案后） | 已确认要装依赖：默认装到系统 Python；加 -Venv / --venv 才创建隔离 venv | scripts\setup.ps1（Windows）/ scripts\setup.sh（Linux/macOS） |
| **C. 开发模式安装** | 二次开发/跑测试 | pip install -e ".[dev]" 然后 python -m bilibili_processor ... |

> **环境策略（v1.4.0 起）**：启动器/bootstrap **只检测、不自动安装、不自动建 venv**，优先直接用系统 Python。
> 检测到问题时以**退出码 10 + 契约 JSON**（含 status 与 options）返回，调用方 agent 应先在
> **对话**中向用户说明并取得确认，再执行对应的显式安装命令。

诊断 status 取值与处理：

| status | 含义 | 对话中给用户的方案（options） |
|--------|------|------------------------------|
| no_python | 未找到 Python | 安装 Python 3.10+（install_python） |
| python_too_old | Python 版本 < 3.10 | 升级 Python（install_python） |
| missing_deps | Python 正常但缺依赖（列出缺失包） | 装到系统 Python（install_system）/ 建隔离 venv（install_venv） |
| dependency_conflict | 已装版本不满足 requirements（列出 要求/已装） | 升级系统 Python 依赖 / 建隔离 venv |
| ready | 环境就绪 | —— |

显式安装命令（**用户确认后** agent 才调用）：

    python scripts/bootstrap.py --install-system   # 装到系统 Python（各 skill 共享，默认推荐）
    python scripts/bootstrap.py --install-venv     # 或在 skill 内创建独立 venv（隔离备选）

| 环境变量 | 作用 |
|---------|------|
| BCP_PIP_INDEX=<url> | 指定 pip 源，如 https://pypi.tuna.tsinghua.edu.cn/simple |
| BCP_PYTHON=<path> | 指定优先使用的系统解释器 |
### 1. 安装依赖（需用户确认，不自动执行）

先跑 scripts\run.* doctor 看诊断；在对话中确认方案后再装：

```bash
# 显式安装：默认装到系统 Python + 自检
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1   # Windows
bash scripts/setup.sh                                        # Linux / macOS

# 手动装到当前 Python
pip install -r requirements.txt

# 需要隔离环境（不碰系统 Python）
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 -Venv   # Windows
bash scripts/setup.sh --venv                                       # Linux / macOS
```
### 2. 生成配置文件

```bash
# 复制示例配置（推荐，带完整中文注释）
cp config.example.yaml config.yaml          # Windows: copy config.example.yaml config.yaml

# 或让程序生成默认配置
python -m bilibili_processor config init ./config.yaml
```

### 3. 配置 Cookie

编辑 `config.yaml`，填写 `cookie_file`（相对路径相对 config.yaml 所在目录）：

```yaml
cookie_file: ./secrets/bilibili_cookies.txt

output:
  save_dir: ./output
  formats: [srt, markdown]
```

Cookie 文件支持三种格式：
- **Netscape**（浏览器插件导出，形如 `# Netscape HTTP Cookie File`）
- **JSON**：`[{"name":"SESSDATA","value":"xxx"}]`
- **纯文本**：`SESSDATA=xxx; bili_jct=yyy`

### 4. 校验配置 & Cookie

```bash
python -m bilibili_processor doctor           # 环境自检（依赖/Cookie/目录/数据库/解析后路径）
python -m bilibili_processor cookie           # 校验 Cookie 有效性
python -m bilibili_processor config validate  # 校验配置文件
```

> 未执行 `pip install -e .` 时把前缀换成 `scripts\run.ps1`（Windows）或 `bash scripts/run.sh`（Linux/macOS），参数不变。
> `cookie` 会联网调用 `/x/web-interface/nav`：Cookie 本身有效但网络不通时返回 `valid: null` +
> `reason: "api_unreachable: ..."`，**不等于 Cookie 失效**，重试即可。

### 5. 处理视频

```bash
# 单视频
python -m bilibili_processor process BV1xxx
python -m bilibili_processor process BV1xxx --no-confirm --output ./subs

# 批量（直接传 BV 号）
python -m bilibili_processor batch BV1xxx BV2xxx BV3xxx
python -m bilibili_processor batch BV1xxx BV2xxx --concurrent 3

# 批量（从文件读取，每行一个 BV 号）
python -m bilibili_processor batch --file videos.txt

# 强制重新处理（包括已成功的）
python -m bilibili_processor batch BV1xxx --force
```

---

## 部署与迁移（换机 / 换平台）

本 skill 设计为**整包可复制**：把 `bilibili-content-processor` 目录整体复制到新机器/新平台，按下面 4 步即可。

```text
1) 复制整个 skill 目录（不带 venv/；venv 与机器/绝对路径绑定，带了也失效）
2) copy config.example.yaml config.yaml  ->  改 cookie_file 指向本机 Cookie
3) scripts\run.ps1 doctor  /  bash scripts/run.sh doctor   ->  全绿即可用
   （首次跑 run 只检测、给出诊断；在对话中确认方案后跑 scripts\setup.ps1 安装依赖）
```

**换机需要改的只有 3 处**（都在 `config.yaml`）：

| 字段 | 说明 |
|------|------|
| `cookie_file` | 本机 B 站 Cookie 文件路径 |
| `output.save_dir` | 字幕输出目录（相对路径=相对 config.yaml 所在目录） |
| `storage.processed_db` | 处理记录库位置（同上） |

**Agent 调用统一入口**（任何语言/任何 cwd 都能用：自动选系统解释器、自动注入 `PYTHONPATH`、自动 UTF-8；环境未就绪时退出码 10 + JSON 诊断，需在对话中确认后才安装）：

```powershell
# Windows（推荐用 run.cmd：纯批处理，不受 PowerShell 执行策略限制）
<skill-dir>\scripts\run.cmd process BV1xx411c7mD --no-confirm --json
<skill-dir>\scripts\run.cmd batch --file videos.txt --json

# Windows（PowerShell）——必须带 -ExecutionPolicy Bypass
powershell -NoProfile -ExecutionPolicy Bypass -File <skill-dir>\scripts\run.ps1 doctor --json
```

```bash
# Linux / macOS
bash <skill-dir>/scripts/run.sh process BV1xx411c7mD --no-confirm --json
```

### 新机器开箱清单（agent 直接使用前先确认）

| 前置条件 | 不满足时的表现 | 处理 |
|---------|---------------|------|
| **Python ≥ 3.10** | 无 Python 退出码 127；版本过低退出码 10 | 安装/升级 Python 3.10+（见 options: install_python） |
| **安装依赖需联网** | 缺依赖/冲突退出码 10（不自动装）；安装失败退出码 2 | 对话确认后 `pip install -r requirements.txt`，或设 `BCP_PIP_INDEX` 镜像 |
| **给足超时**（装依赖 1-2 分钟） | agent 的 exec 超时中断 → 看起来像“工具无响应” | 对话确认后单独跑一次 `scripts\setup.ps1`（不设短超时），之后每次调用都是秒回 |
| **config.yaml 存在且路径对本机有效** | `doctor --json` 返回 `ok=false` + `issues[]` | 从 `config.example.yaml` 复制后改 3 处（见上表） |

> 建议 agent 首次接管该 skill 时的顺序：`doctor --json` → 若 `ok=false` 按 `issues[].fix` 处理 → 再 `process`。
> 全程不用 `pip install -e .`，也不依赖 console script。

**环境变量覆盖**（容器 / 多实例部署时无需改配置文件）：

| 变量 | 作用 |
|------|------|
| `BILIBILI_PROCESSOR_CONFIG` | 指定配置文件路径 |
| `BILIBILI_PROCESSOR_COOKIE_FILE` | 覆盖 `cookie_file` |
| `BILIBILI_PROCESSOR_OUTPUT_DIR` | 覆盖 `output.save_dir` |
| `BILIBILI_PROCESSOR_DB_PATH` | 覆盖 `storage.processed_db` |
| `BCP_PIP_INDEX` / `BCP_PYTHON` | 控制 pip 源 / 指定系统解释器（见「部署方式选择」） |

**路径解析规则（重要）**：相对路径一律相对**配置文件所在目录**，不相对当前工作目录。
因此从任意 cwd（含 workspace 根目录）调用，都不会把数据库/字幕散落到意外位置。

---

## Agent 集成契约（--json）

所有子命令加 `--json` 后，**stdout 只输出一个 JSON 对象**，日志走 stderr，便于下游 `json.loads`。

```bash
python -m bilibili_processor process BV1xxx --no-confirm --json
python -m bilibili_processor batch BV1xxx BV2xxx --json
python -m bilibili_processor cookie --json
python -m bilibili_processor doctor --json
python -m bilibili_processor config validate --json
python -m bilibili_processor processed list --json
python -m bilibili_processor processed stats --json
```

**通用约定**：顶层 `ok: bool`；失败时必有 `error`，可能带 `error_type`（`config_error` / `environment` /
`bad_args` / `cookie_not_set` / `cookie_parse_error`）。**退出码**：`process` 成功 0 / 失败 1；`batch` 全成功 0 / 有失败 2；其余失败 1。

**process 输出**（节选）：

```json
{
  "ok": true,
  "command": "process",
  "result": {
    "success": true,
    "bvid": "BV1xx411c7mD",
    "title": "...",
    "author": "...",
    "subtitle_type": "AI",
    "subtitle_count": 412,
    "attempts": 2,
    "requires_review": false,
    "review_reasons": [],
    "files": {"srt": "...\\UP主名\\标题.srt", "markdown": "..."}
  }
}
```

**失败时 `result` 的关键字段**：

```json
{
  "ok": false,
  "command": "process",
  "result": {
    "success": false,
    "bvid": "BV1xx411c7mD",
    "error": "视频无字幕: BV1xx411c7mD",
    "error_code": "no_subtitle",
    "attempts": 1
  }
}
```

`error_code` 取值（稳定、机器可读，**上游请优先用它分支，不要搜日志关键字**）：

| error_code | 含义 | 是否该重试 |
|---|---|---|
| `no_subtitle` | 该视频本来就没有字幕 | 否（确定性） |
| `subtitle_empty` | 拿到了字幕轨但内容为空 | 否（确定性） |
| `cookie_expired` | 未登录 / Cookie 失效 | 更新 Cookie 后重试 |
| `subtitle_anomaly` | 字幕异常（重复/乱码/过短） | 换轨道后仍失败才上报 |
| `subtitle_duration_mismatch` | 字幕时长与视频对不上（串轨） | 同上 |
| `rate_limited` | 412/429 限流 | 等一段时间重试 |
| `video_not_found` | 视频不存在/已删 | 否 |
| `api_error` | B 站接口报错 | 可重试 |

**batch 输出**（节选）：

```json
{
  "ok": true,
  "command": "batch",
  "summary": {
    "total": 3, "success": 2, "failed": 0, "skipped": 1,
    "retried": 1, "needs_review": 0, "duration_sec": 12.3,
    "results": [ { "success": true, "bvid": "...", "files": {}, "requires_review": false } ]
  }
}
```

> 判断结果请用 JSON 字段（`ok` / `success` / `requires_review`），不要靠解析 emoji 或中文关键字。

---

## 与其他 skill 集成（示例）

下游 skill 需要字幕时，推荐子进程调用统一入口（不要依赖 console script）：

```python
import json, subprocess

SKILL_DIR = r"<path-to>/bilibili-content-processor"
r = subprocess.run(
    ["powershell", "-ExecutionPolicy", "Bypass", "-File", f"{SKILL_DIR}\\scripts\\run.ps1",
     "process", bvid, "--no-confirm", "--json"],
    capture_output=True, text=True, encoding="utf-8", timeout=600,
)
data = json.loads(r.stdout)          # 只解析 stdout；日志在 stderr
if data["ok"]:
    files = data["result"]["files"]  # {"srt": path, "markdown": path, ...}
```

> 注：旧版 Node 入口 `process.js` 已在 v1.0.0 移除。历史上引用 `process.js` 的调用方（如
> `bilibili-knowledge-base` 的 `--subtitle-only`）需要改为上面的调用方式才能继续工作。

---

## 完整配置项（config.yaml）

```yaml
# ==================== 必需配置 ====================
cookie_file: ./secrets/bilibili_cookies.txt   # 相对路径相对本文件所在目录

# ==================== 输出 ====================
output:
  save_dir: ./output                  # 相对路径=相对 config.yaml 所在目录
  formats: [srt, markdown]            # srt / markdown / txt（1-3 个）
  encoding: utf-8-bom                 # utf-8 或 utf-8-bom
  organize_by_uploader: true
  max_title_length: 80

# ==================== 字幕校验（三层机制） ====================
validation:
  enabled: true
  # 第一层：异常检测
  min_subtitle_count: 20
  max_repeat_ratio: 0.5
  max_garbled_ratio: 0.3
  max_line_length: 100
  # 第二层：比例制时长验证
  duration_enabled: true
  duration_upper_ratio: 0.15        # 上界比例（字幕超过 视频时长×15% 判串轨）
  duration_upper_min_sec: 12        # 上界最小绝对容差；实际上界=max(此值, 时长×比例)
  coverage_thresholds: {600: 0.18, 300: 0.22, 180: 0.25}  # 覆盖率下界分级
  min_duration_sec: 5
  # 第三层：关键词匹配
  keyword_threshold: 0.1
  keyword_source: title               # title / desc / both / all

# ==================== 重试 ====================
retry:
  enabled: true
  max_attempts: 3                     # 含首次，最多尝试次数
  base_delay_sec: 10.0
  exponential: true                   # 指数退避（10s → 20s → 40s）
  max_delay_sec: 120.0

# ==================== 批量 ====================
batch:
  max_concurrent: 2                   # 建议 ≤3，避免触发 412 限流
  process_interval_sec: 3.0
  api_interval_sec: 1.0
  rate_limit_base_delay_sec: 15.0
  rate_limit_max_retries: 3

# ==================== HTTP ====================
http:
  timeout_sec: 15.0
  user_agent: "Mozilla/5.0 ..."
  retry_status_codes: [412, 429, 500, 502, 503, 504]  # 需要自动重试的状态码
  retry_max_attempts: 0               # 0 = 自动（可重试状态码数 + 1）
  retry_base_delay_sec: 1.0           # HTTP 层指数退避基础延迟（1s→2s→4s...）
  retry_max_delay_sec: 30.0           # HTTP 层单次等待上限

# ==================== 日志 ====================
logging:
  level: INFO                         # DEBUG / INFO / WARNING / ERROR
  format: console                     # console / json
  file: null                          # ./logs/processor.log

# ==================== 存储 ====================
storage:
  processed_db: ./data/processed.db   # 相对路径=相对 config.yaml 所在目录
```

> 完整带注释的模板见 `config.example.yaml`；字段类型/范围见 `src/bilibili_processor/config.py` 的 pydantic Field。

---

## 字幕校验三层机制

### 第一层：异常检测（阻断 → 触发重试）
任一条件触发即视为异常，**阻断保存并触发重试**：
- 字幕条数过少（< 20）
- 重复内容占比过高（> 50%）
- 疑似乱码（无效字符 > 30%）
- 时间戳不递增
- 单条字幕过长（> 100 字符，且占比 > 30%）

### 第二层：比例制时长验证（换轨道信号）
取所有条目 `from/to` 的全局最大值与视频时长比较（v1.3.0 起，参考成熟浏览器扩展）：
- **上界**：字幕最大时间 > 视频时长 + max(12s, 视频时长×15%) → 判串轨
- **下界（覆盖率）**：字幕最大时间/视频时长 低于分级阈值 → 判串轨
  （≥10 分钟覆盖 18%、≥5 分钟 22%、≥3 分钟 25%）
- 视频时长 < 5 秒时跳过
- **不匹配时先在轮内换下一条轨道；本轮所有轨道都失败才整体重试**

> 旧版固定 ±120s 容差对中短视频过宽松（5 分钟视频偏差 120s = 40%），且只看最后一条，
> 容易漏检串轨；比例制 + 覆盖率模型可同时抓住「字幕过长」和「字幕只覆盖一截」。

### 第三层：关键词匹配（仅警告）
从标题 / 简介 / 标签提取关键词，命中率低于阈值时**仅警告不阻断**：
- ASR 识别误差很常见（如「DeepSeek」→「deep sick」），命中率低不代表字幕错误
- 阈值默认 0.1

### 轨道轮换与自动重试
- 异常检测 / 时长不匹配 → **先换轮内下一条轨道**（不同语言是独立生成任务，同时串轨概率极低）
- 本轮所有轨道均失败 → 指数退避后整体重拉（15s → 30s → 60s）
- 最终成功 → 自动清理临时文件
- 重拉耗尽但最后一轮有内容 → 保存最后一次结果（带人工确认警告）

---

## CLI 命令一览

```bash
python -m bilibili_processor --help

# 单视频
python -m bilibili_processor process BV1xxx --no-confirm
python -m bilibili_processor process BV1xxx -o ./subs --no-confirm --json

# 批量
python -m bilibili_processor batch BV1xxx BV2xxx BV3xxx
python -m bilibili_processor batch --file videos.txt --concurrent 3
python -m bilibili_processor batch BV1xxx --force          # 强制重新处理

# Cookie 校验
python -m bilibili_processor cookie [--json]

# 配置管理
python -m bilibili_processor config init <path>            # 生成配置模板
python -m bilibili_processor config show                   # 显示当前配置（含路径解析结果）
python -m bilibili_processor config validate [--json]      # 校验配置合法性

# 环境自检（换机第一步）
python -m bilibili_processor doctor [--json]

# 处理记录
python -m bilibili_processor processed list [--status success] [--limit 100] [--json]
python -m bilibili_processor processed stats [--json]
python -m bilibili_processor processed reset BV1xxx
```

---

## SDK 调用模式（供其他 skill / agent 调用）

```python
from bilibili_processor import (
    load_config,
    process_video,         # async
    process_video_sync,    # sync
    BatchProcessor,
    run_batch_sync,
    ProcessedStore,
    validate_environment,  # 环境依赖检测
)

# ==================== 加载配置 ====================
# 相对路径相对配置文件所在目录解析；不传参数则按 显式 > 环境变量 > cwd > skill 根目录 查找
config = load_config("<skill-dir>/config.yaml")

# ==================== 环境检测（推荐在处理前调用）====================
report = validate_environment(config)
if report.has_errors:
    print(report.format())  # 友好提示 + 修复建议
    raise SystemExit(1)

# ==================== 单视频（同步） ====================
from bilibili_processor import process_video_sync

result = process_video_sync("BV1xxx", config=config)
if result.success:
    print(f"✅ {result.title}")
    print(f"文件: {result.files}")
else:
    print(f"❌ {result.error}")

# ==================== 单视频（异步） ====================
import asyncio
from bilibili_processor import process_video

async def handle_one():
    result = await process_video("BV1xxx", config=config)
    return result

asyncio.run(handle_one())

# ==================== 批量（带进度回调） ====================
from bilibili_processor import run_batch_sync

def on_progress(event: dict):
    """event 示例：
    {"event": "worker_start", "bvid": "BV1xxx", "title": "...", "completed": 0, "total": 5}
    {"event": "attempt_start", "bvid": "BV1xxx", "attempt": 2, "max_attempts": 3}
    {"event": "batch_complete", "success": 4, "failed": 1, "skipped": 0, "duration_sec": 12.3}
    """
    print(f"[{event.get('completed', 0) + 1}/{event.get('total', 0)}] {event.get('title', '')}")

summary = run_batch_sync(
    ["BV1xxx", "BV2xxx", "BV3xxx"],
    config=config,
    on_progress=on_progress,
)
print(f"成功 {summary.success}/{summary.total}")

# 异步批量 + 精细控制
import asyncio
from bilibili_processor import BatchProcessor, ProcessedStore

async def main():
    store = ProcessedStore(config.storage.processed_db)
    async with BatchProcessor(config, store, on_progress=on_progress, force=False) as batch:
        batch.enqueue_many(["BV1xxx", "BV2xxx"])
        summary = await batch.run()
        return summary

asyncio.run(main())
```

### 高级：直接调用 API 客户端

```python
from bilibili_processor import BilibiliAPI, load_config

config = load_config(...)
import asyncio

async def main():
    async with BilibiliAPI(config.http, cookie="SESSDATA=xxx") as api:
        # 校验 Cookie
        cookie_info = await api.validate_cookie()
        print(f"用户: {cookie_info.uname}")

        # 获取视频信息
        info = await api.get_video_info("BV1xxx")
        print(f"{info.title} - {info.duration_str}")

        # 获取字幕轨道
        tracks = await api.get_subtitle_tracks(info.bvid, info.cid)
        for t in tracks:
            print(f"  [{t.lan}] {t.lan_doc} - {t.url[:60]}...")

asyncio.run(main())
```

### 高级：自定义字幕保存流程（临时目录）

```python
from bilibili_processor import (
    load_config, save_subtitle_to_temp, promote_temp_to_final, cleanup_temp_files,
)
from bilibili_processor.models import VideoInfo, SubtitleItem

config = load_config(...)
items = [...]   # 从 BilibiliAPI 下载得到
video_info = VideoInfo(bvid="BV1xxx", title="...", ...)

# 1. 存到临时目录（中间状态）
temp_files = save_subtitle_to_temp(items, video_info, "AI", config, attempt=1)

# 2. 验证后发现有问题，清理临时文件
if some_validation_failed:
    cleanup_temp_files(temp_files)
    return

# 3. 验证通过，原子移动到最终目录
final_files = promote_temp_to_final(temp_files, video_info, config)
print(f"文件已保存到最终目录: {final_files}")
```

---

## 数据存储

### SQLite (默认)

- 路径：`./data/processed.db`（相对 config.yaml 所在目录；可配置或用 `BILIBILI_PROCESSOR_DB_PATH` 覆盖）
- Schema：`bvid` (PK), `mid`, `title`, `status`, `retry_count`, `error`, `processed_at`, `created_at`
- 索引：`status`, `mid`, `processed_at`
- 用途：去重（已 success 的自动跳过）+ 状态跟踪 + 失败重试

```bash
python -m bilibili_processor processed list --limit 50
python -m bilibili_processor processed stats
python -m bilibili_processor processed reset BV1xxx     # 重置后下次 batch 会重新处理
```

状态共 5 种：`success` / `needs_review`（已保存但需人工确认）/ `failed` / `exhausted` / `skipped`。
批量处理时只跳过 `success`，`needs_review` 下次仍会重跑。

### 文件输出

- 默认按 UP 主分目录：`save_dir/UP主名/标题.srt` 等
- 可关闭：`organize_by_uploader: false`
- 文件名自动清理非法字符 + 截断（默认 80 字符）

---

## 与旧版（v0.3.0 Node.js）的迁移对照

| 旧版（v0.3.0 Node.js） | 新版（v1.0.0 Python） |
|------------------------|------------------------|
| `node process.js BV1xxx` | `python -m bilibili_processor process BV1xxx`（或 `scripts\run.ps1 process BV1xxx`） |
| `node auto-batch.js BV1 BV2` | `python -m bilibili_processor batch BV1 BV2` |
| `node uploader-subscriber.js check` | ❌ 已移除（订阅逻辑去掉） |
| `node uploader-subscriber.js add` | ❌ 已移除 |
| `config.json` | `config.yaml`（YAML 更易读） |
| `subscriptions.json` / `processed.json` | `data/processed.db`（SQLite） |
| 无 SDK 模式 | `from bilibili_processor import ...` |
| `console.log` | `loguru`（console + json + 文件） |
| 手写 HTTP 重试 | `tenacity` 装饰器 |

---

## 已知限制

- **B 站 AI 字幕服务存在概率性「串轨」**：偶发返回不相关视频的字幕。v1.3.0 起通过多轨道轮换 +
  比例制时长校验可自动绕开/拦截绝大多数情况，但：若视频**只有一条字幕轨道**（无英文等可换轨道），
  轮换失效，仍依赖整体重试与时长校验，存在极低残余错误率——此时会标记 `needs_review`。
- **关键词匹配率低 ≠ 字幕错误**：ASR 识别误差（如「DeepSeek」→「deep sick」）很常见，命中率低不代表字幕有问题。命中率低时字幕仍保存，但标记为 `needs_review`（Markdown 头部带“需要人工确认”警告，CLI/JSON 也会提示）。
- **B 站限流（412）**：批量并发建议 ≤3，触发 412 后会自动指数退避（HTTP 层 `http.retry_*` + 批处理层 `batch.rate_limit_*`）。
- **重拉耗尽时保留最后一次结果**：多轮重试仍失败时，最后一轮拿到的字幕会写入最终目录并标记
  `needs_review`（从未拿到任何内容时才判定失败）。

---

## 开发与测试

```bash
# 安装开发依赖
pip install -e ".[dev]"

# 运行测试
pytest tests/ -v

# 运行单个测试
pytest tests/test_cookie.py -v

# Lint
ruff check src/ tests/

# 格式化
ruff format src/ tests/
```

---

## 常见问题

**Q: 报错 `need_login` 或 `字幕内容为空`？**
A: Cookie 过期或路径配置错误。重新导出 Cookie 并更新 `cookie_file` 路径。

**Q: 匹配度很低怎么办？**
A: 可能是 AI 字幕与标题语言不一致，设 `validation.keyword_source: "both"` 同时用简介补充关键词，或临时设 `validation.enabled: false` 跳过校验。

**Q: 批量触发 412 限流？**
A: 自动指数退避（15s → 30s → 60s）。可降低 `batch.max_concurrent` 或增大 `batch.process_interval_sec`。

**Q: 跳过已处理过的视频？**
A: 默认自动跳过 `status=success` 的视频。失败 / 重试耗尽的会自动重试（不超过 `retry.max_attempts`）。可用 `--force` 强制重新处理。

**Q: 如何从其他 agent / skill 调用？**
A: 参考 [SDK 调用模式](#sdk-调用模式供其他-skill--agent-调用)，`process_video_sync` / `BatchProcessor` / `BilibiliAPI` 均可直接 import。

---

**版本**: v1.4.1（v1.4.1 稳定性修复：传输层重试、无字幕不重试、error_code 契约；v1.4.0 环境策略改造：系统 Python 优先、只检测不自动装、缺环境/冲突对话确认；v1.3.0 多轨道轮换 + 比例制时长校验；v1.0.0 为 Python 重写版本，订阅逻辑已移除）
**作者**: tirpitz
**License**: MIT
