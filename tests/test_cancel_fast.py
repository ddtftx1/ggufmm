#!/usr/bin/env python3
"""取消必须「立即生效 + 自动清理」测试。

背景：旧实现里 cancel 只在 chunk 边界检查，慢速链路下 resp.read(1MiB)
会阻塞几分钟，用户按 Esc 却得干等——而用户按 Esc 恰恰就是因为慢。

覆盖：
  A. net.download_file：abort_all() 后 0.2s 内退出
  B. 掐断后不会被误判为「下载成功」（残文件绝不能落盘）
  C. TUI：Esc → job 在 1s 内结束，且自动删除本次所有残留
  D. TUI：不再弹「是否删除残留」确认框
"""

from __future__ import annotations

import http.server
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm.catalog_store import FetchResult        # noqa: E402
from ggufmm.config import Config                    # noqa: E402
from ggufmm.download import Downloader              # noqa: E402
from ggufmm.models import Catalog, CatalogFile      # noqa: E402
from ggufmm.tui import App, Row                     # noqa: E402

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


BODY = b"GGUF" + b"\x00" * (4 << 20)     # 4MiB
CHUNK = 4096
DELAY = 0.2                                # 每 4KiB 睡 0.2s ≈ 20KiB/s


class SlowHandler(http.server.BaseHTTPRequestHandler):
    """龟速链路：整份下完要 200s 以上，足够暴露「等块读完」的问题。"""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        try:
            for i in range(0, len(BODY), CHUNK):
                self.wfile.write(BODY[i:i + CHUNK])
                self.wfile.flush()
                time.sleep(DELAY)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{port}"


def mkfile(size=len(BODY)) -> CatalogFile:
    return CatalogFile(path="Q4_K_M/a.gguf", file_name="a.gguf", size=size,
                       kind="gguf", quant_label="Q4_K_M", quant_raw="Q4_K_M",
                       sha256="")


# ---------------------------------------------------------------- A / B
section("A. abort_all 立即掐断")
TMP = Path(tempfile.mkdtemp(prefix="ggufmm_fast_"))
cfg = Config(model_dir=TMP / "model", cache_dir=TMP / "cache")
cfg.ensure_dirs()

dl = Downloader(cfg, base_url=BASE)
flag = {"cancel": False}
res: dict = {}


def worker():
    t0 = time.time()
    try:
        task = dl.fetch("o/r", mkfile(), cancel=lambda: flag["cancel"],
                        url=f"{BASE}/a.gguf")
        res["task"] = task
    except Exception as exc:
        res["exc"] = exc
    res["secs"] = time.time() - t0


th = threading.Thread(target=worker, daemon=True)
th.start()
time.sleep(1.2)                 # 等它真的进入慢速传输
flag["cancel"] = True
t_abort = time.time()
n_abort = dl.abort()
th.join(timeout=10)
stop = time.time() - t_abort

task = res.get("task")
check("abort 掐断了一条连接", bool(n_abort), str(n_abort))
check("掐断后 0.2s 内退出", stop < 0.2, f"{stop:.3f}s")
check("任务已结束", task is not None, str(res.get("exc")))

section("B. 掐断不被误判为成功")
check("状态是 cancelled", task is not None and task.status == "cancelled",
      task.status if task else "-")
check("残文件没有落盘",
      task is not None and (task.final_path is None or
                            not task.final_path.exists()),
      str(task.final_path if task else "-"))
check("已下字节远小于总量",
      task is not None and task.bytes_done < len(BODY) // 2,
      f"{task.bytes_done}/{len(BODY)}" if task else "-")
check("detail 说明可续传",
      task is not None and ("保留" in task.detail or "取消" in task.detail),
      task.detail if task else "-")


# ---------------------------------------------------------------- C / D
section("C. TUI：Esc 自动清理")
TMP2 = Path(tempfile.mkdtemp(prefix="ggufmm_fast_ui_"))
cfg2 = Config(model_dir=TMP2 / "model", cache_dir=TMP2 / "cache")
cfg2.ensure_dirs()

import ggufmm.download as _D                              # noqa: E402
_orig_url = _D.download_url
_D.download_url = lambda repo, path, base="": f"{BASE}/a.gguf"

raw = {"schema": 1, "generated_at": "t", "source": "s",
       "stats": {"families": 1, "models": 1, "files": 1},
       "families": [{"name": "F", "downloads": 1, "models": [{
           "repo_id": "o/r", "downloads": 1, "likes": 0,
           "last_modified": "t", "sha": "s", "kind": "chat",
           "arch": ["transformer"], "openness": "open-weights",
           "pipeline_tag": "tg", "series": {},
           "files": [{"path": "Q4_K_M/a.gguf", "file_name": "a.gguf",
                      "size": len(BODY), "kind": "gguf",
                      "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                      "sha256": ""}]}]}]}

app = App(cfg2, offline=True)
app.fetch = FetchResult(Catalog.from_json(raw, origin="cache"), "cache", 1.0, "x")
app.level = "files"
app.repo = "o/r"
app.rows = [Row("a.gguf", "", mkfile())]
app.cursor = 0

app.download_current()
check("下载已启动", app.job is not None)
time.sleep(1.2)                            # 进入慢速传输

app.request_cancel()
t_esc = time.time()

done = False
for _ in range(300):
    app.drain_queue()
    if app.job and app.job.done:
        done = True
        break
    time.sleep(0.01)

after = time.time() - t_esc
check("Esc 后 1s 内结束", done and after < 1.0, f"done={done} {after:.2f}s")

# 收尾再 drain 几轮，让自动清理真正跑完
for _ in range(5):
    app.drain_queue()
    time.sleep(0.05)

inc = cfg2.incoming_dir
parts = list(inc.rglob("*.part")) if inc.exists() else []
finals = list(cfg2.model_dir.rglob("*.gguf"))
check("残留 .part 已自动删除", not parts, str([p.name for p in parts]))
check("没有残文件被当成成品", not finals, str([p.name for p in finals]))

section("D. 不再弹确认框")
check("没有进入确认态", app.confirm_purge is False, str(app.confirm_purge))
check("状态说明了删除", "删除" in app.status or "中断" in app.status, app.status)
check("进度页已收尾", app.prog is not None and app.prog.done,
      str(app.prog.done if app.prog else None))

_D.download_url = _orig_url
srv.shutdown()

print("\n" + "=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
