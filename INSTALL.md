# bilibili-knowledge-base 安装与使用指南

> 版本：0.8.0 | 更新时间：2026-12-08
> 支持平台：🪟 Windows · 🍎 macOS · 🐧 Linux

---

## 一、功能简介

自动将 B 站视频/博主内容构建为个人知识库：
- 📥 下载视频或仅下载音频流
- 🎙️ Whisper 语音转文字（GPU/CPU 自动检测）
- 🤖 LLM 文本修正 + 结构化整理
- 🗄️ SQLite 知识库 + 增量更新订阅

---

## 二、环境要求

### 2.1 硬件

| 组件 | 最低要求 | 推荐 |
|------|----------|------|
| CPU | 任何 x86_64 / arm64 | — |
| 内存 | 8 GB | 16 GB |
| 磁盘 | 5 GB 可用 | 20 GB+ |
| GPU | **不需要**（但强烈推荐） | NVIDIA GTX 1060+ / Apple M1+ |

### 2.2 支持平台

| 平台 | 状态 | 备注 |
|------|------|------|
| 🪟 Windows 10/11 | ✅ 完全支持 | Winget 安装 FFmpeg 自动检测 |
| 🍎 macOS (Intel) | ✅ 可用 | CPU 模式，Whisper 速度较慢 |
| 🍎 macOS (Apple Silicon) | ✅ 推荐 | M1/M2/M3 比 Intel Mac 快 3-5 倍 |
| 🐧 Linux | ✅ 可用 | 基本兼容 |

### 2.3 软件

