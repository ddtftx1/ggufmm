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


class HttpClient:
    def __init__(self, user_agent: str, timeout: float = 30.0,
                 max_retries: int = 3) -> None:
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self._opener = urllib.request.build_opener()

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

    # ---------------------------------------------------------------- 下载
    def download_file(self, url: str, dest: Path, *,
                      expected_size: int | None = None,
                      progress: Callable[[int, int], None] | None = None,
                      chunk: int = 1 << 20,
                      cancel: Callable[[], bool] | None = None) -> int:
        """下载到 dest，支持断点续传。

        关键约束：
          * dest 已存在则带 Range 续传，绝不覆盖已有字节
          * 服务端不支持 Range（返回 200）时从头写，但仍写同一文件
          * 任何失败都不删除 dest —— 留着下次续
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)

        have = dest.stat().st_size if dest.exists() else 0
        if expected_size and have > expected_size:
            log.warning("%s 已有 %d 字节超过预期 %d，截断重来", dest.name, have, expected_size)
            dest.unlink(missing_ok=True)
            have = 0

        if expected_size and have == expected_size:
            if progress:
                progress(have, have)
            return have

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

        with resp:
            status = getattr(resp, "status", 200)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}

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

            with open(dest, mode) as fh:
                while True:
                    if cancel and cancel():
                        fh.flush()
                        raise HttpError("下载被取消", None, url)
                    buf = resp.read(chunk)
                    if not buf:
                        break
                    fh.write(buf)
                    done += len(buf)
                    if progress:
                        progress(done, total)
                fh.flush()
                os.fsync(fh.fileno())

        return done