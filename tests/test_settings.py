#!/usr/bin/env python3
"""设置页测试：手动更新索引 + 外链打开。

覆盖：
  A. settings_items 结构：1 个 refresh + 3 个 link
  B. activate_setting：refresh → pending_refresh；link → 调 open_url
  C. refresh_catalog：远程成功 / 回落旧缓存 / 离线 三种结果提示
  D. 按键：s 打开、s/Esc/q 关闭、↑↓ 移动、Enter 执行
  E. 真 curses：设置页在 4 种尺寸下渲染不崩
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm import about                              # noqa: E402
from ggufmm.catalog_store import FetchResult          # noqa: E402
from ggufmm.config import Config                      # noqa: E402
from ggufmm.models import Catalog                     # noqa: E402
from ggufmm.tui import (App, _handle_key, draw,       # noqa: E402
                        settings_items)

passed = failed = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


TMP = Path(tempfile.mkdtemp(prefix="ggufmm_settings_"))
CFG = Config(model_dir=TMP / "model", cache_dir=TMP / "cache")
CFG.ensure_dirs()


def make_app():
    a = App(CFG)
    a.fetch = FetchResult(Catalog(origin="cache"), "cache", 1.0, "缓存 1.0 天")
    a.rebuild()
    return a


# ---------------------------------------------------------------- A
print("--- A. settings_items 结构 ---")
items = settings_items()
check("共 5 项（1 refresh + 1 download_source + 3 link）", len(items) == 5, str(items))
check("首项是 refresh", items[0][0] == "refresh", str(items[0]))
check("第 2 项是 download_source", items[1][0] == "download_source", str(items[1]))
check("其余都是 link", all(k == "link" for k, _, _ in items[2:]), str(items))
urls = [a for _, _, a in items[2:]]
check("含项目仓库 URL", about.PROJECT_URL in urls, str(urls))
check("含索引仓库 URL", about.CATALOG_REPO_URL in urls, str(urls))
check("含作者主页 URL", about.AUTHOR_URL in urls, str(urls))
check("标题包含『手动更新索引』", "手动更新索引" in items[0][1], items[0][1])


# ---------------------------------------------------------------- B
print("--- B. activate_setting 行为 ---")
app = make_app()
app.show_settings = True
app.settings_cursor = 0
app.activate_setting()
check("refresh → 打开索引来源设置页", app.idx_setup is True)
check("refresh → 关闭设置页", app.show_settings is False)
check("refresh 不立即联网", app.pending_refresh is False and app.prog is None)
check("状态提示选来源", "来源" in app.status, app.status)

app = make_app()
app.show_settings = True
app.settings_cursor = 2
called: list[str] = []


def fake_open(url: str):
    called.append(url)
    return True, f"已打开：{url}"


orig_open = about.open_url
import ggufmm.tui as tui_mod                      # noqa: E402
tui_mod.open_url = fake_open
app.activate_setting()
tui_mod.open_url = orig_open
check("link → 调用 open_url", called and called[0] == about.PROJECT_URL, str(called))
check("link 后状态提示包含 URL", about.PROJECT_URL in app.status, app.status)


# ---------------------------------------------------------------- C
print("--- C. refresh_catalog 三种结果 ---")
# C1: 离线
app = make_app()
app.offline = True
app.refresh_catalog()
check("离线时提示未发起更新", "离线" in app.status, app.status)

# C2: 远程成功
app = make_app()
remote = FetchResult(Catalog(origin="remote"), "remote", 0.0, "来自远程发布")


class FakeStore:
    mode = "remote"

    def load(self, **kw):
        if self.mode == "remote":
            return remote
        if self.mode == "fallback":
            return FetchResult(Catalog(origin="cache"), "cache", 3.0,
                               "远程不可用，沿用 3.0 天前的缓存")
        raise RuntimeError("boom")


app.store = FakeStore()
app.refresh_catalog()
check("远程成功 → 状态说『索引已更新』", app.status.startswith("索引已更新"),
      app.status)
check("远程成功 → fetch 换成新结果", app.fetch is remote)

# C3: 回落旧缓存
app = make_app()
fake = FakeStore()
fake.mode = "fallback"
app.store = fake
app.refresh_catalog()
check("回落旧缓存 → 提示『更新未成功』",
      "未成功" in app.status and "本地缓存" in app.status, app.status)


# ---------------------------------------------------------------- D
print("--- D. 按键 ---")
app = make_app()
check("初始不在设置页", app.show_settings is False)
_handle_key(app, ord("s"))
check("按 s 打开设置页", app.show_settings is True)
check("打开时游标归零", app.settings_cursor == 0)

_handle_key(app, ord("j"))
check("j 下移", app.settings_cursor == 1, str(app.settings_cursor))
_handle_key(app, ord("k"))
check("k 上移", app.settings_cursor == 0, str(app.settings_cursor))

_handle_key(app, 27)                       # Esc
check("Esc 关闭设置页", app.show_settings is False)

_handle_key(app, ord("s"))
_handle_key(app, ord("s"))
check("设置页里再按 s 关闭", app.show_settings is False)

# Enter 执行 refresh → 进入索引来源设置页
app = make_app()
_handle_key(app, ord("s"))
_handle_key(app, 10)
check("Enter 在 refresh 项 → 索引来源设置页",
      app.idx_setup is True)

# r 键也进索引来源设置页
app = make_app()
_handle_key(app, ord("r"))
check("r 键 → 索引来源设置页", app.idx_setup is True)
check("r 键 不立即置 pending_refresh", app.pending_refresh is False)

# 设置页打开时不应触发主界面动作
app = make_app()
app.show_settings = True
before = len(app.marks)
_handle_key(app, ord("a"))
check("设置页里按键不穿透到主界面（a 不标记）", len(app.marks) == before)
check("设置页仍然开着", app.show_settings is True)


# ---------------------------------------------------------------- E
print("--- E. 真 curses 渲染（4 尺寸）---")
import os                                         # noqa: E402
import pty                                        # noqa: E402
import select                                     # noqa: E402
import subprocess                                 # noqa: E402
import time                                       # noqa: E402

driver = TMP / "drive_settings.py"
ROOT = Path(__file__).resolve().parent.parent
driver.write_text(f'''
import sys, curses
sys.path.insert(0, {str(ROOT)!r})
from ggufmm.config import load_config
from ggufmm.tui import App, draw

cfg = load_config(None, dict(model_dir={str(TMP / "model")!r},
                            cache_dir={str(TMP / "cache")!r}), ensure_dirs=True)
app = App(cfg, offline=True)
app.load_catalog()
app.rebuild()
app.show_settings = True
app.settings_cursor = 1

def run(stdscr):
    curses.curs_set(0)
    draw(stdscr, app)
    print("DRAWN=OK")
    return 0

print("EXIT=" + str(curses.wrapper(run)))
''', encoding="utf-8")


def run_in_pty(script: Path, env: dict, timeout: float = 30.0):
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen([sys.executable, str(script)],
                                stdin=slave, stdout=slave, stderr=slave,
                                env=env, close_fds=True)
        os.close(slave)
        slave = -1
        chunks: list[bytes] = []
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                proc.kill()
                return -9, b"".join(chunks).decode("utf-8", "replace")
            r, _, _ = select.select([master], [], [], min(0.3, remaining))
            if r:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
            if proc.poll() is not None:
                while True:
                    r, _, _ = select.select([master], [], [], 0.1)
                    if not r:
                        break
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                break
        return proc.wait(timeout=5), b"".join(chunks).decode("utf-8", "replace")
    finally:
        if slave != -1:
            try:
                os.close(slave)
            except OSError:
                pass
        try:
            os.close(master)
        except OSError:
            pass


for cols, rows in ((80, 24), (60, 20), (40, 14), (100, 30)):
    env = dict(os.environ, TERM="xterm-256color",
               LINES=str(rows), COLUMNS=str(cols))
    code, out = run_in_pty(driver, env)
    check(f"{cols}×{rows} 设置页渲染不崩溃", code == 0 and "DRAWN=OK" in out,
          f"exit={code} {out[-120:]!r}")

shutil.rmtree(TMP, ignore_errors=True)

print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)