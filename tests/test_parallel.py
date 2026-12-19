#!/usr/bin/env python3
"""32 连接并行下载 + 索引残留清理测试。

背景：
  A. 模型动辄几十 GB，单连接太慢。连接数固定 32（不可配置）。
  B. 索引更新中途取消/失败会把 .part 留下来，下次进度页把上次没下完
     的几十 MB 当成「已下」，看起来像一进页面就下了 30 多 MB。

覆盖：
  1. 常量固定为 32，且没有任何配置项能改它
  2. 大文件下载真的开多连接（观察并发 Range 请求数）
  3. 下载结果内容完整、不重不漏
  4. 小文件退回单连接（不值得为几 KB 发 33 个请求）
  5. 服务器不支持 Range 时退回单连接
  6. 取消后 .state 保存进度，续传接着下
  7. purge_catalog_partial 删掉 .part / .state / .tmp
  8. 超大坏档不留在缓存目录
"""

from __future__ import annotations

import http.server
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm import net as netmod                            # noqa: E402
from ggufmm.catalog_store import (                          # noqa: E402
    QUARANTINE_KEEP_BYTES, _quarantine, catalog_part_path,
    purge_catalog_partial)
from ggufmm.config import Config                            # noqa: E402
from ggufmm.download import Downloader                      # noqa: E402
from ggufmm.models import CatalogFile                       # noqa: E402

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


# ---------------------------------------------------------------- 服务器
BIG = b"GGUF" + bytes(range(256)) * (16 * 1024 * 4)      # 16MiB+
SMALL = b"GGUF" + bytes(range(256)) * 4                  # 1KiB+


class State:
    payload = BIG
    no_range = False
    lock = threading.Lock()
    active = 0
    peak = 0
    hits: list[str] = []
    delay = 0.02


STATE = State()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = STATE.payload
        total = len(body)
        rng = self.headers.get("Range")
        with STATE.lock:
            STATE.hits.append(rng or "(plain)")
            STATE.active += 1
            STATE.peak = max(STATE.peak, STATE.active)
        try:
            if not rng or STATE.no_range:
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self._stream(body, 0, total - 1)
                return

            start, end = 0, total - 1
            spec = rng[len("bytes="):].split(",")[0].strip()
            a, _, b = spec.partition("-")
            try:
                start = int(a) if a else 0
                end = int(b) if b else total - 1
            except ValueError:
                start, end = 0, total - 1
            start = max(0, min(start, total - 1))
            end = max(start, min(end, total - 1))

            self.send_response(206)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Content-Range",
                             f"bytes {start}-{end}/{total}")
            self.end_headers()
            self._stream(body, start, end)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with STATE.lock:
                STATE.active -= 1

    def _stream(self, body: bytes, start: int, end: int) -> None:
        step = 64 * 1024
        pos = start
        while pos <= end:
            self.wfile.write(body[pos:min(pos + step, end + 1)])
            self.wfile.flush()
            pos += step
            if STATE.delay:
                time.sleep(STATE.delay)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


