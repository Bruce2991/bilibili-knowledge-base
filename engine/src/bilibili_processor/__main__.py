"""CLI 入口：python -m bilibili_processor [args]"""

import sys

# Windows GBK 终端兼容性：强制 UTF-8 输出（emoji/中文）
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from .cli import main

if __name__ == "__main__":
    main()
