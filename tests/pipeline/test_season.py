"""合集（播放合集）支持测试。

三条需求与对应断言：
1. **能下载整个合集**：链接识别、合集列表分页、逐视频走同一条流水线；
2. **产物按合集分文件夹**：`<博主>/<合集名>/<标题_BV>`，且开关可关；
3. **订阅发现合集就整包补齐**：新视频属于合集时，把合集里没处理过的都补进来。

这里全部离线：接口、详情、入库都用替身，只验逻辑。
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.paths import PART_TEMPLATES, artifact_path, part_path, season_dir_name
from core.pipeline import Pipeline, TaskSpec
from core.store import ArtifactProbe, needs_season_metadata, update_video

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402

BVID = "BV1xx411c7mD"
TITLE = "合集内的一个视频标题"
SEASON = "【从零开始的 AI 学习】"
SEASON_ID = "8719249"
UID = "312249633"


def make_config(root: Path, *, season_layer: bool = True) -> dict:
    dirs = {k: str(root / k) for k in ("downloads", "audio", "transcripts", "summaries")}
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    db = str(root / "t.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE videos (
            bvid TEXT PRIMARY KEY, title TEXT, uid TEXT, description TEXT,
            publish_time TEXT, duration INTEGER, view_count INTEGER,
            download_path TEXT, audio_path TEXT, transcript_path TEXT, summary_path TEXT,
            status TEXT DEFAULT 'pending', processing_type TEXT DEFAULT 'none',
            subtitle_source TEXT DEFAULT 'none', season_id TEXT, season_title TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP);
        CREATE TABLE video_parts (
            bvid TEXT NOT NULL, page INTEGER NOT NULL, cid TEXT, title TEXT,
            download_path TEXT, audio_path TEXT, transcript_path TEXT, summary_path TEXT,
            subtitle_source TEXT DEFAULT 'none', processing_type TEXT DEFAULT 'none',
            status TEXT DEFAULT 'pending', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP, PRIMARY KEY (bvid, page));
        CREATE TABLE processing_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT NOT NULL, uid TEXT,
            status TEXT DEFAULT 'pending', priority INTEGER DEFAULT 0, mode TEXT);
        CREATE TABLE knowledge_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT, content_type TEXT,
            content TEXT, embedding BLOB, page INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        """
    )
    conn.commit()
    conn.close()
    return {
        "data_root": str(root),
        "download_dir": dirs["downloads"],
        "audio_dir": dirs["audio"],
        "transcript_dir": dirs["transcripts"],
        "summary_dir": dirs["summaries"],
        "database_path": db,
        "keep_video": True,
        "download_delay": 0,
        "check_creator_interval": 0,
        "file_naming": dict(bkb.DEFAULT_FILE_NAMING),
        "file_layout": {"organize_by_creator": True, "organize_by_season": season_layer},
    }


# ==================== 合集名 ====================


@pytest.mark.parametrize("raw,expected", [
    ("合集·【从零开始的 AI 学习】", "【从零开始的 AI 学习】"),
    ("合集:模型测评", "模型测评"),
    ("合集：模型测评", "模型测评"),
    ("系列·Dify实战", "Dify实战"),
    ("【从零开始的 AI 学习】", "【从零开始的 AI 学习】"),
    ("", ""),
])
def test_strip_season_prefix(raw, expected):
    assert bkb._strip_season_prefix(raw) == expected


def test_norm_season_parses_fields():
    raw = {"id": 8719249, "title": "合集·模型测评", "mid": 312249633, "ep_count": 29,
           "sections": [{"title": "第一季", "episodes": []}]}
    got = bkb._norm_season(raw)
    assert got == {"season_id": "8719249", "title": "模型测评", "mid": "312249633",
                   "section": "第一季", "ep_count": 29}


@pytest.mark.parametrize("raw", [None, {}, {"title": "没有 id 的合集"}])
def test_norm_season_returns_none_without_id(raw):
    assert bkb._norm_season(raw) is None


def test_season_dir_name_is_truncated():
    """合集名常是整句标题，不做长度上限会把 Windows 路径顶爆。"""
    long_name = "【零基础必看】RAG 如何处理PDF与Word 文档，一个视频彻底讲透，全程干货无废话"
    got = season_dir_name(long_name)
    assert len(got) <= 40, got
    assert got == long_name[:40]


