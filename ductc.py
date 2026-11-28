#!/usr/bin/env python3
"""duct 工具链启动入口：在隔离模式下把仓库根加入模块搜索路径。

用法示例：
    python3 -I ductc.py compile procedure/segment-1.duct -o dist
    python3 -I ductc.py play -t turns.json -s runs.json
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from duct.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
