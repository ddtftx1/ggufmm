"""端到端下载测试：本地 HTTP 服务，不联网。

覆盖：
  1. 完整下载 → 校验通过 → 原子落盘（.part 消失）
  2. 服务端中途断流 → .part 保留 → 再跑一次续传成功
  3. 服务端返回错误字节 → 校验失败 → .part 保留且最终文件不存在
  4. 已存在且校验通过 → skipped，不再发请求
  5. Range 请求头确实带上了 bytes=N-
  6. 磁盘预检（size 明显大于可用空间）
"""

from __future__ import annotations

import hashlib
import http.server
import shutil
import socketserver
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm.config import Config
from ggufmm.download import (Downloader, STATUS_FAILED, STATUS_SKIPPED,
                             STATUS_VERIFIED)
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


PAYLOAD = b"GGUF" + bytes(range(256)) * 40      # 10244 字节，magic 正确
PAYLOAD_LEN = len(PAYLOAD)

REPO = "test/repo"
FILE_PATH = "Q4_K_M/test-model.gguf"


class State:
    truncate_at: int | None = None
    corrupt: bool = False
    range_headers: list[str] = []
    request_count: int = 0


STATE = State()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        STATE.request_count += 1
        rng = self.headers.get("Range")
        if rng:
            STATE.range_headers.append(rng)

        body = b"XXXX" + PAYLOAD[4:] if STATE.corrupt else PAYLOAD

        start = 0
        if rng and rng.startswith("bytes="):
            try:
                start = int(rng.split("=", 1)[1].split("-")[0])
            except (IndexError, ValueError):
                start = 0

        if start >= len(body):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(body)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        chunk = body[start:]
        status = 206 if start else 200

        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(chunk)))
        if status == 206:
            self.send_header("Content-Range",
                             f"bytes {start}-{len(body)-1}/{len(body)}")
        self.end_headers()

        if STATE.truncate_at is not None:
            self.wfile.write(chunk[: STATE.truncate_at])
            self.wfile.flush()
            self.close_connection = True
            return

        self.wfile.write(chunk)


class Server(socketserver.TCPServer):
    allow_reuse_address = True


