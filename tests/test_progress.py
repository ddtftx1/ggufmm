#!/usr/bin/env python3
"""独立进度页测试：两条进度条 + 后台刷新。

覆盖：
  A. ProgressJob 比例计算
  B. DownloadJob.total_bytes 聚合
  C. 进度事件映射（download / index 两种 phase）
  D. drain_progress：fetch / cancelled / error 三种收尾
  E. catindex.build_index 进度回调（含取消中止）
  F. 按键：进度页 Esc 中断、完成后任意键返回
  G. 真 curses：进度页在 4 种尺寸下渲染不崩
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

from ggufmm import catindex                              # noqa: E402
from ggufmm.catalog_store import FetchResult             # noqa: E402
from ggufmm.config import Config                         # noqa: E402
from ggufmm.models import Catalog, CatalogFile           # noqa: E402
from ggufmm.tui import (App, DownloadJob, ProgressJob,   # noqa: E402
                        _handle_key, draw)
from ggufmm.download import DownloadTask                 # noqa: E402

passed = failed = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


def section(t: str) -> None:
    print(f"\n--- {t} ---")


TMP = Path(tempfile.mkdtemp(prefix="ggufmm_progress_"))
CFG = Config(model_dir=TMP / "model", cache_dir=TMP / "cache")
CFG.ensure_dirs()


def make_app():
    a = App(CFG, offline=True)
    a.fetch = FetchResult(Catalog(origin="cache"), "cache", 1.0, "缓存 1.0 天")
    a.rebuild()
    return a


def mkfile(name: str, size: int) -> CatalogFile:
    return CatalogFile(path=f"{name}", file_name=name, size=size, kind="gguf",
                       quant_label="Q4_K_M", quant_raw="Q4_K_M", sha256="")


# ---------------------------------------------------------------- A
section("A. ProgressJob 比例")
pj = ProgressJob()
check("空进度 → cur 0", pj.cur_ratio() == 0.0)
check("空进度 → tot 0", pj.tot_ratio() == 0.0)
pj.cur_done, pj.cur_total = 50, 200
pj.tot_done, pj.tot_total = 3, 10
check("cur 50/200 = 0.25", abs(pj.cur_ratio() - 0.25) < 1e-9, str(pj.cur_ratio()))
check("tot 3/10 = 0.3", abs(pj.tot_ratio() - 0.3) < 1e-9, str(pj.tot_ratio()))
pj.cur_done = 999
check("超量夹到 1.0", pj.cur_ratio() == 1.0, str(pj.cur_ratio()))


# ---------------------------------------------------------------- B
section("B. DownloadJob.total_bytes 聚合")
f1, f2, f3 = mkfile("a.gguf", 1000), mkfile("b.gguf", 2000), mkfile("c.gguf", 4000)
job = DownloadJob(items=[("r", f1), ("r", f2), ("r", f3)],
                  tasks=[DownloadTask(repo_id="r", file=f1),
                         DownloadTask(repo_id="r", file=f2),
                         DownloadTask(repo_id="r", file=f3)])
job.tasks[0].bytes_done, job.tasks[0].bytes_total = 500, 1000
job.tasks[1].bytes_done, job.tasks[1].bytes_total = 2000, 2000
done, total = job.total_bytes()
check("总量 = 1000+2000+4000", total == 7000, str(total))
check("已下 = 500+2000+0", done == 2500, str(done))


# ---------------------------------------------------------------- C
section("C. 进度事件映射")
app = make_app()
pj = app.open_progress("catalog")
check("open_progress(catalog) → kind", app.prog is pj and pj.kind == "catalog")
check("两条进度条都有名字", bool(pj.cur_name) and bool(pj.tot_name))

app._apply_progress_event(pj, {"phase": "download", "done": 1 << 20,
                               "total": 8 << 20, "label": "catalog.json"})
check("download → phase=download", pj.phase == "download", pj.phase)
check("download → 当前项只算下载 1M/8M",
      pj.cur_done == 1 << 20 and pj.cur_total == 8 << 20,
      f"{pj.cur_done}/{pj.cur_total}")
check("download → 总进度是整段 1M/16M（下载+解析）",
      pj.tot_done == 1 << 20 and pj.tot_total == 16 << 20,
      f"{pj.tot_done}/{pj.tot_total}")
check("download → 两条条不是同一个",
      (pj.cur_total != pj.tot_total) or (pj.cur_done != pj.tot_done))
check("download → 总进度有阶段说明", "下载" in pj.tot_note, pj.tot_note)
check("download → 提示拉取", "拉取" in pj.step, pj.step)
check("download → 总进度单位是字节", pj.tot_unit == "", pj.tot_unit)

app._apply_progress_event(pj, {"phase": "index", "done": 120,
                               "total": 53865, "offset": 3 << 20,
                               "size": 8 << 20, "label": "a/q1"})
check("index → phase=index", pj.phase == "index", pj.phase)
check("index → 当前项字节 3M/8M",
      pj.cur_done == 3 << 20 and pj.cur_total == 8 << 20,
      f"{pj.cur_done}/{pj.cur_total}")
check("index → 总进度接着下载走 11M/16M",
      pj.tot_done == 11 << 20 and pj.tot_total == 16 << 20,
      f"{pj.tot_done}/{pj.tot_total}")
check("index → 总进度单位仍是字节", pj.tot_unit == "", pj.tot_unit)
check("index → 总进度阶段说明含解析", "解析" in pj.tot_note, pj.tot_note)
check("index → 当前项显示模型名", pj.cur_label == "a/q1", pj.cur_label)
check("index → 当前名字是『解析模型』", "解析" in pj.cur_name, pj.cur_name)

# 从缓存直接解析（没经过下载阶段）：span 从事件 size 补上
pj2 = app.open_progress("catalog")
app._apply_progress_event(pj2, {"phase": "index", "done": 1, "total": 9,
                                "offset": 500, "size": 1000, "label": "b/q2"})
check("缓存直接解析 → span 取自 size", pj2.tot_total == 2000, str(pj2.tot_total))
check("缓存直接解析 → 总进度 1500/2000",
      pj2.tot_done == 1500 and pj2.tot_total == 2000,
      f"{pj2.tot_done}/{pj2.tot_total}")


# ---------------------------------------------------------------- D
section("D. drain_progress 三种收尾")

# D1: 正常 fetch
app = make_app()
pj = app.open_progress("catalog")
remote = FetchResult(Catalog(origin="remote"), "remote", 0.0, "来自远程发布")
app.prog_q.put(("progress", {"phase": "index", "done": 5, "total": 10,
                             "offset": 1, "size": 2, "label": "x"}))
app.prog_q.put(("fetch", remote))
app.drain_progress()
check("fetch → done", pj.done is True)
check("fetch → ok", pj.ok is True)
check("fetch → fetch 已替换", app.fetch is remote)
check("fetch → 状态『索引已更新』", "索引已更新" in app.status, app.status)
check("fetch → 进度事件已应用", pj.cur_label == "x")

# D2: 取消
app = make_app()
pj = app.open_progress("catalog")
app.prog_q.put(("cancelled", None))
app.drain_progress()
check("cancelled → done", pj.done is True)
check("cancelled → cancelled 标记", pj.cancelled is True)
check("cancelled → 说明提到未改动", "未改动" in pj.message, pj.message)

# D3: 失败
app = make_app()
pj = app.open_progress("catalog")
app.prog_q.put(("error", "boom"))
app.drain_progress()
check("error → done", pj.done is True)
check("error → ok False", pj.ok is False)
check("error → 消息含原因", "boom" in pj.message, pj.message)

# D4: 页面已关，事件不崩
app = make_app()
app.open_progress("catalog")
app.close_progress()
app.prog_q.put(("progress", {"phase": "index", "done": 1, "total": 1}))
app.drain_progress()
check("页面关闭后多余事件被丢弃", app.prog is None)

# D5: 下载投影
app = make_app()
fa = mkfile("a.gguf", 1000)
app.job = DownloadJob(items=[("r", fa)],
                      tasks=[DownloadTask(repo_id="r", file=fa)])
app.job.tasks[0].bytes_done, app.job.tasks[0].bytes_total = 400, 1000
pj = app.open_progress("download")
app._sync_download_progress()
check("下载投影 → 当前 0.4", abs(pj.cur_ratio() - 0.4) < 1e-9, str(pj.cur_ratio()))
check("下载投影 → 总进度同步", pj.tot_total == 1000, str(pj.tot_total))
check("下载投影 → 名字带序号", "1/1" in pj.cur_name, pj.cur_name)


# ---------------------------------------------------------------- E
section("E. build_index 进度回调")

RAW = {"schema": 1, "generated_at": "t", "source": "s",
       "stats": {"models": 3},
       "families": [{"name": "F1", "downloads": 1, "models": [
           {"repo_id": f"a/m{i}", "downloads": 1, "likes": 0,
            "last_modified": "t", "sha": "s", "kind": "chat",
            "arch": ["transformer"], "openness": "open-weights",
            "files": [{"path": "Q4_K_M/x.gguf", "file_name": "x.gguf",
                       "size": 10, "kind": "gguf",
                       "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                       "sha256": "aa"}]}
           for i in range(3)]}]}

json_path = TMP / "big.json"
json_path.write_text(json.dumps(RAW), encoding="utf-8")
idx_path = TMP / "big.json.idx"

events: list[dict] = []
catindex.build_index(json_path, idx_path, progress=events.append)
stages = [e["stage"] for e in events]
check("有 prepare 事件", "prepare" in stages, str(stages))
check("有 index 事件", stages.count("index") == 3, str(stages))
check("有 finalize 事件", "finalize" in stages, str(stages))
check("有 done 事件", stages[-1] == "done", str(stages))
idx_events = [e for e in events if e["stage"] == "index"]
check("index 事件带模型总数 3",
      all(e["total"] == 3 for e in idx_events), str(idx_events[:1]))
check("index 事件 done 递增 1,2,3",
      [e["done"] for e in idx_events] == [1, 2, 3],
      str([e["done"] for e in idx_events]))
check("index 事件带 label", all(e["label"].startswith("a/m") for e in idx_events))
check("index 事件带字节总量",
      all(e["size"] == json_path.stat().st_size for e in idx_events))
check("索引文件已生成", idx_path.exists())

# 取消：回调抛异常 → 临时库不落地
idx2 = TMP / "cancel.idx"

def boom(ev: dict) -> None:
    if ev["stage"] == "index":
        raise catindex.IndexBuildCancelled("test")

try:
    catindex.build_index(json_path, idx2, progress=boom)
    raised = False
except catindex.IndexBuildCancelled:
    raised = True
check("取消抛 IndexBuildCancelled", raised is True)
check("取消后不留索引文件", not idx2.exists())
check("取消后不留 .building 临时库",
      not (TMP / "cancel.idx.building").exists())

# 默认行为（不传 progress）不受影响
idx3 = TMP / "noprog.idx"
catindex.build_index(json_path, idx3)
check("不传 progress 照常建索引", idx3.exists())
check("索引可打开且模型数正确",
      catindex.load_indexed_catalog(json_path, index_path=idx3).model_count == 3)


# ---------------------------------------------------------------- F
section("F. 按键")
app = make_app()
pj = app.open_progress("catalog")
check("初始未完成", pj.done is False)
_handle_key(app, 27)
check("Esc → 请求中断", pj.cancelled is True, str(pj.cancelled))
check("中断提示可见", "中断" in pj.step, pj.step)
pj.done = True
pj.ok = True
pj.message = "索引已更新"
_handle_key(app, ord("x"))
check("完成后任意键关页", app.prog is None)

app = make_app()
app.job = DownloadJob(items=[], tasks=[])
pj = app.open_progress("download")
_handle_key(app, ord("q"))
check("下载页 q 也中断", pj.cancelled is True)
check("同时置 job.cancelled", app.job.cancelled is True)


# ---------------------------------------------------------------- G
section("G. 真 curses 渲染")
ROOT = Path(__file__).resolve().parent.parent
driver = TMP / "drive_prog.py"
driver.write_text(f'''
import sys, curses
sys.path.insert(0, {str(ROOT)!r})
from ggufmm.config import load_config
from ggufmm.tui import App, draw

cfg = load_config(None, dict(model_dir={str(TMP / "model")!r},
                            cache_dir={str(TMP / "cache")!r}), ensure_dirs=True)
app = App(cfg, offline=True)
app.fetch = None
pj = app.open_progress("catalog")
pj.step = "正在解析并写入索引…"
pj.phase = "index"
pj.cur_name = "当前解析的模型"
pj.cur_label = "o/some-GGUF"
pj.cur_done, pj.cur_total = 300, 1000
pj.tot_name = "总进度"
pj.tot_done, pj.tot_total = 120, 53865
pj.tot_unit = "个模型"

def run(stdscr):
    curses.curs_set(0)
    stdscr.keypad(True)
    out = []
    draw(stdscr, app); out.append(("index", 1))
    # 下载态
    pj.phase = "download"
    pj.cur_name = "当前文件 [3/7]"
    pj.cur_label = "Qwen3-8B-Q4_K_M.gguf"
    pj.cur_done, pj.cur_total = 2 << 20, 8 << 20
    pj.cur_speed = 1.5e6
    pj.tot_done, pj.tot_total = 3 << 20, 20 << 20
    pj.tot_unit = ""
    draw(stdscr, app); out.append(("download", 1))
    # 完成态
    pj.done = True; pj.ok = True; pj.message = "索引已更新 · 来自远程发布"
    draw(stdscr, app); out.append(("done", 1))
    # 无数据态
    pj.done = False
    pj.cur_total = 0; pj.tot_total = 0
    draw(stdscr, app); out.append(("nodata", 1))
    print("STAGES=" + repr(out))
    return 0

print("EXIT=" + str(curses.wrapper(run)))
''', encoding="utf-8")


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
          and all(s in out for s in ("index", "download", "done", "nodata")))
    check(f"{cols}×{rows} 进度页渲染不崩溃", ok,
          f"exit={code} {out.strip()[-200:]}")

# ---------------------------------------------------------------- H
section("H. 后台线程（真跑）")
import threading  # noqa: E402


class FakeStore:
    """模拟 store.load：先发下载事件，再发索引事件，最后返回。"""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.loaded = threading.Event()

    def load(self, **kw):
        prog = kw.get("on_progress")
        status = kw.get("on_status")
        if status:
            status("正在拉取远程 catalog…")
        for i in range(1, 4):
            if prog:
                prog({"phase": "download", "done": i * 100,
                      "total": 400, "label": "catalog.json"})
            time.sleep(0.15)
        if status:
            status("正在校验并建立本地索引…")
        for i in range(1, 6):
            if prog:
                # 解析的就是同一份 400 字节文件：按字节偏移推进
                prog({"phase": "index", "done": i, "total": 5,
                      "offset": i * 80, "size": 400, "label": f"o/m{i}"})
            time.sleep(0.15)
        self.loaded.set()
        return FetchResult(Catalog(origin="remote"), "remote", 0.0, "来自远程发布")


app = make_app()
app.offline = False           # make_app 默认离线，这里要放行后台拉取
app.store = FakeStore()
app.start_catalog_refresh()
check("起线程 → 立即有进度页", app.prog is not None and app.prog.kind == "catalog")

# 主循环模拟：反复 drain + 看进度是否推进
t0 = time.time()
snapshots: list[tuple[int, int]] = []
while time.time() - t0 < 5.0:
    app.drain_progress()
    pj = app.prog
    if pj is not None:
        snapshots.append((pj.cur_done, pj.tot_done))
    if pj is not None and pj.done:
        break
    time.sleep(0.01)

pj = app.prog
check("后台任务完成", pj is not None and pj.done is True, str(pj and pj.done))
check("完成后 ok", pj is not None and pj.ok is True)
check("两阶段都走过（进度有推进）", len(set(snapshots)) > 2, str(snapshots[:4]))
# 下载 400 字节 + 解析 400 字节 = 整段工作量 800
check("总进度走到整段 800/800",
      pj is not None and pj.tot_done == 800 and pj.tot_total == 800,
      f"{pj and pj.tot_done}/{pj and pj.tot_total}")
check("总进度已满", pj is not None and pj.tot_ratio() == 1.0,
      str(pj and pj.tot_ratio()))
check("phase 最终为 index", pj is not None and pj.phase == "index", str(pj and pj.phase))
check("fetch 已换新", app.fetch is not None and app.fetch.origin == "remote")

# 已完成后再次 start：不应重复起线程
old = app.prog
app.start_catalog_refresh()
check("重复 start 会新建进度页（允许重跑）", app.prog is not None and app.prog is not old)
app.close_progress()


# ---------------------------------------------------------------- 汇总
print("\n" + "=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
