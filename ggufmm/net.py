"""HTTP 客户端：Range 断点续传、429 退避、原子写文本。

设计要点：
  * 只依赖标准库 urllib，Termux 零安装
  * 429/5xx 按 Retry-After 退避，退避上限 45s，避免无限等待
  * 下载始终写 .part，绝不删除已有的 .part
  * 支持从 Content-Range / Content-Length 得知总长
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .logs import get_logger

log = get_logger("net")

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
MAX_BACKOFF = 45.0

_CONTENT_RANGE_TOTAL = re.compile(r"/(\d+)\s*$")

#: 单文件下载的连接数。**固定 32，不提供配置项**——模型动辄几十 GB，
#: 连接越多越快，没有调小的理由；要做的是让 32 条连接自己抢段下。
CONNECTIONS = 32

#: 小于这个字节数就不分段：为几 KB 的文件发 33 个请求不值。
MIN_SEGMENT = 4 << 20

#: 分段进度文件后缀：<part>.state
STATE_SUFFIX = ".state"


def _state_path(dest: Path) -> Path:
    return dest.with_name(dest.name + STATE_SUFFIX)


def _pwrite_all(fd: int, data, offset: int) -> None:
    """把 data 写到 fd 的 offset 处（pwrite 可能短写，循环补齐）。"""
    mv = memoryview(data)
    wrote = 0
    while wrote < len(mv):
        k = os.pwrite(fd, mv[wrote:], offset + wrote)
        if k <= 0:
            raise OSError("pwrite \u8fd4\u56de %d" % k)
        wrote += k


def _make_segments(total: int, prefix: int, connections: int) -> list:
    """把 [prefix, total) 切成小块放进队列，谁下完谁抢下一块。

    \u523b\u610f\u4e0d\u6309\u8fde\u63a5\u6570\u5747\u5206\uff1a\u5747\u5206\u4f1a\u628a\u5feb\u6162\u8fde\u63a5\u7ed1\u6b7b\uff0c\u6162\u7684\u90a3\u6761\u62d6\u4f4f\u5168\u961f\u3002
    """
    segs: list = []
    if prefix > 0:
        head = min(prefix, total)
        segs.append([0, head, head])
    pos = segs[-1][1] if segs else 0
    rest = total - pos
    if rest <= 0:
        return segs

    # \u6bcf\u6761\u5927\u7ea6 8 \u5757\uff1a\u5757\u592a\u5c0f\u8bf7\u6c42\u5934\u5f00\u9500\u5927\uff0c\u592a\u5927\u5c31\u4e0d\u80fd\u300c\u8c01\u5feb\u8c01\u591a\u5e72\u300d\u3002
    n_blocks = max(1, min(connections * 8,
                          (rest + MIN_SEGMENT - 1) // MIN_SEGMENT))
    step = (rest + n_blocks - 1) // n_blocks
    while pos < total:
        end = min(total, pos + step)
        segs.append([pos, end, 0])
        pos = end
    return segs


class HttpError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, url: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.url = url


def human_size(num: float | int | None) -> str:
    if not num:
        return "?"
    n = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TiB"


def disk_free_bytes(path: Path) -> int:
    """可用空间。路径不存在时向上找第一个存在的父目录。"""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return 0


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2))


@dataclass(slots=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8", "replace"))


def _load_state(path: Path, url: str, total: int):
    """读 <part>.state。不匹配（url / total 不同）或损坏则 None。"""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("url") != url or data.get("total") != total:
        return None
    raw = data.get("blocks")
    if not isinstance(raw, list) or not raw:
        return None
    blocks = []
    for item in raw:
        try:
            a, b, d = int(item[0]), int(item[1]), int(item[2])
        except (TypeError, ValueError, IndexError):
            return None
        if a < 0 or b < a or d < 0:
            return None
        blocks.append([a, b, min(d, b - a)])
    return blocks


def _save_state(path: Path, url: str, total: int, blocks: list) -> None:
    payload = {"version": 1, "url": url, "total": total,
               "blocks": [[b[0], b[1], b[2]] for b in blocks]}
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.debug("写分段状态失败：%s", exc)


def segmented_progress(dest: Path) -> tuple[int, int] | None:
    """读 <dest>.state 得 (已下, 总长)。没有状态文件返回 None。"""
    st = _state_path(Path(dest))
    if not st.exists():
        return None
    try:
        data = json.loads(st.read_text(encoding="utf-8"))
        blocks = data.get("blocks") or []
        done = sum(int(b[2]) for b in blocks)
        return done, int(data.get("total") or 0)
    except (OSError, ValueError, TypeError, IndexError):
        return None


class HttpClient:
    def __init__(self, user_agent: str, timeout: float = 30.0,
                 max_retries: int = 3) -> None:
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self._opener = urllib.request.build_opener()
        #: 在途下载的底层 socket。abort_all() 直接掐断它。
        #: 慢速链路下 resp.read(1MiB) 能阻塞几分钟，
        #: 只靠 cancel 标志根本刹不住——用户按 Esc 就是为了不干等。
        self._live: set = set()

    def abort_all(self) -> int:
        """立即关闭所有在途下载连接，返回掐断的数量。"""
        closed = 0
        for sock in list(self._live):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            closed += 1
        self._live.clear()
        return closed

    # ---------------------------------------------------------------- 基础
    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"User-Agent": self.user_agent, "Accept-Encoding": "identity"}
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def _retry_after(headers: Any) -> float | None:
        raw = headers.get("Retry-After") if headers else None
        if not raw:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def request(self, url: str, *, method: str = "GET",
                headers: dict[str, str] | None = None,
                allow_status: tuple[int, ...] = ()) -> Response:
        """发起请求，对可重试状态码自动退避重试。"""
        last_error: HttpError | None = None

        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, method=method,
                                         headers=self._headers(headers))
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    body = resp.read()
                    return Response(
                        status=getattr(resp, "status", 200),
                        headers={k.lower(): v for k, v in resp.headers.items()},
                        body=body,
                        url=resp.geturl() or url,
                    )
            except urllib.error.HTTPError as exc:
                status = exc.code
                if status in allow_status:
                    try:
                        body = exc.read()
                    except Exception:
                        body = b""
                    return Response(status, {k.lower(): v for k, v in (exc.headers or {}).items()},
                                    body, url)
                if status not in RETRYABLE_STATUS or attempt >= self.max_retries:
                    raise HttpError(f"HTTP {status}: {url}", status, url) from exc
                retry_after = self._retry_after(exc.headers)
                wait = (min(max(retry_after or 2.0, 2.0), MAX_BACKOFF)
                        if retry_after is not None
                        else min(2 ** attempt, MAX_BACKOFF) + random.uniform(0, 0.5))
                log.warning("HTTP %d，%.1fs 后重试 (%d/%d)：%s",
                            status, wait, attempt + 1, self.max_retries, url)
                time.sleep(wait)
                last_error = HttpError(f"HTTP {status}: {url}", status, url)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt >= self.max_retries:
                    raise HttpError(f"网络错误: {exc}（{url}）", None, url) from exc
                wait = min(2 ** attempt, MAX_BACKOFF) + random.uniform(0, 0.5)
                log.warning("网络错误 %s，%.1fs 后重试 (%d/%d)：%s",
                            exc, wait, attempt + 1, self.max_retries, url)
                time.sleep(wait)
                last_error = HttpError(f"网络错误: {exc}", None, url)

        raise last_error or HttpError(f"请求失败: {url}", None, url)

    # ---------------------------------------------------------------- 便捷
    def get_json(self, url: str, *, allow_status: tuple[int, ...] = ()) -> Any:
        resp = self.request(url, allow_status=allow_status)
        if resp.status in allow_status and not resp.body:
            return None
        try:
            return resp.json()
        except json.JSONDecodeError as exc:
            raise HttpError(f"响应不是 JSON：{url}", resp.status, url) from exc

    def get_bytes(self, url: str, *, limit: int = 0) -> bytes:
        resp = self.request(url)
        body = resp.body
        if limit and len(body) > limit:
            raise HttpError(f"响应过大：{len(body)} > {limit}（{url}）", resp.status, url)
        return body

    # ---------------------------------------------------- 分段并行（32 连接）
    def _probe_total(self, url: str,
                     expected_size: int | None = None
                     ) -> tuple[int | None, bool]:
        """探一次总长度与 Range 支持（GET Range: bytes=0-0）。

        返回 (total, range_ok)。
        """
        req = urllib.request.Request(
            url, headers=self._headers({"Range": "bytes=0-0"}))
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                if status == 206:
                    m = _CONTENT_RANGE_TOTAL.search(
                        hdrs.get("content-range", ""))
                    total = int(m.group(1)) if m else expected_size
                    return total, True
                cl = hdrs.get("content-length", "")
                total = int(cl) if cl.isdigit() else expected_size
                return total, False
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                return expected_size, False
            raise HttpError(f"HTTP {exc.code}: {url}", exc.code, url) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HttpError(f"网络错误: {exc}（{url}）", None, url) from exc

    def _pull_block_once(self, url: str, dest: Path, block: list,
                         chunk: int, stop: threading.Event,
                         cancel: Callable[[], bool] | None,
                         report: Callable[[], None]) -> None:
        """拉一个块的剩余部分；异常直接抛给调用方重试。"""
        start, end, _ = block
        pos = start + block[2]
        req = urllib.request.Request(
            url, headers=self._headers(
                {"Range": f"bytes={pos}-{end - 1}"}))
        resp = self._opener.open(req, timeout=self.timeout)
        with resp:
            status = getattr(resp, "status", 200)
            if status != 206:
                raise HttpError(
                    f"分段请求返回 {status}（服务器不支持 Range）: {url}",
                    status, url)
            sock = None
            try:
                sock = resp.fp.raw._sock
            except AttributeError:
                pass
            if sock is not None:
                self._live.add(sock)
            reader = getattr(resp, "read1", None) or resp.read
            fd = os.open(dest, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                while pos < end:
                    if stop.is_set() or (cancel and cancel()):
                        return
                    buf = reader(min(chunk, end - pos))
                    if not buf:
                        if stop.is_set() or (cancel and cancel()):
                            return
                        raise HttpError("连接提前断开，块未下完",
                                        None, url)
                    _pwrite_all(fd, buf, pos)
                    pos += len(buf)
                    block[2] = pos - start
                    report()
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
                if sock is not None:
                    self._live.discard(sock)

    def _pull_block(self, url: str, dest: Path, block: list, chunk: int,
                    stop: threading.Event,
                    cancel: Callable[[], bool] | None,
                    report: Callable[[], None]) -> None:
        """把 block 剩余部分下完；可重试错误自动续下。"""
        start, end, _ = block
        attempts = 0
        while block[2] < end - start:
            if stop.is_set() or (cancel and cancel()):
                return
            try:
                self._pull_block_once(url, dest, block, chunk, stop, cancel,
                                      report)
            except urllib.error.HTTPError as exc:
                if stop.is_set() or (cancel and cancel()):
                    return
                if exc.code in RETRYABLE_STATUS and attempts < self.max_retries:
                    attempts += 1
                    time.sleep(min(2 ** attempts, MAX_BACKOFF)
                               + random.uniform(0, 0.5))
                    continue
                raise HttpError(f"HTTP {exc.code}: {url}", exc.code, url) from exc
            except (HttpError, OSError, TimeoutError) as exc:
                if stop.is_set() or (cancel and cancel()):
                    return
                attempts += 1
                if attempts > self.max_retries:
                    if isinstance(exc, HttpError):
                        raise
                    raise HttpError(f"网络错误: {exc}（{url}）",
                                    None, url) from exc
                time.sleep(min(2 ** attempts, MAX_BACKOFF))

    def _download_segmented(self, url: str, dest: Path, total: int, *,
                            prefix: int = 0,
                            progress: Callable[[int, int], None] | None = None,
                            chunk: int = 1 << 20,
                            cancel: Callable[[], bool] | None = None,
                            connections: int = CONNECTIONS) -> int:
        """32 条连接并行下：块队列抢领，谁快谁多干。

        * 进度写 <dest>.state，中途退出下次接着下
        * 写盘用 pwrite 按偏移写：文件里有空洞，不能拿 st_size 当进度
        """
        state = _state_path(dest)
        blocks = _load_state(state, url, total)
        if blocks is None:
            blocks = _make_segments(total, prefix, connections)
            _save_state(state, url, total, blocks)

        lock = threading.Lock()
        stop = threading.Event()
        errors: list = []
        cursor = [0]

        def report() -> None:
            if not progress:
                return
            with lock:
                done = sum(b[2] for b in blocks)
            progress(done, total)

        def take():
            with lock:
                while cursor[0] < len(blocks):
                    b = blocks[cursor[0]]
                    cursor[0] += 1
                    if b[2] < b[1] - b[0]:
                        return b
                return None

        def worker() -> None:
            try:
                while not stop.is_set():
                    if cancel and cancel():
                        return
                    b = take()
                    if b is None:
                        return
                    self._pull_block(url, dest, b, chunk, stop, cancel, report)
            except BaseException as exc:
                with lock:
                    errors.append(exc)
                stop.set()
                try:
                    self.abort_all()
                except Exception:
                    pass

        report()

        threads: list = []
        for _ in range(max(1, min(connections, len(blocks)))):
            t = threading.Thread(target=worker, daemon=True)
            threads.append(t)
        for t in threads:
            t.start()

        # 主线程：每 0.25s 把块进度落盘，中途断电也能续
        while any(t.is_alive() for t in threads):
            with lock:
                _save_state(state, url, total, blocks)
            time.sleep(0.25)
        for t in threads:
            t.join()

        with lock:
            _save_state(state, url, total, blocks)
            complete = all(b[2] >= b[1] - b[0] for b in blocks)

        if errors:
            raise errors[0]
        if not complete:
            raise HttpError("下载被取消", None, url)

        state.unlink(missing_ok=True)
        try:
            fd = os.open(dest, os.O_RDWR)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass
        if progress:
            progress(total, total)
        return total

    # ---------------------------------------------------------------- 下载
    def download_file(self, url: str, dest: Path, *,
                      expected_size: int | None = None,
                      progress: Callable[[int, int], None] | None = None,
                      chunk: int = 1 << 20,
                      cancel: Callable[[], bool] | None = None,
                      connections: int | None = None) -> int:
        """下载到 dest：32 连接分段并行 + 断点续传。

        连接数固定 CONNECTIONS=32（不可配置）；connections 参数仅供测试注入，
        不从配置读。小文件或服务器不支持 Range 时退回单连接。

        关键约束：
          * dest 已存在则带 Range 续传，绝不覆盖已有字节
          * 服务端不支持 Range（返回 200）时从头写，但仍写同一文件
          * 任何失败都不删除 dest —— 留着下次续
          * 有 <dest>.state 时文件大小不可信（分段写留空洞），进度看 state
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        nconn = CONNECTIONS if connections is None else connections
        state = _state_path(dest)
        resume_state = state.exists() and nconn > 1

        have = 0
        if not resume_state:
            have = dest.stat().st_size if dest.exists() else 0
            if expected_size and have > expected_size:
                log.warning("%s 已有 %d 字节超过预期 %d，截断重来", dest.name, have, expected_size)
                dest.unlink(missing_ok=True)
                have = 0

            if expected_size and have == expected_size:
                if progress:
                    progress(have, have)
                return have

        # ---- 分段并行（32 连接）：大文件，或接着上次的分段状态续 ----
        if nconn > 1 and (resume_state or expected_size is None
                          or expected_size > MIN_SEGMENT):
            total, range_ok = expected_size, True
            if not resume_state or total is None:
                try:
                    total, range_ok = self._probe_total(url, expected_size)
                except HttpError as exc:
                    if resume_state:
                        raise
                    log.info("分段探测失败（%s），退回单连接：%s", exc, url)
                    total, range_ok = None, False
            if total and range_ok and (resume_state or total > MIN_SEGMENT):
                return self._download_segmented(
                    url, dest, total,
                    prefix=0 if resume_state else have,
                    progress=progress, chunk=chunk, cancel=cancel,
                    connections=nconn)
            if resume_state:
                state.unlink(missing_ok=True)
                dest.unlink(missing_ok=True)
                have = 0

        headers = self._headers()
        if have:
            headers["Range"] = f"bytes={have}-"

        req = urllib.request.Request(url, headers=headers)
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                # 请求范围无效：本地文件可能已完整但长度信息不一致
                log.info("%s 返回 416，视为已完整", dest.name)
                total = expected_size or (dest.stat().st_size if dest.exists() else 0)
                return total
            raise HttpError(f"HTTP {exc.code}: {url}", exc.code, url) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HttpError(f"网络错误: {exc}（{url}）", None, url) from exc

        sock = None
        with resp:
            status = getattr(resp, "status", 200)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}

            try:
                sock = resp.fp.raw._sock
            except AttributeError:
                sock = None
            if sock is not None:
                self._live.add(sock)

            total = expected_size or 0
            content_range = resp_headers.get("content-range", "")
            m = _CONTENT_RANGE_TOTAL.search(content_range)
            if m:
                total = int(m.group(1))
            elif not total:
                cl = resp_headers.get("content-length")
                if cl and cl.isdigit():
                    total = int(cl) + (have if status == 206 else 0)

            mode = "ab" if status == 206 and have else "wb"
            if mode == "wb":
                have = 0

            done = have
            if progress:
                progress(done, total)

            # read1 只做一次底层读就返回，不会为了凑满 chunk 一直阻塞。
            # 配合 abort_all()，Esc 的响应从「整块读完」降到「一个数据包」。
            reader = getattr(resp, "read1", None) or resp.read

            try:
                with open(dest, mode) as fh:
                    while True:
                        if cancel and cancel():
                            fh.flush()
                            raise HttpError("下载被取消", None, url)
                        try:
                            buf = reader(chunk)
                        except (OSError, ValueError) as exc:
                            if cancel and cancel():
                                fh.flush()
                                raise HttpError("下载被取消", None, url) from exc
                            raise
                        if not buf:
                            # abort_all() 掐断连接后 read 返回空，看起来跟
                            # 「正常读完」一模一样。必须再确认一次取消标志，
                            # 否则残文件会被当成完整下载（自定义直链不校验
                            # 体积，直接 moved 落盘）。
                            if cancel and cancel():
                                fh.flush()
                                raise HttpError("下载被取消", None, url)
                            break
                        fh.write(buf)
                        done += len(buf)
                        if progress:
                            progress(done, total)
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                if sock is not None:
                    self._live.discard(sock)

        return done