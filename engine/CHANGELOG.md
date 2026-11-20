# Changelog

## v1.4.1 - 2026-11-18 稳定性修复：网络抖动、无字幕误重试、错误码契约

### 修复

- **传输层异常现在会重试**（`api.py::_is_retryable`）：原来只对 412/429/5xx 状态码重试，
  `httpx.TransportError`（SSL EOF、连接重置、超时）会直接冒到调用方。表现是 `cookie` 校验
  随机失败：实测 10 次里有 5 次返回 `valid=false`（`api_check: "failed: "` 还是个空消息）。
  修复后 8/8 连续通过。
- **传输层错误不再丢消息**：重试耗尽后包装成 `APIError("网络连接失败（类型）: repr")`，
  避免 `SSLEOFError` 这类异常的 `str()` 为空导致调用方拿到空白原因。
- **无字幕不再重试**（`subtitle.py`）：`tracks` 为空是确定性结果，原来仍要等满
  `max_attempts` 轮退避（默认 5 轮 × 60s ≈ 180s），恰好撞上上游 180s 超时。
  同一条无字幕视频：**185s → 10.8s**。
- **`cookie` 命令区分「Cookie 失效」和「网络不通」**：网络失败时返回 `valid: null` +
  `reason: "api_unreachable: ..."`，不再与真实失效混淆。

### 新增

- **`ProcessResult.error_code`**：机器可读错误码（`no_subtitle` / `subtitle_empty` /
  `cookie_expired` / `rate_limited` / `video_not_found` / `api_error` 等），
  供上游 skill 直接分支，不必再猜 stderr 日志关键字。

### 文档

- 修正版本号自述（正文写 v1.3.0，实际已是 v1.4.0）。
- 补充说明：37 处 `python -m bilibili_processor` 是等价简写，未执行 `pip install -e .` 时
  会报 `No module named bilibili_processor`，应改用 `scripts/run.*`。
- 补 `error_code` 对照表与「哪些该重试」的判断依据。

## v1.4.0 - 2026-10-08 环境策略改造：系统 Python 优先，检测优先、安装需对话确认

改变运行环境的处理方式：不再为每个 skill 自动建独立 venv，改为直接使用系统 Python；
环境缺失或冲突时只诊断、不自动安装，由调用方 agent 在对话中向用户说明、用户确认方案后才执行。

### 新增

- **纯标准库环境诊断模块 `src/bilibili_processor/_envcheck.py`**（零第三方依赖）：
  requirements 解析、版本号比较（`>=/==/~=` 等，含预发布排序）、系统 Python 发现（默认排除
  skill 内 venv）、当前/指定解释器诊断、候选解释器逐个探测找 ready
- **结构化诊断契约**：bootstrap/启动器区分 `no_python` / `python_too_old` / `missing_deps` /
  `dependency_conflict` / `ready` 五种状态，并随诊断给出可执行的 `options`
  （`install_system` / `install_venv` / `install_python`）
- bootstrap 新增 `--launcher-json`：直接产出最终 `{"ok": ...}` 契约 JSON，启动脚本只透传、
  不在 shell 里拼接 JSON
- 新增 6 项离线测试：requirements 解析、版本比较规则、ready/missing/conflict 诊断、
  launcher 契约、候选列表排除 venv

### 改动

- **默认只检测、不自动安装、不自动建 venv**；环境未就绪以**退出码 10** 返回（旧版会自动建
  venv + pip install）
- 安装动作改为显式授权参数：`--install-system`（装到系统 Python，默认推荐，各 skill 共享）/
  `--install-venv`（隔离备选）；旧 `--system` 保留为别名
- `run.cmd` / `run.ps1` / `run.sh`：系统 Python 优先（不再 venv 路径优先）；`--json` 时透传
  契约 JSON，人类场景给简短可读提示
- `setup.ps1` / `setup.sh`：默认装到系统 Python；`-Venv` / `--venv` 才创建隔离环境
- `validate.py` 的依赖检测复用 `_envcheck`，可同时报缺包与版本冲突（旧版只查有没有装）

