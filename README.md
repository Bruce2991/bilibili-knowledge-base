# bilibili-knowledge-base

把 B 站视频变成你自己的、可搜索的知识库。

给一个视频链接、BV 号，或者某个 UP 主的主页，它会自动完成剩下的事：
下载 → 提取音频 → 语音转文字 → AI 整理总结 → 存进数据库。

---

## 这是什么

刷到一个讲得很好的视频，收藏了却再也没看过——这是大多数人的常态。
这个 skill 做的事情很简单：**把视频内容留下来，变成能检索、能复盘的文字。**

它不是下载器。下载只是第一步，真正的产出是**转录稿 + 结构化总结 + SQLite 索引**。

---

## 核心能力

| 能力 | 说明 |
|------|------|
| **单视频全流程** | 给链接或 BV 号，一键走完 下载 → 转写 → 总结 → 入库 |
| **只下载** | `--download-only`，只把视频存下来，不做后续处理 |
| **只取字幕** | `--subtitle-only`，直接拿官方字幕，跳过语音识别（快很多） |
| **音频流模式** | `--stream-type audio`，只下音频，省带宽省磁盘 |
| **UP 主批量** | 给主页链接，批量处理该 UP 主的全部/前 N 个视频 |
| **订阅更新** | 订阅 UP 主，定时检查新视频并自动入队 |
| **处理队列** | 新视频先进队列，再慢慢处理，支持 one-shot / drain 两种节奏 |
| **断点续传** | requests 下载失败会自动切 yt-dlp 继续，带 cookies |
| **412 限流保护** | 视频发现主/备双逻辑自动切换 + 指数退避重试，不会因为一次失败中断整批任务 |
| **空间友好** | 默认处理完删除原视频，只留音频和文字 |

### 三种使用姿势，按成本从低到高

1. **只存视频**（不需要配置任何 Key）→ `--download-only`
2. **拿官方字幕**（不需要 Key，速度快）→ `--subtitle-only`
3. **语音转文字**（需要 Whisper，慢但通用，没字幕的视频只能这样）→ 默认全流程

---

## 快速开始

### 方式一：让 AI 帮你装（推荐）

如果你是 WorkBuddy / OpenClaw 类产品的用户，**直接在对话里说**：

> 帮我用 bilibili-knowledge-base 处理这个视频 BV1xx411c7mD

AI 会自动完成环境自检、生成配置、引导你填必填项，你只需要回答几个问题
（数据存哪、Cookies 在哪、要不要自动生成总结）。你不需要敲任何命令。

### 方式二：手动

```bash
# 1. 一键安装环境（自动建虚拟环境 + 装依赖）
python scripts/run.py --doctor

# 2. 生成配置文件（带完整中文注释）
python scripts/run.py --init-config

# 3. 填三项必填（会保留原文件注释）
python scripts/run.py --config-set data_root="D:/B站知识库"
python scripts/run.py --config-set cookies_file="D:/cookies/bili.txt"

# 4. 再自检一次，确认没问题
python scripts/run.py --doctor
```

> ⚡ **所有命令都建议走 `scripts/run.py`** —— 它会自动处理虚拟环境和依赖。
> 直接调用 `scripts/bilibili_knowledge_base.py` 也可以，但首次用建议走 `run.py`。

### 常用命令

```bash
# 处理单个视频
python scripts/run.py https://www.bilibili.com/video/BV1xx411c7mD

# 只下载视频
python scripts/run.py BV1xx411c7mD --download-only

# 只拿字幕（有官方字幕时最快）
python scripts/run.py BV1xx411c7mD --subtitle-only

# 订阅 UP 主
python scripts/run.py https://space.bilibili.com/123456 --subscribe

# 检查订阅更新（只入队，不处理）
python scripts/run.py --check-updates

# 从队列取一个处理（适合定时任务）
python scripts/run.py --queue-one-shot

# 查看队列
python scripts/run.py --queue-status

# 有永久失败的任务时，重置它们再跑一次
python scripts/run.py --retry-failed
```

### 改完代码想确认没弄坏？

```bash
python tests/smoke.py
```

