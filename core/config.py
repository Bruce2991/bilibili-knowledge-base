"""配置加载 / 解析 / 写回 —— 从 scripts/bilibili_knowledge_base.py 抽出（阶段 3）。

本模块只依赖标准库 + core.paths，绝不 import 主脚本，避免循环依赖。
主脚本通过 `from core.config import (...)` 把这些名字原样 re-export，
调用方与测试无需改动。
"""

import glob
import json
import os
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Tuple

from core.paths import DEFAULT_TEMPLATES


# ==================== 路径配置 ====================
# 脚本所在目录作为基础目录,保证相对路径一致
SCRIPT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
)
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


# ==================== 外部可执行文件跨平台探测（最小必要副本） ====================
# load_config 最后一步要把显式配置的 ffmpeg 生效到 PATH，需要 find_executable /
# ensure_on_path。这两个函数的主副本仍在主脚本（供 resolve_yt_dlp_cmd /
# resolve_node_cmd / --doctor 使用）。这里复制一份最小必要实现，使 core/config.py
# 不必反向 import 主脚本（那会形成循环依赖）。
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
