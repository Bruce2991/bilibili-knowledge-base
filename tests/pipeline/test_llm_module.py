"""守护测试：core/llm.py 的下沉与独立性（阶段 3 第 2 轮）。

做三件事：
1. 断言主脚本里 `BilibiliKnowledgeBase._call_llm` 方法仍存在且可调用；
2. 断言 `core.llm` 能单独 import，且**不**反向导入主脚本；
3. 断言 `build_llm_endpoints` 对同一份手写 config 返回的端点列表与旧实现等价
   （断言长度与首项 key）。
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
import core.llm as llm  # noqa: E402


def test_call_llm_method_still_exists_and_callable():
    """`_call_llm` 仍是 BilibiliKnowledgeBase 的方法，且是可调用对象。"""
    assert hasattr(bkb.BilibiliKnowledgeBase, "_call_llm")
    assert callable(bkb.BilibiliKnowledgeBase._call_llm)
    # 其余两个下沉的方法也应保留（薄包装），签名不变
    assert hasattr(bkb.BilibiliKnowledgeBase, "_build_llm_endpoints")
    assert hasattr(bkb.BilibiliKnowledgeBase, "_call_llm_once")


def test_llm_module_imports_standalone():
    """`python -c "import core.llm"` 不依赖主脚本也能导入。"""
    proc = subprocess.run(
        [sys.executable, "-c", "import core.llm"],
        cwd=str(SKILL_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


def test_llm_module_does_not_import_main_script():
    """core.llm 不得反向导入主脚本（否则循环依赖）。"""
    for value in llm.__dict__.values():
        assert not (
            isinstance(value, types.ModuleType)
            and value.__name__ == "bilibili_knowledge_base"
        ), "core.llm 反向导入了主脚本 bilibili_knowledge_base"


def test_build_llm_endpoints_multi_endpoint_equivalence():
    """多端点配置：按声明顺序返回，端点结构与旧实现一致。"""
    config = {
        "llm_endpoints": [
            {"name": "deepseek", "api_base": "https://api.deepseek.com/v1",
             "model": "deepseek-chat", "api_key": "sk-test"},
        ],
        "llm_api_key": "",
        "openai_api_key": "",
        "llm_provider": "minimax",
        "llm_api_base": "https://api.minimax.chat/v1",
        "llm_model": "MiniMax-Text-01",
    }
    endpoints = llm.build_llm_endpoints(config)
    assert len(endpoints) == 1
    first = endpoints[0]
    assert set(first.keys()) == {"name", "api_base", "model", "api_key"}
    assert first == {
        "name": "deepseek",
        "api_base": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key": "sk-test",
    }


def test_build_llm_endpoints_single_endpoint_fallback():
    """无 llm_endpoints 时回退到旧的 llm_* 单端点逻辑。"""
    config = {
        "llm_endpoints": [],
        "llm_api_key": "sk-minimax",
        "openai_api_key": "",
        "llm_provider": "minimax",
        "llm_api_base": "https://api.minimax.chat/v1",
        "llm_model": "MiniMax-Text-01",
    }
    endpoints = llm.build_llm_endpoints(config)
    assert len(endpoints) == 1
    first = endpoints[0]
    assert set(first.keys()) == {"name", "api_base", "model", "api_key"}
    assert first["name"] == "minimax"
    assert first["api_base"] == "https://api.minimax.chat/v1"
    assert first["model"] == "MiniMax-Text-01"
    assert first["api_key"] == "sk-minimax"
