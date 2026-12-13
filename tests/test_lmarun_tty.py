#!/usr/bin/env python3
"""lmarun 终端转发回归测试。

事故现场（用户报的两个现象，根因是同一个）：

    > Can you speak chinese？        ← llama 的提示符
    Can you speak chinese？          ← 父终端的 ECHO 回显（用户输入的）
    是的，我会说中文。                 ← llama 自己在子 pty 上回显

    方向键 → 屏幕上打出 ^[[D ^[[D

根因：父进程起 pty 之后没把**真实终端**从 shell 的 canonical+echo
切到 raw。行规程于是干了三件不该干的事：

  1. 缓冲输入，按回车才交给父进程（时序错位）
  2. 自己回显一次，llama 又回显一次 → 用户看到两遍
  3. ESC[D 当普通字符回显 → ^[[D

本测试用 pty 嵌套精确复现判据：
  - 写入不带换行的 "abc"，假 llama 必须立刻收到（验证非 canonical）
  - 从 master 读到的 "abc" 只能出现 1 次（验证父终端 ECHO 已关）
  - 写入 ESC[D，假 llama 必须原样收到（验证不做转义解释）
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import pty
import select
import signal
import sys
import tempfile
import time
from pathlib import Path

TARGET = str(Path(__file__).resolve().parent.parent / "tools" / "lmarun")

ok_names: list[str] = []
fail: list[str] = []


def ck(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        ok_names.append(name)
        print(" ✓ " + name)
    else:
        fail.append(name)
        print(" ✗ " + name + (("  [" + extra + "]") if extra else ""))


def load_lmarun():
    loader = importlib.machinery.SourceFileLoader("lm", TARGET)
    spec = importlib.util.spec_from_loader("lm", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lm"] = mod
    loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- 假 llama
# 关键：假 llama 要像真 llama 一样**自己关掉子 pty 的 ECHO/ICANON**。
# llama.cpp 的 console.cpp 就是这么做的（它自己实现 readline）。
# 如果不关，子 pty 的行规程会额外 echo 一次，测试就无法区分
# 「父终端回显」和「子 pty 回显」。
FAKE = r'''#!/usr/bin/env python3
import os, sys, termios, tty

# 像 llama-cli 那样接管终端：关 ECHO / ICANON，输入立即可读
try:
    tty.setraw(0)
except Exception:
    pass

log = sys.argv[1]
with open(log, "wb", buffering=0) as f:
    while True:
        try:
            data = os.read(0, 4096)
        except OSError:
            break
        if not data:
            break
        f.write(b"[" + data + b"]")
        # 自己回显（模拟 llama 的行编辑回显）
        os.write(1, data)
        if b"\x03" in data:
            break
'''


def spawn_under_pty(argv_tail: list[str]):
    """把 lmarun._inject_first_prompt 放进一个 pty 里跑。

    返回 (master_fd, child_pid)。master 相当于"用户的真实终端"，
    lmarun 的 stdin/stdout 是 slave —— 和用户在 Termux 里跑完全同构。
    """
    master, slave = pty.openpty()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(master)
            os.setsid()
            os.dup2(slave, 0)
            os.dup2(slave, 1)
            os.dup2(slave, 2)
            if slave > 2:
                os.close(slave)
            mod = load_lmarun()
            rc = mod._inject_first_prompt(argv_tail, "")
            os._exit(rc if 0 <= rc < 256 else 0)
        except BaseException:
            os._exit(1)
    os.close(slave)
    return master, pid


def drain(master: int, seconds: float) -> bytes:
    out = b""
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = select.select([master], [], [], 0.1)
        if not r:
            continue
        try:
            chunk = os.read(master, 65536)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    return out


def read_log(log: str) -> bytes:
    p = Path(log)
    if not p.exists():
        return b""
    return p.read_bytes()


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="lmarun_tty_")
    fake = os.path.join(tmpdir, "fake_llama.py")
    log = os.path.join(tmpdir, "input.log")
    with open(fake, "w") as f:
        f.write(FAKE)
    os.chmod(fake, 0o755)

    master, pid = spawn_under_pty([sys.executable, fake, log])
    if master < 0:
        print("✗ 无法创建 pty")
        return 1

    try:
        drain(master, 0.8)          # 等假 llama 起来

        # ------------------------------------------------ 判据 1：无重复
        print("--- A. 输入不重复回显 ---")
        os.write(master, b"abc")    # 注意：不带换行
        time.sleep(0.8)
        screen = drain(master, 0.3)
        got = read_log(log)

        ck("不带换行的输入立刻到达子进程（终端已非 canonical）",
           b"abc" in got, repr(got))
        # 回显次数：假 llama 自己会 write 一次 → 屏幕上应恰好 1 次
        n = screen.count(b"abc")
        ck("屏幕上 abc 只出现 1 次（父终端 ECHO 已关）", n == 1,
           "出现 %d 次；若为 2 说明父终端还在 echo：%r" % (n, screen))

        # ------------------------------------------------ 判据 2：方向键
        print("--- B. 方向键原样转发 ---")
        before = len(read_log(log))
        os.write(master, b"\x1b[D")   # 左方向键
        time.sleep(0.6)
        fresh = read_log(log)[before:]
        ck("方向键 ESC[D 原样到达子进程", b"\x1b[D" in fresh, repr(fresh))

        screen2 = drain(master, 0.3)
        ck("屏幕上不出现 ^[[D 字面量",
           b"^[[D" not in screen2, repr(screen2))

        os.write(master, b"\x1b[A")
        time.sleep(0.4)
        fresh = fresh + read_log(log)[before + len(fresh):]
        ck("方向键 ESC[A 原样到达", b"\x1b[A" in fresh, repr(fresh))

        # ------------------------------------------------ 判据 3：Ctrl+C
        print("--- C. Ctrl+C 单次即终止 ---")
        os.write(master, b"\x03")
        time.sleep(1.5)
        try:
            wpid, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            wpid = pid
        ck("Ctrl+C 后父进程退出", wpid == pid, str(wpid))

        # 退出后 slave 已关闭，检查 master 端 termios 是否还能读到 lflag
        # （已关闭的 pty 会 EIO，说明进程确实走了）
        # 直接查进程：pty master 里可能还有未读的输出缓冲，
        # 用“能不能读”判断进程是否存活会误报。
        import subprocess as sp
        left = sp.run(["pgrep", "-f", "fake_llama[.]py"],
                      capture_output=True).stdout.decode().split()
        ck("无残留子进程", not left, str(left))

    finally:
        try:
            os.close(master)
        except OSError:
            pass
        try:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
        # 清理假 llama 残留
        os.system("pkill -f 'fake_llama[.]py' 2>/dev/null")

    print()
    print("=" * 50)
    print("%d passed, %d failed" % (len(ok_names), len(fail)))
    return 0 if not fail else 1


if __name__ == "__main__":
    sys.exit(main())