import os
import re
import sys
import io
import glob
import shutil
import subprocess
import json
import time
import sqlite3
import locale
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse
from typing import List, Dict, Optional, Tuple, Any
from concurrent.futures import ThreadPoolExecutor
import threading

# NOTE(合并 阶段2): core/ 位于 skill 根目录，而本脚本由 scripts/run.py 以
# "python scripts/bilibili_knowledge_base.py" 启动（sys.path[0] = scripts/）。
# 这里把 skill 根目录加入 sys.path，使 `import core` 可用。
_SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SKILL_ROOT not in sys.path:
    sys.path.insert(0, _SKILL_ROOT)

from core.paths import (  # noqa: E402 —— 依赖上面的 sys.path 设置
    DEFAULT_TEMPLATES,
    artifact_path,
    part_path,
    season_dir_name,
)
from core.store import ArtifactProbe, season_dir_for  # noqa: E402 —— 依赖上面的 sys.path 设置

# NOTE(迁移兼容性): whisper / torch / requests / bilibili_api 均改为"按需延迟导入"。
# 这样在未安装 torch(约 800MB) 的目标机上,--queue-status / --download-only /
# --check-updates / --doctor / --init-config 等命令仍可正常运行,不会因为
# 顶层 import whisper 直接 ImportError 崩溃。

# ==================== 输出编码保护 ====================
# Windows 中文环境下 stdout 默认 GBK,cron/管道重定向时 print 中文会抛
# UnicodeEncodeError 并导致任务静默失败。统一强制 UTF-8。
def _force_utf8_streams():
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_force_utf8_streams()


# ==================== 延迟导入工具 ====================
_MISSING_HINT = {
    "requests": "pip install requests",
    "whisper": "pip install -r requirements-ml.txt (openai-whisper, 需要 torch)",
    "torch": "pip install -r requirements-ml.txt (torch)",
    "bilibili_api": "pip install bilibili-api-python",
}


class MissingDependency(RuntimeError):
    """可选依赖缺失。携带可执行的修复提示。"""

    def __init__(self, module: str, reason: str = ""):
        self.module = module
        self.hint = _MISSING_HINT.get(module, f"pip install {module}")
        msg = f"缺少可选依赖 '{module}'"
        if reason:
            msg += f" ({reason})"
        msg += f"。修复: {self.hint}"
        super().__init__(msg)


def require(module: str):
    """按需导入可选依赖,失败时给出可执行的修复提示。"""
    try:
        return __import__(module)
    except Exception as exc:  # ImportError / OSError(torch DLL) 等
        raise MissingDependency(module, str(exc)) from exc


def _http_get(url: str, **kwargs):
    """requests.get 的延迟封装(所有 HTTP 调用统一走这里)。"""
    requests = require("requests")
    return requests.get(url, **kwargs)


# ==================== 路径配置 ====================
# 脚本所在目录作为基础目录,保证相对路径一致
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# 项目根目录(config.json 所在目录)
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
# 数据根目录(可通过 config.json 或环境变量覆盖,默认当前工作目录)
CONFIG_FILE = os.path.join(PROJECT_ROOT, "config.json")

# 环境变量前缀(所有配置均可用 BILIKB_* 覆盖)
ENV_PREFIX = "BILIKB_"

# 用户级配置目录(跨平台): Windows=%APPDATA% / macOS~/Library/Application Support
# / Linux=$XDG_CONFIG_HOME 或 ~/.config
def _user_config_dir() -> str:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "bilibili-knowledge-base")


def _expand(path: str) -> str:
    """统一展开 ~ / 环境变量 / 相对路径,并归一化为绝对路径。

    允许配置里写 "D:/xxx" 或 "~/bilibili" 或 "%DATA%/bilibili" 或相对路径,
    避免 Windows 下 JSON 双反斜杠转义带来的手滑。
    """
    if not path:
        return path
    path = os.path.expanduser(os.path.expandvars(str(path)))
    if not os.path.isabs(path):
        path = os.path.abspath(os.path.join(os.getcwd(), path))
    return os.path.normpath(path)


def find_config_file(explicit: str = None) -> Optional[str]:
    """按优先级搜索配置文件:
       1) --config 显式指定
       2) $BILIKB_CONFIG
       3) 当前工作目录 ./config.json
       4) 从脚本目录向上逐级查找(兼容 skill 被平铺或嵌套安装)
       5) 用户级配置目录
    """
    candidates = []
    if explicit:
        candidates.append(_expand(explicit))
    env_cfg = os.environ.get(ENV_PREFIX + "CONFIG")
    if env_cfg:
        candidates.append(_expand(env_cfg))

    # 同一目录下 YAML 优先于 JSON(新版默认 YAML)
    filenames = ("config.yaml", "config.yml", "config.json")
    candidates += [os.path.join(os.getcwd(), f) for f in filenames]

    # 从 scripts/ 向上最多找 4 层,兼容不同产品的 skill 目录布局
    cur = SCRIPT_DIR
    for _ in range(4):
        candidates += [os.path.join(cur, f) for f in filenames]
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    candidates += [os.path.join(_user_config_dir(), f) for f in filenames]

    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


# ==================== YAML 解析 ====================
def _parse_scalar(raw: str):
    """把 YAML 标量字符串转成 Python 类型。"""
    s = raw.strip()
    if not s:
        return None
    quoted = len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"')
    if not quoted:
        # 剥离行尾注释(形如 "value  # 说明")
        idx = s.find(" #")
        if idx != -1:
            s = s[:idx].rstrip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    low = s.lower()
    if low in ("null", "~", "none", ""):
        return None
    if low == "true" or low == "yes":
        return True
    if low == "false" or low == "no":
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(p) for p in inner.split(",")]
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def _mini_yaml_load(text: str) -> dict:
    """极简 YAML 解析器(fallback)。

    只支持本 skill 配置用到的语法子集: 注释、`key: value`、缩进嵌套、
    块列表 `- item`、内联列表 `[a, b]`、引号字符串。
    这样即使目标机器没装 PyYAML,配置也能正常读取。
    """
    rows = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        rows.append((indent, stripped))

    def parse_block(pos: int, indent: int):
        """解析同一缩进层级,返回 (容器, 下一个位置)。"""
        container = None
        while pos < len(rows):
            cur_indent, content = rows[pos]
            if cur_indent < indent:
                break
            if content.startswith("- "):
                if container is None:
                    container = []
                if not isinstance(container, list):
                    break
                container.append(_parse_scalar(content[2:]))
                pos += 1
                continue
            if ":" not in content:
                pos += 1
                continue
            key, _, value = content.partition(":")
            key = key.strip().strip("'\"")
            value = value.strip()
            if container is None:
                container = {}
            if not isinstance(container, dict):
                break
            if value:
                container[key] = _parse_scalar(value)
                pos += 1
            else:
                # 可能有子块或列表
                pos += 1
                if pos < len(rows) and rows[pos][0] > cur_indent:
                    child, pos = parse_block(pos, rows[pos][0])
                    container[key] = child
                else:
                    container[key] = None
        return (container if container is not None else {}), pos

    result, _ = parse_block(0, 0)
    return result


def load_yaml_file(path: str) -> dict:
    """读取 YAML 配置。优先 PyYAML,缺失时用内置解析器兜底。"""
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except ImportError:
        return _mini_yaml_load(text)


def dump_yaml(data: dict) -> str:
    """序列化为 YAML 文本。优先 PyYAML,否则用简单写入器。"""
    try:
        import yaml  # type: ignore
        return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    except ImportError:
        out = []
        for key, value in data.items():
            if isinstance(value, dict):
                out.append(f"{key}:")
                for sub_key, sub_value in value.items():
                    out.append(f"  {sub_key}: {_format_scalar(sub_value)}")
            elif isinstance(value, list):
                out.append(f"{key}:")
                for item in value:
                    out.append(f"  - {_format_scalar(item)}")
            else:
                out.append(f"{key}: {_format_scalar(value)}")
        return "\n".join(out) + "\n"


def _needs_quotes(s: str) -> bool:
    """判断一个字符串写成 YAML 裸标量是否会改变语义。

    只有确实需要时才加引号,这样写入结果与手写模板的风格保持一致
    (例如 whisper_model 写成 base 而不是 'base')。
    """
    if s == "":
        return True
    # YAML 指示符开头,裸标量会被当成结构或类型
    if s[0] in "-?:,[]{}#&*!|>'\"%@`":
        return True
    # "冒号+空格"会被解析成映射,"空格+井号"后面会被当成注释
    if ": " in s or " #" in s:
        return True
    # 会被隐式解析成布尔/空值/数字的字面量
    if s.lower() in ("true", "false", "null", "~", "yes", "no", "on", "off",
                     "nan", "inf", "-inf", ".nan", ".inf"):
        return True
    for cast in (int, float):
        try:
            cast(s)
            return True
        except (ValueError, TypeError):
            pass
    return False


def _format_scalar(value) -> str:
    """序列化为 YAML 标量。

    关键点:Windows 路径经 normpath 后会含反斜杠,若用双引号包裹会变成
    非法 YAML 转义(如 "D:\\我的B站库" 中的 \\我),PyYAML 会直接报错。
    因此路径统一写成正斜杠 + 单引号(YAML 单引号内不做转义)。
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    if s == "":
        return '""'
    # 路径类值统一正斜杠,跨平台且免转义
    is_path = "/" in s or "\\" in s
    if is_path:
        s = s.replace("\\", "/")
    if "'" in s:
        # 含单引号时改用双引号,并转义内部双引号与反斜杠
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    # 路径恒加引号:路径里最容易混进冒号/井号,加引号最稳
    if is_path or _needs_quotes(s):
        return f"'{s}'"
    return s


def load_config_file(path: str) -> dict:
    """按扩展名分派解析器(同时兼容 JSON 旧配置)。"""
    if path.lower().endswith((".yaml", ".yml")):
        return load_yaml_file(path)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# 默认文件命名模板
#
# 产物命名规则的真源在 core/paths.py（DEFAULT_TEMPLATES），这里只是转出，
# 再补两个只在本脚本内部使用的临时文件名。原来两边各写一份，改一处必漏一处。
# 0.7.0 起所有产物都带标题：`{标题前20字}_{BV}`，光看文件名就能认出是哪个视频。
DEFAULT_FILE_NAMING = {
    **DEFAULT_TEMPLATES,
    "temp_video": "{bvid}_video_temp.mp4",
    "temp_audio": "{bvid}_audio_temp.mp4",
}

def resolve_filename(template: str, bvid: str, safe_title: str = "", ext: str = "", **extra) -> str:
    """根据模板和变量解析最终文件名（实现已收敛到 core.paths.render_filename）

    注意：`safe_title` 是模板变量名，不是 core.paths.safe_title() 的返回值。
    调用方应先用 safe_title(标题) 清洗并截断，再把结果传进来。
    """
    from core.paths import render_filename

    return render_filename(template, bvid=bvid, safe_title=safe_title, ext=ext, **extra)


def _norm_pages(raw) -> List[Dict]:
    """把接口的 `pages[]` 归一成 [{page, cid, title, duration}]。

    单 P 视频 B 站也会返回长度为 1 的 pages；这里原样保留条数，
    上层按 `len(pages) > 1` 判断是否真的分P，不要用"有没有 pages"来判断。
    """
    out: List[Dict] = []
    for idx, item in enumerate(raw or [], 1):
        if not isinstance(item, dict):
            continue
        try:
            page_no = int(item.get("page") or idx)
        except (TypeError, ValueError):
            page_no = idx
        out.append({
            "page": page_no,
            "cid": str(item.get("cid") or ""),
            "title": str(item.get("part") or "").strip(),
            "duration": int(item.get("duration") or 0),
        })
    return out


def _strip_season_prefix(name: str) -> str:
    """去掉合集名的展示前缀（`合集·` / `系列·` / `合集：` 等）。

    同一个合集在两个接口里名字不一致：`seasons_series_list` 返回
    `合集·【从零开始的 AI 学习】`，`ugc_season.title` 返回 `【从零开始的 AI 学习】`。
    两种来源都会进目录名，不统一就会出现「同一个合集两个文件夹」。
    """
    text = str(name or "").strip()
    for prefix in ("合集·", "合集:", "合集：", "系列·", "系列:", "系列：",
                   "合集 ", "系列 "):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text


def _norm_season(raw) -> Optional[Dict]:
    """把详情的 `ugc_season` 归一成 {season_id, title, mid, section}；没有合集返回 None。

    注意：`sections[].episodes[].title` 是**合集内**的标题（形如 `S1-0 引言…`），
    和视频自己的标题不是一回事。目录名只用合集名，视频文件名用视频自己的标题。
    """
    if not isinstance(raw, dict):
        return None
    season_id = str(raw.get("id") or "").strip()
    if not season_id:
        return None
    title = _strip_season_prefix(raw.get("title") or "")
    sections = raw.get("sections") or []
    section_title = ""
    if sections and isinstance(sections[0], dict):
        section_title = str(sections[0].get("title") or "").strip()
    return {
        "season_id": season_id,
        "title": title,
        "mid": str(raw.get("mid") or "").strip(),
        "section": section_title,
        "ep_count": int(raw.get("ep_count") or 0),
    }


def _parse_pages(text: str) -> Optional[List[int]]:
    """解析 `--pages`：支持 `1,3` 与 `2-4`，返回排好序的 P 序号列表。"""
    if not text:
        return None
    wanted: set = set()
    for chunk in str(text).replace("，", ",").split(","):
        piece = chunk.strip()
        if not piece:
            continue
        if "-" in piece:
            left, _, right = piece.partition("-")
            try:
                start, end = int(left), int(right)
            except ValueError:
                raise ValueError(f"--pages 格式不对: {piece}；应形如 1,3 或 2-4") from None
            if start < 1 or end < start:
                raise ValueError(f"--pages 区间不合法: {piece}")
            wanted.update(range(start, end + 1))
        else:
            try:
                value = int(piece)
            except ValueError:
                raise ValueError(f"--pages 格式不对: {piece}；应形如 1,3 或 2-4") from None
            if value < 1:
                raise ValueError(f"--pages 不能小于 1: {piece}")
            wanted.add(value)
    return sorted(wanted)


def _publish_date_of(video_info: Dict) -> str:
    """发布时间 → YYYYMMDD，供 {publish_date} 命名变量使用。"""
    raw_value = (video_info or {}).get("publish_time")
    if not raw_value:
        return ""
    if isinstance(raw_value, datetime):
        return raw_value.strftime("%Y%m%d")
    return str(raw_value)[:10].replace("-", "")


def _parse_datetime(raw_value) -> Optional[datetime]:
    """把库里 / 接口里的时间值统一成 datetime；认不出返回 None。"""
    if not raw_value:
        return None
    if isinstance(raw_value, datetime):
        return raw_value
    text = str(raw_value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None

def _default_data_root() -> str:
    """无配置时的数据根目录。

    注意:不再默认使用"当前工作目录"——那会在 skill 安装目录下生成
    bilibili_kb.db 等垃圾文件(已在迁移包中观察到 0 字节的 db 残留)。
    默认落到用户目录,跨平台且不会污染 skill 本身。
    """
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Documents")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "bilibili-knowledge-base")


# 默认配置(所有键都在此声明,避免 KeyError / NameError)
DEFAULT_CONFIG: Dict[str, Any] = {
    "data_root": None,  # None -> _default_data_root()
    "download_dir": None,
    "audio_dir": None,
    "transcript_dir": None,
    "summary_dir": None,
    "database_path": None,
    "max_downloads_per_session": 20,
    "download_delay": 5,
    "whisper_model": "base",
    "whisper_device": "",
    "whisper_compute_type": "float16",
    "default_update_frequency": 86400,
    "keep_video": True,
    "llm_provider": "minimax",
    "llm_api_base": "https://api.minimax.chat/v1",
    "llm_api_key": "",
    "llm_model": "MiniMax-Text-01",
    "use_external_llm": False,
    "openai_api_key": "",
    "openai_model": "gpt-3.5-turbo",
    # 多端点优先级列表(可选)。每项: {name, api_base, model, api_key, api_key_env}
    # 留空时回退到旧的 llm_* 单端点逻辑。切换策略见 _call_llm。
    "llm_endpoints": [],
    "cookies_file": "",
    "check_creator_interval": 2,
    # 外部可执行文件(留空=自动探测)
    "ffmpeg_path": "",
    "yt_dlp_path": "",
    "node_path": "",
    # 嵌套配置
    "download": {"max_concurrent": 2, "global_interval": 1.0, "per_creator_interval": 3.0},
    "processing": {"timeout_multiplier": 1.5, "default_timeout": 900,
                   "min_timeout": 300, "max_timeout": 1800},
    "file_naming": {},
    # 目录布局：
    #   organize_by_creator —— 产物是否按博主名再分一层（downloads/博主/…）
    "file_layout": {"organize_by_creator": True, "organize_by_season": True},
    # 订阅发现新视频属于某个合集时，是否把该合集里还没处理过的视频一起补进来
    "fill_season": True,
}

# 环境变量覆盖表: BILIKB_<NAME> -> (配置键, 类型)
# 类型: path=路径展开 / int / float / bool / str
ENV_OVERRIDES: Dict[str, Tuple[str, str]] = {
    "DATA_ROOT": ("data_root", "path"),
    "DOWNLOAD_DIR": ("download_dir", "path"),
    "AUDIO_DIR": ("audio_dir", "path"),
    "TRANSCRIPT_DIR": ("transcript_dir", "path"),
    "SUMMARY_DIR": ("summary_dir", "path"),
    "DATABASE_PATH": ("database_path", "path"),
    "COOKIES_FILE": ("cookies_file", "path"),
    "FFMPEG_PATH": ("ffmpeg_path", "path"),
    "YT_DLP_PATH": ("yt_dlp_path", "path"),
    "NODE_PATH": ("node_path", "path"),
    "MAX_DOWNLOADS_PER_SESSION": ("max_downloads_per_session", "int"),
    "DOWNLOAD_DELAY": ("download_delay", "float"),
    "WHISPER_MODEL": ("whisper_model", "str"),
    "WHISPER_DEVICE": ("whisper_device", "str"),
    "WHISPER_COMPUTE_TYPE": ("whisper_compute_type", "str"),
    "DEFAULT_UPDATE_FREQUENCY": ("default_update_frequency", "int"),
    "KEEP_VIDEO": ("keep_video", "bool"),
    "USE_EXTERNAL_LLM": ("use_external_llm", "bool"),
    "LLM_PROVIDER": ("llm_provider", "str"),
    "LLM_API_BASE": ("llm_api_base", "str"),
    "LLM_API_KEY": ("llm_api_key", "str"),
    "LLM_MODEL": ("llm_model", "str"),
    "OPENAI_API_KEY": ("openai_api_key", "str"),
    "OPENAI_MODEL": ("openai_model", "str"),
    "CHECK_CREATOR_INTERVAL": ("check_creator_interval", "float"),
}

# 通用环境变量别名(非 BILIKB_ 前缀,方便在 CI / agent 环境注入密钥)
ENV_ALIASES: Dict[str, str] = {
    "OPENAI_API_KEY": "openai_api_key",
    "MINIMAX_API_KEY": "llm_api_key",
    # DEEPSEEK / MOONSHOT 在多端点模式下由各自端点的 api_key_env 直接读取；
    # 单端点模式下仍保留别名兜底，但优先级低于显式 llm_api_key。
    "DEEPSEEK_API_KEY": "llm_api_key",
    "MOONSHOT_API_KEY": "llm_api_key",
}

# 多端点模式下，每个端点可用的额外错误码切换集合
# 只有"额度/鉴权/网络/服务端"类错误才切换下一个端点；
# 配置类错误(404 模型名错、400 请求格式错)不切换，直接暴露给用户修。
LLM_SWITCHABLE_STATUS = frozenset({401, 402, 403, 408, 429, 500, 502, 503, 504})

_BOOL_TRUE = {"1", "true", "yes", "on", "y", "t"}


def _coerce(value, kind: str):
    if kind == "path":
        return _expand(value)
    if kind == "int":
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None
    if kind == "float":
        try:
            return float(str(value).strip())
        except (TypeError, ValueError):
            return None
    if kind == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in _BOOL_TRUE
    return str(value)


def _strip_comment_keys(d: dict) -> dict:
    """剔除 config.json 里的说明性字段(_comment_* / _note 等)。"""
    return {k: v for k, v in d.items() if not k.startswith("_")}


def load_config(config_file: str = None, data_root: str = None, verbose: bool = True):
    """加载配置。优先级(高 -> 低):

        命令行参数 > 环境变量(BILIKB_*) > config.json > 默认值
    """
    config: Dict[str, Any] = dict(DEFAULT_CONFIG)
    # 嵌套配置做深拷贝,避免修改默认值污染后续调用
    for nested_key in ("download", "processing", "file_naming", "file_layout"):
        config[nested_key] = dict(DEFAULT_CONFIG[nested_key])

    file_config: Dict[str, Any] = {}

    # 1) 定位并读取配置文件(自动搜索,不再只认 skill 根目录)
    cfg_path = find_config_file(config_file)
    if cfg_path:
        try:
            file_config = load_config_file(cfg_path) or {}
            if verbose:
                print(f"已加载配置文件: {cfg_path}")
        except Exception as e:
            print(f"配置文件加载失败({cfg_path}): {e}  — 将使用默认值")
            file_config = {}
    else:
        if verbose:
            print("未找到 config.yaml/config.json,使用默认配置。"
                  "可执行 --init-config 生成,或 --doctor 检查环境")

    file_config = _strip_comment_keys(file_config)

    # 2) 合并配置文件(浅层标量 + 嵌套字典)
    for key, value in file_config.items():
        if key in ("download", "processing", "file_naming", "file_layout"):
            if isinstance(value, dict):
                merged = dict(config[key])
                merged.update(value)
                config[key] = merged
            continue
        config[key] = value

    # 3) 环境变量覆盖
    for env_suffix, (cfg_key, kind) in ENV_OVERRIDES.items():
        raw = os.environ.get(ENV_PREFIX + env_suffix)
        if raw is None or raw == "":
            continue
        coerced = _coerce(raw, kind)
        if coerced is not None:
            config[cfg_key] = coerced

    # 3.1) 通用别名(仅在显式配置/环境变量为空时兜底,避免覆盖用户设定)
    for env_name, cfg_key in ENV_ALIASES.items():
        if config.get(cfg_key):
            continue
        raw = os.environ.get(env_name)
        if raw:
            config[cfg_key] = raw

    # 4) 命令行参数优先级最高
    if data_root:
        config["data_root"] = _expand(data_root)

    # 5) 路径展开与派生目录
    if not config.get("data_root"):
        config["data_root"] = _default_data_root()
    config["data_root"] = _expand(config["data_root"])

    for key in ("download_dir", "audio_dir", "transcript_dir", "summary_dir",
                "database_path", "cookies_file",
                "ffmpeg_path", "yt_dlp_path", "node_path"):
        if config.get(key):
            config[key] = _expand(config[key])

    dr = config["data_root"]
    config["download_dir"] = config["download_dir"] or os.path.join(dr, "downloads")
    config["audio_dir"] = config["audio_dir"] or os.path.join(dr, "audio")
    config["transcript_dir"] = config["transcript_dir"] or os.path.join(dr, "transcripts")
    config["summary_dir"] = config["summary_dir"] or os.path.join(dr, "summaries")
    config["database_path"] = config["database_path"] or os.path.join(dr, "bilibili_kb.db")
    config["log_dir"] = os.path.join(dr, "logs")

    # 6) 类型收敛(配置写错类型时兜底,避免运行到一半崩溃)
    config["max_downloads_per_session"] = int(config["max_downloads_per_session"])
    config["download_delay"] = float(config["download_delay"])
    config["default_update_frequency"] = int(config["default_update_frequency"])
    config["keep_video"] = bool(config["keep_video"])
    config["use_external_llm"] = bool(config["use_external_llm"])
    config["check_creator_interval"] = float(config.get("check_creator_interval", 2))
    for key in ("whisper_model", "whisper_device", "whisper_compute_type",
                "llm_provider", "llm_api_base", "llm_api_key", "llm_model",
                "openai_api_key", "openai_model"):
        config[key] = str(config.get(key, "") or "")

    # 7) 文件命名模板(与默认值合并)
    naming = dict(DEFAULT_FILE_NAMING)
    naming.update(config.get("file_naming") or {})
    config["file_naming"] = naming

    # 8) 让显式配置的 ffmpeg / yt-dlp / node 生效于 PATH
    ensure_on_path(find_executable("ffmpeg", config=config, config_key="ffmpeg_path"))

    # 记录来源,便于 --doctor 诊断
    config["_config_path"] = cfg_path
    return config


def mask_secret(value: str) -> str:
    """密钥脱敏展示,避免日志/终端泄露完整 API Key。"""
    if not value:
        return "(未设置)"
    value = str(value)
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * 8}{value[-4:]}"




# ==================== 外部可执行文件跨平台探测 ====================
# 迁移兼容性:不再硬编码任何用户目录(如 C:\Users\<user>\... 或 ~/.qclaw/...)。
# 解析顺序统一为:
#   1) 配置项(ffmpeg_path / yt_dlp_path / node_path)
#   2) 环境变量(BILIKB_FFMPEG_PATH 等,其次通用 FFMPEG_PATH)
#   3) PATH
#   4) 各平台常见安装位置
#   5) 兄弟 skill 自带的 ffmpeg-static

EXE_SUFFIX = ".exe" if os.name == "nt" else ""

# skills 目录 = 本 skill 根目录的上一级,用于定位兄弟 skill(与具体产品无关)
SKILLS_DIR = os.path.dirname(PROJECT_ROOT)


def _read_env(*names) -> Optional[str]:
    for name in names:
        val = os.environ.get(name)
        if val:
            return val
    return None


def _platform_search_dirs() -> List[str]:
    """按平台返回常见的可执行文件安装目录。"""
    dirs: List[str] = []
    home = os.path.expanduser("~")
    dirs.append(os.path.join(home, ".local", "bin"))
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        dirs += [
            # winget 安装后会在这里放 shim(命令行别名),是最稳的位置
            os.path.join(local_app, "Microsoft", "WinGet", "Links"),
            os.path.join(local_app, "Microsoft", "WinGet", "Packages"),
            os.path.join(local_app, "Programs", "ffmpeg", "bin"),
            os.path.join(os.environ.get("PROGRAMFILES", "C:\\Program Files"), "ffmpeg", "bin"),
            os.path.join(os.environ.get("PROGRAMDATA", "C:\\ProgramData"), "chocolatey", "bin"),
            os.path.join(home, "scoop", "shims"),
        ]
    elif sys.platform == "darwin":
        dirs += ["/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin", "/usr/bin"]
    else:
        dirs += ["/usr/local/bin", "/usr/bin", "/snap/bin", "/opt/ffmpeg/bin"]
    return [d for d in dirs if d]


def find_executable(name: str, config: dict = None, config_key: str = None,
                    env_names: tuple = (), extra_dirs: tuple = ()) -> Optional[str]:
    """跨平台查找可执行文件的绝对路径,找不到返回 None。

    name: 可执行文件名(不含扩展名),如 'ffmpeg' / 'yt-dlp' / 'node'
    """
    exe_name = name + EXE_SUFFIX
    candidates: List[str] = []

    # 1) 配置项
    if config and config_key and config.get(config_key):
        candidates.append(_expand(config[config_key]))
    # 2) 环境变量
    env_val = _read_env(*env_names)
    if env_val:
        candidates.append(_expand(env_val))
    # 3) PATH
    found = shutil.which(name) or shutil.which(exe_name)
    if found:
        candidates.append(found)

    # 4) 平台常见目录(支持一层通配,如 WinGet 的 ffmpeg-*-full_build)
    for base in list(_platform_search_dirs()) + list(extra_dirs):
        if not base or not os.path.isdir(base):
            continue
        candidates.append(os.path.join(base, exe_name))
        if os.name == "nt":
            # winget 的实际层级是两层:<包名>/<ffmpeg-版本>/bin/ffmpeg.exe,
            # 只匹配一层会漏掉,所以这里两种深度都试
            candidates.extend(sorted(glob.glob(os.path.join(base, "*", "bin", exe_name))))
            candidates.extend(sorted(glob.glob(os.path.join(base, "*", "*", "bin", exe_name))))
            candidates.extend(sorted(glob.glob(os.path.join(base, "ffmpeg-*", "bin", exe_name))))

    # 5) 兄弟 skill 自带的 ffmpeg-static(仅 ffmpeg)
    if name == "ffmpeg":
        for rel in (
            os.path.join(SKILLS_DIR, "bilibili-video-downloader", "node_modules", "ffmpeg-static"),
            os.path.join(PROJECT_ROOT, "node_modules", "ffmpeg-static"),
        ):
            candidates.append(os.path.join(rel, exe_name))

    for cand in candidates:
        if not cand:
            continue
        # 配置里可能直接指向目录
        if os.path.isdir(cand):
            cand = os.path.join(cand, exe_name)
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def ensure_on_path(exe_path: Optional[str]):
    """把可执行文件所在目录加入 PATH(供直接调用 'ffmpeg' 的子进程使用)。"""
    if not exe_path:
        return
    bin_dir = os.path.dirname(exe_path)
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if bin_dir and bin_dir not in path_entries:
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")


def resolve_yt_dlp_cmd(config: dict = None) -> Optional[List[str]]:
    """解析 yt-dlp 调用方式,返回 subprocess 命令前缀或 None。

    优先独立可执行文件;找不到时回退到 `python -m yt_dlp`
    (pip 安装在 venv 中时 which 常常找不到,但模块一定可导入)。
    """
    exe = find_executable(
        "yt-dlp", config=config, config_key="yt_dlp_path",
        env_names=(ENV_PREFIX + "YT_DLP_PATH", "YT_DLP_PATH"),
    )
    if exe:
        return [exe]
    # 回退:作为 Python 模块调用
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None






def resolve_node_cmd(config: dict = None) -> Optional[List[str]]:
    """解析 node 调用命令,返回 subprocess 命令前缀或 None。"""
    exe = find_executable(
        "node", config=config, config_key="node_path",
        env_names=(ENV_PREFIX + "NODE_PATH", "NODE_PATH"),
    )
    if exe:
        return [exe]
    # Windows 上可能是 node.exe / 非 Windows 上是 nodejs
    alt = shutil.which("nodejs")
    if alt:
        return [alt]
    return None


# 模块级 best-effort 探测(不依赖 config,保证 import 后 ffmpeg 即可用)
ensure_on_path(find_executable("ffmpeg", env_names=(ENV_PREFIX + "FFMPEG_PATH", "FFMPEG_PATH")))

# ==================== LLM 整理 ====================
def generate_correction_prompt(text: str) -> str:
    """修正语音识别错误:修复错别字、补全被截断的词、还原被误识的专有名词"""
    return f"""下面是一段B站视频的语音转录文本,由于语音识别(ASR)技术限制,原始转录存在较多错误。

