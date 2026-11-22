"""bilibili-knowledge-base 的核心层（阶段 2 起）。

模块分工：
- `engine_bridge` —— 与内嵌字幕引擎（engine/）的唯一边界：构造引擎配置、调用、结果映射
- `paths`         —— 产物目录与文件名的唯一真源（`{标题20字}_{BV}`、博主层、多P汇总层）
- `store`         —— 产物探测与处理类型反推（不碰网络、不碰业务）
- `pipeline`      —— 五步流水线：字幕 → 媒体 → 转写 → 总结 → 入库

设计约束：
1. 本层不 import 主脚本（scripts/bilibili_knowledge_base.py），避免循环依赖；
   需要主脚本能力时通过构造参数传入（Duck Typing）。
2. 本层不实现下载/转写/LLM，只做编排与判定。
"""

from .pipeline import (
    MODE_STEPS,
    NeedsUserDecision,
    Pipeline,
    StepRecord,
    TaskResult,
    TaskSpec,
    normalize_mode,
)
from .paths import TITLE_LIMIT, artifact_path, render_filename, safe_title
from .store import ArtifactProbe, infer_processing_type

__all__ = [
    "MODE_STEPS",
    "NeedsUserDecision",
    "Pipeline",
    "StepRecord",
    "TaskResult",
    "TaskSpec",
    "normalize_mode",
    "ArtifactProbe",
    "infer_processing_type",
    "TITLE_LIMIT",
    "artifact_path",
    "render_filename",
    "safe_title",
]