# ==================== 链接识别 ====================


@pytest.mark.parametrize("url,kind,value", [
    ("https://space.bilibili.com/312249633/channel/collectiondetail?sid=8719249",
     "season", "8719249"),
    ("https://www.bilibili.com/list/312249633?sid=8719249&spm_id_from=333.999",
     "season", "8719249"),
    ("https://www.bilibili.com/medialist/play/312249633"
     "?business=space_collection&business_id=8719249", "season", "8719249"),
    # 新版「合集和列表」页：sid 在路径里，没有 query（实测 8407167 是真实 season_id）
    ("https://space.bilibili.com/28321599/lists/8407167", "season", "8407167"),
    ("https://space.bilibili.com/28321599/lists/8407167?spm_id_from=333.999",
     "season", "8407167"),
    ("https://www.bilibili.com/video/BV1xx411c7mD", "video", "BV1xx411c7mD"),
    ("BV1xx411c7mD", "video", "BV1xx411c7mD"),
    ("https://space.bilibili.com/312249633", "creator", "312249633"),
    ("312249633", "creator", "312249633"),
])
def test_parse_url_recognises_season_and_keeps_old_forms(url, kind, value):
    stub = object()
    parse = bkb.BilibiliKnowledgeBase.parse_bilibili_url.__get__(stub)
    assert parse(url) == (kind, value)


def test_parse_url_ignores_sid_without_collection_path():
    """普通视频链接带 ?sid= 不能当成合集（B 站会带一堆无关参数）。"""
    parse = bkb.BilibiliKnowledgeBase.parse_bilibili_url.__get__(object())
    assert parse("https://www.bilibili.com/video/BV1xx411c7mD?sid=123&p=2") == (
        "video", "BV1xx411c7mD")


# ==================== 合集列表 ====================


class SeasonKB:
    """只实现合集列表取数的替身（分页由真实实现驱动）。"""

    def __init__(self, pages: dict, config: dict | None = None):
        self.config = config or {}
        self._pages = pages
        self.calls = []

    def _season_list_page(self, season_id, page_num=1, page_size=30):  # noqa: ANN001
        self.calls.append((season_id, page_num))
        return self._pages.get(page_num)


def _archives(prefix: str, count: int, start: int = 0):
    return [{"bvid": f"{prefix}{i:02d}", "title": f"第{i}个", "pubdate": 1700000000 + i,
             "duration": 60, "stat": {"view": 10}} for i in range(start, start + count)]


def test_get_season_videos_pages_through_all():
    kb = SeasonKB({
        1: {"meta": {"total": 5, "name": SEASON}, "archives": _archives("BV", 3)},
        2: {"meta": {"total": 5, "name": SEASON}, "archives": _archives("BV", 2, 3)},
    })
    get = bkb.BilibiliKnowledgeBase.get_season_videos.__get__(kb)
    videos = get(SEASON_ID)
    assert [v["bvid"] for v in videos] == [f"BV{i:02d}" for i in range(5)]
    assert isinstance(videos[0]["publish_time"], datetime)
    assert kb.calls == [(SEASON_ID, 1), (SEASON_ID, 2)]


def test_get_season_videos_respects_limit_and_caches():
    kb = SeasonKB({1: {"meta": {"total": 5}, "archives": _archives("BV", 3)}})
    get = bkb.BilibiliKnowledgeBase.get_season_videos.__get__(kb)
    assert len(get(SEASON_ID, limit=2)) == 2
    kb.calls.clear()
    assert len(get(SEASON_ID, limit=2)) == 2
    assert kb.calls == [], "同一次运行内重复问合集应命中缓存"


def test_get_season_videos_stops_when_interface_returns_nothing():
    kb = SeasonKB({1: {"meta": {"total": 9}, "archives": _archives("BV", 1)}})
    get = bkb.BilibiliKnowledgeBase.get_season_videos.__get__(kb)
    assert len(get(SEASON_ID)) == 1, "空页必须停，不能无限翻页"


