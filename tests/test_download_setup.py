#!/usr/bin/env python3
"""下载设置页 + 自定义直链测试。

覆盖：
  A. 文件层 Enter / d 不再立即下载，改为进入设置页
  B. 设置页按键：jk 切换、Esc/q 返回、逐字输入与退格
  C. 自定义直链校验：空、非 http、批量多文件被拦
  D. 默认源走原逻辑（含跳过已下载、批量）
  E. 真实 HTTP：自定义直链能落盘，且 GGUF 头校验仍生效
  F. 真 curses：设置页 4 种尺寸渲染不崩
"""

from __future__ import annotations

import http.server
import os
import pty
import select
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm.catalog_store import FetchResult           # noqa: E402
from ggufmm.config import Config                       # noqa: E402
from ggufmm.download import Downloader                 # noqa: E402
from ggufmm.models import Catalog, CatalogFile         # noqa: E402
import curses                                        # noqa: E402
from ggufmm.tui import (App, Row, _handle_key, draw)   # noqa: E402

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


TMP = Path(tempfile.mkdtemp(prefix="ggufmm_dlsetup_"))
CFG = Config(model_dir=TMP / "model", cache_dir=TMP / "cache")
CFG.ensure_dirs()


def mkfile(name: str, size: int) -> CatalogFile:
    return CatalogFile(path="Q4_K_M/" + name, file_name=name, size=size,
                       kind="gguf", quant_label="Q4_K_M", quant_raw="Q4_K_M",
                       sha256="")


def _cat_raw(files):
    """造一份最小 catalog，让 find_model / 标记解析能真正生效。"""
    return {
        "schema": 1, "generated_at": "t", "source": "test",
        "stats": {"families": 1, "models": 1, "files": len(files)},
        "families": [{"name": "TestFan", "downloads": 1, "models": [{
            "repo_id": "o/repo-GGUF", "downloads": 1, "likes": 0,
            "last_modified": "t", "sha": "s", "kind": "chat",
            "arch": ["transformer"], "openness": "open-weights",
            "pipeline_tag": "text-generation", "series": {},
            "files": [{"path": f.path, "file_name": f.file_name,
                       "size": f.size, "kind": "gguf",
                       "quant_label": f.quant_label,
                       "quant_raw": f.quant_raw, "sha256": ""}
                      for f in files]}]}],
    }


def make_app(files=None) -> App:
    fs = files if files is not None else [mkfile("a.gguf", 1000)]
    a = App(CFG, offline=True)
    a.fetch = FetchResult(Catalog.from_json(_cat_raw(fs), origin="cache"),
                          "cache", 1.0, "x")
    a.level = "files"
    a.repo = "o/repo-GGUF"
    a.rows = [Row(f.file_name or f.path, "", f) for f in fs]
    a.cursor = 0
    return a


# ---------------------------------------------------------------- A
section("A. Enter 先到设置页，不立即下载")
app = make_app()
app.enter()
check("Enter 后没有起 job", app.job is None)
check("Enter 后进入设置页", app.dl_setup is True)
check("设置页带待下载项", len(app.dl_targets) == 1, str(len(app.dl_targets)))
check("默认选中默认源", app.dl_sel == 0, str(app.dl_sel))
check("直链初始为空", app.dl_url == "")

app2 = make_app()
app2.open_download_setup()
check("open_download_setup 也只打开页面",
      app2.job is None and app2.dl_setup is True)

app3 = make_app()
_handle_key(app3, ord("d"))
check("d 键也进设置页", app3.dl_setup is True and app3.job is None)

app4 = make_app()
app4.library.is_downloaded = lambda r, f: True
app4.enter()
check("全部已下载时不进设置页", app4.dl_setup is False and app4.job is None)
check("全部已下载时给出提示", "已在本地" in app4.status, app4.status)


