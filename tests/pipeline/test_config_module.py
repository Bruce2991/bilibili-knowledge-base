"""守护测试：core/config.py 的 re-export 与独立性（阶段 3 第 1 轮）。

只做两件事：
1. 断言主脚本里的 `load_config` 与 `core.config.load_config` 是同一个对象（`is`），
   证明 re-export 没漏；
2. 断言 `core/config.py` 能单独 import，且**不**反向导入主脚本。
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402
import core.config as core_config  # noqa: E402


def test_load_config_reexport_identity():
    """主脚本 load_config 就是 core.config.load_config，re-export 没漏。"""
    assert bkb.load_config is core_config.load_config


def test_config_module_imports_standalone():
    """`python -c "import core.config"` 等价行为：不依赖主脚本也能导入。"""
    proc = subprocess.run(
        [sys.executable, "-c", "import core.config"],
        cwd=str(SKILL_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


def test_config_module_does_not_import_main_script():
    """core.config 不得反向导入主脚本（否则循环依赖）。"""
    for value in core_config.__dict__.values():
        assert not (
            isinstance(value, types.ModuleType)
            and value.__name__ == "bilibili_knowledge_base"
        ), "core.config 反向导入了主脚本 bilibili_knowledge_base"