def test_get_season_videos_dedupes_bvid():
    kb = SeasonKB({
        1: {"meta": {"total": 2}, "archives": _archives("BV", 2)},
        2: {"meta": {"total": 2}, "archives": _archives("BV", 2)},  # 接口偶发重复
    })
    get = bkb.BilibiliKnowledgeBase.get_season_videos.__get__(kb)
    assert len(get(SEASON_ID)) == 2


# ==================== 目录分层 ====================


def test_artifact_goes_into_season_folder(tmp_path):
    cfg = make_config(tmp_path)
    path = artifact_path(cfg, "video", BVID, TITLE, ext="mp4",
                         creator_name="某UP主", season=SEASON)
    assert Path(path).parts[-3:] == ("某UP主", SEASON, f"{TITLE}_{BVID}.mp4"), path


def test_season_layer_can_be_switched_off(tmp_path):
    cfg = make_config(tmp_path, season_layer=False)
    path = artifact_path(cfg, "video", BVID, TITLE, ext="mp4",
                         creator_name="某UP主", season=SEASON)
    assert SEASON not in Path(path).parts
    assert Path(path).parts[-1] == f"{TITLE}_{BVID}.mp4"


def test_part_path_nests_season_outside_video_group(tmp_path):
    cfg = make_config(tmp_path)
    path = part_path(cfg, "transcript", BVID, TITLE, 2,
                     creator_name="某UP主", season=SEASON)
    assert Path(path).parts[-3:-1] == (SEASON, f"{TITLE}_{BVID}"), path
    assert "某UP主" in Path(path).parts
    assert Path(path).name == PART_TEMPLATES["transcript"].replace(
        "{safe_title}", TITLE).replace("{bvid}", BVID).replace("{page}", "2")


def test_probe_finds_artifact_under_season_folder(tmp_path):
    """老文件平铺、新文件进合集目录，探测都必须命中（否则会重下）。"""
    cfg = make_config(tmp_path)
    nested = artifact_path(cfg, "transcript", BVID, TITLE, creator_name="某UP主",
                           season=SEASON)
    Path(nested).parent.mkdir(parents=True, exist_ok=True)
    Path(nested).write_text("x", encoding="utf-8")
    assert ArtifactProbe(cfg).probe("transcript", BVID) == nested


# ==================== 订阅：整包补齐 ====================


class FillKB:
    """订阅补齐逻辑的替身：只需 _meta_of + get_season_videos + 库。"""

    def __init__(self, config, season_of: dict, members: list):
        self.config = config
        self._season_of_map = season_of
        self._members = members

    def _meta_of(self, bvid):  # noqa: ANN001
        sid = self._season_of_map.get(bvid)
        return {"season": {"season_id": sid, "title": SEASON} if sid else None}

    def get_season_videos(self, season_id, limit=0):  # noqa: ANN001
        return [dict(m) for m in self._members]


def _fill_kb(config, season_of, members):
    kb = FillKB(config, season_of, members)
    kb._season_fill_candidates = bkb.BilibiliKnowledgeBase._season_fill_candidates.__get__(kb)
    return kb


def test_fill_returns_rest_of_season(tmp_path):
    cfg = make_config(tmp_path)
    members = [{"bvid": f"BV{i:02d}", "title": f"第{i}个"} for i in range(4)]
    kb = _fill_kb(cfg, {"BV00": SEASON_ID}, members)

    got = kb._season_fill_candidates([{"bvid": "BV00", "title": "第0个"}], UID)
    assert [v["bvid"] for v in got] == ["BV01", "BV02", "BV03"]
    assert got[0]["season_id"] == SEASON_ID
    assert got[0]["uid"] == UID


def test_fill_skips_videos_already_in_queue(tmp_path):
    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO processing_jobs (bvid, status) VALUES ('BV02', 'completed')")
    conn.commit()
    conn.close()

    members = [{"bvid": f"BV{i:02d}", "title": ""} for i in range(4)]
    kb = _fill_kb(cfg, {"BV00": SEASON_ID}, members)
    got = kb._season_fill_candidates([{"bvid": "BV00"}], UID)
    assert "BV02" not in [v["bvid"] for v in got]
    assert len(got) == 2


