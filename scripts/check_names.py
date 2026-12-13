#!/usr/bin/env python3
"""静态检查：模块里用到的名字是否真的导入了。

起因：0.3.0 期间同一类 bug 犯了两次——
  * tui.py 用了 arch_label / arch_desc / openness_desc 却没 import
  * cli.py 用了 capability_mark / openness_mark 却没 import
这类缺失只在「进入某个分支」时才炸，跑主路径测试查不出来。

做法：用 ast 找出每个模块的顶层 Name 引用，减去内置名、模块内定义、
以及 import 进来的名字，剩下的若在全模块任何地方都找不到定义，就报错。

只做**保守**判断：宁可漏报，不误报。
"""

from __future__ import annotations

import ast
import builtins
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "ggufmm"

#: 允许「定义在别处」的名字：类型注解、typing 魔法、curses 常量等
IGNORE = {
    # typing / __future__
    "annotations", "Any", "Iterator", "Sequence", "Callable", "Mapping",
    "Optional", "Union", "Literal", "TYPE_CHECKING", "ClassVar", "Final",
    # 模块内常见但由 import * 提供的，或运行期注入
    "__version__", "__all__", "__name__", "__file__", "__doc__",
}


def module_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """返回 (本模块定义的名字, 本模块 import 的名字)。"""
    defined: set[str] = set()
    imported: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defined.add(node.id)
        elif isinstance(node, ast.arg):
            defined.add(node.arg)
        elif isinstance(node, ast.alias):
            if node.asname:
                imported.add(node.asname)
            else:
                # import a.b.c → 绑定的名字是 a
                imported.add(node.name.split(".")[0])
        elif isinstance(node, ast.Global):
            defined.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            defined.add(node.name)
        elif isinstance(node, (ast.comprehension,)):
            pass  # 目标已在 Name Store 里覆盖

    # with ... as x / for x in ... 也走 Name Store，已覆盖
    return defined, imported


def scan(path: Path) -> list[str]:
    try:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
    except SyntaxError as exc:
        return [f"{path.name}: 语法错误 {exc}"]

    defined, imported = module_names(tree)

    used: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            used.setdefault(node.id, node.lineno)

    builtin_names = set(dir(builtins))
    known = defined | imported | builtin_names | IGNORE

    problems = []
    for name, lineno in sorted(used.items(), key=lambda kv: kv[1]):
        if name in known:
            continue
        problems.append(f"{path.name}:{lineno}: 未定义的名字 `{name}`")
    return problems


def main() -> int:
    files = sorted(PKG.glob("*.py"))
    if not files:
        print("找不到 ggufmm 包", file=sys.stderr)
        return 2

    all_problems: list[str] = []
    for f in files:
        all_problems.extend(scan(f))

    if all_problems:
        print("发现未定义引用：", file=sys.stderr)
        for p in all_problems:
            print("  " + p, file=sys.stderr)
        return 1

    print(f"import 检查通过（{len(files)} 个模块）")
    return 0


if __name__ == "__main__":
    sys.exit(main())