"""产物路径与文件名解析——全项目唯一一处。

为什么单独成文件：`safe_title` 的计算原来散在 5 处，各写各的 `[:100]`；
产物探测又按模板重新拼一遍模式。两边一旦不一致，就会「明明下过却又下一遍」。
三条路径规则集中在这里：

1. 文件名统一为 `{标题前20字}_{BV}`，任何产物都能一眼看出是哪个视频；
2. 订阅产物可按博主名再分一层目录（传 `creator_name`）；
3. 多 P 视频用一个子文件夹汇总（传 `group`）。

第 2、3 条以**参数**形式存在而不是硬编码：不传时行为与旧版完全一致，
探测侧则一律「两种布局都扫」，老文件不会被当成缺失重跑。
"""

from __future__ import annotations

import os
import re
from typing import Any, Optional


def expand_path(path: str) -> str:
    """统一展开 `~` / 环境变量 / 相对路径，并归一化为绝对路径。

    允许配置里写 `D:/xxx` 或 `~/bilibili` 或 `%DATA%/bilibili` 或相对路径，
    避免 Windows 下 JSON 双反斜杠转义带来的手滑。

    全项目唯一实现：`core.config` 与 `core.exe` 都从这里取，
    避免两处展开规则各自漂移，导致「同一份配置、两处理解不同」。
    """
    if not path:
        return path
    path = os.path.expanduser(os.path.expandvars(str(path)))
    if not os.path.isabs(path):
        path = os.path.abspath(os.path.join(os.getcwd(), path))
    return os.path.normpath(path)


# 兼容旧名字（内部私有调用点多，保留别名避免大范围改名）
_expand = expand_path

# 标题在文件名里保留多少个字符（按字符数，不是字节）
TITLE_LIMIT = 20

# 产物种类 → (目录配置键, 数据库列, 命名字段)
KINDS: dict[str, tuple[str, str, str]] = {
    "video": ("download_dir", "download_path", "video"),
    "audio": ("audio_dir", "audio_path", "audio_extracted"),
    "transcript": ("transcript_dir", "transcript_path", "transcript_raw"),
    "summary": ("summary_dir", "summary_path", "summary"),
}

# 与 DEFAULT_FILE_NAMING 保持一致；配置里缺某个键时用这里的兜底
DEFAULT_TEMPLATES: dict[str, str] = {
    "video": "{safe_title}_{bvid}.mp4",
    "audio_extracted": "{safe_title}_{bvid}.mp3",
    "audio_stream": "{safe_title}_{bvid}.{ext}",
    "transcript_raw": "{safe_title}_{bvid}_raw.md",
    "summary": "{safe_title}_{bvid}.md",
}

# 0.7.0 之前的命名。探测时必须一并认，否则升级后老产物会被判成缺失，
# 已有 9 条入库记录会被整批重下重转写。
LEGACY_TEMPLATES: dict[str, tuple[str, ...]] = {
    "video": ("{safe_title}_{bvid}.mp4",),
    "audio": ("{bvid}.mp3", "{safe_title}_{bvid}.{ext}"),
    "transcript": ("{bvid}_raw.md",),
    "summary": ("{safe_title}_{bvid}.md",),
}

# Windows / POSIX 都不接受的文件名字符（含控制换行，避免生成怪文件名）
_ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]')
_WS = re.compile(r"\s+")

# 多 P 视频：所有 P 收进同一个文件夹，文件名用 P 序号。
# 为什么硬编码而不是也走 file_naming：单 P 的模板（如 `{safe_title}_{bvid}.mp4`）
# 套到 P2 上会得到「P1 和 P2 同名」这种必然冲突，多P场景下模板本身没有意义。
#
# 0.7.1：文件名也带标题。原来只叫 `P2.mp4`，一旦文件被拖出文件夹、
# 或在播放器/上传框里只显示文件名，就完全看不出是哪个视频了。
PART_TEMPLATES: dict[str, str] = {
    "video": "{safe_title}_{bvid}_P{page}.mp4",
    "audio": "{safe_title}_{bvid}_P{page}.{ext}",
    "transcript": "{safe_title}_{bvid}_P{page}_raw.md",
    "summary": "{safe_title}_{bvid}_P{page}.md",
}

# 0.7.0 用过的分P命名（只有 P 序号）。探测必须一并认，否则这几天跑出来的
# 分P产物会被判成缺失、整批重下。
LEGACY_PART_TEMPLATES: dict[str, str] = {
    "video": "P{page}.mp4",
    "audio": "P{page}.{ext}",
    "transcript": "P{page}_raw.md",
    "summary": "P{page}.md",
}


def safe_title(text: Any, limit: int = TITLE_LIMIT) -> str:
    """标题 → 可安全用于文件名的片段。

    - 非法字符换下划线，连续空白压成一个空格，去掉首尾空格和结尾的点
      （Windows 上以空格或点结尾的文件名创建会失败）；
    - `limit > 0` 时按**字符**截断（中文一个字算一个），不补省略号——
      省略号会让老文件与新文件的模式匹配变复杂，价值不抵成本。
    """
    s = _ILLEGAL.sub("_", str(text or ""))
    s = _WS.sub(" ", s).strip().rstrip(". ")
    if limit and limit > 0:
        s = s[:limit].strip()
    return s