### 移除

- `BCP_AUTO_SETUP` 环境变量（检测优先成为唯一默认行为，不再需要开关）

## v1.3.0 - 2026-10-08 字幕获取重构：多轨道轮换 + 比例制时长校验

参考浏览器扩展 [Bilibili-Obsidian-Clipper](https://github.com/haixiong1997/Bilibili-Obsidian-Clipper)
的成熟做法，解决「skill 经常下载到错误字幕（串轨）」问题。两边调用的是同一套 B 站官方 API、
下载同一份官方字幕，差异在错误处理策略。

### 新增

- **轮内多轨道候选轮换**：每轮拉取一次轨道列表并按优先级排序（原生中文 > AI中文 > 原生英文
  > AI英文 > 其他），逐轨道下载并做异常 + 时长校验，**首个通过即采用；某轨道串轨则自动换下一条**
  （不同语言轨道是相互独立的生成/存储对象，同时串轨概率极低）。仅当本轮所有轨道均失败时，
  才指数退避后整体重拉
- **比例制时长校验模型**（替代旧版固定 ±120s 容差）：
  - 上界：字幕全局最大时间 > 视频时长 + max(12s, 视频时长×15%) → 判串轨
  - 下界：覆盖率（字幕最大时间/视频时长）低于分级阈值 → 判串轨
    （≥10 分钟覆盖 18%、≥5 分钟 22%、≥3 分钟 25%）
  - 检查所有条目的 from/to 取全局最大值，不再只看最后一条
- **前置时长闸门**：拿不到视频时长（duration≤0）直接终止处理，不冒串轨风险
- **wbi/v2 主接口**：字幕轨道优先通过 `/x/player/wbi/v2?aid=&cid=&bvid=` 获取，请求失败自动
  回退 `/x/player/v2`
- **显式禁缓存**：所有 B 站请求加 `Cache-Control: no-cache` / `Pragma: no-cache`
- `VideoInfo` 增加 `aid` 字段、`SubtitleTrack` 增加 `id` 字段（轨道身份以 id 为准，签名 URL 会过期）
- 新增 4 项离线测试：轮内轨道轮换、时长闸门、比例上界/覆盖率、禁缓存头

### 改动

- 中间失败轨道不再逐个落盘（旧版会在 `.tmp` 堆积重试文件）；重拉耗尽后若最后一轮拿到过内容，
  仍保存最后一次结果并标记 `needs_review`
- 旧配置项 `validation.duration_tolerance_sec` 保留但已废弃（为兼容旧配置，加载不报错）

---

## v1.2.1 - 2026-10-06 文档补充：新机器开箱清单

### 新增（仅文档）

- SKILL.md 新增「新机器开箱清单」表：Python ≥ 3.10 / 首次联网 / exec 超时（首次 1-2 分钟）/ config.yaml 四道前置检查，
  以及 agent 接管时的建议顺序（`doctor --json` → 看 `issues[].fix` → 再 `process`）
- SKILL.md 的 agent 调用示例改为绝对路径 `<skill-dir>\scripts\run.*`，并注明 Windows 下优先用 `run.cmd`
  （纯批处理，不受 PowerShell 执行策略限制；用 `run.ps1` 时必须带 `-ExecutionPolicy Bypass`）

无代码变更。

---

## v1.2.0 - 2026-10-06 依赖自动自举（换机不再需要手动装环境）

### 新增

- **`scripts/bootstrap.py`**：依赖自举器（纯标准库，任何 Python 3.8+ 可运行）。逻辑：
  1. 按优先级扫候选解释器（skill `venv/` → `BCP_PYTHON` → `python` → `python3` → `py` → 当前解释器），
     第一个"依赖齐全"的直接采用（不安装、不改环境，秒过）
  2. 一个都不齐时：建 skill 内独立 `venv/` 并 `pip install -r requirements.txt`（不动系统/QClaw 自带 Python）
  3. 装完复检；失败时给出原因与修复建议（镜像/权限）
- **`run.ps1` / `run.cmd` / `run.sh` 改为调用自举器**：首次调用自动装依赖，之后秒过；三个平台行为一致
  - 依赖自举信息全部走 stderr，`--json` 的 stdout 仍然干净
  - `--print-python` 让启动器拿到最终应使用的解释器
- **控制变量**：`BCP_AUTO_SETUP=0`（只检测不安装）、`BCP_PIP_INDEX`（pip 源）、`BCP_PYTHON`（指定解释器）
- `setup.ps1` / `setup.sh` 改为自举器的显式包装（新增 `-Force` / `--force`），功能仍是"装环境 + doctor 自检"

### 改动

- **`scripts/setup.*` 从"换机必需步骤"变为"可选"**：现在只要调用 `scripts/run.*` 就会自动处理环境
- `requirements.txt` 改为 **ASCII-only**（含注释），修复 pip 在 zh-CN Windows 下按 GBK 解析
  requirement 文件时 `UnicodeDecodeError` 直接崩溃的问题
- `scripts/run.ps1` / `setup.ps1` 改为 **UTF-8 with BOM**，修复 PowerShell 5.1 按 ANSI(GBK) 读取
  含中文脚本导致的语法解析错误

### 修复

- **删除无效旧代码**：`scripts/process.py`、`scripts/batch.py`（v1.0 Node 时代的免安装入口，
  功能已被 `run.*` 完全覆盖且后者支持 `--json`）；SKILL.md / README.md 同步清理引用
- 批量进度/统计、`needs_review`、`attempts`、`retry_count` 等修复见 v1.1.0

### 验证

- 三个启动器（`run.ps1` / `run.cmd` / `run.sh`）均能正确定位可用解释器并输出 `1.2.0`
- 受限 PATH 模拟"全新机器"：自动创建 `venv/` 并成功安装 21 个依赖包，随后 `doctor --json` 返回 `ok=true`
- `bash -n` 语法检查通过（run.sh / setup.sh）

---

## v1.1.0 - 2026-10-06 可迁移 / 可复用优化（面向 openclaw 与 agent 平台）

### 新增

- **免安装可移植入口**：`scripts/setup.ps1`（skill 内建独立 venv + 装依赖 + 自检）、`scripts/run.ps1` /
  `scripts/run.cmd`（自动选解释器 + 注入 PYTHONPATH + 强制 UTF-8）。整包复制到新机器/新平台只需改 3 处配置
- **POSIX 同等支持**：`scripts/setup.sh` / `scripts/run.sh`（Linux / macOS，openclaw 跨平台部署用）
- **Agent 集成契约（`--json`）**：`process` / `batch` / `cookie` / `config validate` / `processed list|stats|reset` /
  新增 `doctor` 均支持 `--json`，stdout 仅输出一个 JSON 对象，日志走 stderr
- **新增 `doctor` 子命令**：环境自检（Python 依赖 / Cookie / 输出目录 / 数据库 / 解析后实际路径）
- **环境变量覆盖**：`BILIBILI_PROCESSOR_COOKIE_FILE` / `_OUTPUT_DIR` / `_DB_PATH`（便于容器/多实例部署）
- **环境依赖检查**：`check_python_deps()` 检查 7 个运行时依赖是否安装，缺失时给出修复建议
- **工程化补齐**：`requirements.txt`、`config.example.yaml`、`.gitignore`、`LICENSE`(MIT)、`py.typed`、
  `tests/test_offline.py`（32 个离线用例，不联网/不需 Cookie）、ruff 规则配置

### 改动（可移植性）

- **相对路径解析基准改为“配置文件所在目录”**（旧版相对 cwd）：从任意目录调用，`data/processed.db` 与字幕输出
  不再散落到意外位置（实测旧版从其他 cwd 执行会在该 cwd 生成 `data/processed.db`）
- `output.save_dir` 默认值 `./downloads` → `./output`
- `http.retry_status_codes` / 新增 `http.retry_max_attempts` / `retry_base_delay_sec` / `retry_max_delay_sec`
  现在真正生效（旧版写死状态码且只对 412/429 重试，5xx 虽在配置里却不重试）
- Cookie 缓存由 `lru_cache` 改为 mtime+size 校验（长驻进程内重新导出 Cookie 后能读到新值）
- SKILL.md / README.md 统一改用 `python -m bilibili_processor` / `scripts\run.ps1` 调用方式

### 修复

- **`needs_review` 标记从未写入文件**：`_write_files` 未把 `needs_review` 传给 `to_markdown`，导致 v1.0.2 声称的
  “Markdown 头部警告标记”实际不存在。已修复并补回归用例
- **`ProcessResult.attempts` 恒等于 `max_attempts`**（第一次成功也报 5）→ 改为真实尝试次数
- **SQLite `retry_count` 恒为 0** → 改为真实重试次数
- **批量进度 `completed` 恒为 0**（`_results` 只在 gather 后填充）→ 改为真实计数
- **批量 `needs_review` / `retried` 统计恒为 0**；`BatchSummary` 新增 `needs_review` 字段
- **BV 号解析大小写不敏感导致误匹配**：`no-bvid-here` 会被识别成 `bvid`，URL 中 `?bvid=` 也会被误取。
  改为大小写敏感 + 长度约束
- **重试成功后残留空的 `.tmp` 目录** → `cleanup_temp_files` 现在会连带清理空的 `.tmp` 根目录
- 失败时保留最后一次中间产物到 `save_dir/.tmp/{bvid}_attempt{N}/` 并在 `retry_files` 返回（原先 `retry_files` 恒为空）
- 清理未使用的 import / 变量（`subtitle.py` 的 tenacity 全家桶、`validate.py` 的 os/sys 等），`ruff check` 全绿

---

## v1.0.2 - 2026-10-06 二次优化

### 调整

- **重试默认参数调整**：`max_attempts` 3→5，`base_delay_sec` 10→15，`max_delay_sec` 120→60
  - 5 次重试 + 指数退避：15s → 30s → 60s → 60s → 60s（封顶）
  - 总等待时间：225s ≈ 3.75 分钟
  - max_attempts 上限调到 5

### 新增功能

- **`needs_review` 状态**：当关键词匹配度低于阈值 或 时长严重不匹配但重试耗尽时，字幕文件仍保存，但在多处标记需人工 review：
  - `ValidationResult.requires_review` 字段
  - `ProcessResult.requires_review` / `review_reasons` 字段
  - SQLite 新增 `needs_review` 状态（与 `success` 分开）
  - Markdown 文件头部添加 "需要人工确认" 警告标记
  - CLI 输出明确提示 "🟡 保存成功但需要人工确认"
  - 批量处理时单独统计 `needs_review` 数量并列出详情
  - 批量跳过逻辑不跳过 `needs_review` 状态（下次会重新处理）

### 依赖

无新增

---

## v1.0.1 - 2026-10-06 优化迭代

### 新增功能

- **环境依赖检测**（`validate_environment`）：启动时检查 Cookie / 输出目录 / 存储 / 格式配置，未设置或错误时给出友好提示 + 修复建议
- **临时目录保存流程**：字幕先存到 `save_dir/.tmp/{bvid}_attempt{N}/`，校验通过后原子移动到最终目录，失败/重试中间状态不会污染最终输出
- **字幕格式限定为 3 种复选**：SRT / Markdown / TXT（1-3 个），去掉 JSON（认为是元数据格式）
- **配置项中文说明**：每个 Config 子类加中文 docstring + pydantic Field description，config.example.yaml 加详细中文注释
- **新增 SDK 导出**：`save_subtitle_to_temp` / `promote_temp_to_final` / `cleanup_temp_files` / `validate_environment` / `EnvironmentReport` / `ValidationIssue`

### Bug 修复

- CLI 的 `process` 命令之前未传 `processed_store`，导致 SQLite 记录不写入。现已默认创建并传入
- 跨调用的 `[重试N]` 后缀文件未清理（旧版遗留问题）。新版采用「临时目录 → 最终目录」原子移动，重试失败时清理临时文件，最终目录始终保持干净

### 依赖

无新增（仅复用 loguru / click / shutil 等已有依赖）

---

## v1.0.0 - 2026-10-06 Python 重写版本

### 重大变更（Breaking Changes）

- **技术栈变更**：Node.js → Python 3.10+（httpx + pydantic + tenacity + loguru + pyyaml + rich）
- **配置格式变更**：JSON → YAML（更易读易管理，可选保留 JSON 兼容）
- **存储变更**：JSON 文件（subscriptions.json / processed.json）→ SQLite 单库
- **订阅功能移除**：`uploader-subscriber.js` 及博主订阅 / 定时检查 / 自动下载全链路已移除
  - 移除命令：`add` / `remove` / `list` / `check` / `dry` / `processed`（订阅侧）
  - 仅保留单视频 + 批量处理能力
- **CLI 命令重写**：基于 click，从 `node *.js` 改为 `bilibili-processor <command>`

### 新增功能

- **SDK 调用模式**：完整的 `process_video` / `process_video_sync` / `BatchProcessor` / `BilibiliAPI` / `ProcessedStore` 公共 API，可被其他 skill / agent 工具 import 调用
- **pydantic 配置 schema**：启动时全量校验，配置错误给出友好提示（指出字段路径）
- **结构化日志**：loguru 支持 console / json 两种格式，可选输出到文件
- **分层异常**：APIError / NeedLoginError / RateLimitError / SubtitleAnomalyError / SubtitleDurationMismatchError / CookieError / ConfigError / ... 便于上层精细化处理
- **tenacity 装饰器**：412/429/5xx 自动指数退避，代码更简洁
- **进度回调**：`on_progress(event)` 函数，可在外部监听批量处理进度
- **原子写入**：SQLite 事务替代 JSON 文件覆盖写，crash 安全
- **自动跳过已成功**：批量时自动跳过 `status=success` 的视频（`--force` 强制重新处理）
- **`config init` / `config show` / `config validate`**：配置管理子命令
- **`processed list` / `processed stats` / `processed reset`**：处理记录查询子命令

### 改进

- **Cookie 解析统一**：单一 `load_cookie()` 函数，支持 Netscape / JSON / 纯文本三种格式
- **HTTP 客户端升级**：httpx（async + 自动连接池 + 超时配置）替代手写 https.get
- **校验机制保留**：三层校验（异常 / 时长 / 关键词）逻辑完整保留
- **重试机制升级**：tenacity 装饰器替代手写 while + setTimeout
- **编码处理**：utf-8-bom / utf-8 通过 Pydantic Literal 类型约束，配置错误立即报错

### 依赖

新增 6 个生产依赖：

| 库 | 用途 |
|---|---|
| httpx >= 0.27 | HTTP 客户端（async） |
| pydantic >= 2.0 | 配置 schema |
| tenacity >= 8.0 | 重试装饰器 |
| loguru >= 0.7 | 结构化日志 |
| pyyaml >= 6.0 | YAML 配置 |
| rich >= 13.0 | 终端美化（通过 click 使用） |

开发依赖：`pytest`、`pytest-asyncio`、`ruff`

---

## v0.3.0 - 2026-08-21 Node.js 版本（已废弃）

Stage 2：博主订阅 + 批量自动字幕下载完成

### 功能

- `auto-batch.js` 批量自动字幕下载（并发 / 412 退避 / 失败重试 / processed.json）
- `uploader-subscriber.js` 博主订阅管理（增删查）+ `check` / `dry` / `processed` 子命令
- 单视频字幕提取（SRT / Markdown / TXT / JSON）
- 三层字幕校验（异常 / 时长 / 关键词）
- 自动重试机制（指数退避）
- Cookie 管理（Netscape / JSON 格式）

---

## v0.2.0 - Stage 1 完成

单视频字幕提取 + 校验 + Cookie 管理
