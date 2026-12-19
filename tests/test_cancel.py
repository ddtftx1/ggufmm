"""取消与残留清理测试。

关键设计：服务端分块发送（每块 64KB，块间 sleep），这样下载循环会迭代很多次，
cancel 回调才有机会在中途返回 True。如果一次性发完，循环只迭代一两次，
取消根本来不及触发，文件会因「字节数不符」被判定为 failed。

覆盖：
  1. 取消后默认保留 .part（可续传）
  2. purge_on_cancel=True 时删除 .part
  3. 取消状态是 STATUS_CANCELLED 而非 FAILED
  4. 汇总里取消与失败分开统计
  5. purge_partial 删单文件残留
  6. cleanup_incomplete 清空整个 .incomplete
  7. 失败分支仍保留 .part（不能被取消逻辑污染）
  8. raw 文件（非 GGUF）取消同样有效
"""

from __future__ import annotations

import http.server
import json
import shutil
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm.config import Config
from ggufmm.download import (STATUS_CANCELLED, STATUS_FAILED, STATUS_VERIFIED,
                             DownloadReport, DownloadTask, Downloader,
                             cleanup_incomplete, purge_partial)
from ggufmm.models import CatalogFile

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  → {detail}" if detail else ""))


def section(t: str) -> None:
    print(f"\n--- {t} ---")


#: 16MB。download_file 的读块固定 1MB，所以下载循环会迭代 16 次，
#: 取消才有机会在中途触发（3MB 只迭代 3 次，来不及）。
PAYLOAD = b"GGUF" + b"\x00" * (16 * 1024 * 1024 - 4)
CHUNK = 256 * 1024
REPO = "test/repo"
FPATH = "Q4_K_M/cancel-me.gguf"
RANGE_HITS: list[str] = []
#: 当前测试的 .incomplete 目录（cancel_after 用它算已下字节）
_INCOMING: list[Path] = [Path(tempfile.mkdtemp())]
#: 服务器已发出的字节（每个请求一个计数器）
_SERVED: list[int] = []


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng:
            RANGE_HITS.append(rng)
        total = len(PAYLOAD)
        start, end = 0, total - 1
        _SERVED.append(0)
        if rng and rng.startswith("bytes="):
            spec = rng.split("=", 1)[1].split(",")[0].strip()
            try:
                a, b = spec.split("-", 1)
                start = int(a) if a else 0
                end = int(b) if b else total - 1
            except ValueError:
                start, end = 0, total - 1
            start = max(0, min(start, total - 1))
            end = max(start, min(end, total - 1))

        length = end - start + 1
        status = 206 if rng else 200
        self.send_response(status)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()

        pos = start
        try:
            while pos <= end:
                stop = min(pos + CHUNK, end + 1)
                _SERVED[-1] += stop - pos
                self.wfile.write(PAYLOAD[pos:stop])
                self.wfile.flush()
                pos = stop
                time.sleep(0.004)     # 适当放慢，确保取消发生在中途
        except (BrokenPipeError, ConnectionResetError):
            pass


class Server(socketserver.TCPServer):
    allow_reuse_address = True
    timeout = 1