def test_fill_dedupes_across_multiple_new_videos_of_same_season(tmp_path):
    cfg = make_config(tmp_path)
    members = [{"bvid": f"BV{i:02d}", "title": ""} for i in range(5)]
    kb = _fill_kb(cfg, {"BV00": SEASON_ID, "BV01": SEASON_ID}, members)
    got = kb._season_fill_candidates([{"bvid": "BV00"}, {"bvid": "BV01"}], UID)
    assert [v["bvid"] for v in got] == ["BV02", "BV03", "BV04"]


def test_no_season_means_nothing_to_fill(tmp_path):
    cfg = make_config(tmp_path)
    kb = _fill_kb(cfg, {}, [])
    assert kb._season_fill_candidates([{"bvid": "BV00"}], UID) == []


# ==================== 记录合集归属 ====================


def test_enrich_metadata_writes_season(tmp_path):
    cfg = make_config(tmp_path)

    class KB:
        config = cfg

        def get_video_info(self, bvid):  # noqa: ANN001
            return {"bvid": bvid, "title": TITLE, "uid": UID, "creator_name": "某UP主",
                    "duration": 60, "view_count": 1,
                    "season": {"season_id": SEASON_ID, "title": SEASON}}

    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO videos (bvid) VALUES (?)", (BVID,))
    conn.commit()
    conn.close()

    pipe = Pipeline(KB(), fetch=lambda *a, **k: None, probe=ArtifactProbe(cfg))
    pipe._enrich_metadata(BVID)

    conn = sqlite3.connect(cfg["database_path"])
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT season_id, season_title, title FROM videos WHERE bvid=?",
                       (BVID,)).fetchone()
    conn.close()
    assert row["season_id"] == SEASON_ID and row["season_title"] == SEASON
    assert row["title"] == TITLE


def test_needs_season_metadata_distinguishes_none_from_no_season(tmp_path):
    """查过没有合集要写空串，不能一直当"没查过"，否则每次都多打一次接口。"""
    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO videos (bvid) VALUES (?)", (BVID,))
    conn.commit()
    conn.close()
    assert needs_season_metadata(cfg, BVID) is True

    update_video(cfg, BVID, season_id="", season_title="")
    assert needs_season_metadata(cfg, BVID) is False


def test_season_of_prefers_database(tmp_path):
    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO videos (bvid) VALUES (?)", (BVID,))
    conn.commit()
    conn.close()
    update_video(cfg, BVID, season_title=SEASON)

    class KB:
        config = cfg

        def _meta_of(self, bvid):  # noqa: ANN001, ARG002
            raise AssertionError("库里有合集名时不该再问接口")

    kb = KB()
    kb._season_of = bkb.BilibiliKnowledgeBase._season_of.__get__(kb)
    assert kb._season_of(BVID) == SEASON


# ==================== 逐视频处理整个合集 ====================


class SeasonRunner:
    def __init__(self, config, members, fail_on=None, needs_user_on=None):
        self.config = config
        self._last_season_result = None
        self._last_pipeline_result = None
        self.processed = []
        self._members = members
        self._fail_on = fail_on
        self._needs_user_on = needs_user_on

    def get_season_info(self, season_id):  # noqa: ANN001
        return {"season_id": season_id, "title": SEASON, "total": len(self._members)}

    def get_season_videos(self, season_id, limit=0):  # noqa: ANN001
        return self._members if not limit else self._members[:limit]

    def process_single_video(self, bvid, keep_video=None, stream_type="video",
                             process_mode=None, pages=None):  # noqa: ANN001
        self.processed.append(bvid)
        ok = bvid != self._fail_on
        needs_user = bvid == self._needs_user_on
        r = SimpleNamespace(
            title=f"标题{bvid}", processing_type="subtitle_only",
            error_code="cookie_expired" if needs_user else "",
            needs_user=needs_user,
        )
        self._last_pipeline_result = r
        return ok


def _runner(config, members, **kwargs):
    kb = SeasonRunner(config, members, **kwargs)
    kb.process_season = bkb.BilibiliKnowledgeBase.process_season.__get__(kb)
    return kb


def test_process_season_runs_every_video(tmp_path):
    cfg = make_config(tmp_path)
    members = [{"bvid": f"BV{i:02d}", "title": ""} for i in range(3)]
    kb = _runner(cfg, members)
    assert kb.process_season(SEASON_ID) is True
    assert kb.processed == ["BV00", "BV01", "BV02"]
    assert kb._last_season_result["success"] == 3
    assert kb._last_season_result["title"] == SEASON


