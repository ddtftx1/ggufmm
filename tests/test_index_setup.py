#!/usr/bin/env python3
"""索引来源设置页测试：更新索引前先选源。

背景：按 r / 设置页「手动更新索引」直接联网拉 catalog 的行为与下载设置页不一致；
用户要求更新索引也要先进入页面，可选默认源或填自定义链接。

覆盖：
  A. r / 设置页 refresh 项不再立即联网，进入索引来源设置页
  B. 设置页按键：jk 切换、Esc/q 返回、逐字输入与退格
  C. 自定义链接校验：空、非 http
  D. 默认源真正开始 → 进度页 + 后台线程
  E. catalog_store.load(url=...) 透传到 _fetch_remote，且默认源不受影响
  F. 真 curses：设置页 4 种尺寸渲染不崩
"""

from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm.catalog_store import FetchResult          # noqa: E402
from ggufmm.config import Config                      # noqa: E402
from ggufmm.models import Catalog                     # noqa: E402
import curses                                        # noqa: E402
from ggufmm.tui import App, _handle_key, draw         # noqa: E402

passed = failed = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f" \u2713 {name}")
    else:
        failed += 1
        print(f" \u2717 {name}" + (f"  [{extra}]" if extra else ""))


def section(t: str) -> None:
    print(f"\n--- {t} ---")


TMP = Path(tempfile.mkdtemp(prefix="ggufmm_idxsetup_"))
CFG = Config(model_dir=TMP / "model", cache_dir=TMP / "cache")
CFG.ensure_dirs()


def make_app() -> App:
    a = App(CFG, offline=False)
    a.fetch = FetchResult(Catalog(origin="cache"), "cache", 1.0, "x")
    a.rebuild()
    return a


# ---------------------------------------------------------------- A
section("A. 更新索引先到设置页，不立即联网")
app = make_app()
_handle_key(app, ord("r"))
check("r 后进入索引来源设置页", app.idx_setup is True)
check("r 后没有起进度页", app.prog is None)
check("r 后没有置 pending_refresh", app.pending_refresh is False)
check("r 后线程未启动", app.prog_thread is None)
check("默认选中默认源", app.idx_sel == 0, str(app.idx_sel))
check("链接初始为空", app.idx_url == "")

app2 = make_app()
app2.show_settings = True
app2.settings_cursor = 0
app2.activate_setting()
check("设置页 refresh 项也进设置页", app2.idx_setup is True)
check("设置页被关掉", app2.show_settings is False)
check("设置页 refresh 不直接联网", app2.prog is None and app2.pending_refresh is False)

# 离线时 r 不开放
app3 = make_app()
app3.offline = True
app3.open_index_setup()
check("离线时不进设置页", app3.idx_setup is False)
check("离线给出提示", "离线" in app3.status, app3.status)


# ---------------------------------------------------------------- B
section("B. 设置页按键")
app = make_app()
app.open_index_setup()
_handle_key(app, ord("j"))
check("默认源态：j 下移到自定义链接", app.idx_sel == 1, str(app.idx_sel))
# 输入态下 j/k/q 必须是普通字符（链接里经常有）
_handle_key(app, ord("j"))
check("输入态 j 不再切换选项", app.idx_sel == 1, str(app.idx_sel))
_handle_key(app, ord("k"))
check("输入态 k 不再切换选项", app.idx_sel == 1, str(app.idx_sel))
check("输入态 jk 进入链接", app.idx_url == "jk", app.idx_url)
app.idx_url = ""
_handle_key(app, curses.KEY_UP)
check("方向键上切回默认源", app.idx_sel == 0, str(app.idx_sel))

app.idx_sel = 1
for ch in "https://e.com/catalog.json":
    _handle_key(app, ord(ch))
check("逐字输入进 idx_url", app.idx_url == "https://e.com/catalog.json",
      app.idx_url)
_handle_key(app, 127)
check("退格删掉一个字符", app.idx_url == "https://e.com/catalog.jso", app.idx_url)

app.idx_sel = 0
before = app.idx_url
_handle_key(app, ord("x"))
check("默认源时输入不进 idx_url", app.idx_url == before, app.idx_url)

_handle_key(app, 27)
check("Esc 关闭设置页", app.idx_setup is False)
check("Esc 清空自填链接", app.idx_url == "")
check("Esc 有状态提示", "取消" in app.status, app.status)

app = make_app()
app.open_index_setup()
_handle_key(app, ord("q"))
check("q 也关闭设置页", app.idx_setup is False)


# ---------------------------------------------------------------- C
section("C. 自定义链接校验")
app = make_app()
app.open_index_setup()
app.idx_sel = 1
app.idx_url = ""
app.start_index_refresh_from_setup()
check("空链接被拦", app.idx_setup is True and app.prog is None)
check("空链接提示已给出", "为空" in app.status, app.status)

app.idx_url = "ftp://e.com/catalog.json"
app.start_index_refresh_from_setup()
check("非 http 被拦", app.idx_setup is True and app.prog is None)
check("非 http 提示含 http", "http" in app.status, app.status)


# ---------------------------------------------------------------- D
section("D. 默认源真正开始")


