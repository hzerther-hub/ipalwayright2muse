# -*- coding: utf-8 -*-
"""转到工作区启动。参数原样传递：desk / web / both。"""
from __future__ import annotations

import os
import runpy
import sys

LIVE = r"E:\muse\deepseek2api\start.py"


def main() -> int:
    if not os.path.isfile(LIVE):
        print("找不到启动脚本：", LIVE)
        return 1
    sys.argv[0] = LIVE
    runpy.run_path(LIVE, run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