srv = Server(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{port}"


def make_cfg(tmp: Path, verify_mode: str = "quick") -> Config:
    return Config(
        model_dir=tmp / "model",
        cache_dir=tmp / "cache",
        verify_mode=verify_mode,
        http_timeout=10.0,
        max_retries=1,
    )


def catalog_file(size: int = PAYLOAD_LEN, sha256: str = "",
                 kind: str = "gguf") -> CatalogFile:
    return CatalogFile(
        path=FILE_PATH, file_name="test-model.gguf", size=size,
        kind=kind, quant_label="Q4_K_M", quant_raw="Q4_K_M", sha256=sha256,
    )


# ------------------------------------------------------------ 1. 完整下载
section("1. 完整下载 → 校验 → 原子落盘")

t1 = Path(tempfile.mkdtemp())
cfg1 = make_cfg(t1)
cfg1.ensure_dirs()
STATE.truncate_at = None
STATE.corrupt = False
STATE.request_count = 0
STATE.range_headers.clear()

dl = Downloader(cfg1, base_url=BASE)
task = dl.fetch(REPO, catalog_file())

check("状态 moved", task.status == STATUS_VERIFIED, task.status)
check("最终文件存在", task.final_path is not None and task.final_path.exists())
check("大小正确",
      task.final_path.stat().st_size == PAYLOAD_LEN if task.final_path else False)
check("内容一致",
      task.final_path.read_bytes() == PAYLOAD if task.final_path else False)
check(".part 已搬走", not task.part_path.exists() if task.part_path else True)
check(".incomplete 已清理",
      not (cfg1.incoming_dir / "test__repo").exists())
check("只发 1 次请求", STATE.request_count == 1, str(STATE.request_count))

# ------------------------------------------------------------ 2. 断流续传
section("2. 服务端断流 → 保留 .part → 续传")

t2 = Path(tempfile.mkdtemp())
cfg2 = make_cfg(t2)
cfg2.ensure_dirs()
STATE.truncate_at = 3000
STATE.corrupt = False
STATE.request_count = 0
STATE.range_headers.clear()

dl2 = Downloader(cfg2, base_url=BASE)
task2 = dl2.fetch(REPO, catalog_file())

check("第一次失败", task2.status == STATUS_FAILED, task2.status)
part2 = cfg2.incoming_dir / "test__repo" / FILE_PATH
check(".part 保留", part2.exists(), str(part2))
first_size = part2.stat().st_size if part2.exists() else 0
check("部分字节写入", 0 < first_size < PAYLOAD_LEN, f"{first_size}/{PAYLOAD_LEN}")
check("最终文件不存在", not (cfg2.model_dir / "test__repo" / FILE_PATH).exists())

STATE.truncate_at = None
STATE.request_count = 0
STATE.range_headers.clear()

task2b = dl2.fetch(REPO, catalog_file())
check("第二次成功", task2b.status == STATUS_VERIFIED, task2b.status)
check("用了 Range 头",
      any(h.startswith("bytes=") for h in STATE.range_headers),
      str(STATE.range_headers))
check("续传起点等于已有字节",
      STATE.range_headers and STATE.range_headers[0] == f"bytes={first_size}-",
      str(STATE.range_headers))
check("续传后内容完整",
      task2b.final_path.read_bytes() == PAYLOAD if task2b.final_path else False)

# ------------------------------------------------------------ 3. 校验失败
section("3. 内容损坏 → 校验失败 → .part 保留")

t3 = Path(tempfile.mkdtemp())
cfg3 = make_cfg(t3)
cfg3.ensure_dirs()
STATE.truncate_at = None
STATE.corrupt = True
STATE.request_count = 0

dl3 = Downloader(cfg3, base_url=BASE)
task3 = dl3.fetch(REPO, catalog_file())

check("状态 failed", task3.status == STATUS_FAILED, task3.status)
check("原因是 magic 不符", "GGUF" in task3.detail, task3.detail)
part3 = cfg3.incoming_dir / "test__repo" / FILE_PATH
check(".part 保留（不删）", part3.exists(), str(part3))
check("最终文件未落盘",
      not (cfg3.model_dir / "test__repo" / FILE_PATH).exists())

# ------------------------------------------------------------ 4. 已存在跳过
section("4. 已存在且校验通过 → skipped")

STATE.corrupt = False
t4 = Path(tempfile.mkdtemp())
cfg4 = make_cfg(t4)
cfg4.ensure_dirs()
STATE.request_count = 0
dl4 = Downloader(cfg4, base_url=BASE)
first = dl4.fetch(REPO, catalog_file())
check("首次下载成功", first.status == STATUS_VERIFIED, first.status)

STATE.request_count = 0
second = dl4.fetch(REPO, catalog_file())
check("第二次 skipped", second.status == STATUS_SKIPPED, second.status)
check("skipped 不发请求", STATE.request_count == 0, str(STATE.request_count))

# ------------------------------------------------------------ 5. strict
section("5. strict 模式 sha256")

sha = hashlib.sha256(PAYLOAD).hexdigest()

t5 = Path(tempfile.mkdtemp())
cfg5 = make_cfg(t5, verify_mode="strict")
cfg5.ensure_dirs()
dl5 = Downloader(cfg5, base_url=BASE)
check("sha256 匹配 → moved",
      dl5.fetch(REPO, catalog_file(sha256=sha)).status == STATUS_VERIFIED)

t5b = Path(tempfile.mkdtemp())
cfg5b = make_cfg(t5b, verify_mode="strict")
cfg5b.ensure_dirs()
dl5b = Downloader(cfg5b, base_url=BASE)
task5b = dl5b.fetch(REPO, catalog_file(sha256="00" * 32))
check("sha256 不符 → failed", task5b.status == STATUS_FAILED, task5b.status)
check("sha256 失败保留 .part",
      (cfg5b.incoming_dir / "test__repo" / FILE_PATH).exists())

# ------------------------------------------------------------ 6. 磁盘预检
section("6. 磁盘预检")

t6 = Path(tempfile.mkdtemp())
cfg6 = make_cfg(t6)
cfg6.ensure_dirs()
dl6 = Downloader(cfg6, base_url=BASE)
task6 = dl6.fetch(REPO, catalog_file(size=10 ** 18))
check("空间不足直接失败", task6.status == STATUS_FAILED, task6.status)
check("信息提到磁盘", "磁盘" in task6.detail, task6.detail)

# ------------------------------------------------------------ 7. 非 GGUF
section("7. kind=raw 不做 magic 校验")

t7 = Path(tempfile.mkdtemp())
cfg7 = make_cfg(t7)
cfg7.ensure_dirs()
STATE.corrupt = False
STATE.truncate_at = None
dl7 = Downloader(cfg7, base_url=BASE)
raw_file = CatalogFile(path="raw/x.safetensors", file_name="x.safetensors",
                       size=PAYLOAD_LEN, kind="raw", quant_label="UNKNOWN",
                       quant_raw="", sha256="")
task7 = dl7.fetch(REPO, raw_file)
check("raw 不做 magic 校验也能落盘",
      task7.status == STATUS_VERIFIED, task7.detail)

# ------------------------------------------------------------ 清理
srv.shutdown()
for d in (t1, t2, t3, t4, t5, t5b, t6, t7):
    shutil.rmtree(d, ignore_errors=True)

print(f"\n{'=' * 50}")
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)