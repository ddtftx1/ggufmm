#!/usr/bin/env python3
"""lmarun 启动前把 LLAMA_BIN_DIR 塞进 LD_LIBRARY_PATH 最前面（v0.5.2）。

事故（2027-01-02）：lmarun 能开、选好模型按启动 → 只打了命令行就回 shell，
连报错都没有。原因是 llama-cli 的 DT_RUNPATH 里 $PREFIX/lib 排在自编译
build/bin 之前，而 $PREFIX/lib 躺着 Termux llama-cpp 包（12-16）的旧
libllama-cli-impl.so —— 新旧 ABI 对不上 → 段错误（core 文件为证）。

修法：_inject_first_prompt 的子进程分支里把 argv[0] 所在目录插到
LD_LIBRARY_PATH 最前面（LD_LIBRARY_PATH 优先级高于 DT_RUNPATH）。
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = str(ROOT / "tools" / "lmarun")

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


# ---- A. 静态：源码里有那段 LD_LIBRARY_PATH 处理 ----
src = Path(TARGET).read_text(encoding="utf-8")
check("源码处理 LD_LIBRARY_PATH", "LD_LIBRARY_PATH" in src)
check("源码拿 argv[0] 的目录", "os.path.dirname(os.path.abspath(argv[0]))" in src,
      "应该用 abspath(argv[0])")
check("插到最前（insert(0", "parts.insert(0, exe_dir)" in src)

# ---- B. 动态：假 llama 打印自己的 LD_LIBRARY_PATH ----
fake_dir = tempfile.mkdtemp(prefix="lmfake_")
fake = os.path.join(fake_dir, "llama-cli")
with open(fake, "w") as fh:
    fh.write("#!/bin/sh\necho \"LDPATH=$LD_LIBRARY_PATH\"\necho ARGV=$@\n")
os.chmod(fake, 0o755)

code = f'''
import importlib.machinery, importlib.util, sys, os
loader = importlib.machinery.SourceFileLoader("lmv", {TARGET!r})
spec = importlib.util.spec_from_loader("lmv", loader)
m = importlib.util.module_from_spec(spec); sys.modules["lmv"] = m; loader.exec_module(m)
os.environ["LD_LIBRARY_PATH"] = "/some/other"
rc = m._inject_first_prompt([{fake!r}], "")
print("RET", rc)
'''
r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                   text=True, timeout=60)
out = r.stdout
check("子进程跑起来了", "RET" in out, out[-200:] + r.stderr[-200:])
line = [x for x in out.splitlines() if x.startswith("LDPATH=")]
ld = line[0][len("LDPATH="):] if line else ""
check("exe_dir 在最前", ld.startswith(fake_dir), ld)
check("原 LD_LIBRARY_PATH 保留在后", "/some/other" in ld, ld)
check("不重复插入", ld.count(fake_dir) == 1, ld)

# ---- C. 真的 llama-cli（有就测）----
BIN = Path.home() / "llama-cpp" / "build" / "bin" / "llama-cli"
if BIN.exists():
    env = dict(os.environ)
    env.pop("LD_LIBRARY_PATH", None)
    plain = subprocess.run([str(BIN), "--version"], capture_output=True,
                           text=True, timeout=30, env=env)
    env["LD_LIBRARY_PATH"] = str(BIN.parent)
    fixed = subprocess.run([str(BIN), "--version"], capture_output=True,
                           text=True, timeout=30, env=env)
    check("带 LD_LIBRARY_PATH 的 llama-cli --version 能跑",
          fixed.returncode == 0 and "version:" in (fixed.stdout + fixed.stderr),
          f"rc={fixed.returncode} {(fixed.stdout + fixed.stderr)[:120]}")
else:
    print(" (跳过：本机没有 llama-cli)")

print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
