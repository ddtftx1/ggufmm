#!/usr/bin/env python3
"""红线检查：确认 download.py 里的删除调用都发生在用户确认路径内。

背景
----
这条规则防的是一个具体事故：把「下载失败」的清理误写成自动删除 `.part`。
手机上几十 GB 的模型重下代价极高，所以失败必须保留残留。

但删除本身是合法需求：
  * 用户中断后选了「删除残留」
  * 用户跑了 `ggufmm cleanup`
  * 本地文件比清单大 → 截断重下
  * os.replace 跨盘失败改为复制，复制成功后删源

所以不能简单地 grep "rmtree" 就判失败（那样会把合法清理也误伤），
要检查每个删除调用的上下文。

用法：python3 scripts/check_deletions.py
退出码：0 全部授权，1 发现未授权删除
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

TARGET = "ggufmm/download.py"

#: 允许出现删除调用的上下文标记
AUTHORIZED_CONTEXTS = (
    "purge_on_cancel",          # 取消清理分支（用户已确认）
    "def cleanup_incomplete",   # ggufmm cleanup 子命令 / 用户选 y
    "def purge_partial",        # TUI 选 y 才调用
)

#: 允许的单行形式（本身语义明确且安全）
AUTHORIZED_LINES = (
    "dest.unlink(missing_ok=True)",   # 本地文件大于清单 → 截断重下
    "tmp.unlink(missing_ok=True)",    # os.replace 失败改复制，成功后删源
)

#: 往上找多少行作为「上下文窗口」
WINDOW = 40


def main() -> int:
    path = Path(TARGET)
    if not path.exists():
        print(f"找不到 {TARGET}", file=sys.stderr)
        return 1

    lines = path.read_text(encoding="utf-8").splitlines()
    hits = [i for i, line in enumerate(lines)
            if re.search(r"\.unlink\(|rmtree\(", line)]

    if not hits:
        print(f"未发现任何删除调用——异常，{TARGET} 至少应有清理逻辑")
        return 1

    print(f"发现 {len(hits)} 处删除调用：")
    bad = 0
    for i in hits:
        window = "\n".join(lines[max(0, i - WINDOW): i + 1])
        line = lines[i]

        reason = ""
        if any(mark in window for mark in AUTHORIZED_CONTEXTS):
            reason = "用户确认路径"
        elif any(mark in line for mark in AUTHORIZED_LINES):
            reason = "安全单行形式"

        status = "OK " if reason else "BAD"
        print(f"  line {i + 1:>4}: {status}  {line.strip()[:64]}")
        if reason:
            print(f"              → {reason}")
        else:
            bad += 1
            print("              → 未授权，请确认删除发生在用户确认之后")

    print()
    if bad:
        print(f"失败：{bad} 处删除调用不在用户确认路径内", file=sys.stderr)
        print("如果确实需要新增清理逻辑，请放进 purge_partial / "
              "cleanup_incomplete，或经 purge_on_cancel 分支触发。",
              file=sys.stderr)
        return 1

    print("全部通过：所有删除调用都在用户确认路径内")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())