| 软件 | 用途 | 安装方式 |
|------|------|----------|
| Python 3.10+ | 运行时（实测 3.12） | [python.org](https://python.org) |
| FFmpeg | 音视频处理 | 见下方 |
| Git（可选） | 获取代码 | — |

---

## 三、安装步骤

### 3.1 安装 FFmpeg

**Windows（推荐 winget）：**
```powershell
winget install Gyan.FFmpeg
```
安装后重启终端，验证：
```powershell
ffmpeg -version
```

**macOS：**
```bash
brew install ffmpeg
```

**Linux：**
```bash
sudo apt install ffmpeg
```

### 3.2 安装 Python 依赖

依赖按体积分成两组，**按需安装**：

```bash
# 方式一：一键脚本（推荐，会自动装依赖 + 检测工具 + 生成配置 + 自检）
bash setup.sh                 # macOS / Linux
powershell -ExecutionPolicy Bypass -File setup.ps1   # Windows

# 方式二：手动
pip install -r requirements-core.txt      # 核心（<5MB）：下载/队列/订阅/字幕够用
pip install -r requirements-ml.txt        # 可选（~800MB）：需要 Whisper 语音转写时才装

# 想一次装全（等同旧行为）
pip install -r requirements.txt
```

> ⚠️ `torch` 约 800MB（CUDA 版）或 200MB（CPU 版），首次安装需要几分钟。
>
> 💡 **没装 torch/whisper 也能用**：脚本对这些依赖是**按需加载**的，
> `--doctor` / `--queue-status` / `--download-only` / `--check-updates` 都能正常运行，
> 只有真正要语音转写时才提示安装。

### 3.3 准备 B 站 Cookies

B站 API 需要在登录状态才能获取视频信息。如果只是下载单个视频（已知 BV 号），可以跳过此步。

**获取方式：**
1. 浏览器安装 **"Get cookies.txt LOCALLY"** 扩展
   - Chrome：[Chrome Web Store](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc)
   - Firefox：[Firefox Add-ons](https://addons.mozilla.org/firefox/addon/get-cookies-txt-locally/)
2. 打开 [bilibili.com](https://www.bilibili.com) 并登录
3. 点击扩展图标 → Export → 保存为 `.txt` 文件
4. 记下文件路径（例如 `C:\Users\你的用户名\Downloads\www.bilibili.com_cookies.txt`）

> ⚠️ Cookies 有效期约 1 个月，过期后需重新导出。

### 3.4 配置

```bash
# 推荐：自动生成（完整保留中文注释）
python scripts/run.py --init-config

# 或手动复制
cp config.example.yaml config.yaml
```

> 🧭 **首次运行不要跳过 `run.py`**：它会自动创建 `venv/` 并写入 `python-env.txt`（记录本机解释器路径）。
> 这两个东西**绑定当前机器**，所以：从别人那里拿到的包里如果带着 `venv/` 或 `python-env.txt`，
> 直接删掉再跑 `python scripts/run.py --doctor`，让它在本机重建。
> 如果报「找不到 …\\venv\\Scripts\\python.exe」，就是这个原因。

编辑 `config.yaml`，必填项：

| 字段 | 说明 | 示例 |
|------|------|------|
| `data_root` | 数据存储根目录（**绝对路径**） | `"D:/B站知识库"` |
| `cookies_file` | B站 Cookies 文件路径（UP主列表必需，单视频下载可留空） | `"D:/cookies.txt"` |
| `llm_api_key` | LLM API Key | 建议留空，改用环境变量 |

> 🔐 **API Key 建议用环境变量注入，不写进文件**：
> ```bash
> export BILIKB_LLM_API_KEY="sk-xxx"        # macOS / Linux
> $env:BILIKB_LLM_API_KEY="sk-xxx"          # Windows PowerShell
> ```
> 这样 `config.yaml` 可以安全地随 skill 一起拷贝而不会泄露密钥。

### 3.5 自检

```bash
python scripts/run.py --doctor
```

会逐项报告：Python 版本、配置文件位置、data_root 可写性、FFmpeg/yt-dlp/Node 探测结果、
可选依赖、Cookies 剩余有效期、数据库状态，并把问题分成「阻断问题」和「警告」。

---

## 四、GPU / CPU 详细说明

### 4.1 Whisper 模型与设备关系

| 模式 | 条件 | 速度（10分钟视频） | 需要 |
|------|------|-------------------|------|
| 🚀 GPU (CUDA) | NVIDIA 显卡 + CUDA 驱动 | ~6 分钟 | `torch` CUDA 版 |
| 🍎 Apple Silicon | M1/M2/M3 Mac | ~12 分钟 | `torch` + macOS |
| 🐢 CPU (Intel Mac / x86) | 无 GPU / 无 CUDA | ~50 分钟 | `torch` CPU 版 |
| 🐢 CPU (Windows/Linux) | 无 GPU | ~45 分钟 | `torch` CPU 版 |

> ⚠️ macOS 不会自动用 MPS 加速（Whisper 的 `device` 选项不支持 `"mps"`），代码会将 Apple Silicon 归为 CPU 模式。但因为 Apple Silicon 的 CPU 性能很强，实际速度比 Intel CPU 快很多。

> 💡 如果想在 Apple Silicon 上手动优化，可以在 `config.yaml` 中设 `whisper_device: cpu` 并装 ARM 优化版 PyTorch。

### 4.2 当前配置项

```json
{
    "whisper_model": "base",         // tiny/base/small/medium/large
    "whisper_device": "",            // 空=自动检测，或"cuda"/"cpu"
    "whisper_compute_type": "float16" // "float16"(GPU) 或 "int8"(CPU)
}
```

- `whisper_device` 为空时，代码会**自动检测** GPU 可用性
- 有 NVIDIA GPU：自动用 CUDA，`fp16=True` 加速
- 无 GPU：自动回退 CPU，`fp16=False`

### 4.3 各模型大小与精度

| 模型 | 大小 | 显存需求 | 中文准确率 |
|------|------|----------|-----------|
| tiny | ~40MB | 1 GB | ⭐⭐ |
| base | ~150MB | 1 GB | ⭐⭐⭐ |
| small | ~500MB | 2 GB | ⭐⭐⭐⭐ |
| medium | ~1.5GB | 5 GB | ⭐⭐⭐⭐⭐ |
| large-v3 | ~3GB | 10 GB | ⭐⭐⭐⭐⭐ |

推荐 `base` 起步，对精度要求高且显存充裕用 `small` 或 `medium`。

### 4.4 纯 CPU 用户的建议

如果你没有 NVIDIA 显卡：
1. 安装 CPU 版 PyTorch：
   ```bash
   pip install torch --index-url https://download.pytorch.org/whl/cpu
   ```
2. 使用 `base` 或 `tiny` 模型
3. 设置 `"whisper_compute_type": "int8"` 减少内存占用
4. 预期处理速度：10 分钟视频需要 ~40-60 分钟

---

## 五、快速开始

### 处理单个视频

> ⚠️ **统一走 `scripts/run.py`**：它会自动建虚拟环境并安装依赖。
> 直接调 `bilibili_knowledge_base.py` 也能跑，但会跳过这一步，容易报"缺少依赖"。

```bash
python scripts/run.py BV1xx4y1K7Gb
# 或完整链接
python scripts/run.py https://www.bilibili.com/video/BV1xx4y1K7Gb
```

### 仅下载音频流（省磁盘）

```bash
python scripts/run.py BV1xx4y1K7Gb --stream-type audio
```

### 订阅博主 + 批量处理

```bash
# 订阅博主（处理最新 20 个视频）
python scripts/run.py https://space.bilibili.com/123456 --subscribe --limit 20
```

### 检查更新

```bash
# 检查所有订阅博主近 24 小时的新视频
python scripts/run.py --check-updates --check-mode recent --check-hours 24

# 检查指定博主
python scripts/run.py --check-updates --uid 123456
```

### 队列管理

```bash
# 查看队列状态
python scripts/run.py --queue-status

# 逐个处理队列
python scripts/run.py --queue-one-shot
```

---

## 六、完整参数列表

| 参数 | 说明 |
|------|------|
| `--config PATH` | 指定配置文件路径 |
| `--data-root PATH` | 覆盖数据存储根目录 |
| `--subscribe` | 订阅博主 |
| `--limit N` | 处理视频数量上限（默认 20） |
| `--stream-type video\|audio` | video=下载视频\|audio=仅音频流 |
| `--keep-video` / `--no-keep-video` | 保留/删除原视频 |
| `--download-only` | 仅下载，不转文字 |
| `--check-updates` | 检查订阅博主更新 |
| `--check-mode incremental\|latest\|recent` | 增量/最新/时间窗口 |
| `--check-hours N` | recent 模式时间窗口（小时） |
| `--output-summary` | 打印整理结果 |
| `--queue-status` / `--queue-one-shot` / `--process-queue` | 队列操作 |

---

## 七、数据目录结构

```
<data_root>/
├── bilibili_kb.db          # SQLite 数据库
├── downloads/              # 下载的视频
├── audio/                  # 提取的音频 / 音频流
├── transcripts/            # Whisper 原始转录
└── summaries/              # LLM 整理后的文章
```

---

## 八、常见问题

**Q: 报错 `whisper.load_model` 失败？**
A: 检查 torch 是否正确安装 + CUDA 版本匹配：`python -c "import torch; print(torch.cuda.is_available())"`

**Q: 报错 `ffmpeg: command not found`？**
A: FFmpeg 未安装或未加入 PATH。运行 `ffmpeg -version` 验证。

**Q: 412 限流错误？**
A: B站 API 反爬。等待几分钟后重试，或确保 `cookies.txt` 中的 SESSDATA 未过期。

**Q: Cookies 过期怎么办？**
A: 重新从浏览器导出 cookies.txt，覆盖原有文件。

**Q: 视频下载后播放没有声音？**
A: B站 DASH 流音视频分离。尝试 `--stream-type audio` 直接下载音频流。

---

## 九、分享给朋友

如果要把这个 skill 分享给别人：

1. ✅ 确认 `config.yaml` 中的 `llm_api_key` 和 `cookies_file` 已清空
2. ✅ **先删掉这些本机专属内容再打包**（否则对方会踩坑）：
   - `venv/`（虚拟环境，绑定本机解释器路径，几百 MB）
   - `python-env.txt`（记录本机 Python 路径）
   - `config.yaml`（含本机数据目录与 Cookies 路径，用 `config.example.yaml` 代替）
   - `downloads/` `audio/` `transcripts/` `summaries/` `*.db`（自己的数据）
   - `logs/`、`__pycache__/`、`.pytest_cache/`、`tmp/`
3. ✅ 把剩下的文件夹打包为 zip
4. ✅ 告知对方按本指南的「安装步骤」操作，首次跑 `python scripts/run.py --doctor`
5. ❌ **绝对不要**把含真实 API Key 的 `config.yaml` 发出去