def safe_dirname(text: Any) -> str:
    """目录名：清洗规则同上，但截断到 `SEASON_LIMIT`（40 字）。

    博主名过长会与深目录（博主层 + 合集层 + 标题_BV 层 + 文件名）叠加，
    顶破 Windows 260 字符路径上限，导致 makedirs / 落盘静默失败。
    """
    return safe_title(text, limit=SEASON_LIMIT)


# 合集目录名的长度上限。合集名经常是「【零基础必看】RAG 如何处理PDF与Word 文档，
# 一个视频彻底讲透，全程干货无废话」这种整句标题，不截断会把路径顶到 Windows
# 的 260 字符上限（博主层 + 合集层 + 标题_BV 层 + 文件名 叠加）。
SEASON_LIMIT = 40


def season_dir_name(text: Any) -> str:
    """合集目录名：清洗同 `safe_dirname`，但截断到 `SEASON_LIMIT`。"""
    return safe_title(text, limit=SEASON_LIMIT)


def render_filename(template: str, bvid: str, safe_title: str = "", ext: str = "",
                    page: Any = "", **extra: Any) -> str:
    """按模板渲染文件名；缺变量时退化为安全默认名（与旧实现一致）。"""
    vars_dict = {"bvid": bvid, "safe_title": safe_title, "ext": ext, "page": page}
    vars_dict.update(extra)
    try:
        return template.format(**vars_dict)
    except (KeyError, IndexError):
        return f"{safe_title}_{bvid}.md" if safe_title else f"{bvid}.md"


def pattern_of(template: str, bvid: str) -> str:
    """把命名模板变成 fnmatch 模式：除 bvid 和 P 序号外全部当通配符。"""
    out = template
    for token in ("{safe_title}", "{ext}", "{creator_name}", "{publish_date}"):
        out = out.replace(token, "*")
    # P 序号按单字符通配：{page} 既可能是 2 也可能是 12，但绝不跨目录分隔符
    out = out.replace("{page}", "*")
    out = out.replace("{bvid}", bvid)
    # 模板里若还有别的占位符，一并视作通配
    while "{" in out and "}" in out:
        start = out.index("{")
        end = out.index("}", start)
        out = out[:start] + "*" + out[end + 1:]
    return out


def dir_key_of(kind: str) -> str:
    return KINDS[kind][0]


def column_of(kind: str) -> str:
    return KINDS[kind][1]


def template_key_of(kind: str) -> str:
    return KINDS[kind][2]


def base_dir(config: dict, kind: str) -> str:
    """配置里该产物的根目录；未配置返回空串。"""
    return str((config or {}).get(dir_key_of(kind)) or "")


def _sub(base: str, name: str) -> str:
    clean = safe_dirname(name)
    return os.path.join(base, clean) if clean else base


def creator_layer_enabled(config: dict) -> bool:
    """产物是否按博主名再分一层（`file_layout.organize_by_creator`，默认开）。

    开关是「一刀切」的：订阅和单独处理都分，不按触发方式区分。
    否则同一个视频会因触发路径不同而落在两个目录里，找文件和探测都变复杂。
    """
    layout = (config or {}).get("file_layout")
    if not isinstance(layout, dict):
        return True
    return bool(layout.get("organize_by_creator", True))


def season_layer_enabled(config: dict) -> bool:
    """产物是否按「合集」名再分一层（`file_layout.organize_by_season`，默认开）。

    与博主层同样的取舍：一刀切。订阅补合集、单独下某个合集视频、在合集里跑分P，
    走的都是同一条目录规则，不会因为触发方式不同而各落一份。
    """
    layout = (config or {}).get("file_layout")
    if not isinstance(layout, dict):
        return True
    return bool(layout.get("organize_by_season", True))


def resolve_dir(config: dict, kind: str, *, creator_name: Optional[str] = None,
                group: Optional[str] = None, season: Optional[str] = None) -> str:
    """产物目录（可能带博主层、合集层与多P汇总层）。

    层次顺序固定为 `<根>/[博主]/[合集]/[多P汇总]/`：
    博主在最外（按人归档），合集其次（一个合集一个文件夹），
    多P汇总在最内（一个视频的所有 P 必须落在同一个文件夹里，
    这一点在合集目录下同样成立）。
    """
    base = base_dir(config, kind)
    if not base:
        return ""
    if creator_name and creator_layer_enabled(config):
        base = _sub(base, creator_name)
    if season and season_layer_enabled(config):
        base = _sub(base, season)
    if group:
        base = _sub(base, group)
    return base


def template_of(config: dict, kind: str, template_key: Optional[str] = None) -> str:
    naming = (config or {}).get("file_naming") or {}
    key = template_key or template_key_of(kind)
    return str(naming.get(key) or "") or DEFAULT_TEMPLATES.get(key, "")