class FakeStore:
    """记录 store.load 收到的 url 参数。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def load(self, **kw):
        self.calls.append(dict(kw))
        return FetchResult(Catalog(origin="remote"), "remote", 0.0, "来自远程发布")


app = make_app()
app.store = FakeStore()
app.open_index_setup()
app.start_index_refresh_from_setup()
check("默认源 → 关设置页", app.idx_setup is False)
check("默认源 → 起进度页", app.prog is not None and app.prog.kind == "catalog")
check("默认源 → 起线程", app.prog_thread is not None)
if app.prog_thread:
    app.prog_thread.join(timeout=5)
app.drain_progress()
call = app.store.calls[0] if app.store.calls else {}
check("默认源不传 url", "url" not in call, str(call.get("url")))
check("默认源 force_refresh=True", call.get("force_refresh") is True)
check("默认源走完 → 状态说已更新", "索引已更新" in app.status, app.status)

# 自定义链接
app = make_app()
app.store = FakeStore()
app.open_index_setup()
app.idx_sel = 1
app.idx_url = "https://e.com/catalog.json"
app.start_index_refresh_from_setup()
check("自定义链接 → 关设置页", app.idx_setup is False)
check("自定义链接 → 起线程", app.prog_thread is not None)
if app.prog_thread:
    app.prog_thread.join(timeout=5)
app.drain_progress()
call = app.store.calls[0] if app.store.calls else {}
check("自定义链接 → 透传 url",
      call.get("url") == "https://e.com/catalog.json", str(call.get("url")))
check("自定义链接 → 进度页标题带来源",
      app.prog is not None and "自定义来源" in app.prog.title,
      app.prog.title if app.prog else "")


# ---------------------------------------------------------------- E
section("E. catalog_store.load(url=...) 透传")
from ggufmm.catalog_store import CatalogStore            # noqa: E402

seen: list[str] = []


class CaptureStore(CatalogStore):
    """只验证 url 透传到 _fetch_remote；不真联网。"""

    def _fetch_remote(self, status=None, progress=None, url=None):
        seen.append(url or self.cfg.catalog_url)
        return Catalog(origin="remote")


c2 = Config(model_dir=TMP / "m2", cache_dir=TMP / "c2",
            catalog_url="https://default.example/catalog.json")
c2.ensure_dirs()
st = CaptureStore(c2)
st.load(force_refresh=True, offline=False)
st.load(force_refresh=True, offline=False, url="https://custom.example/cat.json")
check("不传 url 用 cfg.catalog_url",
      seen[0] == "https://default.example/catalog.json", str(seen[0]))
check("传 url 则覆盖", seen[1] == "https://custom.example/cat.json", str(seen[1]))


# ---------------------------------------------------------------- F
section("F. 真 curses 渲染")
ROOT = Path(__file__).resolve().parent.parent
driver = TMP / "drive_idx.py"
driver.write_text('''
import sys, curses
sys.path.insert(0, %r)
from ggufmm.config import load_config
from ggufmm.tui import App, draw

B = %r
cfg = load_config(None, dict(model_dir=B + '/m', cache_dir=B + '/c'), ensure_dirs=True)
app = App(cfg, offline=False)
app.idx_setup = True
app.status = 'x'

def run(stdscr):
    curses.curs_set(0)
    out = []
    draw(stdscr, app); out.append(('default', 1))
    app.idx_sel = 1
    app.idx_url = 'https://hf-mirror.com/x/catalog.json'
    draw(stdscr, app); out.append(('custom', 1))
    app.status = ''
    draw(stdscr, app); out.append(('nostatus', 1))
    print('STAGES=' + repr(out))
    return 0

print('EXIT=' + str(curses.wrapper(run)))
''' % (str(ROOT), str(TMP)), encoding="utf-8")


def run_in_pty(script: Path, env: dict, timeout: float = 45.0):
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen([sys.executable, str(script)],
                                stdin=slave, stdout=slave, stderr=slave,
                                env=env, close_fds=True)
        os.close(slave)
        slave = -1
        chunks: list[bytes] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                try:
                    buf = os.read(master, 65536)
                except OSError:
                    break
                if not buf:
                    break
                chunks.append(buf)
            if proc.poll() is not None:
                while True:
                    r, _, _ = select.select([master], [], [], 0.1)
                    if not r:
                        break
                    try:
                        buf = os.read(master, 65536)
                    except OSError:
                        break
                    if not buf:
                        break
                    chunks.append(buf)
                break
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return proc.returncode, b"".join(chunks).decode("utf-8", "replace")
    finally:
        if slave != -1:
            os.close(slave)
        os.close(master)


for rows, cols in ((24, 80), (20, 60), (14, 40), (30, 100)):
    env = dict(os.environ)
    env.update({"LINES": str(rows), "COLUMNS": str(cols),
                "TERM": "xterm-256color", "LC_ALL": "C.UTF-8",
                "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"})
    code, out = run_in_pty(driver, env)
    ok = (code == 0 and "STAGES=" in out
          and all(s in out for s in ("default", "custom", "nostatus")))
    check("%d\u00d7%d \u7d22\u5f15\u6765\u6e90\u9875\u6e32\u67d3\u4e0d\u5d29\u6e83" % (cols, rows), ok,
          "exit=%s %s" % (code, out.strip()[-160:]))


print("\n" + "=" * 50)
print("%d passed, %d failed" % (passed, failed))
sys.exit(0 if failed == 0 else 1)