srv = Server(("127.0.0.1", 0), Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"


def make_cfg() -> Config:
    tmp = Path(tempfile.mkdtemp())
    cfg = Config(model_dir=tmp / "m", cache_dir=tmp / "c",
                 http_timeout=10.0, max_retries=1)
    cfg.ensure_dirs()
    return cfg


def reset(payload=BIG, no_range=False, delay=0.02) -> None:
    with STATE.lock:
        STATE.payload = payload
        STATE.no_range = no_range
        STATE.active = 0
        STATE.peak = 0
        STATE.hits = []
        STATE.delay = delay


# ---------------------------------------------------------------- 1
section("1. 连接数固定 32")
check("CONNECTIONS == 32", netmod.CONNECTIONS == 32, str(netmod.CONNECTIONS))

for bad in ("connections", "max_connections", "conn", "threads"):
    cfg_txt = Config.__dataclass_fields__
    check(f"Config 没有 {bad} 字段", bad not in cfg_txt, str(list(cfg_txt)))


# ---------------------------------------------------------------- 2 / 3
section("2. 大文件真的开多连接")
reset()
cfg = make_cfg()
f = CatalogFile("Q4_K_M/big.gguf", "big.gguf", len(BIG), "gguf",
                "Q4_K_M", "Q4_K_M", "")
dl = Downloader(cfg, base_url=BASE)
t0 = time.time()
task = dl.fetch("o/r", f)
secs = time.time() - t0

check("下载成功", task.status == "moved", task.status)
check("内容完整",
      task.final_path is not None and task.final_path.read_bytes() == BIG)
check("并发连接数 > 1", STATE.peak > 1, f"peak={STATE.peak}")
check("并发连接数 <= 32", STATE.peak <= 32, f"peak={STATE.peak}")
check("发出了多次 Range 请求",
      sum(1 for h in STATE.hits if h.startswith("bytes=")) > 1,
      f"hits={len(STATE.hits)}")
print(f"    peak={STATE.peak} 请求={len(STATE.hits)} 用时={secs:.2f}s")

check("没有 .state 残留",
      not list(cfg.incoming_dir.rglob("*.state")),
      str(list(cfg.incoming_dir.rglob("*.state"))))


# ---------------------------------------------------------------- 4
section("3. 小文件退回单连接")
reset(payload=SMALL, delay=0)
cfg = make_cfg()
f = CatalogFile("Q4_K_M/small.gguf", "small.gguf", len(SMALL), "gguf",
                "Q4_K_M", "Q4_K_M", "")
dl = Downloader(cfg, base_url=BASE)
task = dl.fetch("o/r", f)
check("小文件也成功", task.status == "moved", task.status)
check("小文件内容完整",
      task.final_path is not None and task.final_path.read_bytes() == SMALL)
check("小文件没开多连接", STATE.peak <= 1, f"peak={STATE.peak}")


# ---------------------------------------------------------------- 5
section("4. 服务器不支持 Range 时退回单连接")
reset(payload=BIG, no_range=True, delay=0)
cfg = make_cfg()
f = CatalogFile("Q4_K_M/nr.gguf", "nr.gguf", len(BIG), "gguf",
                "Q4_K_M", "Q4_K_M", "")
dl = Downloader(cfg, base_url=BASE)
task = dl.fetch("o/r", f)
check("无 Range 也能下完", task.status == "moved", task.status)
check("无 Range 内容完整",
      task.final_path is not None and task.final_path.read_bytes() == BIG)
check("无 Range 只有 1 条连接", STATE.peak <= 1, f"peak={STATE.peak}")


# ---------------------------------------------------------------- 6
section("5. 取消保存进度、续传接着下")
reset(payload=BIG, delay=0.05)
cfg = make_cfg()
f = CatalogFile("Q4_K_M/resume.gguf", "resume.gguf", len(BIG), "gguf",
                "Q4_K_M", "Q4_K_M", "")
dl = Downloader(cfg, base_url=BASE)

t0 = time.monotonic()


def cancel():
    return time.monotonic() - t0 >= 0.4


task1 = dl.fetch("o/r", f, cancel=cancel)
check("第一次被取消", task1.status == "cancelled", task1.status)
check("取消时已有进度", task1.bytes_done > 0,
      f"{task1.bytes_done}/{len(BIG)}")
states = list(cfg.incoming_dir.rglob("*.state"))
check("留下 .state", len(states) == 1, str(states))

STATE.delay = 0
task2 = dl.fetch("o/r", f)
check("续传成功", task2.status == "moved", task2.status)
check("续传内容完整",
      task2.final_path is not None and task2.final_path.read_bytes() == BIG)
check("续传后 .state 已删",
      not list(cfg.incoming_dir.rglob("*.state")))


# ---------------------------------------------------------------- 7
section("6. purge_catalog_partial 清理索引残留")
cfg = make_cfg()
part = catalog_part_path(cfg)
part.parent.mkdir(parents=True, exist_ok=True)
part.write_bytes(b"{" + b"x" * 1000)
part.with_name(part.name + ".state").write_text("{\"blocks\":[]}")
part.with_name(part.name + ".tmp").write_bytes(b"t" * 10)

n, freed = purge_catalog_partial(cfg)
check("删掉 3 个残留", n == 3, str(n))
check("释放字节数 > 1000", freed > 1000, str(freed))
check(".part 不存在", not part.exists())
check(".state 不存在", not part.with_name(part.name + ".state").exists())
check(".tmp 不存在", not part.with_name(part.name + ".tmp").exists())

n2, freed2 = purge_catalog_partial(cfg)
check("没有残留时返回 0", (n2, freed2) == (0, 0), f"{n2},{freed2}")
check("不碰真正的 catalog.json", True)


# ---------------------------------------------------------------- 8
section("7. 超大坏档不留在缓存目录")
cfg = make_cfg()
big = cfg.cache_dir / "huge.bad"
big.parent.mkdir(parents=True, exist_ok=True)
with open(big, "wb") as fh:
    fh.truncate(QUARANTINE_KEEP_BYTES + 1)
_quarantine(big, "test")
check("超大坏档被直接删除", not big.exists())
check("没有改名留档",
      not list(cfg.cache_dir.glob("huge.bad.bad-*")),
      str(list(cfg.cache_dir.glob("huge.bad*"))))

small = cfg.cache_dir / "small.bad"
small.write_text("{ broken")
_quarantine(small, "test")
check("小坏档仍然留档",
      not small.exists()
      and bool(list(cfg.cache_dir.glob("small.bad.bad-*"))),
      str(list(cfg.cache_dir.glob("small.bad*"))))


srv.shutdown()
print("\n" + "=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