def test_process_season_stops_on_needs_user(tmp_path):
    cfg = make_config(tmp_path)
    members = [{"bvid": f"BV{i:02d}", "title": ""} for i in range(4)]
    kb = _runner(cfg, members, needs_user_on="BV01")
    ok = kb.process_season(SEASON_ID)
    assert ok is False
    assert kb.processed == ["BV00", "BV01"], "Cookie 失效后不该继续打接口"
    assert kb._last_season_result["skipped"] == 2


def test_process_season_reports_partial_failure(tmp_path):
    cfg = make_config(tmp_path)
    members = [{"bvid": f"BV{i:02d}", "title": ""} for i in range(3)]
    kb = _runner(cfg, members, fail_on="BV01")
    assert kb.process_season(SEASON_ID) is False
    assert kb._last_season_result["failed"] == 1


def test_process_season_honours_limit(tmp_path):
    cfg = make_config(tmp_path)
    members = [{"bvid": f"BV{i:02d}", "title": ""} for i in range(5)]
    kb = _runner(cfg, members)
    kb.process_season(SEASON_ID, limit=2)
    assert kb.processed == ["BV00", "BV01"]


def test_process_season_with_empty_result_does_not_crash(tmp_path):
    cfg = make_config(tmp_path)
    kb = _runner(cfg, [])
    assert kb.process_season(SEASON_ID) is False
    assert kb._last_season_result["total"] == 0


# ==================== 字幕归档也要进合集目录 ====================


def test_archive_subtitle_lands_in_season_folder(tmp_path):
    """字幕归档的路径是 core 自己拼的，必须也带合集层。

    这是实测踩到的真 bug：下载/总结进了合集目录，字幕却留在博主目录下，
    同一个视频的四类产物分了家。
    """
    from core.engine_bridge import SubtitleOutcome

    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO videos (bvid) VALUES (?)", (BVID,))
    conn.commit()
    conn.close()
    update_video(cfg, BVID, title=TITLE, season_id=SEASON_ID, season_title=SEASON)

    source = tmp_path / "engine_out.md"
    source.write_text("字幕内容", encoding="utf-8")

    class KB:
        config = cfg

        def get_video_info(self, bvid):  # noqa: ANN001
            return {"bvid": bvid, "title": TITLE, "creator_name": "某UP主"}

    pipe = Pipeline(KB(), fetch=lambda *a, **k: None, probe=ArtifactProbe(cfg))
    target = pipe._archive_subtitle(
        BVID, SubtitleOutcome(success=True, files={"markdown": str(source)}))

    assert target, "归档失败"
    parts = Path(target).parts
    assert SEASON in parts, parts
    assert Path(target).name == f"{TITLE}_{BVID}_raw.md"
    assert Path(target).is_file()


# ==================== 合集级 JSON 契约 ====================


def test_process_one_season_payload(tmp_path):
    cfg = make_config(tmp_path)

    class Args:
        pages = None
        limit = None
        stream_type = "video"

    class KB:
        config = cfg
        _last_season_result = None

        def process_season(self, season_id, keep_video=None, stream_type="video",
                           process_mode=None, pages=None, limit=0):  # noqa: ANN001
            self._last_season_result = {
                "season_id": season_id, "title": SEASON, "total": 2, "processed": 2,
                "success": 1, "failed": 1, "videos": [
                    {"bvid": "BV01", "title": "a", "status": "success"},
                    {"bvid": "BV02", "title": "b", "status": "failed",
                     "error_code": "subtitle_error"},
                ],
            }
            return False

    payload = bkb._process_one_season(cfg, KB(), Args(), "https://x", SEASON_ID,
                                      "subtitle", True)
    assert payload["input_type"] == "season"
    assert payload["season_id"] == SEASON_ID
    assert payload["title"] == SEASON
    assert payload["success_count"] == 1 and payload["failed_count"] == 1
    assert payload["status"] == "partial", "部分成功不能报 success"
    assert payload["videos"][1]["error_code"] == "subtitle_error"