请仔细阅读原文,识别并修正以下类型的错误:
1. 错别字(如 "两个钱包" 误识别为 "挽个钱包","心理资本" 误识别为 "心理质能")
2. 被截断的词语(ASR常将专有名词、术语截断)
3. 音近词错误(如 "求职" 误识别为 "求知","裁员" 误识别为 "财严")
4. 被误识的人名、地名、品牌名等专有名词
5. 缺失的标点和断句

**重要原则**:
- 只修正错误,不要改变原文语义
- 对于无法确定的词汇,保留原文并用括号标注疑似内容
- 不添加任何总结、评论或额外说明
- 保持原文的段落结构,不要重新组织内容顺序

原文:
{text}

修正后的文本:"""

def generate_organize_prompt(text: str, title: str = "") -> str:
    """结构化整理:按主题划分章节,输出内容精炼的文章"""
    instruction = (
        "你是一个专业的知识整理助手。请将下面的B站视频转录文本整理为一篇结构清晰、内容凝练的文章。\n\n"
        "【视频标题】\n"
        + title +
        "\n\n"
        "【整理要求】\n"
        "1. 根据视频内容识别核心主题和子话题,将内容划分到不同的章节/段落中(章节数量视内容而定,不要强行固定)\n"
        "2. 每个章节使用清晰的标题(如 \"## 一、[主题]\" 或 \"## 第二部分:[主题]\")\n"
        "3. 章节顺序应体现视频的逻辑结构(如:从问题提出→分析论证→结论)\n"
        "4. 在保持核心信息完整的前提下,适当精简冗余表达(如重复啰嗦的口语、语气词、无意义的感叹等)\n"
        "5. 添加适当的标点符号,使语句通顺可读\n"
        "6. 保留重要的细节、数据、举例,但删除明显的重复内容\n"
        "7. 修正明显的语音识别错误\n"
        "8. 如果原文是对话/问答/弹幕风格,可以转换为流畅的叙述风格\n"
        "9. 不要添加视频中没有的新内容,不要过度总结(如每段都写\"本章讲了XXX\"之类的废话)\n\n"
        "【输出格式】\n"
        "以 Markdown 格式输出,结构如下:\n"
        "## 一、[第一个主题]\n"
        "[整理后的内容]\n\n"
        "## 二、[第二个主题]\n"
        "[整理后的内容]\n\n"
        "(根据实际内容决定章节数量)\n\n"
        "直接输出整理后的文章,无需任何前言或后记。\n\n"
        "转录文本:\n"
        + text
    )
    return instruction


def _friendly_llm_error(status: int, message: str) -> str:
    """把 LLM 接口的报错翻成能直接照着做的说法。"""
    text = (message or "").strip()
    if status == 401:
        return f"鉴权失败(401)：llm_api_key 无效或已过期 —— {text}"
    if status == 403:
        return f"无权限(403)：该 key 未开通此模型 —— {text}"
    if status == 404:
        return f"模型不存在(404)：检查 llm_model 拼写 —— {text}"
    if status == 429:
        if "用量" in text or "quota" in text.lower() or "Token Plan" in text:
            return f"额度用尽(429)：套餐/积分已用完，需充值或换 key —— {text}"
        return f"被限流(429)：请求过快，稍后重试或降低并发 —— {text}"
    if status >= 500:
        return f"服务端错误({status})：稍后重试 —— {text}"
    return f"HTTP {status}：{text}"


def _connect_db(db_path: str, timeout: float = 30.0):
    """统一的 SQLite 连接入口：开 WAL + busy_timeout，避免并发写时静默锁失败。"""
    conn = sqlite3.connect(db_path, timeout=timeout)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _decode_subprocess_output(raw: bytes) -> str:
    """把子进程 stderr 字节按系统编码解码，避免强制 UTF-8 导致的乱码。

    Windows 中文环境下 ffmpeg/yt-dlp 输出的是 GBK 字节，若直接按 UTF-8 解码
    （哪怕带 errors='replace'）中文会全变乱码，等于没有诊断日志。这里按顺序
    尝试「系统首选编码 → UTF-8 → GBK」，全都解不了才退回 UTF-8 + replace 兜底。
    """
    if not raw:
        return ""
    for enc in (locale.getpreferredencoding(False), "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


class BilibiliKnowledgeBase:
    def __init__(self, config: dict = None):
        self.config = config or load_config()

        self._whisper_model = None  # 延迟加载
        self._credential = None      # B站凭证
        self._last_pipeline_result = None  # 最近一次流水线结果（供 CLI 输出 error_code/steps）
        self._last_season_result = None    # 最近一次合集处理汇总（供 season 级 JSON）
        self.last_llm_error = ""     # 最近一次 LLM 失败原因（额度/鉴权/网络），供步骤详情展示
        # 先建目录再建库：否则 --data-root 指到新路径时 sqlite 会打不开文件
        for dir_path in [
            self.config.get("data_root"),
            self.config.get("download_dir"),
            self.config.get("audio_dir"),
            self.config.get("transcript_dir"),
            self.config.get("summary_dir"),
        ]:
            if dir_path:
                os.makedirs(dir_path, exist_ok=True)
        self.init_database()

        self._load_bilibili_credential()

    def _load_bilibili_credential(self):
        """从 cookies_file 加载 B站登录凭证"""
        cookies_file = self.config.get("cookies_file")
        if not cookies_file or not os.path.exists(cookies_file):
            print("未配置 cookies_file,或文件不存在,将以游客身份访问(可能被限流)")
            return

        # 解析 Netscape 格式 cookies 文件
        cookies = {}
        try:
            with open(cookies_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) >= 7:
                        domain, _, path, secure, expiration, name, value = parts[:7]
                        cookies[name] = value
        except Exception as e:
            print(f"解析 cookies 文件失败: {e}")
            return

        sessdata = cookies.get("SESSDATA", "")
        bili_jct = cookies.get("bili_jct", "")
        buvid3 = cookies.get("buvid3", "")

        if not sessdata:
            print("cookies 文件中未找到 SESSDATA,跳过")
            return

        try:
            from bilibili_api import Credential
            self._credential = Credential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
            print(f"B站凭证加载成功 (SESSDATA expires check OK)")
        except Exception as e:
            print(f"创建 B站 Credential 失败: {e}")

    @property
    def credential(self):
        """返回 B站凭证,未登录返回 None"""
        return self._credential

    @property
    def whisper_model(self):
        """延迟加载Whisper模型(自动检测 GPU/CPU)"""
        if self._whisper_model is None:
            # 延迟导入:只有真正需要转写时才加载 torch + whisper(数百 MB~数 GB)
            whisper = require("whisper")
            model_name = self.config["whisper_model"]
            # 自动检测设备:优先使用配置指定的 device,否则自动检测 GPU
            device = self.config.get("whisper_device")
            if not device:
                try:
                    torch = require("torch")
                    device = "cuda" if torch.cuda.is_available() else "cpu"
                except MissingDependency:
                    device = "cpu"
                except Exception:
                    device = "cpu"
            print(f"加载 Whisper 模型: {model_name} (device={device})")
            self._whisper_model = whisper.load_model(model_name, device=device)
        return self._whisper_model

    def init_database(self):
        """初始化数据库"""
        db_path = self.config["database_path"]
        # --data-root 指向一个还没建的目录时，sqlite 会直接报 unable to open database file
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        # 博主表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS creators (
            uid TEXT PRIMARY KEY,
            name TEXT,
            homepage_url TEXT,
            description TEXT,
            avatar_url TEXT,
            last_crawled_at TIMESTAMP,
            update_frequency INTEGER DEFAULT 86400,
            latest_publish_time TEXT,
            mode TEXT DEFAULT 'full',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        ''')

        # 视频表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS videos (
            bvid TEXT PRIMARY KEY,
            uid TEXT,
            title TEXT,
            description TEXT,
            publish_time TIMESTAMP,
            duration INTEGER,
            view_count INTEGER,
            like_count INTEGER,
            coin_count INTEGER,
            favorite_count INTEGER,
            share_count INTEGER,
            download_path TEXT,
            audio_path TEXT,
            transcript_path TEXT,
            summary_path TEXT,
            status TEXT DEFAULT 'pending',
            processing_type TEXT DEFAULT 'none',
            subtitle_source TEXT DEFAULT 'none',
            season_id TEXT,
            season_title TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (uid) REFERENCES creators (uid)
        )
        ''')

        # 知识库条目表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS knowledge_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bvid TEXT,
            content_type TEXT,
            content TEXT,
            embedding BLOB,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (bvid) REFERENCES videos (bvid)
        )
        ''')

        # 处理任务队列表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS processing_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bvid TEXT NOT NULL,
            uid TEXT,
            status TEXT DEFAULT 'pending',
            priority INTEGER DEFAULT 0,
            estimated_seconds INTEGER,
            actual_seconds INTEGER,
            error_message TEXT,
            retry_count INTEGER DEFAULT 0,
            mode TEXT DEFAULT 'full',
            output_root TEXT DEFAULT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            completed_at TIMESTAMP,
            FOREIGN KEY (bvid) REFERENCES videos (bvid)
        )
        ''')

        # 分P明细表（0.7.0）：一个多P视频的每一 P 各一行。
        # 为什么不改 videos 的主键：bvid 是视频级身份，改主键会连累所有既有查询；
        # 这里用 (bvid, page) 做联合主键，单P视频根本不写这张表。
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS video_parts (
            bvid TEXT NOT NULL,
            page INTEGER NOT NULL,
            cid TEXT,
            title TEXT,
            download_path TEXT,
            audio_path TEXT,
            transcript_path TEXT,
            summary_path TEXT,
            subtitle_source TEXT DEFAULT 'none',
            processing_type TEXT DEFAULT 'none',
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP,
            PRIMARY KEY (bvid, page)
        )
        ''')

        conn.commit()
        conn.close()
        self._migrate_schema()

    def _migrate_schema(self):
        """幂等结构迁移：把老库升级到合并后的统一结构。

        做三件事（都可重复执行）：
        1. 补 `creators.latest_publish_time` —— 老建表语句漏了，导致 --check-updates
           直接抛 `no such column`，订阅功能实际不可用。
        2. 补 `creators.mode` —— 订阅方式沿用（首次订阅时记录，后续视频继承）。
        3. `processing_jobs.process_mode` 改名 `mode`，并把旧值域
           （download_only / subtitle_only）归一到 video / subtitle。
        """
        conn = sqlite3.connect(self.config["database_path"])
        try:
            creator_cols = {r[1] for r in conn.execute("PRAGMA table_info(creators)")}
            if "latest_publish_time" not in creator_cols:
                conn.execute("ALTER TABLE creators ADD COLUMN latest_publish_time TEXT")
            if "mode" not in creator_cols:
                conn.execute("ALTER TABLE creators ADD COLUMN mode TEXT DEFAULT 'full'")

            job_cols = {r[1] for r in conn.execute("PRAGMA table_info(processing_jobs)")}
            if "process_mode" in job_cols and "mode" not in job_cols:
                try:
                    conn.execute("ALTER TABLE processing_jobs RENAME COLUMN process_mode TO mode")
                except sqlite3.OperationalError:
                    # SQLite < 3.25 不支持 RENAME COLUMN：退化为加列 + 拷值
                    conn.execute("ALTER TABLE processing_jobs ADD COLUMN mode TEXT DEFAULT 'full'")
                    conn.execute("UPDATE processing_jobs SET mode = process_mode")
            elif "mode" not in job_cols:
                conn.execute("ALTER TABLE processing_jobs ADD COLUMN mode TEXT DEFAULT 'full'")

            conn.execute("UPDATE processing_jobs SET mode = 'video' WHERE mode = 'download_only'")
            conn.execute("UPDATE processing_jobs SET mode = 'subtitle' WHERE mode = 'subtitle_only'")
            conn.execute("UPDATE processing_jobs SET mode = 'full' WHERE mode IS NULL OR mode = ''")
            conn.execute("UPDATE creators SET mode = 'full' WHERE mode IS NULL OR mode = ''")

            # 4. 分P（0.7.0）：给知识库条目加 page，便于同一视频的多个 P 各存一条总结。
            entry_cols = {r[1] for r in conn.execute("PRAGMA table_info(knowledge_entries)")}
            if "page" not in entry_cols:
                conn.execute("ALTER TABLE knowledge_entries ADD COLUMN page INTEGER DEFAULT 1")

            # 4.1 合集（0.7.2）：记下视频所属合集。
            # season_id 为 NULL 表示「还没查过」，空串表示「查过，没有合集」——
            # 两者必须能区分，否则每次运行都要为同一个视频再问一次接口。
            video_cols = {r[1] for r in conn.execute("PRAGMA table_info(videos)")}
            if "season_id" not in video_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN season_id TEXT")
            if "season_title" not in video_cols:
                conn.execute("ALTER TABLE videos ADD COLUMN season_title TEXT")

            # 5. 老库可能还没建 video_parts（CREATE TABLE IF NOT EXISTS 已覆盖新库）
            conn.execute('''
            CREATE TABLE IF NOT EXISTS video_parts (
                bvid TEXT NOT NULL,
                page INTEGER NOT NULL,
                cid TEXT,
                title TEXT,
                download_path TEXT,
                audio_path TEXT,
                transcript_path TEXT,
                summary_path TEXT,
                subtitle_source TEXT DEFAULT 'none',
                processing_type TEXT DEFAULT 'none',
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP,
                PRIMARY KEY (bvid, page)
            )
            ''')
            conn.commit()
        finally:
            conn.close()

    def parse_bilibili_url(self, url: str) -> Tuple[Optional[str], Optional[str]]:
        """解析B站URL,返回视频BV号或博主UID"""
        # 短链接处理
        if "b23.tv" in url:
            response = _http_get(url, allow_redirects=True)
            url = response.url

        parsed = urlparse(url)
        query = parse_qs(parsed.query or "")

        # 合集（播放合集）：三种入口都认
        #   ① space.bilibili.com/<mid>/channel/collectiondetail?sid=<sid>
        #   ② bilibili.com/list/<mid>?sid=<sid>           （新版播放页）
        #   ③ medialist/play/<mid>?business=space_collection&business_id=<sid>
        sid = (query.get("sid") or [""])[0].strip()
        if sid.isdigit() and ("collectiondetail" in parsed.path
                              or parsed.path.startswith("/list/")
                              or "medialist" in parsed.path):
            return "season", sid
        business_id = (query.get("business_id") or [""])[0].strip()
        if business_id.isdigit() and "space_collection" in (parsed.query or ""):
            return "season", business_id
        # ④ space.bilibili.com/<mid>/lists/<sid>
        #    新版"合集和列表"页把 sid 放在路径里，没有 query。这类 id 就是
        #    season_id（实测 8407167 → 合集「loop engineering」），走同一套接口。
        lists_match = re.search(r"/lists/(\d+)", parsed.path)
        if lists_match:
            return "season", lists_match.group(1)

        # 视频链接
        if "/video/" in parsed.path:
            bvid_match = re.search(r'BV([a-zA-Z0-9]+)', parsed.path)
            if bvid_match:
                return "video", f"BV{bvid_match.group(1)}"

        # 博主主页(支持 /space/uid 和 /uid 两种格式)
        if "/space/" in parsed.path:
            uid_match = re.search(r'space/(\d+)', parsed.path)
            if uid_match:
                return "creator", uid_match.group(1)

        # 博主主页的纯 UID 格式(如 https://space.bilibili.com/3546938207111447)
        # 没有 /space/ 前缀,但 path 是纯数字
        if parsed.netloc == "space.bilibili.com" and parsed.path.strip("/").isdigit():
            return "creator", parsed.path.strip("/")

        # UID直接输入
        if url.isdigit():
            return "creator", url

        # 裸 BV 号识别(BV1xxx 格式)
        if re.match(r'^BV[A-Za-z0-9]{10}$', url.strip()):
            return "video", url.strip()

        return None, None

    def get_creator_info(self, uid: str) -> Optional[Dict]:
        """获取博主信息"""
        url = f"https://api.bilibili.com/x/space/acc/info?mid={uid}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
        }

        try:
            response = _http_get(url, headers=headers)
            data = response.json()

            if data["code"] == 0:
                info = data["data"]
                return {
                    "uid": uid,
                    "name": info["name"],
                    "homepage_url": f"https://space.bilibili.com/{uid}",
                    "description": info["sign"],
                    "avatar_url": info["face"],
                }
        except Exception as e:
            print(f"获取博主信息失败: {e}")

        return None

    def get_creator_videos(self, uid: str, limit: int = 20, retry: int = 3, base_delay: float = 3.0) -> List[Dict]:
        """获取博主发布的视频列表(双逻辑前后备选)。

        主逻辑：bilibili_api(User.get_videos, WBI 签名)——官方/结构化,绝大多数博主走这条。
        备选逻辑：直连 x/space/arc/search(非 WBI)——当主逻辑被 B 站 WAF(412)/超时/异常
                  拦截时自动切换,避免整条发现链路失败(bilibili_api 的 412 对该接口较常见,
                  直连更稳定,且已有实战验证)。

        任一逻辑成功即返回;都失败才按退避重试主逻辑。
        """
        last_error = None
        for attempt in range(retry + 1):
            # ---------- 主逻辑：bilibili_api ----------
            try:
                # 用 require 而不是裸 import:缺失时给出可执行的修复命令,
                # 否则只会看到一句 No module named 'bilibili_api',用户不知道要装什么
                require("bilibili_api")
                from bilibili_api import user
                from bilibili_api import sync as bili_sync

                u = user.User(uid=int(uid), credential=self._credential)
                result = bili_sync(u.get_videos(pn=1, ps=min(limit, 30), order=user.VideoOrder.PUBDATE))

                vlist = result.get('list', {}).get('vlist', [])
                videos = []
                for video in vlist[:limit]:
                    duration_str = video.get('length', '0')
                    try:
                        parts = duration_str.split(':')
                        if len(parts) == 2:
                            duration_sec = int(parts[0]) * 60 + int(parts[1])
                        elif len(parts) == 3:
                            duration_sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                        else:
                            duration_sec = 0
                    except Exception:
                        duration_sec = 0

                    videos.append({
                        'bvid': video['bvid'],
                        'title': video['title'],
                        'description': video.get('description', ''),
                        'publish_time': datetime.fromtimestamp(video['created']) if video.get('created') else None,
                        'duration': duration_sec,
                        'view_count': video.get('play', 0),
                        'uid': uid,
                        'author': video.get('author', ''),
                    })
                if videos:
                    return videos
                # 主逻辑返回空,可能是被软拦截,转备选
                print("[主逻辑] bilibili_api 未返回视频,尝试备选直连")
            except Exception as e:
                last_error = e
                print(f"[主逻辑] bilibili_api 获取视频列表失败: {e}")

            # ---------- 备选逻辑：直连 arc/search ----------
            backup = self._get_creator_videos_direct(uid, limit)
            if backup:
                return backup

            # 主逻辑 + 备选都失败：按退避重试主逻辑(仅 412/网络类需要)
            if attempt < retry:
                delay = base_delay * (2 ** attempt)
                print(f"主逻辑+备选均失败,{delay:.0f}s 后重试 ({attempt+1}/{retry})...")
                time.sleep(delay)
                continue
            break

        print(f"获取博主视频列表失败(重试耗尽): {last_error}")
        return []

    def _get_creator_videos_direct(self, uid: str, limit: int = 20) -> List[Dict]:
        """备选逻辑：直连 B 站非 WBI 接口 x/space/arc/search 获取视频列表。

        当 bilibili_api 的 get_videos 被 WAF(412)/超时/异常拦截时作为后备。
        不依赖 bilibili_api,仅用标准库 urllib + cookies,返回结构与 get_creator_videos 一致。
        """
        try:
            import urllib.request, urllib.error, json

            cookies: Dict[str, str] = {}
            cf = self.config.get("cookies_file")
            if cf and os.path.exists(cf):
                with open(cf, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        p = line.split("\t")
                        if len(p) >= 7:
                            cookies[p[5]] = p[6]
            ck = "; ".join(f"{k}={v}" for k, v in cookies.items())

            url = (f"https://api.bilibili.com/x/space/arc/search"
                   f"?mid={uid}&ps={min(limit, 30)}&pn=1&order=pubdate&jsonp=jsonp")
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                "Referer": "https://space.bilibili.com/",
                "Cookie": ck,
            })
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            if data.get("code") != 0:
                print(f"[备选arc/search] 返回 code={data.get('code')}, 放弃")
                return []
            vlist = data.get("data", {}).get("list", {}).get("vlist", [])
            videos = []
            for video in vlist[:limit]:
                duration_str = video.get("length", "0")
                try:
                    parts = duration_str.split(":")
                    if len(parts) == 2:
                        duration_sec = int(parts[0]) * 60 + int(parts[1])
                    elif len(parts) == 3:
                        duration_sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                    else:
                        duration_sec = 0
                except Exception:
                    duration_sec = 0
                videos.append({
                    "bvid": video["bvid"],
                    "title": video.get("title", ""),
                    "description": video.get("description", ""),
                    "publish_time": datetime.fromtimestamp(video["created"]) if video.get("created") else None,
                    "duration": duration_sec,
                    "view_count": video.get("play", 0),
                    "uid": uid,
                    "author": video.get("author", ""),
                })
            print(f"[备选arc/search] 成功获取 {len(videos)} 个视频")
            return videos
        except Exception as e:
            print(f"[备选arc/search] 调用失败: {e}")
            return []

    def download_video(self, bvid: str, page: int = None) -> Optional[str]:
        """下载B站视频(直接调用B站API获取视频流,无需yt-dlp)。

        `page`：多P视频取第几 P，不传按单P处理（cid 用详情接口的顶层值，即 P1）。
        """
        try:
            # 1. 获取视频信息
            print(f"获取视频信息: {bvid}")
            video_info = self.get_video_info(bvid)
            if not video_info:
                print(f"无法获取视频信息: {bvid}")
                return None

            cid = self._cid_for(video_info, page) or self._get_cid(bvid)
            if not cid:
                print(f"无法获取CID: {bvid}{f' P{page}' if page else ''}")
                return None

            title = video_info.get("title") or bvid
            creator = video_info.get("creator_name") or ""

            # 2. 获取播放链接(视频流+音频流)
            print(f"获取播放链接...")
            play_data = self._get_playurl(bvid, cid)
            if not play_data:
                print(f"无法获取播放链接: {bvid}")
                return None

            dash_data = play_data.get("dash", {})
            videos = dash_data.get("video", [])
            audios = dash_data.get("audio", [])

            if not videos:
                print(f"没有可用的视频流: {bvid}")
                return None

            # 3. 选择最佳视频流(优先1080p)
            video_stream = self._select_best_video(videos)
            print(f"选择视频流: {video_stream.get('width')}x{video_stream.get('height')}, {video_stream.get('bandwidth')} bandwidth")

            video_url = video_stream.get("baseUrl")
            if not video_url:
                print("视频流URL无效")
                return None

            # 4. 选择音频流
            audio_url = None
            has_audio = False
            if audios:
                audio_stream = max(audios, key=lambda x: x.get("bandwidth", 0))
                audio_url = audio_stream.get("baseUrl")
                if audio_url:
                    has_audio = True
                    print(f"选择音频流: {audio_stream.get('codecs')}")

            # 5. 下载视频和音频
            temp_video_path = os.path.join(self.config["download_dir"], resolve_filename(self.config["file_naming"]["temp_video"], bvid=bvid))
            temp_audio_path = os.path.join(self.config["download_dir"], resolve_filename(self.config["file_naming"]["temp_audio"], bvid=bvid))

            print(f"\n下载视频流...")
            if not self._download_file(video_url, temp_video_path, referer="https://www.bilibili.com/", fallback_url=f"https://www.bilibili.com/video/{bvid}", fallback_mode="video"):
                return None

            if has_audio and audio_url:
                print(f"\n下载音频流...")
                if not self._download_file(audio_url, temp_audio_path, referer="https://www.bilibili.com/", fallback_url=f"https://www.bilibili.com/video/{bvid}", fallback_mode="audio"):
                    # 音频下载失败,尝试只用视频
                    has_audio = False

            # 6. 合并音视频
            if has_audio:
                final_path = self._artifact("video", bvid, title, page, ext="mp4",
                                            creator_name=creator)
                if not final_path:
                    print(f"无法确定视频保存路径(目录创建失败): {bvid}")
                    return None
                print(f"\n合并音视频...")
                success = self._merge_with_ffmpeg(temp_video_path, temp_audio_path, final_path)

                if success:
                    # 清理临时文件(仅在合并成功时清理)
                    self._cleanup([temp_video_path, temp_audio_path])
                    print(f"视频下载完成: {final_path}")
                    return final_path
                else:
                    # 合并失败,保留临时文件供调用方处理
                    print(f"合并失败,返回分离文件")
                    return temp_video_path
            else:
                # 没有音频,直接重命名
                final_path = self._artifact("video", bvid, title, page, ext="mp4",
                                            creator_name=creator)
                if not final_path:
                    print(f"无法确定视频保存路径(目录创建失败): {bvid}")
                    return None
                if os.path.exists(temp_video_path):
                    os.rename(temp_video_path, final_path)
                print(f"视频下载完成: {final_path}")
                return final_path

        except Exception as e:
            print(f"视频下载失败 {bvid}: {e}")
            return None

    def download_audio_stream(self, bvid: str, page: int = None) -> Optional[str]:
        """直接下载音频流(不下载视频),节省磁盘和带宽
        返回 m4a 音频文件路径,存放在 audio_dir/
        """
        try:
            # 1. 获取视频信息(取标题)
            print(f"获取视频信息: {bvid}")
            video_info = self.get_video_info(bvid)
            if not video_info:
                print(f"无法获取视频信息: {bvid}")
                return None

            cid = self._cid_for(video_info, page) or self._get_cid(bvid)
            if not cid:
                print(f"无法获取CID: {bvid}{f' P{page}' if page else ''}")
                return None

            title = video_info.get("title") or bvid
            creator_name = video_info.get("creator_name") or ""

            # 2. 获取 dash 播放链接
            print(f"获取音频流...")
            play_data = self._get_playurl(bvid, cid)
            if not play_data:
                print(f"无法获取播放链接: {bvid}")
                return None

            dash_data = play_data.get("dash", {})
            audio_list = dash_data.get("audio", [])

            if not audio_list:
                print(f"没有可用的音频流: {bvid}")
                return None

            # 3. 选择最佳音频流(带宽最大)
            audio_stream = max(audio_list, key=lambda x: x.get("bandwidth", 0))
            audio_url = audio_stream.get("baseUrl")
            codec = audio_stream.get("codecs", "unknown")
            bw = audio_stream.get("bandwidth", 0)
            print(f"选择音频流: codec={codec}, bandwidth={bw}")

            if not audio_url:
                print("音频流URL无效")
                return None

            # 4. 下载音频(直接存到 audio_dir,扩展名根据 codec 判断)
            audio_ext = "m4a" if "mp4a" in codec.lower() else "mp3"
            audio_path = self._artifact("audio", bvid, title, page,
                                        ext=audio_ext,
                                        creator_name=creator_name,
                                        publish_date=_publish_date_of(video_info),
                                        template_key="audio_stream")
            if not audio_path:
                print(f"无法确定音频保存路径(目录创建失败): {bvid}")
                return None

            print(f"\n下载音频流...")
            if not self._download_file(audio_url, audio_path, referer="https://www.bilibili.com/", fallback_url=f"https://www.bilibili.com/video/{bvid}", fallback_mode="audio"):
                return None

            print(f"音频下载完成: {audio_path}")
            return audio_path

        except Exception as e:
            print(f"音频流下载失败 {bvid}: {e}")
            return None

    def _meta_of(self, bvid: str) -> Dict:
        """视频元数据（进程内缓存）。

        命名与目录规则都要用到标题和博主名，同一个 bvid 在一次处理里会被问好几次
        （下载、提音频、转写、整理、归档字幕）。不缓存就是四五个重复的网络请求。
        取失败时缓存空字典，让上层退化到「只有 BV 号」而不是把报错当成标题。
        """
        cache = getattr(self, "_meta_cache", None)
        if cache is None:
            cache = self._meta_cache = {}
        if bvid not in cache:
            info = None
            try:
                info = self.get_video_info(bvid)
            except Exception:
                info = None
            cache[bvid] = info if isinstance(info, dict) else {}
        return cache[bvid]

    def _artifact(self, kind: str, bvid: str, title: str, page: int = None,
                  *, ext: str = "", creator_name: str = "", template_key: str = None,
                  publish_date: str = "") -> str:
        """产物落盘路径：单P走平铺命名，多P走「汇总文件夹/P{n}」。

        全部写入点都必须经过这里，否则"文件名带标题/按博主分层/多P汇总"
        三条规则就会在不同产物上各走一套。
        """
        if page:
            return part_path(self.config, kind, bvid, title, page, ext=ext,
                             creator_name=creator_name or None,
                             season=self._season_of(bvid) or None)
        return artifact_path(self.config, kind, bvid, title, ext=ext,
                             creator_name=creator_name or None,
                             season=self._season_of(bvid) or None,
                             template_key=template_key, publish_date=publish_date)

    def _season_of(self, bvid: str) -> str:
        """该视频所属合集的目录名；没有合集返回空串。

        离线优先：库里有 `season_title` 就直接用（省一次接口，也让断网重跑
        仍然落在同一个目录里）；库里没有才回去问 `_meta_of`（它自己有进程内缓存）。
        结果按 bvid 缓存，因为一次处理里每个产物都要问一次。
        """
        cache = getattr(self, "_season_name_cache", None)
        if cache is None:
            cache = self._season_name_cache = {}
        if bvid in cache:
            return cache[bvid]
        name = season_dir_for(self.config, bvid)
        if not name:
            season = (self._meta_of(bvid) or {}).get("season") or {}
            name = season_dir_name(_strip_season_prefix(season.get("title") or ""))
        cache[bvid] = name
        return name

    def _cid_for(self, info: Dict, page: int = None) -> Optional[str]:
        """取第 page P 的 cid；page 为空/1 时沿用详情接口的顶层 cid（即 P1）。"""
        if page and page > 1:
            for chunk in (info.get("pages") or []):
                if int(chunk.get("page") or 0) == int(page):
                    return str(chunk.get("cid") or "") or None
            return None
        return str((info or {}).get("cid") or "") or None

    def _title_of(self, bvid: str) -> str:
        """能用的标题；拿不到时退回 bvid（保证文件名不会变成 `_BV1xx.mp4` 这种残名）。"""
        return str(self._meta_of(bvid).get("title") or "").strip() or bvid

    def _creator_of(self, bvid: str) -> str:
        """博主名（用于产物目录分层）；拿不到时返回空串，目录就不分层。"""
        return str(self._meta_of(bvid).get("creator_name") or "").strip()

    def _get_cid(self, bvid: str) -> Optional[str]:
        """获取视频CID

        修于 2026-10-12: 原实现裸调 web-interface 必触发 412 WAF。
        策略: 先调 get_video_info (已有 web-interface + bilibili_api 双 fallback),
        从返回的 cid 字段拿;拿不到再 fallback 到 bilibili_api 直取。
        """
        # 1) 优先复用 get_video_info
        info = self.get_video_info(bvid)
        if info and info.get("cid"):
            return info["cid"]
        # 2) Fallback: bilibili_api
        try:
            from bilibili_api import video as _bili_video, sync as _bili_sync
            v = _bili_video.Video(bvid=bvid)
            data = _bili_sync(v.get_detail() if hasattr(v, "get_detail") else v.get_info())
            if data and data.get("cid"):
                return str(data["cid"])
        except Exception as e:
            print(f"获取CID失败(已尝试 web-interface + bilibili_api): {e}")
        return None

    def _get_playurl(self, bvid: str, cid: str, qn: int = 80) -> Optional[Dict]:
        """获取视频播放链接"""
        url = f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&qn={qn}&fnval=16&fnver=0&fourk=1&try_look=1"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/"
        }
        try:
            response = _http_get(url, headers=headers)
            data = response.json()
            if data.get("code") == 0:
                return data.get("data", {})
        except Exception as e:
            print(f"获取播放链接失败: {e}")
        return None

    def _select_best_video(self, videos: List[Dict]) -> Dict:
        """选择最佳视频流(优先1080p,其次带宽最大)"""
        if not videos:
            return {}

        # 按分辨率排序,优先1080p
        quality_order = [1080, 720, 480, 360]

        for target_height in quality_order:
            matching = [v for v in videos if v.get("height") == target_height]
            if matching:
                return max(matching, key=lambda x: x.get("bandwidth", 0))

        # 没有精确匹配,返回带宽最大的
        return max(videos, key=lambda x: x.get("bandwidth", 0))

    def _download_file(self, url: str, output_path: str, referer: str = "https://www.bilibili.com/", retries: int = 3, fallback_url: str = None, fallback_mode: str = "auto") -> bool:
        """下载文件(带重试和进度)。requests 失败/停滞时自动切换 yt-dlp fallback。
        fallback_url: yt-dlp 使用的页面 URL(如 https://www.bilibili.com/video/BVxxx)
        fallback_mode: 'video'=纯视频 / 'audio'=纯音频 / 'full'=完整音视频 / 'auto'=按 output_path 后缀推断
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": referer,
            # B站 CDN(TencentEdgeOne) 对不带 Range 的整段请求直接返 567，
            # 带 Range 才返回 206；统一按分段请求下载，避免 567 死循环。
            "Range": "bytes=0-",
        }

        for attempt in range(1, retries + 1):
            try:
                print(f"下载中({attempt}/{retries}): {os.path.basename(output_path)}")

                response = _http_get(url, headers=headers, stream=True, timeout=(20, 30))

                if response.status_code not in (200, 206):
                    print(f"HTTP {response.status_code},{2000 * attempt}ms后重试..")
                    time.sleep(2 * attempt)
                    continue

                total_size = int(response.headers.get("content-length", 0))
                downloaded = 0
                last_progress = -1
                start_time = time.time()

                with open(output_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)

                            if total_size > 0:
                                progress = int((downloaded / total_size) * 100)
                                if progress != last_progress and progress % 10 == 0:
                                    print(f"\r进度: {progress}%", end="", flush=True)
                                    last_progress = progress

                            # 停滞检测: 超过 180s 且进度 < 50% -> 判定限流,触发 fallback
                            if time.time() - start_time > 180 and total_size > 0 and downloaded < total_size * 0.5:
                                raise TimeoutError(f"下载速度过慢(180s仅{progress}%),疑似B站限流")

                print(f"\n下载完成: {os.path.basename(output_path)}")
                return True

            except Exception as e:
                print(f"\n下载失败: {e}")
                if os.path.exists(output_path):
                    os.remove(output_path)
                if attempt < retries:
                    time.sleep(2 * attempt)
                else:
                    # requests 重试耗尽,自动切换 yt-dlp fallback
                    if fallback_url:
                        return self._download_with_ytdlp(fallback_url, output_path, fallback_mode)
                    return False

        return False

    def _download_with_ytdlp(self, url: str, output_path: str, mode: str = "auto") -> bool:
        """yt-dlp fallback 下载(带 cookies + 断点续传),处理 B 站 412 限流/CDN 断连。
        mode: 'video'=纯视频流 / 'audio'=纯音频流 / 'full'=完整音视频 / 'auto'=按扩展名推断
        """
        try:
            yt_dlp_cmd = resolve_yt_dlp_cmd(self.config)
            if not yt_dlp_cmd:
                # 不硬编码任何用户目录,给出明确的安装指引
                print("[yt-dlp fallback] 未找到 yt-dlp,跳过 fallback。"
                      "修复: pip install -U yt-dlp,或设置环境变量 BILIKB_YT_DLP_PATH,"
                      "或在 config.json 中配置 yt_dlp_path")
                return False

            if mode == "auto":
                mode = "audio" if str(output_path).lower().endswith((".m4a", ".mp3", ".aac")) else "full"

            if mode == "video":
                fmt = "bv*[ext=mp4]/bv*"
                merge_args = []
            elif mode == "audio":
                fmt = "ba/b"
                merge_args = []
            else:  # full
                fmt = "bv*+ba/b"
                merge_args = ["--merge-output-format", "mp4"]

            out_dir = os.path.dirname(output_path) or "."
            os.makedirs(out_dir, exist_ok=True)

            cmd = list(yt_dlp_cmd) + ["-f", fmt, "-o", output_path] + merge_args
            cookies_file = self.config.get("cookies_file", "")
            if cookies_file and os.path.exists(cookies_file):
                cmd += ["--cookies", cookies_file]
            if "bilibili.com" in url:
                cmd += ["--add-header", "Referer:https://www.bilibili.com/"]
            cmd.append(url)

            print(f"[yt-dlp fallback] 开始下载: {os.path.basename(output_path)}")
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    timeout=600)
            if result.returncode != 0:
                err_text = _decode_subprocess_output(result.stderr)
                print(f"[yt-dlp fallback] 失败 rc={result.returncode}: {err_text[-300:]}")
                return False

            # 确认产物(yt-dlp 可能按实际编码改扩展名)
            if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                print(f"[yt-dlp fallback] 下载完成: {output_path}")
                return True
            base = os.path.splitext(output_path)[0]
            for ext in (".mp4", ".m4a", ".webm", ".mkv", ".mp3"):
                cand = base + ext
                if os.path.exists(cand) and os.path.getsize(cand) > 0:
                    os.rename(cand, output_path)
                    print(f"[yt-dlp fallback] 下载完成(改扩展名): {output_path}")
                    return True
            print(f"[yt-dlp fallback] 未找到下载产物: {output_path}")
            return False
        except Exception as e:
            print(f"[yt-dlp fallback] 异常: {e}")
            return False

    def _merge_with_ffmpeg(self, video_path: str, audio_path: str, output_path: str) -> bool:
        """使用ffmpeg合并音视频"""
        try:
            print(f"合并音视频: {os.path.basename(output_path)}")
            import subprocess
            # Windows 中文环境 ffmpeg/yt-dlp 输出 GBK 字节,不能按 UTF-8 强解
            # (否则中文变乱码)。统一取 bytes 后交给 _decode_subprocess_output,
            # 按「系统编码 → UTF-8 → GBK」顺序解码,可读且不会卡死。
            result = subprocess.run(
                ['ffmpeg', '-i', video_path, '-i', audio_path, '-c', 'copy', '-y', output_path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800
            )
            if result.returncode == 0:
                return True
            else:
                err_text = _decode_subprocess_output(result.stderr)
                print(f"ffmpeg错误: {err_text[:500]}")
                return False
        except subprocess.TimeoutExpired:
            print(f"合并音视频超时: {os.path.basename(output_path)}，超过 1800 秒未完成")
            return False
        except Exception as e:
            print(f"合并失败: {e}")
            return False

    def _cleanup(self, files: List[str]):
        """清理临时文件"""
        for file in files:
            try:
                if os.path.exists(file):
                    os.remove(file)
                    print(f"清理: {os.path.basename(file)}")
            except Exception:
                pass

    def extract_audio(self, video_path: str, bvid: str, page: int = None) -> Optional[str]:
        """从视频中提取音频(直接用subprocess避免ffmpeg-python的编码问题)"""
        audio_path = self._artifact("audio", bvid, self._title_of(bvid), page, ext="mp3",
                                    creator_name=self._creator_of(bvid))
        if not audio_path:
            return None

        try:
            import subprocess
            result = subprocess.run(
                ['ffmpeg', '-i', video_path, '-vn', '-acodec', 'libmp3lame',
                 '-ac', '1', '-ar', '16k', '-y', audio_path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800
            )
            if result.returncode == 0:
                print(f"音频提取完成: {audio_path}")
                return audio_path
            else:
                err_text = _decode_subprocess_output(result.stderr)
                print(f"音频提取失败 {bvid}: {err_text[:300]}")
                return None
        except subprocess.TimeoutExpired:
            print(f"音频提取超时 {bvid}: {os.path.basename(video_path)}，超过 1800 秒未完成")
            return None
        except Exception as e:
            print(f"音频提取失败 {bvid}: {e}")
            return None

    def transcribe_audio(self, audio_path: str, bvid: str, page: int = None) -> Optional[str]:
        """语音转文字(whisper GPU/CPU)"""
        video_info = self.get_video_info(bvid) or {}
        title = video_info.get("title") or bvid
        transcript_path = self._artifact("transcript", bvid, title, page,
                                         creator_name=video_info.get("creator_name") or "",
                                         publish_date=_publish_date_of(video_info))

        try:
            # 自动检测 fp16 支持:GPU 可用时启用加速,CPU 模式或 int8 模式时关闭
            try:
                torch = require("torch")
                fp16 = self.config.get("whisper_compute_type", "float16") != "int8" and torch.cuda.is_available()
            except MissingDependency:
                fp16 = False
            except Exception:
                fp16 = False
            result = self.whisper_model.transcribe(audio_path, language="zh", fp16=fp16)
            transcript = result["text"]

            with open(transcript_path, "w", encoding="utf-8") as f:
                # 分P时把序号写进正文，否则同一视频的 P1/P2 文字稿开头一模一样
                label = f"{bvid} P{page}" if page else bvid
                f.write(f"# {title}（{label}）语音转文字结果\n\n")
                f.write(transcript)

            print(f"语音转文字完成: {transcript_path}")
            return transcript_path
        except Exception as e:
            print(f"语音转文字失败 {bvid}: {e}")
            return None

    def correct_transcript(self, raw_transcript_path: str, bvid: str) -> Optional[str]:
        """步骤2:LLM修正转录文本(修复ASR错误)"""
        try:
            with open(raw_transcript_path, "r", encoding="utf-8") as f:
                content = f.read()
                if "语音转文字结果" in content:
                    text = content.split("\n\n", 1)[1]
                else:
                    text = content

            prompt = generate_correction_prompt(text)
            corrected_text = self._call_llm(prompt)
            if not corrected_text:
                print(f"[!] LLM修正失败,使用原始转录文本")
                return text

            print(f"[OK] 步骤2/3:转录文本修正完成 ({len(corrected_text)} chars)")
            return corrected_text
        except Exception as e:
            print(f"转录修正失败: {e}")
            return None

    def organize_transcript(self, corrected_text: str, bvid: str, video_info: Dict,
                            page: int = None) -> Optional[str]:
        """步骤3:LLM结构化整理"""
        try:
            title = video_info.get("title", bvid)
            prompt = generate_organize_prompt(corrected_text, title)
            organized_text = self._call_llm(prompt)
            if not organized_text:
                print(f"[!] LLM整理失败")
                return None

            print(f"[OK] 步骤3/3:结构化整理完成 ({len(organized_text)} chars)")

            # 保存文件（路径规则统一在 core.paths，文件名必带标题）
            summary_path = self._artifact("summary", bvid, title, page,
                                          creator_name=video_info.get("creator_name") or "",
                                          publish_date=_publish_date_of(video_info))
            with open(summary_path, "w", encoding="utf-8") as f:
                # 分P时补上 P 序号：多P视频每个 P 的总结标题不能完全相同
                heading = f"{title} - P{page}" if page else title
                f.write(f"# {heading}\n\n")
                f.write(organized_text.strip())

            print(f"整理完成: {summary_path}")
            return summary_path
        except Exception as e:
            print(f"文本整理失败 {bvid}: {e}")
            return None

    def _build_llm_endpoints(self) -> list:
        """按优先级构造 LLM 端点列表。兼容旧的单端点配置。

        每个端点为 dict: {name, api_base, model, api_key}。
        - 配置了 llm_endpoints 时按声明顺序返回（跳过 key 为空的端点）；
        - 未配置或全部无 key 时回退到旧的 llm_* / openai_* 单端点逻辑。
        """
        endpoints = []
        raw = self.config.get("llm_endpoints") or []
        for ep in raw:
            if not isinstance(ep, dict):
                continue
            name = str(ep.get("name") or "endpoint")
            api_base = str(ep.get("api_base") or "").strip()
            model = str(ep.get("model") or "").strip()
            api_key = str(ep.get("api_key") or "").strip()
            # api_key_env: 从环境变量读 key，避免密钥写进配置文件
            env_name = str(ep.get("api_key_env") or "").strip()
            if env_name:
                api_key = os.environ.get(env_name, "").strip() or api_key
            if not (api_base and model and api_key):
                print(f"[LLM端点跳过] {name}: 缺少 api_base/model/api_key"
                      + (f"（已尝试环境变量 {env_name}）" if env_name else ""))
                continue
            endpoints.append({"name": name, "api_base": api_base,
                              "model": model, "api_key": api_key})

        if endpoints:
            return endpoints

        # 回退：旧的单端点配置
        api_key = self.config.get("llm_api_key") or self.config.get("openai_api_key")
        if not api_key:
            return []
        return [{
            "name": str(self.config.get("llm_provider") or "default"),
            "api_base": str(self.config.get("llm_api_base") or ""),
            "model": str(self.config.get("llm_model") or ""),
            "api_key": api_key,
        }]

    def _call_llm_once(self, endpoint: dict, prompt: str):
        """调用单个端点。返回 (output, err_msg, switchable)。
        output 非空 = 成功；否则 err_msg 为原因，switchable 表示是否该切换端点。
        """
        import urllib.request
        import urllib.error
        import re

        name = endpoint["name"]
        model = endpoint["model"]
        request_data = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}]
        }
        req = urllib.request.Request(
            f"{endpoint['api_base'].rstrip('/')}/chat/completions",
            data=json.dumps(request_data).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {endpoint['api_key']}"
            },
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
            output = resp_data["choices"][0]["message"]["content"]
            # 过滤 LLM 思考标签,避免干扰下一步处理
            output = re.sub(r'<think>[\s\S]*?</think>', '', output)
            output = re.sub(r'<think>[\s\S]*?</think>', '', output)
            print(f"LLM调用成功 ({name}/{model})")
            return output.strip(), "", False

        except urllib.error.HTTPError as e:
            try:
                err_body = json.loads(e.read().decode("utf-8"))
                msg = err_body.get("error", {}).get("message", str(e))
            except Exception:
                msg = str(e)
            friendly = _friendly_llm_error(e.code, msg)
            # 额度/鉴权/服务端错误才切换；404 模型名错、400 请求格式错属于配置问题，不切
            switchable = e.code in LLM_SWITCHABLE_STATUS
            return None, f"{name}: {friendly}", switchable

        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            # 网络层：DNS/连接失败/超时/断连，一律切换
            return None, f"{name}: 网络错误({type(e).__name__}): {e}", True

        except Exception as e:
            # 未知异常（如响应 JSON 结构异常）：保守起见不切换，直接暴露
            return None, f"{name}: {type(e).__name__}: {e}", False

    def _call_llm(self, prompt: str) -> Optional[str]:
        """统一的 LLM 调用（支持多端点按优先级 fallback）。

        失败原因同时记到 self.last_llm_error，供流水线写进步骤详情 ——
        "额度用尽"和"模型名写错"的处理办法完全不同，不能都只报一句"总结失败"。

        切换策略：仅当端点返回额度(429/402)、鉴权(401/403)、限流(408)、
        服务端(5xx) 或网络层错误时，才尝试下一个端点；配置类错误(404/400/
        响应结构异常)直接失败并暴露，避免掩盖模型名/接口配置问题。
        """
        self.last_llm_error = ""
        if not self.config["use_external_llm"]:
            self.last_llm_error = (
                "use_external_llm=false：填了 llm_api_key 但总结开关没打开，"
                "把 config.yaml 的 use_external_llm 改成 true"
            )
            return None

        endpoints = self._build_llm_endpoints()
        if not endpoints:
            self.last_llm_error = "use_external_llm=true 但未配置任何可用端点（llm_endpoints / llm_api_key 均为空）"
            print(self.last_llm_error)
            return None

        failures = []
        for idx, endpoint in enumerate(endpoints):
            output, err_msg, switchable = self._call_llm_once(endpoint, prompt)
            if output is not None:
                return output
            failures.append(err_msg)
            if not switchable:
                break
            if idx < len(endpoints) - 1:
                print(f"[LLMfallback] {err_msg} → 切换下一个端点: {endpoints[idx+1]['name']}")

        self.last_llm_error = "；".join(failures)
        print(f"所有 LLM 端点均失败: {self.last_llm_error}")
        return None

    def optimize_transcript_and_summarize(self, transcript_path: str, bvid: str,
                                          video_info: Dict, page: int = None) -> Optional[Tuple[str, str]]:
        """三步流水线:转录 -> 修正 -> 整理
        返回 (transcript_path, summary_path)
        """
        try:
            # 步骤2:修正转录
            corrected_text = self.correct_transcript(transcript_path, bvid)
            if not corrected_text:
                return None

            # 步骤3:结构化整理
            summary_path = self.organize_transcript(corrected_text, bvid, video_info, page=page)
            if not summary_path:
                return None

            return transcript_path, summary_path
        except Exception as e:
            print(f"文本处理流水线失败 {bvid}: {e}")
            return None

    def save_to_knowledge_base(self, bvid: str, video_info: Dict, transcript_path: str,
                               summary_path: str, page: int = 1) -> bool:
        """入库：把这条视频（该 P）的元数据写进 knowledge_entries 表。

        单一真源是数据库。历史上还会同步写一份 knowledge_base/{bvid}.json，
        但全代码没有任何地方回读它（与表里那一行内容完全相同），已移除。

        `page`：多P视频的第几 P。每 P 一条独立条目，互不覆盖。
        """
        kb_entry = {
            "bvid": bvid,
            "page": page or 1,
            "title": video_info["title"],
            "creator_name": video_info.get("creator_name", "未知"),
            "creator_uid": video_info["uid"],
            "publish_time": video_info["publish_time"].isoformat() if isinstance(video_info["publish_time"], datetime) else str(video_info["publish_time"]),
            "duration": video_info.get("duration", "未知"),
            "view_count": video_info.get("view_count", 0),
            "transcript_path": transcript_path,
            "summary_path": summary_path,
            "processed_at": datetime.now().isoformat(),
        }

        conn = sqlite3.connect(self.config["database_path"])
        try:
            # 分P：先删同 (bvid, page) 的旧条目再插入，等价于按 (bvid,page) 去重。
            # 直接用 INSERT OR REPLACE 不行——knowledge_entries 的主键是自增 id，
            # 没有 (bvid,page) 唯一约束，replace 只会不断追加。
            conn.execute(
                "DELETE FROM knowledge_entries WHERE bvid = ? AND content_type = 'summary'"
                " AND COALESCE(page, 1) = ?",
                (bvid, page or 1),
            )
            conn.execute(
                "INSERT INTO knowledge_entries (bvid, content_type, content, page)"
                " VALUES (?, ?, ?, ?)",
                (bvid, "summary", json.dumps(kb_entry, ensure_ascii=False), page or 1),
            )
            conn.commit()
            return True
        except sqlite3.Error as exc:
            print(f"入库失败 {bvid}{f' P{page}' if page else ''}: {exc}")
            return False
        finally:
            conn.close()


    # ==================== 处理类型辅助方法 ====================
    def _get_processing_type(self, bvid: str) -> str:
        """查询当前视频的处理类型,返回 'none'/'download_only'/'subtitle_only'/'full'"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute("SELECT processing_type FROM videos WHERE bvid = ?", (bvid,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row and row[0] else 'none'

    def _set_processing_type(self, bvid: str, processing_type: str):
        """更新视频处理类型"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE videos SET processing_type = ?, updated_at = CURRENT_TIMESTAMP WHERE bvid = ?",
            (processing_type, bvid)
        )
        conn.commit()
        conn.close()

    def _set_subtitle_source(self, bvid: str, subtitle_source: str):
        """更新字幕来源:cp / whisper / manual / none"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE videos SET subtitle_source = ?, updated_at = CURRENT_TIMESTAMP WHERE bvid = ?",
            (subtitle_source, bvid)
        )
        conn.commit()
        conn.close()

    def _video_exists(self, bvid: str) -> bool:
        """检查视频文件是否已存在(download_path 且文件在)"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute("SELECT download_path FROM videos WHERE bvid = ?", (bvid,))
        row = cursor.fetchone()
        conn.close()
        return bool(row and row[0] and os.path.exists(row[0]))

    def _audio_exists(self, bvid: str) -> bool:
        """检查音频文件是否已存在(audio_path 且文件在)"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute("SELECT audio_path FROM videos WHERE bvid = ?", (bvid,))
        row = cursor.fetchone()
        conn.close()
        return bool(row and row[0] and os.path.exists(row[0]))

    def _transcript_exists(self, bvid: str) -> bool:
        """检查字幕文件是否已存在"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute("SELECT transcript_path FROM videos WHERE bvid = ?", (bvid,))
        row = cursor.fetchone()
        conn.close()
        return bool(row and row[0] and os.path.exists(row[0]))

    def _summary_exists(self, bvid: str) -> bool:
        """检查总结文件是否已存在"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute("SELECT summary_path FROM videos WHERE bvid = ?", (bvid,))
        row = cursor.fetchone()
        conn.close()
        return bool(row and row[0] and os.path.exists(row[0]))

    def _get_audio_path(self, bvid: str, stream_type: str) -> Optional[str]:
        """获取已有音频文件路径(用于跳过已下载步骤)"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute("SELECT download_path, audio_path FROM videos WHERE bvid = ?", (bvid,))
        row = cursor.fetchone()
        conn.close()
        if stream_type == "audio":
            return row[1] if row and row[1] and os.path.exists(row[1]) else None
        else:
            return row[0] if row and row[0] and os.path.exists(row[0]) else None

    def _update_paths(self, bvid: str, download_path: str = None, audio_path: str = None,
                      transcript_path: str = None, summary_path: str = None):
        """更新 videos 表中的文件路径字段"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        fields, values = [], []
        for name, val in [('download_path', download_path), ('audio_path', audio_path),
                          ('transcript_path', transcript_path), ('summary_path', summary_path)]:
            if val is not None:
                fields.append(f"{name} = ?")
                values.append(val)
        if fields:
            values.append(bvid)
            cursor.execute(f"UPDATE videos SET {', '.join(fields)}, updated_at = CURRENT_TIMESTAMP WHERE bvid = ?", values)
            conn.commit()
        conn.close()

    # ==================== 字幕来源辅助方法 ====================
    def _ensure_video_row(self, bvid: str):
        """确保 videos 表存在该行。

        check-updates / enqueue_video 只写 processing_jobs、不 INSERT videos,
        导致本批增量入队的视频在 videos 表里没有行。后续 _set_processing_type /
        _update_paths 的 UPDATE 对不存在的行是 no-op,processing_type 永远记不上
        'full',下次 --process-queue 会重复下载处理。这里 INSERT OR IGNORE 补行。
        """
        try:
            conn = _connect_db(self.config["database_path"])
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM videos WHERE bvid = ?", (bvid,))
            if cursor.fetchone() is None:
                cursor.execute(
                    "SELECT uid FROM processing_jobs WHERE bvid = ? LIMIT 1", (bvid,))
                r = cursor.fetchone()
                uid = r[0] if r else 'unknown'
                cursor.execute(
                    "INSERT OR IGNORE INTO videos "
                    "(bvid, uid, status, processing_type, subtitle_source, created_at, updated_at) "
                    "VALUES (?, ?, 'pending', 'none', 'none', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                    (bvid, uid))
                conn.commit()
            conn.close()
        except Exception as e:
            print(f"[_ensure_video_row] 补行失败(忽略): {e}")


    # ==================== 核心处理方法 ====================
    def _pages_to_process(self, bvid: str, pages: List[int] = None) -> List[Optional[int]]:
        """决定这次要处理哪些 P。

        - 单 P 视频 → [None]：走老的平铺逻辑，产物与升级前完全一致
        - 多 P 视频 → [1..N]：每 P 独立走完五步，产物收进同一个汇总文件夹
        - 显式 --pages → 只处理这些 P；越界直接报错，不能悄悄跳过
          （静默跳过会让人以为"处理过了"，实际一个都没动）
        """
        info = self._meta_of(bvid)
        total = len(info.get("pages") or [])
        if total <= 1:
            if pages:
                raise ValueError(f"该视频没有分P（共 {total or 1} P），不能指定 --pages")
            return [None]
        if pages:
            invalid = [p for p in pages if p < 1 or p > total]
            if invalid:
                raise ValueError(f"分P越界: {invalid}；该视频共 {total} P")
            return list(pages)
        return list(range(1, total + 1))

    def process_single_video(self, bvid: str, keep_video: bool = None, stream_type: str = "video",
                             process_mode: str = None, pages: List[int] = None) -> bool:
        """单视频处理入口 —— 委托给五步流水线（合并 阶段2）。

        三种业务方式（与需求确认一致）：
          - full    （默认）字幕 + 总结：步骤 1→2→3→4→5
          - subtitle 只取字幕：步骤 1→2→3（官方字幕优先，Whisper 兜底）
          - video    只下视频：步骤 2

        多 P 视频默认逐 P 全部处理；`pages` 可限定只跑某几个 P。
        """

        from core.pipeline import Pipeline, TaskSpec

        try:
            page_list = self._pages_to_process(bvid, pages)
        except ValueError as exc:
            print(f"\n[分P参数错误] {bvid}: {exc}")
            return False

        if len(page_list) > 1:
            print(f"该视频共 {len(page_list)} 个分P，逐个处理: {page_list}")

        results = []
        for page in page_list:
            label = f"{bvid} P{page}" if page else bvid
            spec = TaskSpec.from_legacy(
                bvid, process_mode, stream_type=stream_type, keep_video=keep_video, page=page
            )
            try:
                result = Pipeline(self).run(spec)
            except Exception as exc:  # 编排层自身异常：不吞，但要给出可操作的提示
                print(f"\n[流水线异常] {label}: {type(exc).__name__}: {exc}")
                print("  这是编排层自身的问题，请把上面的异常信息反馈出来")
                return False

            results.append(result)
            print(f"\n处理结果: {result.summary_line()}")
            if result.requires_review:
                print("  [!] 字幕被标记为「需人工确认」，已采用，请复核文字稿质量")
            if result.needs_user:
                print(f"  [!] 需要你决定：{result.message}")
                # Cookie 失效/限流：后面每个 P 都会得到同样结果，别再打一遍接口
                break

        # 单P 保持旧契约（_last_pipeline_result 是唯一结果）；
        # 多P 额外提供列表，供 CLI 组装 parts 字段。
        self._last_pipeline_results = results
        self._last_pipeline_result = results[-1] if results else None
        return bool(results) and all(r.ok for r in results)

    def process_season(self, season_id: str, keep_video: bool = None,
                       stream_type: str = "video", process_mode: str = None,
                       pages: List[int] = None, limit: int = 0) -> bool:
        """处理一整个合集：按合集里的顺序逐个走五步流水线。

        为什么不做成"一个新入口"：合集里的每个视频就是一个普通视频，
        分P、探测、幂等、错误码全都不该有第二套实现。这里只负责
        「列出合集 → 挨个调 process_single_video → 汇总」。

        `limit>0` 时只处理前 N 个（顺着 UP 在合集里的排序，不是按发布时间倒序）。
        结果写进 `_last_season_result`，供 CLI 组装 season 级 JSON。
        """
        info = self.get_season_info(season_id)
        videos = self.get_season_videos(season_id, limit=limit)
        if not videos:
            print(f"合集 {season_id} 没有取到视频（合集为空，或接口被限流）")
            self._last_season_result = {
                "season_id": str(season_id), "title": (info or {}).get("title", ""),
                "total": 0, "processed": 0, "success": 0, "failed": 0, "videos": [],
            }
            return False

        name = (info or {}).get("title") or ""
        total = (info or {}).get("total") or len(videos)
        print(f"合集「{name}」共 {total} 个视频，本次处理 {len(videos)} 个"
              + (f"（--limit {limit}）" if limit else ""))

        records: List[Dict] = []
        success = failed = skipped = 0
        for index, video in enumerate(videos, 1):
            bvid = video["bvid"]
            print(f"\n--- 合集 {index}/{len(videos)}: {video.get('title') or bvid} ({bvid}) ---")
            ok = self.process_single_video(
                bvid, keep_video=keep_video, stream_type=stream_type,
                process_mode=process_mode, pages=pages)
            res = getattr(self, "_last_pipeline_result", None)
            record = {
                "bvid": bvid,
                "title": getattr(res, "title", "") or video.get("title") or "",
                "status": "success" if ok else "failed",
                "processing_type": getattr(res, "processing_type", "none"),
            }
            if res is not None and getattr(res, "error_code", ""):
                record["error_code"] = res.error_code
            records.append(record)
            if ok:
                success += 1
            else:
                failed += 1

            # Cookie 失效/限流：后面每个视频都会得到同样结果，不必再打 N 次接口
            if res is not None and getattr(res, "needs_user", False):
                print(f"  [!] 需要你决定（{res.error_code}），合集剩余 "
                      f"{len(videos) - index} 个视频已跳过")
                skipped = len(videos) - index
                break
            if index < len(videos):
                time.sleep(self.config.get("download_delay", 1))

        self._last_season_result = {
            "season_id": str(season_id),
            "title": name,
            "total": int(total or len(videos)),
            "processed": len(records),
            "success": success,
            "failed": failed,
            "skipped": skipped,
            "videos": records,
        }
        print(f"\n合集处理完成: 成功 {success}/{len(records)}"
              + (f"，跳过 {skipped}" if skipped else ""))
        return failed == 0 and skipped == 0


    def get_video_info(self, bvid: str) -> Optional[Dict]:
        """获取视频信息

        策略: web-interface 优先(轻量),失败/412 fallback 到 bilibili_api 库
        (带 WBI 签名和 curl_cffi 浏览器伪装,能过 B 站 WAF)。
        修于 2026-10-12: 原实现裸调 web-interface 必触发 412 风控。
        """
        # 1) 优先: web-interface (老路径,无 cookie 时也能拉部分字段)
        url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        }
        try:
            response = _http_get(url, headers=headers, timeout=15)
            # 412/HTML 错误页会在这里抛 JSONDecodeError,落到 except
            data = response.json()
            if data.get("code") == 0 and data.get("data"):
                info = data["data"]
                return {
                    "bvid": bvid,
                    "uid": str(info["owner"]["mid"]),
                    "creator_name": info["owner"]["name"],
                    "title": info["title"],
                    "description": info["desc"],
                    "publish_time": datetime.fromtimestamp(info["pubdate"]),
                    "duration": info["duration"],
                    "view_count": info["stat"]["view"],
                    "like_count": info["stat"]["like"],
                    "coin_count": info["stat"]["coin"],
                    "favorite_count": info["stat"]["favorite"],
                    "share_count": info["stat"]["share"],
                    "cid": str(info.get("cid", "")),
                    "pages": _norm_pages(info.get("pages")),
                    # 合集：有就带上，目录分层与订阅补合集都靠它，不再额外打一次接口
                    "season": _norm_season(info.get("ugc_season")),
                }
        except Exception:
            pass  # 落到 fallback

        # 2) Fallback: bilibili_api 库(带 WBI 签名 + curl_cffi 浏览器伪装)
        try:
            from bilibili_api import video as _bili_video, sync as _bili_sync
            v = _bili_video.Video(bvid=bvid)
            info = _bili_sync(v.get_info())
            if info:
                owner = info.get("owner") or {}
                stat = info.get("stat") or {}
                pubdate = info.get("pubdate") or 0
                return {
                    "bvid": bvid,
                    "uid": str(owner.get("mid", "")),
                    "creator_name": owner.get("name", ""),
                    "title": info.get("title", ""),
                    "description": info.get("desc", ""),
                    "publish_time": datetime.fromtimestamp(pubdate) if pubdate else None,
                    "duration": info.get("duration", 0),
                    "view_count": stat.get("view", 0),
                    "like_count": stat.get("like", 0),
                    "coin_count": stat.get("coin", 0),
                    "favorite_count": stat.get("favorite", 0),
                    "share_count": stat.get("share", 0),
                    "cid": str(info.get("cid", "")),
                    "pages": _norm_pages(info.get("pages")),
                    "season": _norm_season(info.get("ugc_season")),
                }
        except Exception as e:
            print(f"获取视频信息失败(已尝试 web-interface + bilibili_api): {e}")

        return None

    def get_season_info(self, season_id: str) -> Optional[Dict]:
        """合集元信息：{season_id, title, total, mid}。

        只取第 1 页（`page_size=1`）：这里要的是 `meta` 里的名字和总数，
        没必要顺带把 29 条视频也拉一遍。
        """
        sid = str(season_id or "").strip()
        if not sid:
            return None
        data = self._season_list_page(sid, page_num=1, page_size=1)
        if not data:
            return None
        meta = data.get("meta") or {}
        return {
            "season_id": sid,
            "title": _strip_season_prefix(meta.get("name") or ""),
            "total": int(meta.get("total") or 0),
            "mid": str(meta.get("mid") or ""),
        }

    def _season_list_page(self, season_id: str, page_num: int = 1,
                          page_size: int = 30) -> Optional[Dict]:
        """拉合集视频列表的一页。

        接口是 `x/polymer/web-space/seasons_archives_list`，**mid 可以省略**
        （实测只给 season_id 也能返回），所以合集链接里没有 mid 时不必先反查作者。
        """
        url = ("https://api.bilibili.com/x/polymer/web-space/seasons_archives_list"
               f"?season_id={season_id}&page_num={page_num}&page_size={page_size}")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": f"https://space.bilibili.com/{season_id}/channel/collectiondetail"
                       f"?sid={season_id}",
        }
        try:
            response = _http_get(url, headers=headers, timeout=20)
            data = response.json()
        except Exception as exc:
            print(f"获取合集 {season_id} 视频列表失败: {exc}")
            return None
        if data.get("code") != 0:
            print(f"获取合集 {season_id} 视频列表失败: "
                  f"code={data.get('code')} {data.get('message')}")
            return None
        return data.get("data") or None

    def get_season_videos(self, season_id: str, limit: int = 0) -> List[Dict]:
        """合集里的全部视频（按发布顺序），结构对齐 `get_creator_videos` 的条目。

        limit: 0=不限；>0 只要前 N 个（顺着合集顺序，也就是 UP 排的顺序）。
        列表项里**没有** `uid`/`creator_name`，由调用方按需补——
        合集列表的语义是「一组视频」，不是「某个博主的最新视频」。
        """
        sid = str(season_id or "").strip()
        if not sid:
            return []
        cache = getattr(self, "_season_videos_cache", None)
        if cache is None:
            cache = self._season_videos_cache = {}
        key = (sid, int(limit or 0))
        if key in cache:
            return list(cache[key])

        out: List[Dict] = []
        seen = set()
        page_num, page_size = 1, 30
        total = None
        while True:
            data = self._season_list_page(sid, page_num, page_size)
            if not data:
                break
            if total is None:
                try:
                    total = int((data.get("meta") or {}).get("total") or 0)
                except (TypeError, ValueError):
                    total = 0
            archives = data.get("archives") or []
            for item in archives:
                bvid = str(item.get("bvid") or "").strip()
                if not bvid or bvid in seen:
                    continue
                seen.add(bvid)
                pubdate = item.get("pubdate") or item.get("ctime") or 0
                stat = item.get("stat") or {}
                out.append({
                    "bvid": bvid,
                    "title": str(item.get("title") or "").strip(),
                    "description": "",
                    "publish_time": (datetime.fromtimestamp(pubdate) if pubdate else None),
                    "duration": int(item.get("duration") or 0),
                    "view_count": int(stat.get("view") or 0),
                })
                if limit and len(out) >= limit:
                    break
            if limit and len(out) >= limit:
                break
            if not archives:
                break
            if total is not None and len(out) >= total:
                break
            page_num += 1
            if page_num > 200:      # 兜底：接口异常时别无限翻页
                break
            time.sleep(self.config.get("check_creator_interval", 2))

        cache[key] = list(out)
        return out

    def add_creator_subscription(self, uid: str, update_frequency: int = None,
                                 creator_info: Dict = None, mode: str = None) -> bool:
        """添加博主订阅,支持多级降级:
        1. 优先使用传入的 creator_info
        2. 调用 get_creator_info(有 WBI 签名会自动处理)
        3. 调用 get_creator_videos 从视频数据中提取博主名称兜底

        mode: 该博主的默认处理方式（subtitle/video/full）。留空则沿用已有值，
              首次订阅且未指定时默认 full。后续该博主的新视频按此方式处理，
              除非用户显式覆盖。
        """
        from core.pipeline import normalize_mode

        if creator_info is None:
            creator_info = self._get_creator_info_with_fallback(uid)

        if not creator_info:
            print(f"无法获取博主 {uid} 的信息,跳过订阅")
            return False

        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()

        try:
            # INSERT OR REPLACE 会先删后插，未指定的列会回落默认值，
            # 所以 created_at / mode 都要显式保留。
            cursor.execute("SELECT created_at, mode FROM creators WHERE uid = ?", (uid,))
            existing = cursor.fetchone()
            created_at = existing[0] if existing else None
            effective_mode = normalize_mode(mode or (existing[1] if existing else None))

            if created_at is None:
                created_at = datetime.now().isoformat()

            cursor.execute(
                "INSERT OR REPLACE INTO creators "
                "(uid, name, homepage_url, description, avatar_url, update_frequency, mode, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                (
                uid,
                creator_info.get("name") or f"UID_{uid}",
                creator_info.get("homepage_url") or f"https://space.bilibili.com/{uid}",
                creator_info.get("description") or "",
                creator_info.get("avatar_url") or "",
                # 只在"没传"时用默认值；显式传 0 表示每次检查都跑
                # （之前用 `or`，0 会被当成假值回落成 86400，手动连查两次会被挡）
                (self.config["default_update_frequency"] if update_frequency is None
                 else update_frequency),
                effective_mode,
                created_at
            ))

            conn.commit()
            print(f"成功添加博主订阅: {creator_info.get('name', 'UID_' + uid)} "
                  f"(UID: {uid}, 处理方式: {effective_mode})")
            return True
        except Exception as e:
            print(f"添加博主订阅失败: {e}")
            return False
        finally:
            conn.close()

    def _get_creator_info_with_fallback(self, uid: str) -> Optional[Dict]:
        """获取博主信息,带三重降级,自动处理限流"""
        # 策略1:直接调用带 WBI 签名的 API
        info = self.get_creator_info(uid)
        if info:
            return info

        # 策略2:调用 get_creator_videos,从视频数据提取博主名
        # 间隔防反爬
        time.sleep(self.config.get("check_creator_interval", 2))
        videos = self.get_creator_videos(uid, limit=1)
        if videos:
            author_name = videos[0].get('author', '')
            return {
                "uid": uid,
                "name": author_name or f"UID_{uid}",
                "homepage_url": f"https://space.bilibili.com/{uid}",
                "description": "",
                "avatar_url": "",
            }

        return None


    def process_creator_videos(self, uid: str, limit: int = 20, keep_video: bool = None, update_frequency: int = None, stream_type: str = "video") -> Tuple[int, int]:
        """处理博主的视频"""
        if keep_video is None:
            keep_video = self.config["keep_video"]

        # 先确保博主已订阅(传入 update_frequency 和博主信息避免重复API调用)
        creator_info = self.get_creator_info(uid)
        self.add_creator_subscription(uid, update_frequency=update_frequency, creator_info=creator_info)

        # 获取视频列表
        videos = self.get_creator_videos(uid, limit)
        if not videos:
            print(f"未找到博主 {uid} 的视频")
            return 0, 0

        # 获取博主信息
        creator_info = self.get_creator_info(uid)
        creator_name = creator_info["name"] if creator_info else "未知"

        # 保存视频到数据库
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()

        for video in videos:
            video["creator_name"] = creator_name
            real_title = video["title"]
            try:
                info = self.get_video_info(video["bvid"])
                if info and info.get("title"):
                    real_title = info["title"]
            except Exception:
                pass
            cursor.execute('''
            INSERT OR IGNORE INTO videos
            (bvid, uid, title, description, publish_time, duration, view_count, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            ''', (
                video["bvid"],
                video["uid"],
                real_title,
                video["description"],
                video["publish_time"],
                video["duration"],
                video["view_count"],
            ))

        conn.commit()
        conn.close()

        # 处理每个视频
        success_count = 0
        total_count = len(videos)

        for i, video in enumerate(videos, 1):
            print(f"\n处理进度: {i}/{total_count}")
            if self.process_single_video(video["bvid"], keep_video, stream_type):
                success_count += 1

            # 下载间隔
            if i < total_count:
                time.sleep(self.config["download_delay"])

        # 更新最后爬取时间
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute('''
        UPDATE creators
        SET last_crawled_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
        WHERE uid = ?
        ''', (uid,))
        conn.commit()
        conn.close()

        print(f"\n博主视频处理完成: 成功 {success_count}/{total_count} 个")
        return success_count, total_count

    def check_creator_updates(self, uid_list: List[str] = None, enqueue: bool = True,
                               check_mode: str = "recent", check_limit: int = 0,
                               check_hours: int = 24,
                               since: str = None, after_bvid: str = None) -> List[Dict]:
        """检查博主新视频(检查阶段,不处理)

        三种模式:
        - "incremental": 获取发布时间晚于上次最新记录的增量视频
        - "latest": 获取最新 check_limit 条视频(固定数量)
        - "recent": 获取近 check_hours 小时内发布的视频(时间窗口,check_limit=0 表示不限量)

        下界过滤(可选,与上面三种模式叠加,取更严格的那个):
        - since: "2026-11-01"(含当天) 或完整 ISO 时间
        - after_bvid: 该 BV 号之后发布的视频(不含它自己)

        uid_list: None=所有订阅博主, str=单个UID, List[str]=多个UID
        enqueue: 是否将新视频加入处理队列
        """
        # 下界解析放在查询博主之前：参数写错要立刻报错，
        # 不能查了一圈、跑了一堆网络请求之后才说 --since 格式不对。
        lower_bound, bound_inclusive = self._resolve_lower_bound(since, after_bvid)
        if lower_bound is not None:
            print(f"时间下界: 只处理 {lower_bound.strftime('%Y-%m-%d %H:%M')} "
                  f"{'及之后' if bound_inclusive else '之后'}发布的视频")

        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()

        if uid_list is None:
            cursor.execute('SELECT uid, name, last_crawled_at, update_frequency, latest_publish_time, mode FROM creators')
        elif isinstance(uid_list, str):
            cursor.execute('SELECT uid, name, last_crawled_at, update_frequency, latest_publish_time, mode FROM creators WHERE uid = ?', (uid_list,))
        else:
            placeholders = ','.join('?' * len(uid_list))
            cursor.execute(f'SELECT uid, name, last_crawled_at, update_frequency, latest_publish_time, mode FROM creators WHERE uid IN ({placeholders})', uid_list)

        creators = cursor.fetchall()
        conn.close()

        if not creators:
            print("没有订阅的博主")
            self._last_check_errors = []
            return []

        updated_creators = []
        # 记录"检查本身失败"的博主。不这样做的话,依赖缺失导致一个视频都没抓到时,
        # 上层只会看到"没有发现新视频",用户会误以为博主真的没更新。
        errors: List[Dict] = []

        fetch_limit = check_limit if check_limit > 0 else 30

        for uid, name, last_crawled_at, update_frequency, latest_publish_time, creator_mode in creators:
            # 频率控制:检查距离上次是否足够间隔
            if last_crawled_at:
                try:
                    last_crawled = datetime.fromisoformat(last_crawled_at)
                    next_check = last_crawled + timedelta(seconds=update_frequency)
                    if datetime.now() < next_check:
                        print(f"博主 {name} (UID: {uid}) 未到检查时间,跳过")
                        continue
                except Exception:
                    pass

            print(f"\n检查博主 {name} (UID: {uid}) 的更新... (模式: {check_mode})")

            # 获取最新视频(间隔防反爬)
            latest_videos = self.get_creator_videos(uid, limit=fetch_limit)
            if not latest_videos:
                print(f"博主 {name} 未找到视频或API调用失败"
                      f"(若提示缺少依赖,请先 pip install -r requirements-core.txt)")
                errors.append({"uid": uid, "name": name, "reason": "fetch_failed"})
                self._update_creator_crawled_at(uid)
                continue

            # 解析上次最新发布时间(增量模式用)
            last_pub = None
            if check_mode == "incremental" and latest_publish_time:
                try:
                    last_pub = datetime.fromisoformat(latest_publish_time)
                except Exception:
                    pass

            # 根据模式过滤新视频
            conn = _connect_db(self.config["database_path"])
            cursor = conn.cursor()
            new_videos = []
            new_latest_pub = last_pub

            for video in latest_videos:
                pub_time = video.get("publish_time")
                if not pub_time or not isinstance(pub_time, datetime):
                    continue

                # 已入队或已处理的跳过
                cursor.execute("SELECT id FROM processing_jobs WHERE bvid = ?", (video["bvid"],))
                if cursor.fetchone():
                    continue

                # 时间下界（--since / --after-bvid）。用 continue 而不是把 include 置 False，
                # 是为了不推进 new_latest_pub —— 被下界挡掉的视频不该影响增量水位线。
                if lower_bound is not None:
                    if bound_inclusive:
                        if pub_time < lower_bound:
                            continue
                    elif pub_time <= lower_bound:
                        continue

                include = False
                if check_mode == "incremental":
                    if last_pub is None or pub_time > last_pub:
                        include = True
                elif check_mode == "latest":
                    include = True
                else:  # recent
                    cutoff = datetime.now() - timedelta(hours=check_hours)
                    if pub_time >= cutoff:
                        include = True

                if include:
                    new_videos.append(video)
                    if new_latest_pub is None or pub_time > new_latest_pub:
                        new_latest_pub = pub_time

                if check_mode == "latest" and check_limit > 0 and len(new_videos) >= check_limit:
                    break

            conn.close()

            if new_videos:
                if check_mode == "recent" and check_limit > 0 and len(new_videos) > check_limit:
                    new_videos = new_videos[:check_limit]

                print(f"发现 {len(new_videos)} 个新视频")
                # 合集补齐：新视频属于某个合集时，把合集里还没处理过的视频一起入队。
                # 用户明确要「发现合集就整包补齐」，所以这是默认行为。
                fill: List[Dict] = []
                if self.config.get("fill_season", True):
                    fill = self._season_fill_candidates(new_videos, uid)
                updated_creators.append({
                    "uid": uid, "name": name, "new_videos": new_videos,
                    "season_filled": fill,
                })
                if enqueue:
                    # 沿用该博主的订阅方式：首次订阅时确定，后续不显式改动就保持不变
                    for video in new_videos:
                        self.enqueue_video(video["bvid"], uid, mode=creator_mode)
                    for video in fill:
                        self.enqueue_video(video["bvid"], uid, mode=creator_mode)

            # 更新时间戳
            self._update_creator_crawled_at(uid)
            if new_latest_pub:
                self._update_creator_latest_publish_time(uid, new_latest_pub)

            # 博主间间隔(防反爬)
            check_interval = self.config.get("check_creator_interval", 2)
            time.sleep(check_interval)

        self._last_check_errors = errors
        return updated_creators

    def _season_fill_candidates(self, videos: List[Dict], uid: str = None) -> List[Dict]:
        """新视频属于合集时，返回该合集里「还没入队/没处理过」的其它视频。

        只补合集、不碰别的：这里不判断时间窗口、不推进增量水位线——
        补齐的是历史视频，用发布时间去卡它只会让合集永远补不齐。

        跳过的两类：本次已发现的新视频（避免重复入队）、
        `processing_jobs` 里有任何记录的视频（跑过、跑挂了、跑一半都在里面，
        一律不重复入队；要重跑用 --retry-failed 或直接指定 BV）。
        """
        season_of: Dict[str, str] = {}
        for video in videos:
            bvid = video.get("bvid")
            if not bvid:
                continue
            season = (self._meta_of(bvid) or {}).get("season") or {}
            sid = str(season.get("season_id") or "").strip()
            if sid and sid not in season_of:
                season_of[sid] = str(season.get("title") or sid)
        if not season_of:
            return []

        known = {v.get("bvid") for v in videos if v.get("bvid")}
        conn = _connect_db(self.config["database_path"])
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT bvid FROM processing_jobs")
            known.update(row[0] for row in cursor.fetchall() if row[0])
        finally:
            conn.close()

        extra: List[Dict] = []
        for sid, name in season_of.items():
            members = self.get_season_videos(sid)
            todo = [m for m in members if m.get("bvid") and m["bvid"] not in known]
            print(f"  合集「{name}」共 {len(members)} 个视频，"
                  f"需补齐 {len(todo)} 个（其余已入队或已处理）")
            for item in todo:
                if item["bvid"] in known:
                    continue
                known.add(item["bvid"])
                extra.append({**item, "uid": uid or "", "season_id": sid,
                              "season_title": name})
        return extra

    def _resolve_lower_bound(self, since: str = None, after_bvid: str = None):
        """把 --since / --after-bvid 解析成一个时间下界，返回 (datetime|None, 是否含该时刻)。

        两个都给时取更严格的那个：先各算各的下界，再取较晚的时刻；
        时刻相同时按「不含」处理（少处理一条可以补跑，多处理会污染队列）。
        解析失败直接抛 ValueError —— 静默当成「无下界」会把博主的全部历史
        视频一次性塞进队列，这是最坏的一种"看起来成功"。
        """
        bounds = []
        if since:
            raw_since = str(since).strip()
            try:
                if len(raw_since) == 10:
                    bounds.append((datetime.strptime(raw_since, "%Y-%m-%d"), True))
                else:
                    bounds.append((datetime.fromisoformat(raw_since), True))
            except ValueError:
                raise ValueError(
                    f"--since 格式不对: {since}；应形如 2026-11-01 或 2026-11-01T08:30"
                ) from None
        if after_bvid:
            anchor = str(after_bvid).strip()
            anchor_time = self._publish_time_of(anchor)
            if anchor_time is None:
                raise ValueError(
                    f"--after-bvid 查不到该视频的发布时间: {anchor}；"
                    f"请确认 BV 号，或改用 --since 2026-11-01"
                )
            bounds.append((anchor_time, False))
        if not bounds:
            return None, True
        return max(bounds, key=lambda item: (item[0], not item[1]))

    def _publish_time_of(self, bvid: str) -> Optional[datetime]:
        """查某个视频的发布时间：先查库，库里没有（或为空）再问接口。"""
        conn = sqlite3.connect(self.config["database_path"])
        try:
            row = conn.execute("SELECT publish_time FROM videos WHERE bvid = ?",
                               (bvid,)).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            conn.close()
        parsed = _parse_datetime(row[0] if row else None)
        if parsed:
            return parsed
        info = self.get_video_info(bvid) or {}
        return _parse_datetime(info.get("publish_time"))

    def _update_creator_crawled_at(self, uid: str):
        """更新博主最后爬取时间"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute('''
        UPDATE creators
        SET last_crawled_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
        WHERE uid = ?
        ''', (uid,))
        conn.commit()
        conn.close()

    def _update_creator_latest_publish_time(self, uid: str, publish_time: datetime):
        """更新博主最新视频发布时间(用于增量模式)"""
        conn = sqlite3.connect(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute('''
        UPDATE creators
        SET latest_publish_time = ?, updated_at = CURRENT_TIMESTAMP
        WHERE uid = ?
        ''', (publish_time.isoformat(), uid))
        conn.commit()
        conn.close()

    def estimate_processing_time(self, duration_seconds: int) -> int:
        """估算视频处理时间(秒)"""
        whisper_time = int(duration_seconds * 1.2)  # Whisper约1.2x实时
        download_time = 120
        audio_extract = 20
        llm_correction = 150
        llm_organize = 180
        overhead = 30
        return download_time + audio_extract + whisper_time + llm_correction + llm_organize + overhead

    def enqueue_video(self, bvid: str, uid: str = None, priority: int = 0,
                     mode: str = None, output_root: str = None) -> bool:
        """将视频加入处理队列

        mode: 'subtitle' 只取字幕 | 'video' 只下视频 | 'full' 字幕+总结
              留空则沿用该视频所属博主的订阅方式（creators.mode），仍为空才用 full。
        output_root: 指定该任务的输出根目录,None 则使用全局 data_root
        """
        from core.pipeline import normalize_mode

        conn = _connect_db(self.config["database_path"])
        cursor = conn.cursor()

        # 方式沿用：显式指定 > 博主订阅方式 > full
        if not mode:
            owner = uid
            if not owner:
                cursor.execute("SELECT uid FROM videos WHERE bvid = ?", (bvid,))
                row = cursor.fetchone()
                owner = row[0] if row else None
            if owner:
                cursor.execute("SELECT mode FROM creators WHERE uid = ?", (owner,))
                row = cursor.fetchone()
                if row and row[0]:
                    mode = row[0]
        mode = normalize_mode(mode)

        # 获取视频时长用于估算
        estimated_seconds = None
        cursor.execute("SELECT duration FROM videos WHERE bvid = ?", (bvid,))
        row = cursor.fetchone()
        if row and row[0]:
            estimated_seconds = self.estimate_processing_time(row[0])

        try:
            # 已在队列中且 pending 的不重复入队
            cursor.execute(
                "SELECT id FROM processing_jobs WHERE bvid = ? AND status IN ('pending', 'running')",
                (bvid,)
            )
            if cursor.fetchone():
                print(f"视频 {bvid} 已在队列中,跳过")
                return False

            cursor.execute('''
            INSERT INTO processing_jobs (bvid, uid, status, priority, estimated_seconds, mode, output_root)
            VALUES (?, ?, 'pending', ?, ?, ?, ?)
            ''', (bvid, uid, priority, estimated_seconds, mode, output_root))
            conn.commit()
            dir_hint = f" (输出目录: {output_root})" if output_root else ""
            print(f"视频 {bvid} 已加入处理队列 (mode={mode}{dir_hint}, 预估耗时: {estimated_seconds or '?'}秒)")
            return True
        except Exception as e:
            print(f"入队失败: {e}")
            return False
        finally:
            conn.close()

    def get_next_job(self) -> Optional[Dict]:
        """原子认领下一个待处理任务(按priority降序,created_at升序)。

        原来「SELECT pending」和「UPDATE running」分在两条连接里做,两个 worker
        并发时会同时 SELECT 到同一条任务,视频被下载/转写/调 LLM 两遍。这里改成
        单条 UPDATE ... RETURNING 把「选中 + 置为 running」合成一步,拿不到行就
        返回 None(队列空,或被别的 worker 抢走了)。

        SQLite < 3.35 不支持 RETURNING 时,退回 BEGIN IMMEDIATE 事务把
        SELECT + UPDATE 包在一起(写锁保证同样只有一方能成功)。
        """
        db_path = self.config["database_path"]
        cols = "id, bvid, uid, priority, estimated_seconds, retry_count, mode, output_root"

        if sqlite3.sqlite_version_info >= (3, 35, 0):
            conn = _connect_db(db_path)
            try:
                row = conn.execute(f"""
                    UPDATE processing_jobs
                    SET status='running', started_at=CURRENT_TIMESTAMP
                    WHERE id = (
                        SELECT id FROM processing_jobs
                        WHERE status='pending'
                        ORDER BY priority DESC, created_at ASC
                        LIMIT 1
                    )
                    RETURNING {cols}
                """).fetchone()
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        else:
            # 旧版 SQLite 兜底：autocommit + BEGIN IMMEDIATE 抢写锁,再 SELECT+UPDATE。
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.isolation_level = None  # 关闭隐式事务,手动控制 BEGIN/COMMIT
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(f"""
                    SELECT {cols}
                    FROM processing_jobs
                    WHERE status='pending'
                    ORDER BY priority DESC, created_at ASC
                    LIMIT 1
                """).fetchone()
                if row:
                    conn.execute(
                        "UPDATE processing_jobs SET status='running', "
                        "started_at=CURRENT_TIMESTAMP WHERE id=?",
                        (row[0],),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        if not row:
            return None
        return {
            "id": row[0], "bvid": row[1], "uid": row[2],
            "priority": row[3], "estimated_seconds": row[4], "retry_count": row[5],
            "mode": row[6], "output_root": row[7]
        }

    def process_queue(self, mode: str = "one-shot", timeout_multiplier: float = 1.5, stream_type: str = "video") -> Dict:
        """处理队列任务

        mode: 'one-shot' 单个任务, 'drain' 清空队列
        timeout_multiplier: 超时阈值 = 预估时间 × 此系数

        失败重试策略: 最多重试3次,指数退避(30s → 1min → 5min)
        3次后标记 permanent_failed
        """
        MAX_RETRIES = 3
        RETRY_DELAYS = [30, 60, 300]  # 秒,对应第1/2/3次重试
        results = {"processed": 0, "failed": 0, "skipped": 0, "retried": 0}
        # 函数内局部 import：避免顶层循环依赖（engine_bridge 会反向 import 本模块的配置逻辑）
        from core.engine_bridge import FATAL_CODES, NEEDS_USER_CODES

        while True:
            job = self.get_next_job()
            if not job:
                print("队列为空")
                break

            print(f"\n取到任务: {job['bvid']} (job_id={job['id']})")

            # 状态已在 get_next_job 里原子地置为 running,这里不再二次写。

            # 子进程超时已下沉到各自函数（ffmpeg 合并/提取音频里各自带 timeout=1800）

            # 动态覆盖 config 子目录(per-job output_root)
            # 注意:只切文件类目录,database_path 保持全局--
            # 队列状态与 videos 元数据都在全局 DB,切到新库会导致任务状态无法更新
            original_config = dict(self.config)  # 备份原始 config
            job_output_root = job.get("output_root")
            job_mode = job.get("mode") or "full"
            if job_output_root:
                self.config["data_root"] = job_output_root
                self.config["download_dir"] = os.path.join(job_output_root, "downloads")
                self.config["audio_dir"] = os.path.join(job_output_root, "audio")
                self.config["transcript_dir"] = os.path.join(job_output_root, "transcripts")
                self.config["summary_dir"] = os.path.join(job_output_root, "summaries")
                print(f"  [output_root override] {job_output_root}")

            start_time = time.time()
            # 每轮处理前复位上一次流水线结果，避免读到上一个任务的残留 error_code/needs_user
            self._last_pipeline_result = None
            try:
                success = self.process_single_video(job["bvid"], stream_type=stream_type, process_mode=job_mode)
                elapsed = int(time.time() - start_time)

                conn = _connect_db(self.config["database_path"])
                cursor = conn.cursor()
                if success:
                    cursor.execute(
                        "UPDATE processing_jobs SET status='completed', completed_at=CURRENT_TIMESTAMP, actual_seconds=? WHERE id=?",
                        (elapsed, job["id"])
                    )
                    conn.commit()
                    conn.close()
                    results["processed"] += 1
                    print(f"任务 {job['bvid']} 完成,耗时 {elapsed}秒")
                else:
                    res = getattr(self, "_last_pipeline_result", None)
                    code = (getattr(res, "error_code", "") or "") if res is not None else ""
                    needs_user = bool(getattr(res, "needs_user", False)) if res is not None else False

                    if needs_user or code in NEEDS_USER_CODES:
                        # Cookie 失效/限流：不该重试，等用户换 Cookie 或错峰再来
                        cursor.execute(
                            "UPDATE processing_jobs SET status='needs_user', error_message=?, started_at=NULL WHERE id=?",
                            (code, job["id"])
                        )
                        print(f"任务 {job['bvid']} 需要用户处理（Cookie 失效/限流，error_code={code}）：请更新 Cookie 或错峰重试，不自动重试")
                        conn.commit()
                        conn.close()
                        results["failed"] += 1
                    elif code in FATAL_CODES:
                        # 视频不存在/已删等无可挽回错误：直接终态，不重试
                        cursor.execute(
                            "UPDATE processing_jobs SET status='permanent_failed', error_message=?, completed_at=CURRENT_TIMESTAMP, actual_seconds=? WHERE id=?",
                            (code, elapsed, job["id"])
                        )
                        print(f"任务 {job['bvid']} 致命错误（{code}）：已标记 permanent_failed，不重试")
                        conn.commit()
                        conn.close()
                        results["failed"] += 1
                    else:
                        rc = (job.get("retry_count") or 0) + 1
                        if rc <= MAX_RETRIES:
                            delay = RETRY_DELAYS[rc-1] if rc <= len(RETRY_DELAYS) else 300
                            cursor.execute(
                                "UPDATE processing_jobs SET status='pending', retry_count=?, error_message='PROCESS_FAILED', started_at=NULL WHERE id=?",
                                (rc, job["id"])
                            )
                            print(f"任务 {job['bvid']} 失败,{delay}s后重试 (retry {rc}/{MAX_RETRIES})")
                            conn.commit()
                            conn.close()
                            time.sleep(delay)
                            results["retried"] += 1
                        else:
                            cursor.execute(
                                "UPDATE processing_jobs SET status='permanent_failed', error_message='PROCESS_FAILED', completed_at=CURRENT_TIMESTAMP, actual_seconds=? WHERE id=?",
                                (elapsed, job["id"])
                            )
                            print(f"任务 {job['bvid']} 重试{MAX_RETRIES}次均失败,已标记 permanent_failed")
                            conn.commit()
                            conn.close()
                            results["failed"] += 1
            except Exception as e:
                elapsed = int(time.time() - start_time)
                conn = _connect_db(self.config["database_path"])
                cursor = conn.cursor()
                rc = (job.get("retry_count") or 0) + 1
                if rc <= MAX_RETRIES:
                    delay = RETRY_DELAYS[rc-1] if rc <= len(RETRY_DELAYS) else 300
                    cursor.execute(
                        "UPDATE processing_jobs SET status='pending', retry_count=?, error_message=?, started_at=NULL WHERE id=?",
                        (rc, str(e)[:500], job["id"])
                    )
                    print(f"任务 {job['bvid']} 失败,{delay}s后重试 (retry {rc}/{MAX_RETRIES}): {e}")
                    conn.commit()
                    conn.close()
                    time.sleep(delay)
                    results["retried"] += 1
                else:
                    cursor.execute(
                        "UPDATE processing_jobs SET status='permanent_failed', error_message=?, completed_at=CURRENT_TIMESTAMP, actual_seconds=? WHERE id=?",
                        (str(e)[:500], elapsed, job["id"])
                    )
                    print(f"任务 {job['bvid']} 重试{MAX_RETRIES}次均失败,已标记 permanent_failed")
                    conn.commit()
                    conn.close()
                    results["failed"] += 1
            finally:
                # 恢复原始 config(per-job output_root 影响结束)
                self.config = original_config

            if mode == "one-shot":
                break

        print(f"\n队列处理完成: 成功={results['processed']}, 失败={results['failed']}")
        return results

    def get_queue_status(self) -> Dict:
        """获取队列状态"""
        conn = _connect_db(self.config["database_path"])
        cursor = conn.cursor()
        cursor.execute('''
        SELECT status, COUNT(*) as cnt FROM processing_jobs GROUP BY status
        ''')
        rows = cursor.fetchall()
        cursor.execute("SELECT COUNT(*) FROM processing_jobs")
        total = cursor.fetchone()[0]
        conn.close()
        status_map = {row[0]: row[1] for row in rows}
        permanent = status_map.get("permanent_failed", 0)
        return {"total": total, "pending": status_map.get("pending", 0),
                "running": status_map.get("running", 0), "completed": status_map.get("completed", 0),
                # permanent_failed 也属于失败,之前漏统计导致队列明明有死任务却显示 failed=0
                "failed": status_map.get("failed", 0) + permanent,
                "permanent_failed": permanent}

    def retry_failed_jobs(self, bvids: List[str] = None, limit: int = 0) -> Dict:
        """把 permanent_failed 的队列任务重置为 pending,让它们重新可被处理。

        为什么需要:队列重试 3 次后进入 permanent_failed 终态,
        get_next_job 不会再取到,原先只能人工 --enqueue 重新入队。
        """
        db = self.config["database_path"]
        if not db or not os.path.isfile(db):
            return {"retried": 0, "jobs": [],
                    "message": "数据库不存在,无需重试"}

        conn = _connect_db(db)
        try:
            jobs = _select_failed_jobs(conn, bvids, limit)
            if not jobs:
                return {"retried": 0, "jobs": []}

            cur = conn.cursor()
            for job in jobs:
                cur.execute(
                    "UPDATE processing_jobs SET status='pending', retry_count=0, "
                    "error_message=NULL, started_at=NULL, completed_at=NULL, actual_seconds=NULL "
                    "WHERE id=?", (job["id"],))
                # 同步把视频状态从 failed 拉回 pending,否则列表页看到的还是失败
                cur.execute(
                    "UPDATE videos SET status='pending', updated_at=CURRENT_TIMESTAMP WHERE bvid=?",
                    (job["bvid"],))
            conn.commit()
            return {"retried": len(jobs), "jobs": jobs}
        finally:
            conn.close()

    def process_input(self, input_str: str, limit: int = 20, keep_video: bool = None, stream_type: str = "video") -> Dict:
        """处理输入(视频URL或博主UID/URL)"""
        if keep_video is None:
            keep_video = self.config["keep_video"]

        input_type, content = self.parse_bilibili_url(input_str)

        if not input_type:
            return {"status": "error", "message": "无法识别的输入格式,请输入有效的B站视频链接或博主UID/主页链接"}

        result = {
            "input_type": input_type,
            "input": input_str,
            "processed_at": datetime.now().isoformat()
        }

        if input_type == "video":
            # 获取视频信息
            video_info = self.get_video_info(content)
            if video_info:
                # 保存到数据库
                conn = sqlite3.connect(self.config["database_path"])
                cursor = conn.cursor()
                cursor.execute('''
                INSERT OR IGNORE INTO videos
                (bvid, uid, title, description, publish_time, duration, view_count, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                ''', (
                    video_info["bvid"],
                    video_info["uid"],
                    video_info["title"],
                    video_info["description"],
                    video_info["publish_time"],
                    video_info["duration"],
                    video_info["view_count"],
                ))
                conn.commit()
                conn.close()

                # 处理视频
                success = self.process_single_video(content, keep_video, stream_type)
                result["video_info"] = video_info
                result["success"] = success
                if success:
                    result["message"] = "视频处理完成"
                else:
                    result["message"] = "视频处理失败"
            else:
                result["status"] = "error"
                result["message"] = "无法获取视频信息"

        elif input_type == "creator":
            # 处理博主视频
            success_count, total_count = self.process_creator_videos(content, limit, keep_video, stream_type=stream_type)
            creator_info = self.get_creator_info(content)
            result["creator_info"] = creator_info
            result["total_videos"] = total_count
            result["success_count"] = success_count
            result["message"] = f"博主视频处理完成,成功 {success_count}/{total_count} 个"

        elif input_type == "season":
            success = self.process_season(content, keep_video=keep_video,
                                          stream_type=stream_type)
            result["season"] = self._last_season_result
            result["success"] = success
            result["message"] = ("合集处理完成"
                                 if success else "合集部分视频处理失败")

        return result


# ==================== 日志(终端 + 文件双写) ====================
class _Tee:
    """把输出同时写到原 stream 和日志文件,cron 场景便于排错。"""

    def __init__(self, stream, log_file):
        self.stream = stream
        self.log_file = log_file

    def write(self, data):
        try:
            self.stream.write(data)
        except Exception:
            pass
        try:
            with open(self.log_file, "a", encoding="utf-8", errors="replace") as f:
                f.write(data)
        except Exception:
            pass
        return len(data)

    def flush(self):
        try:
            self.stream.flush()
        except Exception:
            pass

    def reconfigure(self, *args, **kwargs):
        return None


def setup_logging(config: dict, enabled: bool = True):
    """把 stdout/stderr 双写到 <data_root>/logs/YYYY-MM-DD.log。

    失败时静默降级为仅终端输出,绝不影响主流程。
    """
    if not enabled:
        return None
    try:
        log_dir = config.get("log_dir") or os.path.join(config["data_root"], "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, f"{datetime.now().strftime('%Y-%m-%d')}.log")
        sys.stdout = _Tee(sys.stdout, log_file)
        sys.stderr = _Tee(sys.stderr, log_file)
        return log_file
    except Exception:
        return None


# ==================== 环境自检 ====================
def _check_optional_module(module: str) -> Dict[str, Any]:
    try:
        mod = __import__(module)
        version = getattr(mod, "__version__", "")
        return {"name": module, "ok": True, "version": str(version), "hint": ""}
    except Exception as exc:
        return {"name": module, "ok": False, "version": "",
                "hint": _MISSING_HINT.get(module, f"pip install {module}"),
                "reason": str(exc)[:120]}


def _probe_cookies(path: str) -> Dict[str, Any]:
    """检查 cookies 文件:是否存在、是否含关键字段、是否疑似过期。"""
    info = {"ok": False, "path": path or "(未配置)", "fields": [], "expires_in_days": None, "message": ""}
    if not path:
        info["message"] = "未配置 cookies_file(将以游客身份访问,可能受限流影响)"
        return info
    if not os.path.isfile(path):
        info["message"] = "cookies 文件不存在"
        return info
    try:
        cookies = {}
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    cookies[parts[5]] = parts[6]
        required = ["SESSDATA", "bili_jct", "buvid3"]
        info["fields"] = [k for k in required if cookies.get(k)]
        missing = [k for k in required if not cookies.get(k)]
        # 过期检查(取任一 cookie 的过期时间戳)
        stamps = []
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.strip().split("\t")
                if len(parts) >= 7 and parts[5] == "SESSDATA":
                    try:
                        stamps.append(float(parts[4]))
                    except ValueError:
                        pass
        if stamps:
            days = (max(stamps) - time.time()) / 86400
            info["expires_in_days"] = round(days, 1)
            if days <= 0:
                info["message"] = "SESSDATA 已过期,请重新导出 cookies"
                return info
        if missing:
            info["message"] = f"缺少字段: {', '.join(missing)}"
            return info
        info["ok"] = True
        info["message"] = "cookies 可用"
    except Exception as exc:
        info["message"] = f"解析失败: {exc}"
    return info


def run_doctor(config: dict) -> Dict[str, Any]:
    """环境自检:一次性定位"为什么在这台机器上跑不起来"。"""
    report: Dict[str, Any] = {
        "ok": True,
        "platform": {
            "os": sys.platform,
            "windows": os.name == "nt",
            "python": sys.version.split()[0],
            "python_executable": sys.executable,
        },
        "config": {},
        "executables": {},
        "optional_deps": [],
        "cookies": {},
        "database": {},
        "issues": [],
        "warnings": [],
        # 合并后新增：内嵌字幕引擎状态；以及"配了但已无用"的旧配置项
        "engine": {},
        "deprecated": [],
    }

    # -- 配置 --
    report["config"] = {
        "path": config.get("_config_path") or "(未找到)",
        "data_root": config.get("data_root"),
        "data_root_writable": False,
        "llm_api_key": mask_secret(config.get("llm_api_key")),
        "use_external_llm": config.get("use_external_llm"),
    }
    try:
        os.makedirs(config["data_root"], exist_ok=True)
        probe = os.path.join(config["data_root"], ".write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        report["config"]["data_root_writable"] = True
    except Exception as exc:
        report["issues"].append(f"data_root 不可写({config.get('data_root')}): {exc}")

    if not config.get("_config_path"):
        report["warnings"].append(
            "未找到 config.yaml,当前使用默认配置。"
            "生成方式: --init-config(会保留中文注释),或 --config-set data_root=<路径>")

    # -- 外部可执行文件 --
    for label, resolver in (
        ("ffmpeg", lambda: find_executable("ffmpeg", config=config, config_key="ffmpeg_path")),
        ("yt-dlp", lambda: (resolve_yt_dlp_cmd(config) or [None])[0]),
        ("node", lambda: (resolve_node_cmd(config) or [None])[0]),
    ):
        try:
            path = resolver()
        except Exception:
            path = None
        report["executables"][label] = path or None
        if not path:
            # ffmpeg 是必需项(提取音频/合并流),其余为可选项
            severity = "issues" if label == "ffmpeg" else "warnings"
            report[severity].append(
                f"未找到 {label}"
                + ("(必需)" if label == "ffmpeg" else "(可选,仅 fallback / 字幕通道需要)")
            )
    ffmpeg_path = report["executables"].get("ffmpeg")
    if ffmpeg_path:
        ensure_on_path(ffmpeg_path)

    # -- 内嵌字幕引擎 --
    # 原 bilibili-content-processor 已整包并入 engine/，不再依赖外部 skill 目录。
    engine_info: Dict[str, Any] = {"path": "", "version": "", "ok": False, "message": ""}
    try:
        from core.engine_bridge import ENGINE_ROOT, engine_version, load_engine
        engine_info["path"] = str(ENGINE_ROOT)
        load_engine()                      # 真导入一次，比只看目录存在可靠
        engine_info["version"] = engine_version()
        engine_info["ok"] = True
    except Exception as exc:
        engine_info["message"] = f"{type(exc).__name__}: {exc}"
        report["issues"].append(f"内嵌字幕引擎不可用: {exc}")
    report["engine"] = engine_info

    # -- 可选依赖 --
    for module in ("requests", "bilibili_api", "torch", "whisper"):
        report["optional_deps"].append(_check_optional_module(module))

    # -- cookies --
    report["cookies"] = _probe_cookies(config.get("cookies_file"))
    if not report["cookies"]["ok"]:
        report["warnings"].append("cookies 未就绪: " + report["cookies"]["message"])

    # -- 数据库 --
    db_path = config.get("database_path")
    db_info = {"path": db_path, "ok": False, "tables": [], "message": ""}
    try:
        if os.path.isfile(db_path) and os.path.getsize(db_path) > 0:
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            db_info["tables"] = [r[0] for r in cur.fetchall()]
            conn.close()
            db_info["ok"] = True
            db_info["message"] = f"已初始化,含 {len(db_info['tables'])} 张表"
        else:
            db_info["message"] = "数据库尚未创建(首次运行会自动初始化)"
    except Exception as exc:
        db_info["message"] = f"数据库检查失败: {exc}"
        report["issues"].append(db_info["message"])
    report["database"] = db_info

    report["ok"] = not report["issues"]
    return report


def print_doctor(report: Dict[str, Any], as_json: bool = False):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    p = report["platform"]
    print("=" * 60)
    print("bilibili-knowledge-base 环境自检")
    print("=" * 60)
    print(f"平台      : {p['os']} | Python {p['python']}")
    print(f"解释器    : {p['python_executable']}")

    c = report["config"]
    print(f"\n[配置]")
    print(f"  配置文件 : {c['path']}")
    print(f"  数据根目录: {c['data_root']} (可写: {'是' if c['data_root_writable'] else '否'})")
    print(f"  外部LLM  : {c['use_external_llm']}  key={c['llm_api_key']}")

    eng = report.get("engine") or {}
    if eng:
        mark = "OK  " if eng.get("ok") else "x   "
        ver = f" (v{eng['version']})" if eng.get("version") else ""
        print(f"\n[字幕引擎]  {mark}内嵌 engine/{ver}")
        print(f"  路径: {eng.get('path') or '-'}")
        if not eng.get("ok"):
            print(f"  错误: {eng.get('message')}")

    print("\n[外部可执行文件]")
    for name, path in report["executables"].items():
        mark = "OK  " if path else "--  "
        print(f"  {mark}{name:<18} {path or '未找到'}")

    print("\n[可选依赖]")
    for dep in report["optional_deps"]:
        mark = "OK  " if dep["ok"] else "--  "
        ver = f" (v{dep['version']})" if dep.get("version") else ""
        print(f"  {mark}{dep['name']:<18}{ver}{'' if dep['ok'] else '  修复: ' + dep['hint']}")

    ck = report["cookies"]
    print(f"\n[Cookies]  {'OK' if ck['ok'] else '未就绪'} - {ck['message']}")
    if ck.get("fields"):
        print(f"  字段: {', '.join(ck['fields'])}")
    if ck.get("expires_in_days") is not None:
        print(f"  剩余有效期: {ck['expires_in_days']} 天")

    db = report["database"]
    print(f"\n[数据库]  {'OK' if db['ok'] else '-'} - {db['message']}")
    if db["tables"]:
        print(f"  表: {', '.join(db['tables'])}")

    deprecated = report.get("deprecated") or []
    if deprecated:
        print("\n[可清理] 这些配置/依赖已不再使用，删掉不会影响运行:")
        for item in deprecated:
            print(f"  - {item}")

    if report["issues"]:
        print("\n[阻断问题] 必须修复后才能正常运行:")
        for item in report["issues"]:
            print(f"  x {item}")
    if report["warnings"]:
        print("\n[警告] 不影响主流程,但部分功能受限:")
        for item in report["warnings"]:
            print(f"  ! {item}")
    print("\n结论: " + ("环境就绪" if report["ok"] else "存在阻断问题,请按上面提示修复"))
    print("=" * 60)


def _locate_example_config() -> Optional[str]:
    """定位配置模板(config.example.yaml 优先,其次 .json)。"""
    for name in ("config.example.yaml", "config.example.yml", "config.example.json"):
        for base in (PROJECT_ROOT, SCRIPT_DIR):
            path = os.path.join(base, name)
            if os.path.isfile(path):
                return path
    return None


def _detect_newline(text: str) -> str:
    """沿用文件原有换行符,避免写回时整份文件的换行风格被悄悄换掉。"""
    return "\r\n" if "\r\n" in text else "\n"


def _apply_yaml_value(text: str, key: str, new_value) -> str:
    """在 YAML 文本中替换某个顶层键的值。

    保留该行原有的行尾注释(如 `download_dir: null  # 视频下载目录`),
    以及文件原有的换行符风格。
    """
    nl = _detect_newline(text)
    # 注意 \r 的处理:CRLF 文件里 $ 落在 \n 之前,若不用 \r? 收尾,
    # 那个 \r 会被算进"原值"里并在替换时丢掉,导致整行变成 LF
    pattern = re.compile(
        rf"^(\s*{re.escape(key)}\s*:\s*)"            # 键名与冒号
        r"('[^'\r\n]*'|\"[^\"\r\n]*\"|[^#\r\n]*?)"   # 原值:引号包裹 或 裸标量(非贪婪)
        r"([ \t]*(?:#[^\r\n]*)?\r?)$",               # 行尾空格/注释 + 可选 CR
        re.MULTILINE,
    )
    if not pattern.search(text):
        return text + f"{nl}{key}: {_format_scalar(new_value)}{nl}"
    return pattern.sub(
        lambda m: f"{m.group(1)}{_format_scalar(new_value)}{m.group(3)}", text, count=1)


def init_config(target: str = None, force: bool = False, data_root: str = None,
                overrides: Dict[str, Any] = None) -> int:
    """生成一份可直接编辑的配置文件。

    优先复制 config.example.yaml 的原文 —— 这样中文注释会完整保留,
    用户(或 AI)只需填少数几个必填项。
    """
    example_path = _locate_example_config()

    # 决定输出路径与格式:显式给了 .json 就按 JSON,否则默认 YAML
    if target:
        out_path = _expand(target)
    else:
        out_path = os.path.join(PROJECT_ROOT, "config.yaml")
    as_json = out_path.lower().endswith(".json")

    if os.path.isfile(out_path) and not force:
        print(f"配置文件已存在: {out_path}(如需覆盖请加 --force)")
        return 1
    _warn_if_overwriting(out_path, force)

    values: Dict[str, Any] = {}
    if example_path:
        try:
            values = _strip_comment_keys(load_config_file(example_path)) or {}
        except Exception as exc:
            print(f"读取配置模板失败({example_path}): {exc}")

    # 用默认值补全模板缺失项
    for key, value in DEFAULT_CONFIG.items():
        if key not in values:
            values[key] = value
    # 密钥一律留空,不写入文件
    for secret_key in ("llm_api_key", "openai_api_key"):
        values[secret_key] = ""
    if data_root:
        values["data_root"] = _expand(data_root)
    elif not values.get("data_root"):
        values["data_root"] = _default_data_root()
    for key, value in (overrides or {}).items():
        values[key] = value
    values.pop("_config_path", None)

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    # YAML:尽量沿用模板原文(保留中文注释),只覆盖需要改的键
    if not as_json and example_path and example_path.lower().endswith((".yaml", ".yml")):
        try:
            # newline="" 保持模板原换行符,否则 Windows 上复制模板会整份变成 CRLF
            with open(example_path, "r", encoding="utf-8", newline="") as f:
                text = f.read()
            for key in ("data_root", "cookies_file", "llm_api_key", "openai_api_key"):
                if key in values:
                    text = _apply_yaml_value(text, key, values[key])
            for key, value in (overrides or {}).items():
                text = _apply_yaml_value(text, key, value)
            with open(out_path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            _report_config_created(out_path)
            return 0
        except Exception as exc:
            print(f"沿用模板失败,改为生成精简配置: {exc}")

    with open(out_path, "w", encoding="utf-8") as f:
        if as_json:
            json.dump(values, f, ensure_ascii=False, indent=2)
        else:
            f.write(dump_yaml(values))
    _report_config_created(out_path)
    return 0


def _select_failed_jobs(conn, bvids: List[str] = None, limit: int = 0) -> List[Dict]:
    """挑出 permanent_failed 的队列任务(按入队时间正序)。"""
    sql = ("SELECT id, bvid, retry_count, error_message, created_at "
           "FROM processing_jobs WHERE status = 'permanent_failed'")
    params: List[Any] = []
    if bvids:
        sql += " AND bvid IN (%s)" % ",".join("?" * len(bvids))
        params.extend(bvids)
    sql += " ORDER BY created_at ASC"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    cur = conn.cursor()
    cur.execute(sql, params)
    return [{"id": r[0], "bvid": r[1], "retry_count": r[2],
             "error_message": r[3], "created_at": r[4]} for r in cur.fetchall()]


def preview_retry_failed(config: dict, bvids: List[str] = None, limit: int = 0) -> Dict[str, Any]:
    """只读预览将被重试的任务,供 --dry-run 使用(不打开写连接、不建表)。"""
    db = config.get("database_path")
    if not db or not os.path.isfile(db):
        return {"count": 0, "jobs": [], "database": db}
    conn = _connect_db(db)
    try:
        jobs = _select_failed_jobs(conn, bvids, limit)
        return {"count": len(jobs), "jobs": jobs, "database": db}
    finally:
        conn.close()


def _report_config_created(out_path: str):
    print(f"已生成配置文件: {out_path}")


def _warn_if_overwriting(out_path: str, force: bool) -> None:
    """覆盖已有配置时把话说清楚：这个文件里的个人设置会被模板重置。"""
    if force and os.path.isfile(out_path):
        print(f"[注意] 正在覆盖已存在的配置文件: {out_path}")
        print("       其中的 cookies_file / llm_api_key 会被模板重置，请确认覆盖的是你想要的文件。")
    print("接下来需要填的必填项:")
    print("  1) data_root     数据存储根目录")
    print("  2) cookies_file  B站 Cookies 文件路径(只下载单视频可留空)")
    print("  3) llm_api_key   LLM API Key(建议留空,改用环境变量 BILIKB_LLM_API_KEY)")
    print("提示: 也可以不改文件,用 --config-set key=value 或环境变量逐个设置。")


def config_get_payload(config: dict, key: str = None) -> Dict[str, Any]:
    """读取配置项(供 AI / 脚本读取),密钥自动脱敏。"""
    if key:
        value = config.get(key)
        if key in ("llm_api_key", "openai_api_key") and value:
            value = mask_secret(value)
        return {"key": key, "value": value}
    safe = dict(config)
    for secret_key in ("llm_api_key", "openai_api_key"):
        if safe.get(secret_key):
            safe[secret_key] = mask_secret(safe[secret_key])
    return safe


def config_set_payload(config_path: Optional[str], assignments: List[str]) -> Dict[str, Any]:
    """逐项写入配置(供 AI 安全地改配置,不必手写 YAML)。

    用法: --config-set data_root=D:/xxx cookies_file=D:/c.txt
    """
    if not assignments:
        return {"status": "error", "message": "--config-set 至少需要一个 key=value"}

    path = config_path or find_config_file(None) or os.path.join(PROJECT_ROOT, "config.yaml")
    path = _expand(path)
    as_json = path.lower().endswith(".json")

    if not os.path.isfile(path):
        # 文件不存在时先生成一份
        init_config(target=path, force=True)
        if not os.path.isfile(path):
            return {"status": "error", "message": f"无法创建配置文件: {path}"}

    try:
        data = load_config_file(path) or {}
    except Exception as exc:
        return {"status": "error", "message": f"读取配置失败: {exc}"}

    applied = {}
    skipped = []
    for item in assignments:
        if "=" not in item:
            skipped.append(item)
            continue
        key, _, raw_value = item.partition("=")
        key = key.strip()
        raw_value = raw_value.strip()
        data[key] = _parse_scalar(raw_value)
        applied[key] = data[key]

    # YAML 输出时尽量保留原注释
    if not as_json:
        try:
            # newline="" 保留原始换行符(LF/CRLF),否则 Windows 上写回会整份变成 CRLF,
            # 让 git diff 显示全文件变更
            with open(path, "r", encoding="utf-8", newline="") as f:
                text = f.read()
            for key, value in applied.items():
                text = _apply_yaml_value(text, key, value)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        except Exception:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(dump_yaml(data))
    else:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    safe_applied = {k: (mask_secret(v) if k in ("llm_api_key", "openai_api_key") else v)
                    for k, v in applied.items()}
    result = {"status": "success", "config_file": path, "applied": safe_applied}
    if skipped:
        result["skipped"] = skipped
    return result


def print_template() -> int:
    """输出配置模板原文(AI 可直接拿到带中文注释的 YAML)。"""
    example_path = _locate_example_config()
    if not example_path:
        print(dump_yaml({k: v for k, v in DEFAULT_CONFIG.items()}))
        return 0
    with open(example_path, "r", encoding="utf-8") as f:
        print(f.read())
    return 0


def _json_default(obj):
    """JSON 序列化兜底(datetime 等)。"""
    if isinstance(obj, datetime):
        return obj.isoformat()
    return str(obj)


def emit_json(payload: Dict[str, Any]):
    """结构化输出:agent 层可直接 json.loads(stdout),不必再 grep 日志。"""
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))


# ==================== CLI 层 ====================
#
# 结构（阶段 3 收敛，替代原来 409 行的单块 main()）：
#   build_parser()  参数定义，按「处理 / 订阅 / 队列 / 运维」分组
#   resolve_mode()  把 --mode 与各种别名收敛成一个业务方式
#   _Output         --json 模式下的输出缓冲与统一收尾
#   cmd_*           每个命令一个函数，签名统一 (config, kb, args, out) -> exit_code
#   main()          解析 → 按优先级调度到手函数
#
# 为什么没按原计划拆出 scripts/cli.py：
#   脚本是以 `python scripts/bilibili_knowledge_base.py` 方式运行的，
#   此时本模块名是 __main__。若 cli.py 顶层 `import bilibili_knowledge_base`，
#   Python 会把它当成另一个模块**再执行一遍**（两份 CONFIG_DEFAULTS / 两个类对象），
#   后续 isinstance 判断会莫名其妙失效。收益只是文件归置，不值得引入这种隐患。
#   放在同一文件里，阶段 5 精简时再整体评估。

MODE_CHOICES = ("subtitle", "video", "full")


def build_parser():
    """参数定义。分组只为让 --help 可读，不影响任何已有调用方式。"""
    import argparse

    parser = argparse.ArgumentParser(
        description="B站视频知识库构建工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "处理方式（三选一，默认 full）：\n"
            "  --mode subtitle   只取字幕（官方字幕优先，确实没有才转写）\n"
            "  --mode video      只下视频（含音频，单个 mp4）\n"
            "  --mode full       字幕 + 总结 + 入库\n"
            "\n"
            "示例：\n"
            "  run.py BV1xx411c7mD                      # 字幕+总结\n"
            "  run.py BV1xx411c7mD --mode subtitle      # 只要字幕\n"
            "  run.py <space_url> --subscribe --mode subtitle\n"
            "  run.py --enqueue BV1xx --mode video\n"
            "  run.py --check-updates ; run.py --queue-one-shot\n"
        ),
    )

    general = parser.add_argument_group("通用")
    general.add_argument("--config", help="指定配置文件路径(不同 agent 可各自配置)")
    general.add_argument("--data-root", help="覆盖数据存储根目录(优先级高于配置文件)")
    general.add_argument("--json", action="store_true", dest="as_json",
                         help="以 JSON 输出结果(供 agent / 脚本可靠解析,避免靠 grep 日志)")
    general.add_argument("--no-log-file", action="store_true",
                         help="不写日志文件(默认写入 <data_root>/logs/)")
    general.add_argument("input", nargs="*",
                         help="B站视频URL/BV号、博主UID或主页URL(支持多个,队列逐个处理)")

    mode = parser.add_argument_group("处理方式")
    mode.add_argument("--mode", choices=list(MODE_CHOICES), default=None,
                      help="subtitle=只取字幕 | video=只下视频 | full=字幕+总结(默认)。"
                           "订阅时指定会记为该博主的默认方式,后续新视频沿用")
    mode.add_argument("--subtitle", action="store_const", const="subtitle", dest="mode",
                      help="等价于 --mode subtitle")
    mode.add_argument("--video", action="store_const", const="video", dest="mode",
                      help="等价于 --mode video")
    # 兼容旧名：现有 cron / agent 调用不必改
    mode.add_argument("--subtitle-only", action="store_const", const="subtitle", dest="mode",
                      help="[兼容别名] 等价于 --mode subtitle")
    mode.add_argument("--download-only", action="store_const", const="video", dest="mode",
                      help="[兼容别名] 等价于 --mode video")
    mode.add_argument("--allow-guest", action="store_true",
                      help="Cookie 失效时改用游客身份继续处理(默认停下等你决定)")
    mode.add_argument("--stream-type", choices=["video", "audio"], default="video",
                      help="media 步骤取什么: video=下载视频再提音频(默认), audio=直接下音频流")
    mode.add_argument("--keep-video", action="store_true", default=None,
                      help="处理完成后保留原视频文件(覆盖默认配置)")
    mode.add_argument("--no-keep-video", action="store_true", default=None,
                      help="处理完成后删除原视频文件(覆盖默认配置)")
    mode.add_argument("--output-summary", action="store_true",
                      help="处理完成后输出总结内容(用于IM返回)")
    mode.add_argument("--pages", metavar="1,3-5",
                      help="只处理指定分P(如 1,3 或 2-4)；默认整个视频的所有P")
    mode.add_argument("--season-all", action="store_true", dest="season_all",
                      help="输入的 BV 属于某个合集时，顺带把整个合集都处理一遍"
                           "(默认只处理这一个视频；直接传合集链接则总是整包处理)")
    mode.add_argument("--limit", type=int, default=None,
                      help="数量上限：博主=最多爬多少个(默认 20)；合集=最多处理前几个"
                           "(默认全部)。不给就按各自默认，避免一边的默认值误伤另一边")

    subscribe = parser.add_argument_group("订阅")
    subscribe.add_argument("--subscribe", action="store_true", help="订阅博主(仅对博主输入有效)")
    subscribe.add_argument("--update-frequency", type=int, help="订阅更新频率(秒),默认86400(1天)")
    subscribe.add_argument("--check-updates", action="store_true", help="检查所有订阅博主的更新")
    subscribe.add_argument("--check-mode", choices=["incremental", "latest", "recent"], default="recent",
                           help="检查模式: incremental=增量(仅新于上次), latest=最新N条, "
                                "recent=近N小时内(默认recent)")
    subscribe.add_argument("--check-limit", type=int, default=0,
                           help="--check-updates 时每个博主最多检查的视频数(默认0=不限量,"
                                "仅 latest/recent 模式有效)")
    subscribe.add_argument("--check-hours", type=int, default=24,
                           help="--check-mode recent 时的时间窗口(小时,默认24)")
    subscribe.add_argument("--since", metavar="YYYY-MM-DD",
                           help="--check-updates 的下界: 只处理该日期(含当天)之后发布的视频")
    subscribe.add_argument("--after-bvid", metavar="BV号",
                           help="--check-updates 的下界: 只处理该视频之后发布的视频(不含它自己)")
    subscribe.add_argument("--uid", action="append", default=[],
                           help="指定博主UID(可重复,用于--check-updates过滤)")

    queue = parser.add_argument_group("队列")
    queue.add_argument("--enqueue", help="将指定BV号加入处理队列(可配合 --mode)")
    queue.add_argument("--output-root", help="指定该次入队的输出根目录(优先级高于配置文件)")
    queue.add_argument("--process-queue", action="store_true", help="处理队列中的所有待处理任务")
    queue.add_argument("--queue-one-shot", action="store_true",
                       help="从队列中取出1个任务处理(适合cron每次触发一个)")
    queue.add_argument("--queue-status", action="store_true", help="查看当前队列状态")
    queue.add_argument("--retry-failed", action="store_true",
                       help="把队列中 permanent_failed 的任务重置为 pending(可跟 BV 号限定范围)")
    queue.add_argument("--retry-limit", type=int, default=0,
                       help="--retry-failed 时最多重置多少个,默认 0=不限")

    ops = parser.add_argument_group("运维")
    ops.add_argument("--doctor", action="store_true",
                     help="环境自检:检查 python/ffmpeg/yt-dlp/node/依赖/cookies/数据库/字幕引擎")
    ops.add_argument("--dry-run", action="store_true",
                     help="只打印将执行的操作,不实际下载/写库")
    ops.add_argument("--init-config", action="store_true",
                     help="生成一份可编辑的 config.yaml(保留中文注释)")
    ops.add_argument("--force", action="store_true", help="配合 --init-config,覆盖已存在的配置文件")
    ops.add_argument("--print-template", action="store_true",
                     help="输出带中文注释的配置模板原文,供 AI 直接参考")
    ops.add_argument("--config-get", metavar="KEY", nargs="?", const="", default=None,
                     help="读取配置(省略 KEY 则输出全部),JSON 格式,密钥自动脱敏")
    ops.add_argument("--config-set", nargs="+", metavar="KEY=VALUE", default=None,
                     help="逐项写入配置,如: --config-set data_root=D:/B站知识库 keep_video=true")

    return parser


def resolve_mode(args) -> Optional[str]:
    """把 --mode / --subtitle / --video / 旧别名收敛成一个业务方式。

    都没给返回 None —— 表示「沿用」（订阅时用博主已有值，处理后用默认 full）。
    """
    from core.pipeline import normalize_mode

    raw = getattr(args, "mode", None)
    return normalize_mode(raw, strict=True) if raw else None


class _Output:
    """--json 模式下的输出收尾。

    过程性 print 在 main() 里被重定向进缓冲区，最后只吐一份干净 JSON；
    非 --json 模式下 structured 命令（config-get / config-set / dry-run）也输出 JSON。
    """

    def __init__(self, args, real_stdout, buffer):
        self.args = args
        self.real_stdout = real_stdout
        self.buffer = buffer

    def finish(self, payload: Dict[str, Any], exit_code: int = 0, structured: bool = False) -> int:
        if self.args.as_json:
            sys.stdout = self.real_stdout
            # 用 getattr：这个类可以被单独调用（测试/脚本复用），不强制 args 字段齐全
            if getattr(self.args, "output_summary", False) or getattr(self.args, "doctor", False):
                payload["log"] = self.buffer.getvalue()[-8000:]
            emit_json(payload)
        elif structured:
            emit_json(payload)
        return exit_code


# ==================== 各命令 ====================


def cmd_config_get(config, kb, args, out) -> int:
    return out.finish(config_get_payload(config, args.config_get or None), 0, structured=True)


def cmd_config_set(config, kb, args, out) -> int:
    payload = config_set_payload(args.config, args.config_set)
    return out.finish(payload, 0 if payload.get("status") == "success" else 1, structured=True)


def cmd_doctor(config, kb, args, out) -> int:
    # 不实例化主类：避免建目录/建表这类副作用
    report = run_doctor(config)
    if args.as_json:
        return out.finish(report, 0 if report["ok"] else 1)
    print_doctor(report)
    return 0 if report["ok"] else 1


def cmd_dry_run(config, kb, args, out) -> int:
    mode = resolve_mode(args)
    payload = {
        "command": "dry-run",
        "config_file": config.get("_config_path"),
        "data_root": config["data_root"],
        "database": config["database_path"],
        "inputs": args.input,
        "options": {
            "limit": args.limit,
            # mode 是唯一真相；两个旧布尔值保留，避免老脚本读不到
            "mode": mode or "inherit",
            "subtitle_only": mode == "subtitle",
            "download_only": mode == "video",
            "stream_type": args.stream_type,
            "keep_video": _resolve_keep_video(config, args),
            "allow_guest": bool((config.get("subtitle") or {}).get("allow_guest")),
            "check_updates": args.check_updates,
            "process_queue": args.process_queue,
            "queue_one_shot": args.queue_one_shot,
            "retry_failed": args.retry_failed,
            "retry_limit": args.retry_limit,
        },
    }
    if args.retry_failed:
        # 只读预览：会重置哪些任务（不写库）
        payload["retry_failed_preview"] = preview_retry_failed(
            config, bvids=[b for b in args.input if b] or None, limit=args.retry_limit)
    if args.as_json:
        return out.finish(payload)
    # 提示走 stderr：dry-run 是结构化命令，stdout 必须保持纯 JSON 供解析
    print("[DRY-RUN] 仅预览,不会实际下载或写入数据库", file=sys.stderr)
    emit_json(payload)
    return 0


def cmd_queue_status(config, kb, args, out) -> int:
    status = kb.get_queue_status()
    print(f"队列状态: 总计={status['total']}, 待处理={status['pending']}, "
          f"运行中={status['running']}, 完成={status['completed']}, 失败={status['failed']}")
    return out.finish({"command": "queue-status", "status": "success", "queue": status})


def cmd_enqueue(config, kb, args, out) -> int:
    bvid = args.enqueue
    if not bvid.startswith("BV"):
        print("错误: 请提供有效的BV号")
        return out.finish({"command": "enqueue", "status": "error",
                           "message": "请提供有效的BV号"}, 1)
    job_mode = resolve_mode(args)  # None = 沿用博主订阅方式 / 默认 full
    kb.enqueue_video(bvid, mode=job_mode, output_root=args.output_root)
    return out.finish({"command": "enqueue", "status": "success",
                       "bvid": bvid, "mode": job_mode or "inherit",
                       "output_root": args.output_root})


def cmd_process_queue(config, kb, args, out) -> int:
    drain = bool(args.process_queue)
    print("开始处理队列(drain模式)..." if drain else "从队列取1个任务处理...")
    kb.process_queue(mode="drain" if drain else "one-shot", stream_type=args.stream_type)
    return out.finish({"command": "process-queue", "status": "success",
                       "mode": "drain" if drain else "one-shot"})


def cmd_retry_failed(config, kb, args, out) -> int:
    # 位置参数作为 BV 号过滤,不传则重试全部失败任务
    bvids = [b for b in args.input if b] or None
    result = kb.retry_failed_jobs(bvids=bvids, limit=args.retry_limit)
    n = result["retried"]
    if n:
        print(f"已把 {n} 个失败任务重置为 pending,"
              f"下次 --process-queue / --queue-one-shot 会重新处理")
        for job in result["jobs"]:
            print(f"- {job['bvid']} (原错误: {job['error_message']})")
    else:
        print(result.get("message") or "没有需要重试的失败任务")
    payload = {
        "command": "retry-failed",
        "status": "success",
        "retried": n,
        "bvids": [job["bvid"] for job in result["jobs"]],
    }
    if result.get("message"):
        payload["message"] = result["message"]
    return out.finish(payload)


def cmd_check_updates(config, kb, args, out) -> int:
    uid_filter = args.uid[0] if len(args.uid) == 1 else args.uid if args.uid else None
    print(f"检查订阅博主更新... "
          f"{'(指定博主: ' + str(uid_filter) + ')' if uid_filter else '(全部博主)'}")
    try:
        updates = kb.check_creator_updates(uid_list=uid_filter, check_mode=args.check_mode,
                                           check_limit=args.check_limit,
                                           check_hours=args.check_hours,
                                           since=args.since, after_bvid=args.after_bvid)
    except ValueError as exc:
        # 下界参数写错：当场停下并说清楚。
        # 若静默忽略，结果就是"没发现新视频"，用户会以为博主真的没更新。
        print(f"参数错误: {exc}")
        return out.finish({"command": "check-updates", "status": "error",
                           "message": str(exc)}, 1)
    errors = getattr(kb, "_last_check_errors", []) or []
    if updates:
        print("\n发现更新的博主:")
        for creator in updates:
            filled = len(creator.get("season_filled") or [])
            tail = f"，合集补齐 {filled} 个" if filled else ""
            print(f"- {creator['name']} (UID: {creator['uid']}): "
                  f"{len(creator['new_videos'])} 个新视频{tail},已入队")
    elif errors:
        print(f"\n未发现新视频,但 {len(errors)} 位博主本次检查失败(不代表真的没更新):")
        for e in errors:
            print(f"- {e['name']} (UID: {e['uid']}): 获取视频列表失败,请检查依赖与网络")
    else:
        print("\n没有发现新视频")
    payload = {
        "command": "check-updates",
        "status": "success",
        "creators": [{"uid": c["uid"], "name": c["name"], "new_videos": len(c["new_videos"]),
                      "season_filled": len(c.get("season_filled") or [])}
                     for c in (updates or [])],
        "new_total": sum(len(c["new_videos"]) for c in (updates or [])),
        "season_filled_total": sum(len(c.get("season_filled") or []) for c in (updates or [])),
        # checked_ok=false 表示结果不可信(有博主没查成功),agent 不要当成"确实没更新"
        "checked_ok": not errors,
    }
    if args.since:
        payload["since"] = args.since
    if args.after_bvid:
        payload["after_bvid"] = args.after_bvid
    if errors:
        payload["errors"] = errors
    return out.finish(payload)


def cmd_subscribe(config, kb, args, out) -> int:
    if len(args.input) != 1:
        print("订阅一次只能操作一个博主")
        return out.finish({"command": "subscribe", "status": "error",
                           "message": "订阅一次只能操作一个博主"}, 1)
    input_type, content = kb.parse_bilibili_url(args.input[0])
    if input_type != "creator":
        print("只能订阅博主")
        return out.finish({"command": "subscribe", "status": "error", "message": "只能订阅博主"}, 1)
    mode = resolve_mode(args)
    success = kb.add_creator_subscription(content, args.update_frequency, mode=mode)
    return out.finish({"command": "subscribe",
                       "status": "success" if success else "failed",
                       "uid": content,
                       "mode": mode or "unchanged"}, 0 if success else 1)


def _resolve_keep_video(config, args) -> bool:
    """--keep-video / --no-keep-video 覆盖配置；都没给用配置值（默认 true）。"""
    if args.keep_video:
        return True
    if args.no_keep_video:
        return False
    return bool(config.get("keep_video", True))


def _process_one_video(config, kb, args, input_str, content, mode, keep_video) -> Dict[str, Any]:
    """单视频、单一方式（subtitle / video）——统一走五步流水线。

    合并后这里不再各写一套下载/字幕逻辑：产物探测、处理类型、错误码只有一处实现。
    """
    print(f"处理方式: {mode}")
    try:
        page_filter = _parse_pages(getattr(args, "pages", None))
    except ValueError as exc:
        print(f"参数错误: {exc}")
        return {"input": input_str, "input_type": "video", "status": "failed",
                "mode": mode, "error_code": "bad_pages", "message": str(exc)}

    ok = kb.process_single_video(content, keep_video=keep_video,
                                 stream_type=args.stream_type, process_mode=mode,
                                 pages=page_filter)
    results = getattr(kb, "_last_pipeline_results", None) or []
    res = results[-1] if results else getattr(kb, "_last_pipeline_result", None)
    multi = len(results) > 1
    probe = ArtifactProbe(kb.config)
    # 多P时顶层 artifacts 给第 1 P 的，老消费方仍能拿到一份路径；
    # 完整明细在 parts 里。
    snap = probe.snapshot(content, 1) if multi else probe.snapshot(content)
    existed = bool(res and res.step(1) and res.step(1).status == "skipped")

    payload: Dict[str, Any] = {
        "input": input_str,
        "input_type": "video",
        # 标题写进契约：以前只有裸 BV 号，agent 拿到结果也不知道处理的是哪个视频
        "title": getattr(res, "title", "") or "",
        "status": "success" if ok else "failed",
        "mode": mode,
        "artifacts": {k: v for k, v in snap.items() if v},
    }
    if multi:
        payload["pages_total"] = len(results)
        payload["pages_ok"] = sum(1 for r in results if r.ok)
        payload["parts"] = [
            {
                "page": r.page,
                "title": getattr(r, "part_title", "") or "",
                "status": "success" if r.ok else "failed",
                "processing_type": r.processing_type,
                "artifacts": {k: v for k, v in (r.artifacts or {}).items() if v},
                **({"error_code": r.error_code} if r.error_code else {}),
                **({"message": r.message} if r.message else {}),
            }
            for r in results
        ]
    if res is not None:
        payload["steps"] = [str(x) for x in res.steps]
        if res.error_code:
            payload["error_code"] = res.error_code
        if res.needs_user:
            payload["needs_user"] = True
        if res.requires_review:
            payload["requires_review"] = True
            payload["review_reasons"] = res.review_reasons

    # source 是给 agent 看的"这份文字稿从哪来"：existing=本来就有，
    # engine=内置字幕引擎抓到的官方/AI 字幕，whisper=语音转写兜底。
    # 0.7.1 前这里写的是 "content-processor"（外部技能名），技能已删除，
    # 继续输出那个名字只会让人以为还要去调一个不存在的技能。
    payload["source"] = ("existing" if existed
                         else "engine" if (res and res.subtitle_source == "cp")
                         else "whisper" if (res and res.subtitle_source == "whisper")
                         else "none")

    if mode == "video":
        payload["download_path"] = snap.get("video")
        payload["message"] = "视频下载完成" if ok else (res.message if res else "视频下载失败")
    elif mode == "subtitle":
        payload["transcript_path"] = snap.get("transcript")
        payload["message"] = ("字幕已存在,跳过" if existed
                              else "字幕获取成功" if ok
                              else (res.message if res else "字幕获取失败"))
    else:  # full
        payload["transcript_path"] = snap.get("transcript")
        payload["summary_path"] = snap.get("summary")
        payload["message"] = "处理完成" if ok else (res.message if res else "处理失败")

    if not ok and res is not None and res.error_code:
        # 契约保持：agent 层靠这一行捕获可判定的错误类型
        print(f"[SUBTITLE_ONLY_ERROR] error_type={res.error_code}", file=sys.stderr)
    return payload


def _process_one_season(config, kb, args, input_str, season_id, mode, keep_video) -> Dict[str, Any]:
    """整个合集：逐个视频走同一条流水线，最后给一份合集级汇总。

    「合集」不是一个新流程，只是「一批视频」的循环，所以这里不重新实现
    任何下载/转写逻辑，只负责参数解析与结果汇总。
    """
    try:
        page_filter = _parse_pages(getattr(args, "pages", None))
    except ValueError as exc:
        print(f"参数错误: {exc}")
        return {"input": input_str, "input_type": "season", "season_id": str(season_id),
                "status": "failed", "error_code": "bad_pages", "message": str(exc)}

    limit = int(getattr(args, "limit", 0) or 0)
    # 合集默认不设上限：传了合集链接就是要整个合集，用博主的默认 20 去截断
    # 会让 29 集的合集「悄悄少 9 个」。显式 --limit 才限制。
    ok = kb.process_season(season_id, keep_video=keep_video,
                           stream_type=args.stream_type, process_mode=mode,
                           pages=page_filter, limit=limit)
    summary = kb._last_season_result or {}

    payload: Dict[str, Any] = {
        "input": input_str,
        "input_type": "season",
        "season_id": str(season_id),
        "title": summary.get("title", ""),
        "total": summary.get("total", 0),
        "processed": summary.get("processed", 0),
        "success_count": summary.get("success", 0),
        "failed_count": summary.get("failed", 0),
        "status": "success" if ok else "partial" if summary.get("success") else "failed",
        "mode": mode,
        "videos": summary.get("videos", []),
    }
    if summary.get("skipped"):
        payload["skipped"] = summary["skipped"]
    if not ok:
        payload["message"] = "部分视频处理失败，详见 videos[].error_code"
    return payload


def cmd_process(config, kb, args, out) -> int:
    if not args.input:
        print("请提供至少一个输入(视频URL/BV号或博主UID/URL)")
        return out.finish({"command": "process", "status": "error", "message": "缺少输入"}, 1)

    keep_video = _resolve_keep_video(config, args)
    mode = resolve_mode(args)
    results: List[Dict[str, Any]] = []
    total_success = 0

    for i, input_str in enumerate(args.input, 1):
        print(f"\n{'='*60}")
        print(f"正在处理第 {i}/{len(args.input)} 个输入: {input_str}")
        print(f"{'='*60}\n")

        input_type, content = kb.parse_bilibili_url(input_str)
        if not input_type:
            print(f"错误: 无法识别的输入格式 - {input_str}")
            results.append({"input": input_str, "status": "error",
                            "message": "无法识别的输入格式"})
            continue

        if input_type == "video":
            # --season-all：这个 BV 属于某个合集时，整包处理该合集
            if getattr(args, "season_all", False):
                season = (kb._meta_of(content) or {}).get("season") or {}
                season_id = str(season.get("season_id") or "").strip()
                if season_id:
                    print(f"该视频属于合集「{season.get('title') or season_id}」，按合集处理")
                    payload = _process_one_season(config, kb, args, input_str,
                                                  season_id, mode or "full", keep_video)
                else:
                    print("该视频不属于任何合集，按单个视频处理")
                    payload = _process_one_video(config, kb, args, input_str, content,
                                                 mode or "full", keep_video)
            else:
                # 三种方式走同一条实现：单视频永远产生同一份 JSON 契约
                payload = _process_one_video(config, kb, args, input_str, content,
                                             mode or "full", keep_video)
            results.append(payload)
            if payload["status"] == "success":
                total_success += 1
        elif input_type == "season":
            payload = _process_one_season(config, kb, args, input_str, content,
                                          mode or "full", keep_video)
            results.append(payload)
            if payload["status"] == "success":
                total_success += 1
        else:
            # 博主链接才需要批量爬取。--limit 不传时按博主的默认 20
            if getattr(args, "season_all", False):
                print("[提示] --season-all 只对视频输入生效；博主输入本来就按合集目录分层")
            creator_limit = args.limit if args.limit is not None else 20
            result = kb.process_input(input_str, creator_limit, keep_video, args.stream_type)
            results.append(result)
            if result.get("success", False) or result.get("success_count", 0) > 0:
                total_success += 1

        if i < len(args.input):
            time.sleep(config["download_delay"])

    print(f"\n{'='*60}")
    print(f"全部处理完成: 成功 {total_success}/{len(args.input)}")
    print(f"{'='*60}\n")

    if args.output_summary:
        _print_summaries(config, results)

    print("\n详细处理结果:")
    print(json.dumps(results, ensure_ascii=False, indent=2, default=_json_default))

    return out.finish({
        "command": "process",
        "status": "success" if total_success == len(args.input) else "partial",
        "success_count": total_success,
        "total": len(args.input),
        "mode": mode or "full",
        "data_root": config["data_root"],
        "results": results,
    }, 0 if total_success else 1)


def _bvid_of(text: str) -> str:
    """从输入串里抠出 BV 号（输入可能是 URL 或裸号）。"""
    m = re.search(r"(BV[0-9A-Za-z]+)", text or "")
    return m.group(1) if m else ""


def _print_summaries(config, results: List[Dict[str, Any]]) -> None:
    """--output-summary：把总结正文打到 stdout，供 IM 直接复制。"""
    print("\n" + "=" * 60)
    print("总结内容(可直接复制发送)")
    print("=" * 60 + "\n")

    for result in results:
        if result.get("status") == "error":
            print(f"❌ **{result.get('input')}**: {result.get('message')}\n")
            continue

        if result.get("input_type") != "video":
            continue

        video_info = result.get("video_info", {}) or {}
        bvid = video_info.get("bvid") or _bvid_of(result.get("input", ""))
        title = (video_info.get("title") or result.get("title")
                 or (result.get("artifacts") or {}).get("_title") or "未知标题")
        # 直接按产物探测定位：三种方式写出来的文件名都认
        summary_path = (result.get("artifacts") or {}).get("summary")
        if not summary_path and bvid:
            summary_path = ArtifactProbe(config).snapshot(bvid).get("summary")
        if not summary_path and bvid:
            summary_path = artifact_path(config, "summary", bvid, title)

        print(f"### {title}")
        print(f"链接: {result.get('input')}\n")
        if os.path.exists(summary_path):
            with open(summary_path, "r", encoding="utf-8") as f:
                print(f.read())
        else:
            print("✅ 处理完成,但未找到整理文件" if result.get("success") else "❌ 处理失败")
        print("\n---\n")


# ==================== 入口 ====================


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # 不依赖已有配置的命令，优先处理
    if args.print_template:
        return print_template()
    if args.init_config:
        target = args.config
        if not target and len(args.input) == 1 and args.input[0].lower().endswith(
                (".yaml", ".yml", ".json")):
            # 兼容 `--init-config path/to/config.yaml` 这种写法。
            # 不做这层兼容的话，路径会被当作普通输入忽略，直接写成默认 config.yaml。
            target = args.input[0]
        return init_config(target=target, force=args.force, data_root=args.data_root)

    # 结构化命令不打印过程信息，保证 stdout 纯净。
    # dry-run 也算：它的输出是给脚本/agent 解析的 JSON，不能被"已加载配置文件"这类行污染。
    structured_cmd = (bool(args.as_json) or args.config_get is not None
                      or args.config_set is not None or args.dry_run)
    config = load_config(config_file=args.config, data_root=args.data_root,
                         verbose=not structured_cmd)

    # Cookie 失效策略：默认停下等用户决定；显式 --allow-guest 才允许游客续跑
    if args.allow_guest:
        sub = config.get("subtitle")
        if not isinstance(sub, dict):
            sub = config["subtitle"] = {}
        sub["allow_guest"] = True
        print("已开启 --allow-guest：Cookie 失效时将以游客身份继续（AI 字幕可能取不到）")

    # 日志双写（--json 模式关闭以免污染 stdout）
    setup_logging(config, enabled=not args.no_log_file and not args.as_json)

    real_stdout = sys.stdout
    log_buffer = io.StringIO()
    if args.as_json:
        sys.stdout = log_buffer
    out = _Output(args, real_stdout, log_buffer)

    # ---- 不实例化主类的命令（避免建目录/建表的副作用）----
    if args.config_get is not None:
        return cmd_config_get(config, None, args, out)
    if args.config_set is not None:
        return cmd_config_set(config, None, args, out)
    if args.doctor:
        return cmd_doctor(config, None, args, out)
    if args.dry_run:
        return cmd_dry_run(config, None, args, out)

    kb = BilibiliKnowledgeBase(config=config)

    # ---- 队列 / 订阅 / 处理，按「先轻后重」的顺序判定 ----
    dispatch = [
        (args.queue_status, cmd_queue_status),
        (bool(args.enqueue), cmd_enqueue),
        (args.process_queue or args.queue_one_shot, cmd_process_queue),
        (args.retry_failed, cmd_retry_failed),
        (args.check_updates, cmd_check_updates),
        (args.subscribe, cmd_subscribe),
    ]
    for matched, handler in dispatch:
        if matched:
            return handler(config, kb, args, out)

    return cmd_process(config, kb, args, out)


if __name__ == "__main__":
    sys.exit(main() or 0)
