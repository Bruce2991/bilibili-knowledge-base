"""外部可执行文件跨平台探测 —— 从 scripts/bilibili_knowledge_base.py 抽出（阶段 3 第 2 轮）。

上一轮为了避开循环依赖，把这 6 个符号在 core/config.py 里复制了一份，
主脚本里还留着原版，两份并存是隐患。现在它们集中到本模块，成为唯一真源：

- `EXE_SUFFIX` / `SKILLS_DIR`（常量）
- `_read_env` / `_platform_search_dirs`（辅助）
- `find_executable` / `ensure_on_path`（对外能力）

本模块只依赖标准库；`PROJECT_ROOT` 与 `_expand` 在这里独立计算/实现，
不 import core.config（否则 core.config 反向 import 本模块会形成循环依赖）。
"""

import glob
import os
import shutil
import sys
from typing import List, Optional


def _expand(path: str) -> str:
    """统一展开 ~ / 环境变量 / 相对路径,并归一化为绝对路径。

    与 core.config._expand 行为一致;这里独立实现,使本模块只依赖标准库,
    否则 core.config 反向 import 本模块会形成循环依赖。
    """
    if not path:
        return path
    path = os.path.expanduser(os.path.expandvars(str(path)))
    if not os.path.isabs(path):
        path = os.path.abspath(os.path.join(os.getcwd(), path))
    return os.path.normpath(path)


# ==================== 外部可执行文件跨平台探测 ====================
# 迁移兼容性:不再硬编码任何用户目录(如 C:\Users\<user>\... 或 ~/.qclaw/...)。
# 解析顺序统一为:
#   1) 配置项(ffmpeg_path / yt_dlp_path / node_path)
#   2) 环境变量(BILIKB_FFMPEG_PATH 等,其次通用 FFMPEG_PATH)
#   3) PATH
#   4) 各平台常见安装位置
#   5) 兄弟 skill 自带的 ffmpeg-static

EXE_SUFFIX = ".exe" if os.name == "nt" else ""

# 项目根目录 = core/ 的上一级；独立计算，避免 import core.config 造成循环依赖
_PROJECT_ROOT = os.path.dirname(
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
)

# skills 目录 = 本 skill 根目录的上一级,用于定位兄弟 skill(与具体产品无关)
SKILLS_DIR = os.path.dirname(_PROJECT_ROOT)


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
            os.path.join(_PROJECT_ROOT, "node_modules", "ffmpeg-static"),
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