19 个用例，**全程用临时目录，不会碰你的真实数据**，也不需要联网。
详细说明见 [SKILL.md](SKILL.md#自测)。

---

## 环境要求

| 项目 | 要求 | 必需？ |
|------|------|--------|
| Python | 3.9+ | ✅ |
| FFmpeg | 任意版本 | ✅ 必需 |
| yt-dlp | 任意版本 | ⬜ 下载失败时的备用通道 |
| Node.js | 18+ | ⬜ 仅 `--subtitle-only` 需要 |
| torch + whisper | — | ⬜ 仅语音转写需要（约 800MB） |

**没装 Whisper 也能用**：这些依赖是**按需加载**的，只下载视频、取字幕、查队列这些操作
完全不需要它们。真正要语音转写时，脚本会明确告诉你该怎么装。

安装 FFmpeg：

```bash
winget install Gyan.FFmpeg      # Windows
brew install ffmpeg             # macOS
sudo apt install ffmpeg         # Linux
```

---

## 配置说明

配置文件是 **`config.yaml`**，YAML 格式，**注释和配置项写在一起**，
打开文件就能看懂每一项是干什么的。

实际上你只需要关心三项：

```yaml
data_root: D:/B站知识库                 # 数据存哪里
cookies_file: "D:/cookies/bili.txt"     # B站 Cookies（只下单个视频可留空）
llm_api_key: ""                         # LLM Key（建议留空，改用环境变量）
```

其余全部有合理的默认值，不用动。

### 关于 Cookies

获取 UP 主视频列表需要登录态。

1. 浏览器装插件 **"Get cookies.txt LOCALLY"**
2. 登录 [bilibili.com](https://www.bilibili.com)
3. 点插件 → Export → 存成 `.txt`
4. 把路径填进 `cookies_file`

> SESSDATA 大约 **1 个月**过期。`--doctor` 会告诉你还剩多少天。

### 关于 LLM Key

不配也能用——脚本会生成 prompt 文件，交给当前对话的 AI 来整理总结。

要配的话，**建议用环境变量而不是写进文件**（避免密钥随配置泄露）：

```bash
export BILIKB_LLM_API_KEY="sk-xxx"        # macOS / Linux
$env:BILIKB_LLM_API_KEY="sk-xxx"          # Windows PowerShell
```

所有配置项都可用环境变量覆盖，规则是 `BILIKB_` + 字段名大写，
完整对照表见 [MIGRATION.md](MIGRATION.md#五环境变量对照表)。

---

## 产出结构

```
<data_root>/
├── downloads/      视频文件（默认保留，keep_video: true）
├── audio/          提取的音频
├── transcripts/    转录稿（_raw.md 原始 + _优化版.md）
├── summaries/      结构化总结
├── logs/           运行日志
└── bilibili_kb.db  SQLite 索引
```

总结的内容包含：核心观点、关键知识点、适合受众、推荐指数。

---

## 文档

| 文档 | 内容 |
|------|------|
| [SKILL.md](SKILL.md) | 完整能力说明、所有命令参数、AI 引导流程 |
| [INSTALL.md](INSTALL.md) | 详细安装步骤、GPU/CPU 选型建议 |
| [CONFIG_GUIDE.md](CONFIG_GUIDE.md) | 每个配置项的含义与推荐值 |
| [MIGRATION.md](MIGRATION.md) | 换机器迁移指南、环境变量对照表 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 架构与业务流程分析（含 Mermaid 图） |
| [tests/smoke.py](tests/smoke.py) | 冒烟测试，一条命令验证没改坏 |
| [CHANGELOG.md](CHANGELOG.md) | 版本历史 |

---

## 换个机器用？

可以整体拷贝，**但下面三样不要带**：

| 不要带 | 原因 |
|--------|------|
| `config.yaml` | 含本机路径，可能含明文 API Key |
| `venv/` | 虚拟环境与创建它的 Python 绝对路径绑定，跨机必然失效 |
| `*.db` | 数据库，可以在新机器重新生成 |

到新机器后跑 `python scripts/run.py --doctor`，它会自动重建环境。
详细步骤见 [MIGRATION.md](MIGRATION.md)。

---

## 已知限制

1. **UP 主信息接口限流**：获取 UP 主名称/头像需要登录凭证，失败时会自动降级为 `UID_xxx`
2. **B站 412 限流**：频繁调用会触发。视频发现已改为双逻辑——主逻辑（WBI 签名接口）失败会自动切换备选直连接口，两条都失败才退避重试；仍建议两次检查间隔 ≥10 分钟
3. **Cookies 会过期**：SESSDATA 约 1 个月，过期需重新导出
4. **语音转写较慢**：CPU 模式下 10 分钟视频约需 40-60 分钟；有 NVIDIA 显卡约 6 分钟。
   优先用 `--subtitle-only` 拿官方字幕会快得多
5. **任务失败 3 次后会被搁置**：标记为 `permanent_failed` 后不再自动重试，
   用 `--retry-failed` 重新排队；若原因是缺 ffmpeg/whisper，请先修好环境再重试

---

## 版本

当前 **v0.6.3**。v0.5.0 起重点做了跨环境迁移优化（去除硬编码路径、依赖按需加载、
`--doctor` 自检、`--json` 输出）；v0.6.0 配置改为 YAML 并新增对话式安装引导；
v0.6.1 修掉配置写入会吞注释/改换行符等问题；v0.6.2 补上冒烟测试、`--retry-failed`，
并修好 FFmpeg 探测与队列失败计数；v0.6.3 加固环境引导（pip 镜像回退、复用系统 torch）。

历史记录见 [CHANGELOG.md](CHANGELOG.md)。
