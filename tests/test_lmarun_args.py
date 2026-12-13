#!/usr/bin/env python3
"""lmarun 参数与线程策略测试。

核心设计原则（本文件就是它的可执行规格）：
  * **默认保守**：第一次打开不会把机器拖死
  * **上限跟随设备**：8 核设备能选到 8，16 核能选到 16，服务器能到 128
  * **不写死常数**：没有任何「最多 4 核」这种只适配某台机器的限制
  * **手输不受候选列表限制**：候选档只是快捷方式

前两条看起来矛盾，其实不是：默认值和上限是两件事。
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

TARGET = str(Path(__file__).resolve().parent.parent / "tools" / "lmarun")


def load():
    loader = importlib.machinery.SourceFileLoader("lm", TARGET)
    spec = importlib.util.spec_from_loader("lm", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lm"] = mod
    loader.exec_module(mod)
    return mod


m = load()
BIN = Path("/fake/llama-cli")
SRV = Path("/fake/llama-server")
GP = Path("/fake/m.gguf")

ok_names: list[str] = []
fail: list[str] = []


def ck(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        ok_names.append(name)
        print(" ✓ " + name)
    else:
        fail.append(name)
        print(" ✗ " + name + (("  [" + extra + "]") if extra else ""))


def fake_cpu(n: int):
    """临时把 cpu_total 换成固定值，用来模拟不同设备。"""
    orig = m.cpu_total
    m.cpu_total = lambda: n
    return orig


# ------------------------------------------------------------ 默认值保守
print("--- A. 默认值保守（第一屏不伤设备）---")
c = m.ModelConf()
ck("默认 ctx <= 2048", c.ctx <= 2048, str(c.ctx))
ck("默认 predict <= 256", c.predict <= 256, str(c.predict))
ck("默认 threads = 0（表示走 default_threads）", c.threads == 0, str(c.threads))

orig = fake_cpu(8)
d8 = m.default_threads()
m.cpu_total = orig
ck("8 核设备默认 4 线程（不默认跑满）", d8 == 4, str(d8))

orig = fake_cpu(2)
d2 = m.default_threads()
m.cpu_total = orig
ck("2 核设备默认 2 线程", d2 == 2, str(d2))


# ------------------------------------------------------- 上限跟随设备
print("--- B. 上限跟随设备（不写死常数）---")
for n in (2, 4, 6, 8, 12, 16, 32, 128):
    orig = fake_cpu(n)
    mt = m.max_threads()
    steps = m.thread_steps()
    m.cpu_total = orig
    ck(f"{n} 核 → max_threads={n}", mt == n, str(mt))
    ck(f"{n} 核 → 候选含 {n}（能跑满）",
       steps[-1] == n, str(steps))


print("--- C. 候选按设备展开 ---")
orig = fake_cpu(8)
s8 = m.thread_steps()
m.cpu_total = orig
ck("8 核候选 = [1,2,3,4,6,8]", s8 == [1, 2, 3, 4, 6, 8], str(s8))

orig = fake_cpu(4)
s4 = m.thread_steps()
m.cpu_total = orig
ck("4 核候选 = [1,2,3,4]", s4 == [1, 2, 3, 4], str(s4))

orig = fake_cpu(6)
s6 = m.thread_steps()
m.cpu_total = orig
ck("6 核候选含 6（种子集合缺 6 也要补上）", 6 in s6, str(s6))


# --------------------------------------------------- compose_args 钳制
print("--- D. compose_args 钳制（上界是本机核数）---")
orig = fake_cpu(8)
a = m.compose_args(BIN, GP, m.ModelConf(threads=8))
m.cpu_total = orig
ck("8 核设备配 8 → -t 8（不被砍到 4）",
   "-t" in a and a[a.index("-t") + 1] == "8", str(a))

orig = fake_cpu(16)
a = m.compose_args(BIN, GP, m.ModelConf(threads=12))
m.cpu_total = orig
ck("16 核设备配 12 → -t 12", "-t" in a and a[a.index("-t") + 1] == "12", str(a))

orig = fake_cpu(4)
a = m.compose_args(BIN, GP, m.ModelConf(threads=64))
m.cpu_total = orig
ck("4 核设备配 64 → 夹到 4", "-t" in a and a[a.index("-t") + 1] == "4", str(a))

orig = fake_cpu(8)
a = m.compose_args(BIN, GP, m.ModelConf(threads=99999))
m.cpu_total = orig
ck("荒谬值 99999 → 夹到本机核数 8",
   "-t" in a and a[a.index("-t") + 1] == "8", str(a))


# --------------------------------------------------- 手输任意值
print("--- E. 手输任意值（不只限于候选档）---")
orig = fake_cpu(8)
conf = m.ModelConf()
st = m.apply_value(conf, 0, "6144")
ck("手输 ctx=6144 生效（不在候选档里也可以）", conf.ctx == 6144, str(conf.ctx))
ck("回显包含 6144", "6144" in st, st)

st = m.apply_value(conf, 1, "3000")
ck("手输 predict=3000 生效", conf.predict == 3000, str(conf.predict))

st = m.apply_value(conf, 1, "-1")
ck("手输 predict=-1 = 不限", conf.predict == -1, str(conf.predict))

st = m.apply_value(conf, 2, "8")
ck("8 核设备手输 8 核生效", conf.threads == 8, str(conf.threads))
m.cpu_total = orig

orig = fake_cpu(4)
conf2 = m.ModelConf()
st = m.apply_value(conf2, 2, "8")
m.cpu_total = orig
ck("4 核设备手输 8 核 → 夹到 4", conf2.threads == 4, str(conf2.threads))
ck("夹紧时给出说明", "已夹紧" in st, st)

st = m.apply_value(conf, 0, "abc")
ck("非整数被拒绝并提示", "不是整数" in st, st)


# --------------------------------------------------- 其它参数
print("--- F. 其它参数 ---")
orig = fake_cpu(8)
a = m.compose_args(BIN, GP, m.ModelConf())
m.cpu_total = orig
ck("默认 ctx 传进 -c", "-c" in a and a[a.index("-c") + 1] == "2048", str(a))
ck("默认 predict 传进 -n", "-n" in a and a[a.index("-n") + 1] == "256", str(a))
ck("首句不进 argv（走 pty 注入）",
   "你好" not in " ".join(m.compose_args(BIN, GP, m.ModelConf(first_prompt="你好"))))

a = m.compose_args(BIN, GP, m.ModelConf(predict=-1))
ck("predict=-1 时不传 -n", "-n" not in a, str(a))

a = m.compose_args(SRV, GP, m.ModelConf(), True, 9090)
ck("server 有 --port 9090",
   "--port" in a and a[a.index("--port") + 1] == "9090", str(a))
ck("server 不传 -n", "-n" not in a, str(a))

a = m.compose_args(BIN, GP, m.ModelConf(extra="--top-k 40"))
ck("extra 透传 --top-k 40",
   "--top-k" in a and a[a.index("--top-k") + 1] == "40", str(a))

ck("ctx 候选覆盖到 32768", max(m.CTX_STEPS) >= 32768, str(m.CTX_STEPS))
ck("predict 候选含 -1（不限）", -1 in m.PREDICT_STEPS, str(m.PREDICT_STEPS))

print("--- G. exec_launch 必须守护，不能 execv ---")
import inspect
src = inspect.getsource(m.exec_launch)
ck("exec_launch 调用 _inject_first_prompt（有守护层）",
   "_inject_first_prompt" in src)
# 用 ast 找真正的函数调用节点 —— 字符串/注释里提到 execv 不算。
# inspect.getsource 返回的代码带顶层缩进，必须 dedent 才能解析。
import ast
import textwrap
tree = ast.parse(textwrap.dedent(src))
calls = [n.func.attr for n in ast.walk(tree)
         if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
names = [n.func.id for n in ast.walk(tree)
         if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
ck("exec_launch 里没有真正的 execv 调用",
   "execv" not in calls, "发现 execv，会失去清理能力")
ck("exec_launch 会调用 _inject_first_prompt",
   "_inject_first_prompt" in names, str(calls + names))

print()
print("=" * 50)
print("%d passed, %d failed" % (len(ok_names), len(fail)))
sys.exit(1 if fail else 0)
