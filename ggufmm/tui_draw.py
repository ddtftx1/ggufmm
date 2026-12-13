"""TUI 绘制工具：宽度计算、截断、进度条、面包屑。

不计入东亚宽字符的精细度量是可接受的：这里做保守估计，
宁可早截断也不让整行折行 —— 折行会让 curses 布局错位。
"""

from __future__ import annotations

import unicodedata

ELLIPSIS = "…"


def char_width(ch: str) -> int:
    """单字符显示宽度。全角/宽字符算 2。"""
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def text_width(text: str) -> int:
    return sum(char_width(c) for c in text)


def truncate(text: str, limit: int, ellipsis: str = ELLIPSIS) -> str:
    """按显示宽度截断，超出时把省略号放在末尾。"""
    if limit <= 0:
        return ""
    if text_width(text) <= limit:
        return text

    budget = limit - text_width(ellipsis)
    if budget <= 0:
        return ellipsis[:limit]

    out = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out) + ellipsis


def pad(text: str, width: int, align: str = "left") -> str:
    """按显示宽度补空格到 width。超宽时先截断。"""
    text = truncate(text, width)
    gap = width - text_width(text)
    if gap <= 0:
        return text
    if align == "right":
        return " " * gap + text
    if align == "center":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


def bar(ratio: float, width: int, filled: str = "█", empty: str = "░") -> str:
    """进度条。ratio 会被夹到 [0,1]。"""
    width = max(1, width)
    r = min(1.0, max(0.0, ratio))
    n = int(round(r * width))
    return filled * n + empty * (width - n)


def human_size(num: float | int | None) -> str:
    if not num:
        return "?"
    n = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TiB"


def human_speed(bps: float | None) -> str:
    if not bps or bps <= 0:
        return "-"
    return human_size(bps) + "/s"


def breadcrumb(parts: list[str], max_width: int, sep: str = " › ") -> str:
    """面包屑。超宽时从左侧丢弃前若干段，保留最深一层。"""
    if not parts:
        return ""
    out = parts[-1]
    for p in reversed(parts[:-1]):
        candidate = p + sep + out
        if text_width(candidate) > max_width:
            return ELLIPSIS + sep + out
        out = candidate
    return out


def two_col(left: str, right: str, width: int, gap: int = 1) -> str:
    """左对齐 + 右对齐拼一行，总宽不超过 width。"""
    rw = text_width(right)
    if rw + gap >= width:
        return truncate(right, width, "")
    lw = width - rw - gap
    return pad(left, lw) + " " * gap + right


def spinner(tick: int) -> str:
    frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    return frames[tick % len(frames)]