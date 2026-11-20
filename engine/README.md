# Bilibili Content Processor

> B 站视频字幕处理工具，Python 重构版

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.2.1-orange)]()

支持单视频 + 批量下载字幕，三层字幕校验（异常/时长/关键词），多格式输出（SRT/Markdown/TXT），
提供 SDK 调用模式 + CLI `--json` 契约；**整包复制到其他 openclaw / agent 平台即可用，首次调用自动装依赖**。

## 快速开始

```bash
# 什么都不用准备，直接用（首次调用自动检测环境、缺依赖自动装，约 1-2 分钟）
powershell -ExecutionPolicy Bypass -File scripts\run.ps1 doctor   # Windows
bash scripts/run.sh doctor                                       # Linux / macOS
```

```bash
# 1. 生成配置
copy config.example.yaml config.yaml         # 编辑 cookie_file / save_dir

# 2. 环境自检
scripts\run.ps1 doctor

# 3. 处理
scripts\run.ps1 process BV1xxx --no-confirm --json
scripts\run.ps1 batch --file videos.txt --json
```

可选：想把环境提前装好、或不想自动装，用显式安装脚本

```bash
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1        # Windows
bash scripts/setup.sh                                            # Linux / macOS
```

## 项目结构

```
bilibili-content-processor/
├── src/bilibili_processor/   # 主代码包
│   ├── __init__.py           # SDK 公共 API 导出
│   ├── cli.py                # CLI 入口（click）+ --json 契约 + doctor
│   ├── config.py             # YAML/JSON 加载 + pydantic 校验 + 路径解析
│   ├── cookie.py             # Cookie 解析（Netscape/JSON/纯文本）
│   ├── api.py                # B 站 API 封装（httpx + 配置化重试）
│   ├── subtitle.py           # 字幕下载 + 三层校验 + 原子保存
│   ├── formatters.py         # SRT/MD/TXT 输出
│   ├── batch.py              # 异步批量并发处理
│   ├── storage.py            # SQLite 处理记录
│   ├── models.py             # pydantic 数据模型
│   ├── validate.py           # 环境/依赖自检
│   ├── exceptions.py         # 分层异常
│   └── logger.py             # loguru 结构化日志
├── scripts/
│   ├── bootstrap.py          # 依赖自举：挑解释器 / 缺则自动建 venv 并安装
│   ├── run.ps1 / run.cmd / run.sh      # 统一启动器（Windows / CMD / POSIX）
│   └── setup.ps1 / setup.sh            # 显式安装 + 自检（可选）
├── tests/                    # 离线单元测试（不联网、不需 Cookie）
├── config.example.yaml       # 配置模板（含中文注释）
├── requirements.txt
├── pyproject.toml
└── SKILL.md                  # Skill 使用文档（含部署迁移与集成契约）
```

## 部署与迁移（换机 / 换平台）

```text
1) 复制整个 skill 目录（不需要带 venv/，新机器会自动建）
2) copy config.example.yaml config.yaml   → 改 cookie_file
3) scripts\run.ps1 doctor                 → 全绿即可用（首次调用会自动装依赖）
```

只需改 3 处配置：`cookie_file` / `output.save_dir` / `storage.processed_db`。
相对路径一律相对 **config.yaml 所在目录**解析，不受 cwd 影响。

依赖自举相关环境变量：

| 变量 | 作用 |
|------|------|
| `BCP_AUTO_SETUP=0` | 只检测不安装（CI / 不想被写盘） |
| `BCP_PIP_INDEX=<url>` | 指定 pip 源，如 `https://pypi.tuna.tsinghua.edu.cn/simple` |
| `BCP_PYTHON=<path>` | 指定优先使用的解释器 |

## Agent 集成（--json）

```bash
scripts\run.ps1 process BV1xxx --no-confirm --json
scripts\run.ps1 batch BV1xxx BV2xxx --json
```

stdout 只输出一个 JSON 对象（日志与自举提示走 stderr），顶层含 `ok`；失败含 `error` / `error_type`。
判断结果请用 `ok` / `success` / `requires_review` 字段，不要解析 emoji。详见 [SKILL.md](SKILL.md)。

## SDK 调用

```python
from bilibili_processor import load_config, process_video_sync

config = load_config("<skill-dir>/config.yaml")
result = process_video_sync("BV1xxx", config=config)
print(result.success, result.requires_review, result.files)
```

详细示例见 [SKILL.md](SKILL.md) 的「SDK 调用模式」章节。

## 开发

```bash
pip install -e ".[dev]"
pytest tests/ -v          # 离线用例（不联网、不需 Cookie）
ruff check src tests      # 应为 All checks passed
```

## 版本

| 版本 | 说明 |
|------|------|
| **v1.2.1** | 文档：新增「新机器开箱清单」（Python 版本/网络/超时/config 四道前置检查）与 agent 直接调用示例 |
| v1.2.0 | 依赖自动自举（`bootstrap.py`）：首次调用自动挑解释器/装 venv，换机不再需要手动装环境；删除无效旧入口 |
| v1.1.0 | 可迁移/可复用优化：免安装入口、`--json` 契约、`doctor`、路径可移植、修复 needs_review/attempts/统计等缺陷 |
| v1.0.2 | needs_review 状态（⚠️ 实际未落盘，已在 v1.1.0 修复） |
| v1.0.1 | 环境依赖检测、临时目录原子保存、格式限定 3 种 |
| v1.0.0 | Python 重写，订阅逻辑已移除，SDK 模式，新增 SQLite 存储 |
| v0.3.0 | Node.js 版本，含博主订阅 + 定时自动更新 |

## License

MIT
