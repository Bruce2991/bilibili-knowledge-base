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
from .store import (
    ArtifactProbe,
    has_knowledge_entry,
    infer_processing_type,
    needs_metadata,
    render_filename,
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
        return f"{self.bvid} mode={self.mode} ok={self.ok} type={self.processing_type}{flag} | {parts}"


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

        result = TaskResult(bvid=spec.bvid, mode=spec.mode, ok=True)
        self._ensure_row(spec.bvid)

        transcript: Optional[str] = None
        video_path: Optional[str] = None
        source = "none"

        try:
            # ---- ① 字幕 ----
            if 1 in steps:
                record, transcript, outcome = self._step_subtitle(spec.bvid)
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
                record, video_path = self._step_media(spec.bvid, spec.stream_type)
                result.steps.append(record)
                if record.status == "failed":
                    _mark_failed(result, record, 2)
                    return self._finalize(result, spec, keep_video, video_path, source)

            # ---- ③ 转写 ----
            if need_transcript and transcript is None:
                record, transcript = self._step_transcribe(spec.bvid, video_path)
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
                record, summary_path = self._step_summarize(spec.bvid, transcript)
                result.steps.append(record)
                if record.status == "failed":
                    _mark_failed(result, record, 4)
                    return self._finalize(result, spec, keep_video, video_path, source)

                # ---- ⑤ 入库 ----
                if 5 in steps:
                    record5 = self._step_index(spec.bvid, transcript, summary_path)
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

    def _step_subtitle(self, bvid: str) -> tuple[StepRecord, Optional[str], Optional[SubtitleOutcome]]:
        existing = self.probe.probe("transcript", bvid)
        if existing:
            return StepRecord(1, STEP_NAMES[1], "skipped", "已有文字稿"), existing, None

        save_dir = self._engine_tmp_dir(bvid)
        try:
            outcome = self._fetch(bvid, self.cfg, save_dir)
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
            archived = self._archive_subtitle(bvid, outcome)
            shutil.rmtree(save_dir, ignore_errors=True)
            if archived:
                self._set_subtitle_source(bvid, "cp")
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

    def _step_media(self, bvid: str, stream_type: str) -> tuple[StepRecord, Optional[str]]:
        if stream_type == "audio":
            existing = self.probe.probe("audio", bvid)
            if existing:
                return StepRecord(2, STEP_NAMES[2], "skipped", "已有音频"), None
            path = getattr(self.kb, "download_audio_stream", lambda _b: None)(bvid)
            if not path:
                return StepRecord(2, STEP_NAMES[2], "failed", "音频下载失败"), None
            update_video(self.cfg, bvid, audio_path=path)
            return StepRecord(2, STEP_NAMES[2], "done", "音频流"), None

        existing = self.probe.probe("video", bvid)
        if existing:
            return StepRecord(2, STEP_NAMES[2], "skipped", "已有视频"), existing
        path = getattr(self.kb, "download_video", lambda _b: None)(bvid)
        if not path:
            return StepRecord(2, STEP_NAMES[2], "failed", "视频下载失败"), None
        update_video(self.cfg, bvid, download_path=path)
        return StepRecord(2, STEP_NAMES[2], "done", "视频"), path

    def _step_transcribe(self, bvid: str, video_path: Optional[str]) -> tuple[StepRecord, Optional[str]]:
        existing = self.probe.probe("transcript", bvid)
        if existing:
            return StepRecord(3, STEP_NAMES[3], "skipped", "已有文字稿"), existing

        audio = self.probe.probe("audio", bvid)
        if not audio:
            if not video_path:
                video_path = self.probe.probe("video", bvid)
            if video_path:
                audio = getattr(self.kb, "extract_audio", lambda *_: None)(video_path, bvid)
                if audio:
                    update_video(self.cfg, bvid, audio_path=audio)
        if not audio:
            return StepRecord(3, STEP_NAMES[3], "failed", "无可用音频"), None

        path = getattr(self.kb, "transcribe_audio", lambda *_: None)(audio, bvid)
        if not path:
            return StepRecord(3, STEP_NAMES[3], "failed", "Whisper 转写失败"), None
        update_video(self.cfg, bvid, transcript_path=path)
        self._set_subtitle_source(bvid, "whisper")
        return StepRecord(3, STEP_NAMES[3], "done", "Whisper"), path

    def _step_summarize(self, bvid: str, transcript: str) -> tuple[StepRecord, Optional[str]]:
        existing = self.probe.probe("summary", bvid)
        if existing:
            return StepRecord(4, STEP_NAMES[4], "skipped", "已有总结"), existing

        info = self._video_info(bvid)
        maybe = getattr(self.kb, "optimize_transcript_and_summarize", lambda *_: None)(
            transcript, bvid, info
        )
        if not maybe:
            # 把 LLM 那一侧的真实原因带出来：额度用尽/模型名错/网络不通 的处理办法完全不同
            reason = str(getattr(self.kb, "last_llm_error", "") or "").strip()
            if not reason:
                reason = "未配置可用的 LLM（llm_api_key 为空或 use_external_llm=false）" \
                    if not self.cfg.get("llm_api_key") else "LLM 未返回内容"
            return StepRecord(4, STEP_NAMES[4], "failed", f"LLM 总结失败: {reason}"), None
        summary_path = maybe[1] if isinstance(maybe, (tuple, list)) and len(maybe) > 1 else None
        if summary_path:
            update_video(self.cfg, bvid, summary_path=summary_path)
        return StepRecord(4, STEP_NAMES[4], "done", "总结"), summary_path

    def _step_index(self, bvid: str, transcript: str, summary: Optional[str]) -> StepRecord:
        if has_knowledge_entry(self.cfg, bvid):
            return StepRecord(5, STEP_NAMES[5], "skipped", "已有知识库条目")
        if not summary:
            return StepRecord(5, STEP_NAMES[5], "failed", "无总结可入库")
        save = getattr(self.kb, "save_to_knowledge_base", None)
        if not save:
            return StepRecord(5, STEP_NAMES[5], "failed", "缺少入库能力")
        save(bvid, self._video_info(bvid), transcript, summary)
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
        # 删视频：仅在明确要求不保留、且本次确实处理过视频时
        if not keep_video and spec.stream_type == "video":
            target = video_path or self.probe.probe("video", spec.bvid)
            if target and os.path.isfile(target):
                try:
                    os.remove(target)
                    update_video(self.cfg, spec.bvid, download_path="")
                except OSError:
                    pass

        ptype = infer_processing_type(self.probe, spec.bvid)
        update_video(self.cfg, spec.bvid, processing_type=ptype, status="completed" if not result.needs_user else "needs_user")

        result.processing_type = ptype
        result.subtitle_source = source
        result.ok = bool(result.ok and not result.failed_steps() and not result.needs_user)
        result.artifacts = self.probe.snapshot(spec.bvid)
        return result

    # ==================== 小工具 ====================

    def _engine_tmp_dir(self, bvid: str) -> str:
        base = str(self.cfg.get("transcript_dir") or tempfile.gettempdir())
        os.makedirs(base, exist_ok=True)
        return tempfile.mkdtemp(prefix=f".engine_{bvid}_", dir=base)

    def _archive_subtitle(self, bvid: str, outcome: SubtitleOutcome) -> Optional[str]:
        """把引擎产物按 KB 命名规则落到 transcript_dir。

        引擎写的是 `{标题}.md`（可能按 UP 主分过目录），KB 需要 `{bvid}_raw.md`，
        否则 `_transcript_exists` / ArtifactProbe 找不到，下次会重复下载。
        """
        source_file = None
        for key in ("markdown", "srt", "txt"):
            candidate = (outcome.files or {}).get(key)
            if candidate and os.path.isfile(candidate):
                source_file = candidate
                break
        if not source_file:
            return None

        transcript_dir = self.cfg.get("transcript_dir")
        if not transcript_dir:
            return None
        os.makedirs(transcript_dir, exist_ok=True)

        naming = self.cfg.get("file_naming") or {}
        template = naming.get("transcript_raw") or "{bvid}_raw.md"
        target = os.path.join(transcript_dir, render_filename(template, bvid=bvid))

        try:
            if os.path.abspath(source_file) != os.path.abspath(target):
                shutil.copy2(source_file, target)
            update_video(self.cfg, bvid, transcript_path=target)
            return target
        except OSError:
            return None

    def _video_info(self, bvid: str) -> dict:
        getter = getattr(self.kb, "get_video_info", None)
        info = None
        if getter:
            try:
                info = getter(bvid)
            except Exception:
                info = None
        if not info:
            info = {"bvid": bvid, "title": bvid, "uid": "unknown",
                    "creator_name": "未知", "publish_time": None, "duration": 0}
        return info

    def _ensure_row(self, bvid: str) -> None:
        fn = getattr(self.kb, "_ensure_video_row", None)
        if fn:
            try:
                fn(bvid)
            except Exception:
                pass
        self._enrich_metadata(bvid)

    def _enrich_metadata(self, bvid: str) -> None:
        """补全 videos 的标题 / UP / 发布时间 / 时长。

        以前只有「全流程」（走 process_input）会写这些字段，先跑 --mode subtitle
        的视频标题就一直是 NULL —— 知识库里剩一行光秃秃的 BV 号。
        三种方式应当产出同一份元数据，所以提到流水线统一做。
        """
        if not needs_metadata(self.cfg, bvid):
            return
        info = self._video_info(bvid)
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
        self._enrich_metadata(bvid)

    def _enrich_metadata(self, bvid: str) -> None:
        """补全 videos 的标题 / UP / 发布时间 / 时长。

        以前只有「全流程」（走 process_input）会写这些字段，先跑 --mode subtitle
        的视频标题就一直是 NULL —— 知识库里剩一行光秃秃的 BV 号。
        三种方式应当产出同一份元数据，所以提到流水线统一做。
        """
        if not needs_metadata(self.cfg, bvid):
            return
        info = self._video_info(bvid)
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

    def _set_subtitle_source(self, bvid: str, value: str) -> None:
        fn = getattr(self.kb, "_set_subtitle_source", None)
        if fn:
            try:
                fn(bvid, value)
                return
            except Exception:
                pass
        update_video(self.cfg, bvid, subtitle_source=value)