srv = Server(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{port}"


def make_cfg(tmp: Path, retries: int = 2) -> Config:
    _INCOMING[0] = tmp / "models" / ".incomplete"
    _SERVED.clear()
    return Config(
        model_dir=tmp / "models",
        cache_dir=tmp / "cache",
        http_timeout=10.0,
        max_retries=retries,
    )


def cf(path: str = FPATH, kind: str = "gguf", size: int = len(PAYLOAD)) -> CatalogFile:
    name = Path(path).name
    return CatalogFile(path, name, size, kind, "Q4_K_M", "Q4_K_M", "")


def cancel_after(n_times: int, delay: float = 0.35, after_bytes: int = 0):
    """下到一定字节数后取消，保证残留里真有数据。

    为什么不按回调次数：32 连接并行时，cancel() 在每轮读开头就被调，
    次数计数会在真正下到数据之前就用完，结果一块都没下。

    为什么不按时间：CI 机器很快，16MB 一瞬就下完，时间过了也没东西可取消。
    按「已下字节数」触发才与机器快慢无关。

    after_bytes 为 0 时取总长的 1/8（至少 1 MiB）。
    """
    need = after_bytes or max(1 << 20, len(PAYLOAD) // 8)
    state = {"tripped": False, "last": 0, "t0": time.monotonic()}

    def fn() -> bool:
        if state["tripped"]:
            return True
        # 看服务器已经发出多少：分段并行时文件里有空洞，
        # st_size 反映不了真实进度；服务器侧计数才准。
        done = sum(_SERVED)
        if done >= need:
            state["tripped"] = True
            return True
        # 兜底：彻底下不动时别挂死（比如服务器异常）
        if time.monotonic() - state["t0"] > 30:
            state["tripped"] = True
            return True
        return False

    return fn


# ------------------------------------------------------------ 1. 取消保留 .part
section("1. 取消后默认保留 .part")

t1 = Path(tempfile.mkdtemp())
cfg1 = make_cfg(t1)
cfg1.ensure_dirs()

dl1 = Downloader(cfg1, base_url=BASE)
task1 = dl1.fetch(REPO, cf(), cancel=cancel_after(3))
part1 = cfg1.incoming_dir / "test__repo" / FPATH

check("状态为 cancelled", task1.status == STATUS_CANCELLED, task1.status)
check("不是 failed", task1.status != STATUS_FAILED)
check(".part 保留", part1.exists(), str(part1))
check("说明提到保留", "保留" in task1.detail, task1.detail)
check("残留小于总大小", 0 < task1.bytes_done < len(PAYLOAD),
      f"{task1.bytes_done}/{len(PAYLOAD)}")

# ------------------------------------------------------------ 2. purge_on_cancel
section("2. purge_on_cancel=True 删除残留")

t2 = Path(tempfile.mkdtemp())
cfg2 = make_cfg(t2)
cfg2.ensure_dirs()

dl2 = Downloader(cfg2, base_url=BASE)
task2 = dl2.fetch(REPO, cf(), cancel=cancel_after(3), purge_on_cancel=True)
part2 = cfg2.incoming_dir / "test__repo" / FPATH

check("状态为 cancelled", task2.status == STATUS_CANCELLED, task2.status)
check(".part 已删除", not part2.exists(), str(part2))
check("说明提到删除", "删除" in task2.detail, task2.detail)
check("最终文件不存在", not (cfg2.model_dir / "test__repo" / FPATH).exists())

# ------------------------------------------------------------ 3. 失败仍保留
section("3. 失败分支不受取消逻辑污染")

t3 = Path(tempfile.mkdtemp())
cfg3 = make_cfg(t3, retries=0)
cfg3.ensure_dirs()

dl3 = Downloader(cfg3, base_url=BASE)
# 故意给错大小 → magic 对但字节数不符 → 校验失败
wrong = cf(size=len(PAYLOAD) + 99999)
task3 = dl3.fetch(REPO, wrong)
part3 = cfg3.incoming_dir / "test__repo" / FPATH

check("状态为 failed", task3.status == STATUS_FAILED, task3.status)
check("失败时 .part 仍保留（记忆约束）", part3.exists(), str(part3))
check("说明提到保留", "保留" in task3.detail, task3.detail)
check("不是 cancelled", task3.status != STATUS_CANCELLED)

# ------------------------------------------------------------ 4. 汇总分开统计
section("4. 汇总区分取消与失败")

rep = DownloadReport()
rep.tasks = [
    DownloadTask(REPO, cf(), status=STATUS_VERIFIED),
    DownloadTask(REPO, cf(), status=STATUS_CANCELLED),
    DownloadTask(REPO, cf(), status=STATUS_FAILED),
]
s = rep.summary()
check("汇总含「已取消 1」", "已取消 1" in s, s)
check("汇总含「失败 1」", "失败 1" in s, s)
check("汇总含「完成 1」", "完成 1" in s, s)
check("cancelled 属性为真", rep.cancelled is True)
check("all_ok 为假", rep.all_ok is False)

rep2 = DownloadReport()
rep2.tasks = [DownloadTask(REPO, cf(), status=STATUS_VERIFIED)]
check("全成功时 cancelled 为假", rep2.cancelled is False)
check("全成功时 all_ok 为真", rep2.all_ok is True)

# ------------------------------------------------------------ 5. purge_partial
section("5. purge_partial 单文件清理")

t5 = Path(tempfile.mkdtemp())
cfg5 = make_cfg(t5)
cfg5.ensure_dirs()
part5 = cfg5.incoming_dir / "test__repo" / FPATH
part5.parent.mkdir(parents=True, exist_ok=True)
part5.write_bytes(b"GGUF" + b"\x00" * 100)

done, msg = purge_partial(cfg5, REPO, cf())
check("purge_partial 返回已删除", done is True, msg)
check(".part 不存在", not part5.exists())
check("说明含文件名", "cancel-me.gguf" in msg, msg)

done2, msg2 = purge_partial(cfg5, REPO, cf())
check("无残留时返回 False", done2 is False, msg2)
check("说明为没有残留", "没有" in msg2, msg2)

# ------------------------------------------------------------ 6. cleanup_incomplete
section("6. cleanup_incomplete 整体清理")

t6 = Path(tempfile.mkdtemp())
cfg6 = make_cfg(t6)
cfg6.ensure_dirs()

for i in range(3):
    q = cfg6.incoming_dir / f"repo{i}" / "sub" / f"file{i}.part"
    q.parent.mkdir(parents=True, exist_ok=True)
    q.write_bytes(b"x" * 100)

n, freed = cleanup_incomplete(cfg6)
check("删除 3 个文件", n == 3, str(n))
check("释放 300 字节", freed == 300, str(freed))
check(".incomplete 仍存在（重建）", cfg6.incoming_dir.is_dir())
check("目录已空", not any(cfg6.incoming_dir.rglob("*")))

n2, freed2 = cleanup_incomplete(cfg6)
check("空目录返回 0", (n2, freed2) == (0, 0), f"{n2},{freed2}")

# ------------------------------------------------------------ 7. 取消后续传
section("7. 取消后接着下载能成功")

t7 = Path(tempfile.mkdtemp())
cfg7 = make_cfg(t7)
cfg7.ensure_dirs()

RANGE_HITS.clear()
dl7 = Downloader(cfg7, base_url=BASE)
task7a = dl7.fetch(REPO, cf(), cancel=cancel_after(3))
check("第一次已取消", task7a.status == STATUS_CANCELLED, task7a.status)
resumed_at = task7a.bytes_done

# 把 .state 里真实已完成的区间拍下来：
# bytes_done 是各块进度之和，不是「从 0 开始的连续前缀」。
done_ranges = []
for _st in cfg7.incoming_dir.rglob("*.state"):
    _data = json.loads(_st.read_text(encoding="utf-8"))
    for _a, _b, _d in _data.get("blocks", []):
        if _d > 0:
            done_ranges.append((int(_a), int(_a) + int(_d) - 1))

# 只看续传那次的请求：第一次被取消的记录要先清掉
RANGE_HITS.clear()
task7b = dl7.fetch(REPO, cf())
check("续传后成功", task7b.status == STATUS_VERIFIED, task7b.detail)
check("续传用了 Range 头", bool(RANGE_HITS), str(RANGE_HITS[:3]))

# 分段并行下没有单连接时代的「起点 = 已下字节」那一条 Range：
# 每块各自从自己的偏移继下。要验的是「不重不漏地覆盖全部字节」。
def _ranges(hits, total):
    out = []
    for h in hits:
        if not h.startswith("bytes="):
            continue
        a, _, b = h[len("bytes="):].partition("-")
        try:
            start = int(a)
            end = int(b) if b else total - 1
        except ValueError:
            continue
        out.append((start, min(end, total - 1)))
    return out


# 剔除探测请求 bytes=0-0：它不下数据，只用来问「支持 Range 吗」
segs = _ranges([h for h in RANGE_HITS
                if not h.strip() == "bytes=0-0"], len(PAYLOAD))

# 分段并行下，各段各自从断点继下，请求区间不一定从 0 开始。
# 正确的判据：本次请求区间 ∪ 上次已完成区间，应该完整覆盖文件。
intervals = sorted(segs + done_ranges)
covered = 0
cursor = 0
ok_cover = True
for a, b in intervals:
    if b < a:
        continue
    if a > cursor:          # 中间有洞：这段没人请求过
        ok_cover = False
        break
    if b + 1 > cursor:
        covered += b + 1 - max(a, cursor)
        cursor = b + 1

check("Range 覆盖全部字节且没重复下",
      ok_cover and cursor >= len(PAYLOAD) and covered == len(PAYLOAD),
      f"covered={covered} cursor={cursor} done={len(done_ranges)} "
      f"segs={len(segs)} {intervals[:4]}")

check("续传不从 0 重下",
      bool(RANGE_HITS) and any(
          h.startswith("bytes=") and not h.startswith("bytes=0-")
          for h in RANGE_HITS),
      str(RANGE_HITS[:4]))

final7 = cfg7.model_dir / Path(FPATH).name      # 平铺
check("最终文件存在", final7.exists())
check("内容完整", final7.read_bytes() == PAYLOAD if final7.exists() else False)

# ------------------------------------------------------------ 8. raw 文件取消
section("8. raw 文件取消同样生效")

t8 = Path(tempfile.mkdtemp())
cfg8 = make_cfg(t8)
cfg8.ensure_dirs()

dl8 = Downloader(cfg8, base_url=BASE)
raw = cf(path="raw/weights.safetensors", kind="raw")
task8 = dl8.fetch(REPO, raw, cancel=cancel_after(3), purge_on_cancel=True)
part8 = cfg8.incoming_dir / "test__repo" / "raw" / "weights.safetensors"

check("raw 取消状态正确", task8.status == STATUS_CANCELLED, task8.status)
check("raw 残留已删", not part8.exists(), str(part8))

# ------------------------------------------------------------ 清理
srv.shutdown()
for d in (t1, t2, t3, t5, t6, t7, t8):
    shutil.rmtree(d, ignore_errors=True)

print(f"\n{'=' * 50}")
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)