# ---------------------------------------------------------------- B
section("B. 设置页按键")
app = make_app()
app.enter()
_handle_key(app, ord("j"))
check("默认源态：j 下移到自定义直链", app.dl_sel == 1, str(app.dl_sel))
# 输入态下 j/k/q 必须是普通字符（直链里常有）
app.dl_url = ""
_handle_key(app, ord("j"))
_handle_key(app, ord("k"))
check("输入态 j/k 写进链接而不是切换", app.dl_url == "jk", app.dl_url)
app.dl_url = ""
_handle_key(app, curses.KEY_UP)
check("方向键上切回默认源", app.dl_sel == 0, str(app.dl_sel))

app.dl_sel = 1
for ch in "https://e.com/a.gguf":
    _handle_key(app, ord(ch))
check("逐字输入进 dl_url", app.dl_url == "https://e.com/a.gguf", app.dl_url)
_handle_key(app, 127)
check("退格删掉一个字符", app.dl_url == "https://e.com/a.ggu", app.dl_url)

app.dl_sel = 0
before = app.dl_url
_handle_key(app, ord("x"))
check("默认源时输入不进 dl_url", app.dl_url == before, app.dl_url)

_handle_key(app, 27)
check("Esc 关闭设置页", app.dl_setup is False)
check("Esc 清空待下载项", app.dl_targets == [])
check("Esc 有状态提示", "取消" in app.status, app.status)

app = make_app()
app.enter()
_handle_key(app, ord("q"))
check("q 也关闭设置页", app.dl_setup is False)


# ---------------------------------------------------------------- C
section("C. 自定义直链校验")
app = make_app()
app.enter()
app.dl_sel = 1
app.dl_url = ""
app.start_download_from_setup()
check("空直链被拦", app.dl_setup is True and app.job is None)
check("空直链提示已给出", "为空" in app.status, app.status)

app.dl_url = "ftp://e.com/a.gguf"
app.start_download_from_setup()
check("非 http 被拦", app.dl_setup is True and app.job is None)
check("非 http 提示含 http", "http" in app.status, app.status)

appm = make_app([mkfile("a.gguf", 1000), mkfile("b.gguf", 2000)])
appm.marks.add(App._key("o/repo-GGUF", "Q4_K_M/a.gguf"))
appm.marks.add(App._key("o/repo-GGUF", "Q4_K_M/b.gguf"))
appm.open_download_setup()
check("批量进入设置页带 2 项", len(appm.dl_targets) == 2, str(len(appm.dl_targets)))
appm.dl_sel = 1
appm.dl_url = "https://e.com/a.gguf"
appm.start_download_from_setup()
check("批量 + 自定义直链被拦", appm.dl_setup is True and appm.job is None)
check("批量拦截说明单文件限制", "单文件" in appm.status, appm.status)


# ---------------------------------------------------------------- D
section("D. 默认源走原逻辑")
app = make_app()
app.enter()
app.dl_sel = 0
app.start_download_from_setup()
check("默认源 → 起 job", app.job is not None)
check("默认源 → 关设置页", app.dl_setup is False)
check("默认源 → custom_url 为空", app.job.custom_url == "",
      str(app.job.custom_url))
check("默认源 → 进入进度页",
      app.prog is not None and app.prog.kind == "download")
app.job.cancelled = True
if app.job_thread:
    app.job_thread.join(timeout=5)

appm = make_app([mkfile("a.gguf", 1000), mkfile("b.gguf", 2000)])
appm.marks.add(App._key("o/repo-GGUF", "Q4_K_M/a.gguf"))
appm.marks.add(App._key("o/repo-GGUF", "Q4_K_M/b.gguf"))
appm.open_download_setup()
appm.start_download_from_setup()
check("批量默认源 → 起 job", appm.job is not None)
check("批量默认源 → 2 个任务", len(appm.job.tasks) == 2, str(len(appm.job.tasks)))
appm.job.cancelled = True
if appm.job_thread:
    appm.job_thread.join(timeout=5)


# ---------------------------------------------------------------- E
section("E. 真实 HTTP：自定义直链")
BODY = b"GGUF" + b"\x00" * 4092


class RangeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        start = 0
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                start = int(rng.split("=")[1].split("-")[0])
            except ValueError:
                start = 0
        chunk = BODY[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(chunk)))
        if start:
            self.send_header("Content-Range",
                             "bytes %d-%d/%d" % (start, len(BODY) - 1, len(BODY)))
        self.end_headers()
        self.wfile.write(chunk)


class HtmlHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        data = b"<html>not a model</html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

srv_bad = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HtmlHandler)
port_bad = srv_bad.server_address[1]
threading.Thread(target=srv_bad.serve_forever, daemon=True).start()

# E1: 自定义直链，清单 size 故意写成别的值 → 不因体积不符而失败
tmp_e = Path(tempfile.mkdtemp(prefix="ggufmm_custom_"))
cfg_e = Config(model_dir=tmp_e / "model", cache_dir=tmp_e / "cache")
cfg_e.ensure_dirs()
f = mkfile("custom.gguf", 99999)
dl = Downloader(cfg_e, base_url="http://127.0.0.1:%d" % port)
task = dl.fetch("o/r", f, url="http://127.0.0.1:%d/whatever.gguf" % port)
check("自定义直链下载成功", task.status == "moved",
      task.status + " " + task.detail)
check("落盘文件存在",
      task.final_path is not None and task.final_path.exists())
check("落盘内容完整",
      task.final_path is not None and task.final_path.stat().st_size == len(BODY),
      str(task.final_path))
check("自定义直链不按清单体积判失败", task.status != "failed", task.detail)

# E2: 自定义直链内容不是 GGUF → 头校验仍然生效
tmp_bad = Path(tempfile.mkdtemp(prefix="ggufmm_custom_bad_"))
cfg_bad = Config(model_dir=tmp_bad / "model", cache_dir=tmp_bad / "cache")
cfg_bad.ensure_dirs()
dl_bad = Downloader(cfg_bad, base_url="http://127.0.0.1:%d" % port_bad)
f_bad = mkfile("bad.gguf", 21)
task_bad = dl_bad.fetch("o/r", f_bad,
                        url="http://127.0.0.1:%d/x.gguf" % port_bad)
check("非 GGUF 内容被拦", task_bad.status == "failed", task_bad.status)
check("拦截原因提到 GGUF", "GGUF" in task_bad.detail, task_bad.detail)
check("失败时 .part 保留",
      task_bad.part_path is not None and task_bad.part_path.exists())

srv.shutdown()
srv_bad.shutdown()


# ---------------------------------------------------------------- F
section("F. 真 curses 渲染")
ROOT = Path(__file__).resolve().parent.parent
driver = TMP / "drive_setup.py"
driver.write_text('''
import sys, curses
sys.path.insert(0, %r)
from ggufmm.config import load_config
from ggufmm.tui import App, draw
from ggufmm.models import CatalogFile

B = %r
cfg = load_config(None, dict(model_dir=B + '/m', cache_dir=B + '/c'), ensure_dirs=True)
app = App(cfg, offline=True)
app.dl_targets = [('o/some-GGUF', CatalogFile(path='Q4_K_M/a.gguf', file_name='a.gguf',
                  size=4700000000, kind='gguf', quant_label='Q4_K_M',
                  quant_raw='Q4_K_M', sha256=''))]
app.dl_setup = True
app.status = 'x'

def run(stdscr):
    curses.curs_set(0)
    out = []
    draw(stdscr, app); out.append(('default', 1))
    app.dl_sel = 1
    app.dl_url = 'https://hf-mirror.com/o/r/resolve/main/a.gguf'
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
    check("%d\u00d7%d 设置页渲染不崩溃" % (cols, rows), ok,
          "exit=%s %s" % (code, out.strip()[-160:]))


print("\n" + "=" * 50)
print("%d passed, %d failed" % (passed, failed))
sys.exit(0 if failed == 0 else 1)
