#!/usr/bin/env python3
"""进程泄漏回归测试。

事故背景：上一次 llama 进程没被关掉，占满 CPU，
导致前台应用闪退、输入法进程被 LMK 杀掉。

本测试用「假 llama」验证三条路径都不会留下孤儿：
  1. 子进程自己退出
  2. 父进程收到 SIGTERM（finally 会跑）
  3. 子进程被外部 SIGKILL

注意假 llama 必须有「可退出」的行为，否则测试自己会挂住 ——
这就是上一版测试卡死的原因。
"""
import importlib.machinery
import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
import time

TARGET = str(Path(__file__).resolve().parent.parent / "tools" / "lmarun")


def load():
    loader = importlib.machinery.SourceFileLoader("lm", TARGET)
    spec = importlib.util.spec_from_loader("lm", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lm"] = mod
    loader.exec_module(mod)
    return mod


def pids_of(pattern: str) -> list[str]:
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True)
    return [p for p in r.stdout.decode().split() if p.isdigit()]


def write_fake(path: str, sleep_s: float) -> None:
    """假 llama：打提示符，短暂等待后自己退出。"""
    with open(path, "w") as f:
        f.write("#!/bin/sh\n")
        f.write("printf 'Loading...\\n\\n> '\n")
        f.write("sleep %s\n" % sleep_s)
        f.write("echo bye\n")
    os.chmod(path, 0o755)


def main() -> int:
    mod = load()
    tmpdir = tempfile.mkdtemp(prefix="lmarun_test_")
    fake = os.path.join(tmpdir, "fake_llama.sh")
    failures = []

    print("=== 1) 子进程自己退出，父进程应正常收尾 ===")
    write_fake(fake, 1.5)
    rc = mod._inject_first_prompt([fake], "你好")
    time.sleep(0.4)
    left = pids_of("fake_llam[a].sh")
    print("  rc=%s 残留=%s" % (rc, left or "NONE"))
    if left:
        failures.append("用例1：子进程残留")
        for p in left:
            os.kill(int(p), signal.SIGKILL)
    else:
        print("  OK")

    print("=== 2) 父进程被 SIGTERM，finally 应杀掉子进程 ===")
    write_fake(fake, 30)
    code = (
        "import sys, importlib.machinery, importlib.util\n"
        "loader=importlib.machinery.SourceFileLoader('lm',%r)\n" % TARGET
        + "spec=importlib.util.spec_from_loader('lm',loader)\n"
        "mm=importlib.util.module_from_spec(spec); sys.modules['lm']=mm\n"
        "loader.exec_module(mm)\n"
        "mm._inject_first_prompt([%r],'hi')\n" % fake
    )
    p = subprocess.Popen([sys.executable, "-c", code],
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    time.sleep(2.0)
    before = pids_of("fake_llam[a].sh")
    print("  杀父前子进程=%s" % (before or "NONE"))
    if not before:
        print("  警告：没抓到子进程，测试前提不成立")
    p.send_signal(signal.SIGTERM)
    try:
        p.wait(timeout=15)
    except subprocess.TimeoutExpired:
        p.kill()
        failures.append("用例2：父进程不响应 SIGTERM")
    time.sleep(1.2)
    after = pids_of("fake_llam[a].sh")
    print("  杀父后子进程=%s" % (after or "NONE"))
    if after:
        failures.append("用例2：finally 未杀掉子进程")
        for q in after:
            os.kill(int(q), signal.SIGKILL)
    else:
        print("  OK 子进程被清理")

    print("=== 3) 子进程被外部 SIGKILL，父进程应感知并收尾 ===")
    write_fake(fake, 60)
    p = subprocess.Popen([sys.executable, "-c", code],
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    time.sleep(2.0)
    kids = pids_of("fake_llam[a].sh")
    print("  子进程=%s" % (kids or "NONE"))
    for q in kids:
        os.kill(int(q), signal.SIGKILL)
    try:
        rc3 = p.wait(timeout=15)
        print("  父进程已退出 rc=%s" % rc3)
        print("  OK")
    except subprocess.TimeoutExpired:
        p.kill()
        failures.append("用例3：子进程死后父进程卡住")

    print()
    if failures:
        print("FAIL:")
        for f in failures:
            print("  -", f)
        return 1
    print("RESULT: PASS（三种路径都没有孤儿进程）")
    return 0


if __name__ == "__main__":
    sys.exit(main())