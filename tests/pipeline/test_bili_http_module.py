"""守护测试：core/bili_http.py 的 re-export 与独立性（阶段 3 第 3 轮）。

只做两件事：
1. 断言主脚本里这些名字与 `core.bili_http` 里是同一个对象（`is`），
   证明 re-export 没漏（含下划线开头的私有名）；
2. 断言 `core.bili_http` 的 `__dict__` 中不含 `bilibili_knowledge_base` 模块对象，
   证明它不反向依赖主脚本。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402
import core.bili_http as bili_http  # noqa: E402

# 本轮下沉的全部符号（含下划线开头的私有名）。
MOVED_NAMES = (
    "_MISSING_HINT",
    "MissingDependency",
    "require",
    "_http_get",
    "_norm_pages",
    "_strip_season_prefix",
    "_norm_season",
    "_parse_pages",
    "_publish_date_of",
    "_parse_datetime",
)


def test_bili_http_reexport_identity():
    """主脚本里的这些名字就是 core.bili_http 里的同一对象，re-export 没漏。"""
    for name in MOVED_NAMES:
        assert getattr(bkb, name, None) is getattr(bili_http, name, None), (
            f"主脚本的 {name} 与 core.bili_http.{name} 不是同一对象"
        )


def test_bili_http_module_does_not_import_main_script():
    """core.bili_http 不得反向导入主脚本（否则循环依赖）。"""
    for value in bili_http.__dict__.values():
        assert not (
            isinstance(value, types.ModuleType)
            and value.__name__ == "bilibili_knowledge_base"
        ), "core.bili_http 反向导入了主脚本 bilibili_knowledge_base"
