#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""zen —— 本机 zen-gate（127.0.0.1:8787）命令行入口。

薄壳：全部实现在 `fleet/zen_gate.py`（预检 / 分档超时 / 空回重试 / 并行 / probe）。
放这里只是为了 `python tools/zen.py ...` 这种顺手写法，和仓库其它 tools 一致。

    python tools/zen.py ask "用一句话解释 QUIC" -m deepseek-v4.1-flash-free
    python tools/zen.py ask "总结这份材料" --file notes.md --chunk 6000
    python tools/zen.py ask "列三条风险" --json-mode --pretty
    python tools/zen.py fanout "一句话说明你是谁" --models kilo-auto/free,big-pickle
    python tools/zen.py probe --concurrency 4
    python tools/zen.py models
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fleet.zen_gate import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