def test_process_one_season_no_limit_means_all(tmp_path):
    """没传 --limit 时必须处理整个合集，不能被博主的默认 20 截断。"""
    cfg = make_config(tmp_path)
    seen = {}

    class Args:
        pages = None
        limit = None
        stream_type = "video"

    class KB:
        config = cfg
        _last_season_result = None

        def process_season(self, season_id, keep_video=None, stream_type="video",
                           process_mode=None, pages=None, limit=0):  # noqa: ANN001
            seen["limit"] = limit
            self._last_season_result = {"title": "", "total": 0, "processed": 0,
                                        "success": 0, "failed": 0, "videos": []}
            return False

    bkb._process_one_season(cfg, KB(), Args(), "https://x", SEASON_ID, "subtitle", True)
    assert seen["limit"] == 0


# ==================== 字幕归档也要进合集目录 ====================


def test_archive_subtitle_lands_in_season_folder(tmp_path):
    """字幕归档的路径是 core 自己拼的，必须也带合集层。

    这是实测踩到的真 bug：下载/总结进了合集目录，字幕却留在博主目录下，
    同一个视频的四类产物分了家。
    """
    from core.engine_bridge import SubtitleOutcome

    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO videos (bvid) VALUES (?)", (BVID,))
    conn.commit()
    conn.close()
    update_video(cfg, BVID, title=TITLE, season_id=SEASON_ID, season_title=SEASON)

    source = tmp_path / "engine_out.md"
    source.write_text("字幕内容", encoding="utf-8")

    class KB:
        config = cfg

        def get_video_info(self, bvid):  # noqa: ANN001
            return {"bvid": bvid, "title": TITLE, "creator_name": "某UP主"}

    pipe = Pipeline(KB(), fetch=lambda *a, **k: None, probe=ArtifactProbe(cfg))
    target = pipe._archive_subtitle(
        BVID, SubtitleOutcome(success=True, files={"markdown": str(source)}))

    assert target, "归档失败"
    parts = Path(target).parts
    assert SEASON in parts, parts
    assert Path(target).name == f"{TITLE}_{BVID}_raw.md"
    assert Path(target).is_file()


# ==================== 合集级 JSON 契约 ====================


def test_process_one_season_payload(tmp_path):
    cfg = make_config(tmp_path)

    class Args:
        pages = None
        limit = None
        stream_type = "video"

    class KB:
        config = cfg
        _last_season_result = None

        def process_season(self, season_id, keep_video=None, stream_type="video",
                           process_mode=None, pages=None, limit=0):  # noqa: ANN001
            self._last_season_result = {
                "season_id": season_id, "title": SEASON, "total": 2, "processed": 2,
                "success": 1, "failed": 1, "videos": [
                    {"bvid": "BV01", "title": "a", "status": "success"},
                    {"bvid": "BV02", "title": "b", "status": "failed",
                     "error_code": "subtitle_error"},
                ],
            }
            return False

    payload = bkb._process_one_season(cfg, KB(), Args(), "https://x", SEASON_ID,
                                      "subtitle", True)
    assert payload["input_type"] == "season"
    assert payload["season_id"] == SEASON_ID
    assert payload["title"] == SEASON
    assert payload["success_count"] == 1 and payload["failed_count"] == 1
    assert payload["status"] == "partial", "部分成功不能报 success"
    assert payload["videos"][1]["error_code"] == "subtitle_error"


def test_process_one_season_no_limit_means_all(tmp_path):
    """没传 --limit 时必须处理整个合集，不能被博主的默认 20 截断。"""
    cfg = make_config(tmp_path)
    seen = {}

    class Args:
        pages = None
        limit = None
        stream_type = "video"

    class KB:
        config = cfg
        _last_season_result = None

        def process_season(self, season_id, keep_video=None, stream_type="video",
                           process_mode=None, pages=None, limit=0):  # noqa: ANN001
            seen["limit"] = limit
            self._last_season_result = {"title": "", "total": 0, "processed": 0,
                                        "success": 0, "failed": 0, "videos": []}
            return False

    bkb._process_one_season(cfg, KB(), Args(), "https://x", SEASON_ID, "subtitle", True)
    assert seen["limit"] == 0
