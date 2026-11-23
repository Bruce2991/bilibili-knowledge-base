"""五步流水线：字幕 → 媒体 → 转写 → 总结 → 入库。

对外只暴露 3 种业务方式（与用户确认一致）：
    ① subtitle  只取字幕       → 步骤 [1,2,3]（官方字幕优先，Whisper 兜底；不总结不入库）
    ② video     只下视频       → 步骤 [2]
    ③ full      字幕 + 总结    → 步骤 [1,2,3,4,5]（默认）

内部规则只有一条：**先查产物在不在，在就跳过**（ArtifactProbe 负责判定）。
因此同一视频可按任意顺序多次执行，只补缺的部分，不重复下载、不重复转写、不重复调 LLM。

失败分流（用户确认）：
- cookie_expired / rate_limited → 抛 NeedsUserDecision，任务置 needs_user，**不转 Whisper**
- no_subtitle / subtitle_empty / 校验失败 → 静默降级到 Whisper
- video_not_found → 直接失败（转写也无意义）
- requires_review → 采用字幕，标记后交给用户确认
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .engine_bridge import (
    FATAL_CODES,
    NEEDS_USER_CODES,
    SubtitleOutcome,
    fetch_subtitle as _default_fetch,
)
from .paths import artifact_path, part_path
from .store import (
    ArtifactProbe,
    ensure_part_row,
    has_knowledge_entry,
    infer_processing_type,
    needs_metadata,
    needs_season_metadata,
    season_dir_for,
    sync_video_status,
    update_part,
    update_video,
)

# 业务方式 → 需要执行的步骤编号
MODE_STEPS: dict[str, tuple[int, ...]] = {
    "subtitle": (1, 2, 3),
    "video": (2,),
    "full": (1, 2, 3, 4, 5),
}

STEP_NAMES = {
    1: "字幕",
    2: "媒体",
    3: "转写",
    4: "总结",
    5: "入库",
}

# 旧 process_mode 值 → 新方式（旧库里 subtitle_only 语义是反的，这里一次性纠正）
LEGACY_MODE_MAP = {
    None: "full",
    "": "full",
    "full": "full",
    "download_only": "video",
    "subtitle_only": "subtitle",
}


def normalize_mode(value: Optional[str], *, strict: bool = False) -> str:
    """把「历史 process_mode」或「新方式名」统一成新方式名。

    为什么要容错两层：合并后新代码往库里写的是 subtitle/video/full，
    但老行里可能还是 download_only/subtitle_only。若只查旧映射表，
    传进来的 `subtitle` 会落到默认值 `full`——静默把「只取字幕」升级成
    「下载+转写+总结+入库」，这是最不该发生的一类错误。
    """
    if value is None or value == "":
        return "full"
    key = str(value).strip().lower()
    if key in MODE_STEPS:
        return key
    if key in LEGACY_MODE_MAP:
        return LEGACY_MODE_MAP[key]
    if strict:
        raise ValueError(f"未知处理方式: {value}；可选 {sorted(MODE_STEPS)}")
    return "full"


# 步骤失败 → 机器可读错误码（供 CLI / 任务队列落库，不要只留在人读的 detail 里）
STEP_ERROR_CODES = {
    1: "subtitle_error",
    2: "media_error",
    3: "transcribe_error",
    4: "summary_error",
    5: "index_error",
}


def _mark_failed(result: "TaskResult", record: "StepRecord", step: int) -> None:
    """把步骤失败翻译成结果级 error_code / message。

    之前媒体、转写、总结失败只往 StepRecord.detail 写中文，error_code 一直是空的，
    调用方拿不到可判定的原因。这里统一补齐，且不覆盖已有的更精确错误码。
    """
    if not result.error_code:
        result.error_code = record.code or STEP_ERROR_CODES.get(step, "error")
    if not result.message:
        result.message = record.detail or f"步骤 {record.name} 失败"


class NeedsUserDecision(Exception):
    """需要用户决策才能继续（Cookie 过期 / 限流）。携带稳定错误码。"""

    def __init__(self, code: str, message: str = "", hint: str = ""):
        self.code = code
        self.hint = hint or _default_hint(code)
        super().__init__(message or self.hint)


def _default_hint(code: str) -> str:
    if code == "cookie_expired":
        return "Cookie 已失效：请更新 cookies_file 后重试；或明确指示用无 Cookie 方式继续（--allow-guest）"
    if code == "rate_limited":
        return "触发 B 站限流（412/429）：请稍后重试，或调大请求间隔"
    return "需要人工介入后继续"


@dataclass
class TaskSpec:
    bvid: str
    mode: str = "full"
    stream_type: str = "video"          # video | audio（仅决定媒体步骤取什么）
    keep_video: Optional[bool] = None
    output_root: Optional[str] = None
    # 多 P：None = 不分 P（单 P 视频，落库进 videos）；
    # 1..N = 该视频的第几 P（每 P 一行 video_parts，产物收进同一个汇总文件夹）
    page: Optional[int] = None

    @classmethod
    def from_legacy(cls, bvid: str, process_mode: Optional[str] = None, **kwargs: Any) -> "TaskSpec":
        return cls(bvid=bvid, mode=normalize_mode(process_mode), **kwargs)


@dataclass
class StepRecord:
    step: int
    name: str
    status: str            # done | skipped | fallback | failed
    detail: str = ""
    code: str = ""         # 精确错误码（有则优先于步骤级的默认码）

    def __str__(self) -> str:
        return f"[{self.step}]{self.name}:{self.status}" + (f"({self.detail})" if self.detail else "")


@dataclass
class TaskResult:
    bvid: str
    mode: str
    ok: bool
    title: str = ""
    part_title: str = ""      # 分P 自己的标题（P3 讲什么）；单 P 视频为空
    page: Optional[int] = None
    steps: list[StepRecord] = field(default_factory=list)
    processing_type: str = "none"
    subtitle_source: str = "none"
    needs_user: bool = False
    error_code: str = ""
    message: str = ""
    requires_review: bool = False
    review_reasons: list[str] = field(default_factory=list)
    artifacts: dict[str, Optional[str]] = field(default_factory=dict)

    def step(self, number: int) -> Optional[StepRecord]:
        for record in self.steps:
            if record.step == number:
                return record
        return None

    def failed_steps(self) -> list[StepRecord]:
        return [s for s in self.steps if s.status == "failed"]

    def summary_line(self) -> str:
        parts = " ".join(str(s) for s in self.steps)
        flag = ""
        if self.needs_user:
            flag = f" [需要你决定: {self.error_code}]"
        elif self.requires_review:
            flag = " [字幕待人工确认]"
        # 标题在前、BV 在后：只看日志也要能认出是哪个视频，
        # 而不能是一串需要复制出去查的 BV 号。
        name = f"{self.title} {self.bvid}" if self.title else self.bvid
        if self.page is not None:
            name = f"{name} P{self.page}"
            if self.part_title:
                # 顺带打出这一 P 的标题：日志里 "P7" 本身不含信息量，
                # 事后回看时根本想不起第 7 集讲了什么。
                name = f"{name}({self.part_title})"
        return f"{name} mode={self.mode} ok={self.ok} type={self.processing_type}{flag} | {parts}"


class Pipeline:
    """编排器。能力（下载/转写/LLM）由传入的 `kb` 提供，本类只做判定与串联。

    参数：
        kb:    主脚本的 BilibiliKnowledgeBase 实例（或用同形接口的替身，便于测试）
        fetch: 取字幕的函数，签名 (bvid, cfg, save_dir) -> SubtitleOutcome，默认走内嵌引擎
        probe: 产物探测器，默认按配置构造
    """

    def __init__(
        self,
        kb: Any,
        *,
        fetch: Optional[Callable[[str, dict, str], SubtitleOutcome]] = None,
        probe: Optional[ArtifactProbe] = None,
    ):
        self.kb = kb
        self.cfg: dict = getattr(kb, "config", {}) or {}
        self.probe = probe or ArtifactProbe(self.cfg)
        self._fetch = fetch or _default_fetch

    # ==================== 入口 ====================

    def run(self, spec: TaskSpec) -> TaskResult:
        if spec.mode not in MODE_STEPS:
            raise ValueError(f"未知处理方式: {spec.mode}；可选 {sorted(MODE_STEPS)}")

        steps = MODE_STEPS[spec.mode]
        keep_video = spec.keep_video if spec.keep_video is not None else bool(self.cfg.get("keep_video", True))

        page = spec.page
        result = TaskResult(bvid=spec.bvid, mode=spec.mode, ok=True, page=page)
        self._ensure_row(spec.bvid)
        if page is not None:
            # 建行时就把「这是哪一 P」记下来：只写 P 序号的话，
            # 事后看数据库完全无法分辨 P3 是哪一集，只能再联网查一次。
            meta = self._part_meta(spec.bvid, page)
            ensure_part_row(self.cfg, spec.bvid, page, **meta)
            if meta:
                update_part(self.cfg, spec.bvid, page, **meta)
            if meta.get("title"):
                result.part_title = str(meta["title"])

        transcript: Optional[str] = None
        video_path: Optional[str] = None
        source = "none"

        try:
            # ---- ① 字幕 ----
            if 1 in steps:
                record, transcript, outcome = self._step_subtitle(spec.bvid, page)
                result.steps.append(record)
                if outcome is not None:
                    result.requires_review = outcome.requires_review
                    result.review_reasons = list(outcome.review_reasons or [])
                    if outcome.success:
                        source = "cp"
                if record.status == "failed":
                    # 致命失败（如视频不存在）：转写也没有意义，立刻结束
                    result.error_code = (outcome.error_code if outcome else "") or "subtitle_error"
                    result.message = (outcome.message if outcome else "") or record.detail
                    return self._finalize(result, spec, keep_video, video_path, source)

            # ---- ② 媒体 ----
            # full 模式无条件下载一份视频并保留（keep_video=true 时不删，方便回看/二次处理）；
            # subtitle 模式仅在缺文字稿时才下载（只为 Whisper 转写服务）
            need_transcript = 3 in steps
            if spec.mode == "full" or (transcript is None and (need_transcript or 2 in steps)):
                record, video_path = self._step_media(spec.bvid, spec.stream_type, page)
                result.steps.append(record)
                if record.status == "failed":
                    _mark_failed(result, record, 2)
                    return self._finalize(result, spec, keep_video, video_path, source)

            # ---- ③ 转写 ----
            if need_transcript and transcript is None:
                record, transcript = self._step_transcribe(spec.bvid, video_path, page)
                result.steps.append(record)
                if record.status == "done":
                    source = "whisper"
                if record.status == "failed":
                    _mark_failed(result, record, 3)
                    return self._finalize(result, spec, keep_video, video_path, source)

            # ---- ④ 总结 ----
            if 4 in steps:
                if transcript is None:
                    record = StepRecord(4, STEP_NAMES[4], "failed", "无文字稿，无法总结")
                    result.steps.append(record)
                    _mark_failed(result, record, 4)
                    return self._finalize(result, spec, keep_video, video_path, source)
                record, summary_path = self._step_summarize(spec.bvid, transcript, page)
                result.steps.append(record)
                if record.status == "failed":
                    _mark_failed(result, record, 4)
                    return self._finalize(result, spec, keep_video, video_path, source)

                # ---- ⑤ 入库 ----
                if 5 in steps:
                    record5 = self._step_index(spec.bvid, transcript, summary_path, page)
                    result.steps.append(record5)

        except NeedsUserDecision as exc:
            result.ok = False
            result.needs_user = True
            result.error_code = exc.code
            result.message = exc.hint
            result.steps.append(StepRecord(1, STEP_NAMES[1], "failed", exc.code))
            return self._finalize(result, spec, keep_video, video_path, source)

        return self._finalize(result, spec, keep_video, video_path, source)

    # ==================== 各步骤 ====================

    def _step_subtitle(self, bvid: str, page: Optional[int] = None) -> tuple[StepRecord, Optional[str], Optional[SubtitleOutcome]]:
        existing = self.probe.probe("transcript", bvid, page)
        if existing:
            return StepRecord(1, STEP_NAMES[1], "skipped", "已有文字稿"), existing, None

        save_dir = self._engine_tmp_dir(bvid)
        try:
            outcome = self._fetch_page(bvid, save_dir, page)
        finally:
            pass

        if outcome.needs_user:
            shutil.rmtree(save_dir, ignore_errors=True)
            raise NeedsUserDecision(outcome.error_code, outcome.message)

        if outcome.fatal:
            shutil.rmtree(save_dir, ignore_errors=True)
            return (
                StepRecord(1, STEP_NAMES[1], "failed", outcome.error_code, outcome.error_code),
                None,
                outcome,
            )

        if outcome.success:
            archived = self._archive_subtitle(bvid, outcome, page)
            shutil.rmtree(save_dir, ignore_errors=True)
            if archived:
                self._set_subtitle_source(bvid, page, "cp")
                detail = f"{outcome.subtitle_count} 条"
                if outcome.requires_review:
                    detail += "·待人工确认"
                return StepRecord(1, STEP_NAMES[1], "done", detail), archived, outcome
            return StepRecord(1, STEP_NAMES[1], "failed", "引擎产出未落盘"), None, outcome

        # 只有"官方字幕这条路走不通、但视频本身没毛病"才允许降级转写。
        # 引擎不可用属部署问题，硬降级等于静默改用 Whisper 重跑一遍，必须直接失败。
        if not outcome.can_fallback:
            shutil.rmtree(save_dir, ignore_errors=True)
            detail = outcome.error_code
            if outcome.message:
                detail = f"{outcome.error_code}: {outcome.message}"
            return (
                StepRecord(1, STEP_NAMES[1], "failed", detail, outcome.error_code),
                None,
                outcome,
            )

        # 可降级：交给后续 ③ 转写
        shutil.rmtree(save_dir, ignore_errors=True)
        return (
            StepRecord(1, STEP_NAMES[1], "fallback", f"无可用字幕({outcome.error_code})"),
            None,
            outcome,
        )

    def _step_media(self, bvid: str, stream_type: str,
                    page: Optional[int] = None) -> tuple[StepRecord, Optional[str]]:
        if stream_type == "audio":
            existing = self.probe.probe("audio", bvid, page)
            if existing:
                return StepRecord(2, STEP_NAMES[2], "skipped", "已有音频"), None
            path = self._call("download_audio_stream", bvid, page=page)
            if not path:
                return StepRecord(2, STEP_NAMES[2], "failed", "音频下载失败"), None
            self._save(bvid, page, audio_path=path)
            return StepRecord(2, STEP_NAMES[2], "done", "音频流"), None

        existing = self.probe.probe("video", bvid, page)
        if existing:
            return StepRecord(2, STEP_NAMES[2], "skipped", "已有视频"), existing
        path = self._call("download_video", bvid, page=page)
        if not path:
            return StepRecord(2, STEP_NAMES[2], "failed", "视频下载失败"), None
        self._save(bvid, page, download_path=path)
        return StepRecord(2, STEP_NAMES[2], "done", "视频"), path

    def _step_transcribe(self, bvid: str, video_path: Optional[str],
                         page: Optional[int] = None) -> tuple[StepRecord, Optional[str]]:
        existing = self.probe.probe("transcript", bvid, page)
        if existing:
            return StepRecord(3, STEP_NAMES[3], "skipped", "已有文字稿"), existing

        audio = self.probe.probe("audio", bvid, page)
        if not audio:
            if not video_path:
                video_path = self.probe.probe("video", bvid, page)
            if video_path:
                audio = self._call("extract_audio", video_path, bvid, page=page)
                if audio:
                    self._save(bvid, page, audio_path=audio)
        if not audio:
            return StepRecord(3, STEP_NAMES[3], "failed", "无可用音频"), None

        path = self._call("transcribe_audio", audio, bvid, page=page)
        if not path:
            return StepRecord(3, STEP_NAMES[3], "failed", "Whisper 转写失败"), None
        self._save(bvid, page, transcript_path=path)
        self._set_subtitle_source(bvid, page, "whisper")
        return StepRecord(3, STEP_NAMES[3], "done", "Whisper"), path

    def _step_summarize(self, bvid: str, transcript: str,
                        page: Optional[int] = None) -> tuple[StepRecord, Optional[str]]:
        existing = self.probe.probe("summary", bvid, page)
        if existing:
            return StepRecord(4, STEP_NAMES[4], "skipped", "已有总结"), existing

        info = dict(self._video_info(bvid))
        if page is not None:
            # 让总结标题能区分分集（详情接口只给视频级标题）
            info["page"] = page
        maybe = self._call("optimize_transcript_and_summarize", transcript, bvid, info, page=page)
        if not maybe:
            # 把 LLM 那一侧的真实原因带出来：额度用尽/模型名错/网络不通 的处理办法完全不同
            reason = str(getattr(self.kb, "last_llm_error", "") or "").strip()
            if not reason:
                reason = "未配置可用的 LLM（llm_api_key 为空或 use_external_llm=false）" \
                    if not self.cfg.get("llm_api_key") else "LLM 未返回内容"
            return StepRecord(4, STEP_NAMES[4], "failed", f"LLM 总结失败: {reason}"), None
        summary_path = maybe[1] if isinstance(maybe, (tuple, list)) and len(maybe) > 1 else None
        if summary_path:
            self._save(bvid, page, summary_path=summary_path)
        return StepRecord(4, STEP_NAMES[4], "done", "总结"), summary_path

    def _step_index(self, bvid: str, transcript: str, summary: Optional[str],
                    page: Optional[int] = None) -> StepRecord:
        if has_knowledge_entry(self.cfg, bvid, page or 1):
            return StepRecord(5, STEP_NAMES[5], "skipped", "已有知识库条目")
        if not summary:
            return StepRecord(5, STEP_NAMES[5], "failed", "无总结可入库")
        if getattr(self.kb, "save_to_knowledge_base", None) is None:
            return StepRecord(5, STEP_NAMES[5], "failed", "缺少入库能力")
        saved = self._call("save_to_knowledge_base", bvid, self._video_info(bvid),
                           transcript, summary, page=page)
        if saved is False:
            return StepRecord(5, STEP_NAMES[5], "failed", "入库失败")
        return StepRecord(5, STEP_NAMES[5], "done", "已入库")

    # ==================== 收尾 ====================

    def _finalize(
        self,
        result: TaskResult,
        spec: TaskSpec,
        keep_video: bool,
        video_path: Optional[str],
        source: str,
    ) -> TaskResult:
        page = spec.page
        # 删视频：仅在明确要求不保留、且本次确实处理过视频时
        if not keep_video and spec.stream_type == "video":
            target = video_path or self.probe.probe("video", spec.bvid, page)
            if target and os.path.isfile(target):
                try:
                    os.remove(target)
                    self._save(spec.bvid, page, download_path="")
                except OSError:
                    pass

        ptype = infer_processing_type(self.probe, spec.bvid, page)
        status = "completed" if not result.needs_user else "needs_user"
        self._save(spec.bvid, page, status=status)
        if page is None:
            # 视频级汇总字段只在单 P 时写：多 P 的 processing_type 各不相同，
            # 写进 videos 只会留下最后一 P 的状态，误导后续查询。
            update_video(self.cfg, spec.bvid, processing_type=ptype)
        else:
            self._save(spec.bvid, page, processing_type=ptype)
            # 状态要往上收敛一层，否则 videos.status 永远停在 pending：
            # 一个 18 P 全做完的视频在库里显示"还没处理"，看统计的人会被误导。
            # 总 P 数必须一起传，否则「只跑了 1 P」会被当成整体完成。
            total = len(self._video_info(spec.bvid).get("pages") or [])
            sync_video_status(self.cfg, spec.bvid, total=total or None)

        result.processing_type = ptype
        result.subtitle_source = source
        result.title = self._display_title(spec.bvid)
        result.ok = bool(result.ok and not result.failed_steps() and not result.needs_user)
        result.artifacts = self.probe.snapshot(spec.bvid, page)
        return result

    # ==================== 小工具 ====================

    def _save(self, bvid: str, page: Optional[int], **fields: Any) -> None:
        """落库：单 P 写 `videos`，分P写 `video_parts`（每 P 一行）。"""
        # 删视频时传 download_path="" 表示"清空"，update_* 会忽略 None 但接受空串
        if page is None:
            update_video(self.cfg, bvid, **fields)
        else:
            update_part(self.cfg, bvid, page, **fields)

    def _call(self, name: str, *args: Any, page: Optional[int] = None) -> Any:
        """调用 kb 上的一个能力；分P时把 page 作为关键字参数传进去。

        单 P（page=None）保持旧签名不变，测试替身与外部实现只需实现单 P 版本。
        """
        fn = getattr(self.kb, name, None)
        if fn is None:
            return None
        if page is None:
            return fn(*args)
        return fn(*args, page=page)

    def _fetch_page(self, bvid: str, save_dir: str, page: Optional[int]) -> SubtitleOutcome:
        """取字幕。只有 P>1 才需要把 page 透传给引擎（P1 与单 P 完全同路）。"""
        if page is None or page <= 1:
            return self._fetch(bvid, self.cfg, save_dir)
        try:
            return self._fetch(bvid, self.cfg, save_dir, page=page)
        except TypeError:
            # 自定义 fetch 没实现 page 参数：明确失败，别拿 P1 的字幕冒充 Pn
            return SubtitleOutcome(
                success=False,
                error_code="engine_config_error",
                message=f"当前字幕实现不支持分P(page={page})",
            )

    def _engine_tmp_dir(self, bvid: str) -> str:
        base = str(self.cfg.get("transcript_dir") or tempfile.gettempdir())
        os.makedirs(base, exist_ok=True)
        return tempfile.mkdtemp(prefix=f".engine_{bvid}_", dir=base)

    def _archive_subtitle(self, bvid: str, outcome: SubtitleOutcome,
                          page: Optional[int] = None) -> Optional[str]:
        """把引擎产物按 KB 命名规则落到 transcript_dir。

        引擎写的是 `{标题}.md`（可能按 UP 主分过目录），KB 需要
        `{标题20}_{bvid}_raw.md`，否则 ArtifactProbe 找不到，下次会重复下载。
        """
        source_file = None
        for key in ("markdown", "srt", "txt"):
            candidate = (outcome.files or {}).get(key)
            if candidate and os.path.isfile(candidate):
                source_file = candidate
                break
        if not source_file:
            return None

        title = self._display_title(bvid)
        creator = self._video_info(bvid).get("creator_name")
        # 合集层必须在这里也算上：字幕归档是 core 自己拼路径的，
        # 不传 season 就会落进博主目录、和下载/总结分家（实测踩过）。
        season = season_dir_for(self.cfg, bvid) or None
        if page is None:
            target = artifact_path(self.cfg, "transcript", bvid, title,
                                   creator_name=creator, season=season)
        else:
            target = part_path(self.cfg, "transcript", bvid, title, page,
                               creator_name=creator, season=season)
        if not target:
            return None
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)

        try:
            if os.path.abspath(source_file) != os.path.abspath(target):
                shutil.copy2(source_file, target)
            self._save(bvid, page, transcript_path=target)
            return target
        except OSError:
            return None

    def _video_info(self, bvid: str) -> dict:
        """视频元数据（单次运行内缓存）。

        命名规则要求每个产物文件名都带标题，一次处理里会被问好几遍
        （归档文字稿、写总结、补元数据）。不缓存就是四五个重复的网络请求。
        """
        cache = getattr(self, "_info_cache", None)
        if cache is None:
            cache = self._info_cache = {}
        if bvid not in cache:
            # 优先用主脚本的 `_meta_of`（它自己带进程级缓存）：多 P 视频每个 P 都会
            # 问一次标题，直接调 `get_video_info` 就是 N 次真实网络请求，容易触发 412。
            getter = getattr(self.kb, "_meta_of", None) or getattr(self.kb, "get_video_info", None)
            info = None
            if getter:
                try:
                    info = getter(bvid)
                except Exception:
                    info = None
            if not info:
                info = {"bvid": bvid, "title": bvid, "uid": "unknown",
                        "creator_name": "未知", "publish_time": None, "duration": 0}
            cache[bvid] = info
        return cache[bvid]

    def _display_title(self, bvid: str) -> str:
        """能用的标题；拿不到真标题时返回空串（让文件名退化成纯 BV 号）。"""
        title = str(self._video_info(bvid).get("title") or "").strip()
        return "" if title == bvid else title

    def _part_meta(self, bvid: str, page: Optional[int]) -> dict:
        """某一 P 的 cid 和分P标题，用于写进 `video_parts`。

        没有它，分P表里这两列永远是空的：既看不出 P2 讲什么，
        也没法在不重新解析详情接口的情况下复查 cid。取不到就返回空字典，
        `ensure_part_row` / `update_part` 都会按"没值"跳过。
        """
        if not page:
            return {}
        info = self._video_info(bvid)
        meta: dict = {}
        for chunk in (info.get("pages") or []):
            try:
                number = int(chunk.get("page") or 0)
            except (TypeError, ValueError):
                continue
            if number != int(page):
                continue
            cid = str(chunk.get("cid") or "").strip()
            # 主脚本把分P标题归一在 `title`，原始接口叫 `part`，两种都认
            part = str(chunk.get("part") or chunk.get("title") or "").strip()
            if cid:
                meta["cid"] = cid
            if part:
                meta["title"] = part
            break
        return meta

    def _ensure_row(self, bvid: str) -> None:
        fn = getattr(self.kb, "_ensure_video_row", None)
        if fn:
            try:
                fn(bvid)
            except Exception:
                pass
        self._enrich_metadata(bvid)

    def _enrich_metadata(self, bvid: str) -> None:
        """补全 videos 的标题 / UP / 发布时间 / 时长 / 合集归属。

        以前只有「全流程」（走 process_input）会写这些字段，先跑 --mode subtitle
        的视频标题就一直是 NULL —— 知识库里剩一行光秃秃的 BV 号。
        三种方式应当产出同一份元数据，所以提到流水线统一做。
        """
        want_meta = needs_metadata(self.cfg, bvid)
        want_season = needs_season_metadata(self.cfg, bvid)
        if not (want_meta or want_season):
            return
        info = self._video_info(bvid)

        if want_season:
            # 没有合集时写空串而不是跳过：空串代表「查过了，确实没有」，
            # 否则每次运行都会为同一个视频再问一次接口。
            season = info.get("season") or {}
            update_video(
                self.cfg, bvid,
                season_id=str(season.get("season_id") or ""),
                season_title=str(season.get("title") or ""),
            )

        if not want_meta:
            return
        title = (info.get("title") or "").strip()
        if not title or title == bvid:
            return  # 拿不到真标题，保持原样，别把 bvid 当标题写进去
        publish_time = info.get("publish_time")
        update_video(
            self.cfg,
            bvid,
            title=title,
            uid=info.get("uid") or None,
            description=info.get("description") or None,
            publish_time=(publish_time.isoformat()
                          if hasattr(publish_time, "isoformat") else publish_time),
            duration=info.get("duration") or None,
            view_count=info.get("view_count") or None,
        )

    def _set_subtitle_source(self, bvid: str, page: Optional[int], value: str) -> None:
        if page is None:
            fn = getattr(self.kb, "_set_subtitle_source", None)
            if fn:
                try:
                    fn(bvid, value)
                    return
                except Exception:
                    pass
        self._save(bvid, page, subtitle_source=value)