def artifact_path(config: dict, kind: str, bvid: str, title: Any = "", *,
                  ext: str = "", page: Any = "", publish_date: str = "",
                  creator_name: Optional[str] = None, group: Optional[str] = None,
                  season: Optional[str] = None,
                  template_key: Optional[str] = None) -> str:
    """算出一个产物应写到哪：目录 + 文件名。目录没配置/建不出来时返回空串。

    标题为空时不生成 `_BV1xx.mp4` 这种残名，而是退化成 `BV1xx.mp4`：
    拿不到标题属于接口异常，退化后至少还能被探测规则认出来。

    **会顺手把父目录建好**。产物现在可能落在 `博主/合集/标题_BV/` 这些
    本来不存在的层级里，而 ffmpeg 和 open() 都不会自己建目录——漏了就会静默失败
    （临时文件留下了、成品没生成），排查起来极其费时。
    """
    directory = resolve_dir(config, kind, creator_name=creator_name, group=group,
                            season=season)
    if not directory:
        return ""
    template = template_of(config, kind, template_key)
    if not template:
        return ""
    clean = safe_title(title)
    if not clean:
        template = template.replace("{safe_title}_", "").replace("{safe_title}", "")
    filename = render_filename(template, bvid=bvid, safe_title=clean, ext=ext, page=page,
                               creator_name=creator_name or "", publish_date=publish_date)
    path = os.path.join(directory, filename)
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        print(f"[路径告警] 创建目录失败: {directory}（{exc}）")
        return ""
    if len(path) > 255:
        print(f"[路径告警] 完整路径长度 {len(path)} 超过 255，可能顶破 Windows 260 上限: {path}")
    return path


def pattern_candidates(config: dict, kind: str, bvid: str) -> list[str]:
    """探测用的全部模式：当前模板 + 历史模板（含直接用音频流下载的那种）。"""
    patterns: list[str] = []
    for template in (template_of(config, kind),
                     *LEGACY_TEMPLATES.get(kind, ())):
        if template:
            pattern = pattern_of(template, bvid)
            if pattern not in patterns:
                patterns.append(pattern)
    if kind == "audio":
        naming = (config or {}).get("file_naming") or {}
        stream = str(naming.get("audio_stream") or "")
        if stream:
            pattern = pattern_of(stream, bvid)
            if pattern not in patterns:
                patterns.append(pattern)
    return patterns


# ==================== 多 P ====================


def part_group(title: Any, bvid: str) -> str:
    """多 P 汇总文件夹名：`{标题前20字}_{BV}`（拿不到标题时退化为纯 BV 号）。"""
    clean = safe_title(title)
    return f"{clean}_{bvid}" if clean else bvid


def part_path(config: dict, kind: str, bvid: str, title: Any, page: int, *,
              ext: str = "", creator_name: Optional[str] = None,
              season: Optional[str] = None) -> str:
    """第 `page` P 的产物路径：`<根>/[博主]/[合集]/{标题20}_{BV}/{标题20}_{BV}_P{n}.<ext>`。

    多 P 的目录层级与单 P 一致（都受 organize_by_creator / organize_by_season 控制），
    所以同一个多 P 视频无论单独处理、在博主目录下、还是在某个合集里，结构完全相同。

    文件名同时带标题与 P 序号：把文件单独拎出来、或在只显示文件名的界面里，
    也能立刻认出是「哪个视频的第几 P」。
    """
    if kind not in PART_TEMPLATES:
        raise ValueError(f"未知产物类型: {kind}")
    directory = resolve_dir(config, kind, creator_name=creator_name, season=season,
                            group=part_group(title, bvid))
    if not directory:
        return ""
    clean = safe_title(title)
    template = PART_TEMPLATES[kind]
    if not clean:
        template = template.replace("{safe_title}_", "").replace("{safe_title}", "")
    filename = render_filename(template, bvid=bvid, safe_title=clean, ext=ext or "mp3",
                               page=page)
    path = os.path.join(directory, filename)
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        print(f"[路径告警] 创建目录失败: {directory}（{exc}）")
        return ""
    if len(path) > 255:
        print(f"[路径告警] 完整路径长度 {len(path)} 超过 255，可能顶破 Windows 260 上限: {path}")
    return path


def part_patterns(kind: str, page: int, bvid: str = "") -> list[str]:
    """探测第 `page` P 用的模式：当前命名 + 0.7.0 的纯 `P{n}` 命名。

    老命名必须一并认，否则前几天跑出来的分P产物会被判成缺失、整批重下。
    """
    if kind not in PART_TEMPLATES:
        return []
    patterns: list[str] = []
    for template in (PART_TEMPLATES[kind], LEGACY_PART_TEMPLATES[kind]):
        text = template.replace("{page}", str(page))
        pattern = pattern_of(text, bvid) if bvid else text.replace("{ext}", "*")
        if pattern not in patterns:
            patterns.append(pattern)
    return patterns
