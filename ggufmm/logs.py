"""日志：默认只写文件，终端输出交给 CLI/TUI 自己排版。"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

_FMT = "%(asctime)s %(levelname)-7s %(name)-10s %(message)s"
_configured = False


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"ggufmm.{name}")


def setup_logging(path: Path | str | None = None,
                  level: str | int = "INFO",
                  console: bool = False) -> None:
    """初始化根 logger。重复调用无副作用。"""
    global _configured
    root = logging.getLogger("ggufmm")
    lvl = getattr(logging, str(level).upper(), logging.INFO) if isinstance(level, str) else level
    root.setLevel(lvl)

    if _configured:
        for h in root.handlers:
            h.setLevel(lvl)
        return

    formatter = logging.Formatter(_FMT)

    if path:
        try:
            p = Path(os.path.expanduser(str(path)))
            p.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(p, encoding="utf-8")
            fh.setFormatter(formatter)
            root.addHandler(fh)
        except OSError as exc:  # 写不了日志也要能跑
            print(f"[ggufmm] 无法写日志 {path}: {exc}", file=sys.stderr)

    if console:
        ch = logging.StreamHandler(sys.stderr)
        ch.setFormatter(formatter)
        root.addHandler(ch)

    if not root.handlers:
        root.addHandler(logging.NullHandler())

    root.propagate = False
    _configured = True