"""下载执行层：磁盘预检 → .part 续传 → 校验 → 原子落盘。

不变量：
  1. 目标已存在且校验通过 → skipped，不重复下载
  2. 下载永远先写 MODEL_DIR/.incomplete/<repo>/<path>
  3. 校验通过才 os.replace() 到 MODEL_DIR/<repo>/<path>
  4. 校验失败或网络中断 → .part 原样保留，下次续传
  5. 绝不静默跳过校验
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import Config
from .logs import get_logger
from .models import KIND_GGUF, CatalogFile
from .net import (HttpClient, HttpError, disk_free_bytes, human_size,
                  segmented_progress)
from .layout import NameIndex, part_path, target_path
from .paths import UnsafePathError, llama_server_hint
from .verify import verify_file

log = get_logger("download")

DISK_HEADROOM = 1.10

STATUS_PENDING = "pending"
STATUS_DOWNLOADING = "downloading"
STATUS_SKIPPED = "skipped"
STATUS_VERIFIED = "moved"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


def download_url(repo_id: str, file_path: str,
                 base: str = "https://hf-mirror.com") -> str:
    """构造 resolve 直链。catalog 不存 URL，这里按固定规则拼。"""
    return f"{base.rstrip('/')}/{repo_id}/resolve/main/{file_path}"


@dataclass(slots=True)
class DownloadTask:
    repo_id: str
    file: CatalogFile
    status: str = STATUS_PENDING
    detail: str = ""
    final_path: Path | None = None
    part_path: Path | None = None
    bytes_done: int = 0
    bytes_total: int = 0
    elapsed: float = 0.0
    speed_bps: float = 0.0

    @property
    def label(self) -> str:
        return f"{self.repo_id}/{self.file.path}"

    @property
    def display_name(self) -> str:
        return self.file.file_name or self.file.path

    def progress_ratio(self) -> float:
        if not self.bytes_total:
            return 0.0
        return min(1.0, self.bytes_done / self.bytes_total)


@dataclass(slots=True)
class DownloadReport:
    tasks: list[DownloadTask] = field(default_factory=list)

    def summary(self) -> str:
        ok = sum(1 for t in self.tasks if t.status == STATUS_VERIFIED)
        skip = sum(1 for t in self.tasks if t.status == STATUS_SKIPPED)
        fail = sum(1 for t in self.tasks if t.status == STATUS_FAILED)
        cancel = sum(1 for t in self.tasks if t.status == STATUS_CANCELLED)
        bits = [f"完成 {ok}"]
        if skip:
            bits.append(f"已存在 {skip}")
        if cancel:
            bits.append(f"已取消 {cancel}")
        if fail:
            bits.append(f"失败 {fail}")
        bits.append(f"共 {len(self.tasks)}")
        return "，".join(bits)

    @property
    def all_ok(self) -> bool:
        return all(t.status in (STATUS_VERIFIED, STATUS_SKIPPED) for t in self.tasks)

    @property
    def cancelled(self) -> bool:
        return any(t.status == STATUS_CANCELLED for t in self.tasks)


def resolve_download_base(cfg, catalog=None) -> str:
    """下载源优先级：cfg.download_base → catalog.endpoint → hf-mirror。"""
    b = str(getattr(cfg, "download_base", "") or "").strip()
    if b:
        return b.rstrip("/")
    ep = str(getattr(catalog, "endpoint", "") or "").strip()
    if ep:
        return ep.rstrip("/")
    return "https://hf-mirror.com"


def download_bases(cfg, catalog=None) -> list[str]:
    """默认源的全部候选 base（第一个为主，其余是失败后自动重试的备选）。

    * cfg.download_base 非空（用户在设置页/配置里钉了镜像或官方）→ 只用它。
    * cfg.download_base 空（自动）→ 主源跟 catalog.endpoint（缺则 hf-mirror），
      失败时自动换成另一个（hf-mirror ↔ huggingface.co）再试。
    """
    primary = resolve_download_base(cfg, catalog)
    if str(getattr(cfg, "download_base", "") or "").strip():
        return [primary]
    other = ("https://huggingface.co" if "hf-mirror" in primary
             else "https://hf-mirror.com")
    if other.rstrip("/") == primary:
        return [primary]
    return [primary, other]


class Downloader:
    def __init__(self, cfg: Config, http: HttpClient | None = None,
                 verify_mode: str | None = None,
                 base_url: str | None = None,
                 names: NameIndex | None = None) -> None:
        self.cfg = cfg
        self.http = http or HttpClient(cfg.user_agent, cfg.http_timeout, cfg.max_retries)
        self.verify_mode = verify_mode or cfg.verify_mode
        # base_url 传 None 才用 cfg → 保持测试里显式传 base_url 的行为
        self.base_url = (base_url
                         or str(getattr(cfg, "download_base", "") or "").rstrip("/")
                         or "https://hf-mirror.com")
        #: 失败时可自动重试的备选 base（下载源模式 auto 时才 > 1 个）
        self.base_urls = [self.base_url]
        for b in download_bases(cfg, None):
            b = str(b or "").rstrip("/")
            if b and b not in self.base_urls:
                self.base_urls.append(b)
        #: 文件名索引，用来判定是否需要加 owner 前缀消歧
        self.names = names or NameIndex()

    def abort(self) -> int:
        """立即掐断正在下载的连接（TUI 按 Esc 时用）。"""
        fn = getattr(self.http, "abort_all", None)
        return fn() if callable(fn) else 0

    # ------------------------------------------------------------- 单文件判断
    def local_path(self, repo_id: str, file_path: str,
                   file_name: str = "", size: int = 0) -> Path | None:
        try:
            name = file_name or Path(str(file_path).replace("\\", "/")).name
            collide = self.names.collides(repo_id, name, size)
            return target_path(self.cfg.model_dir, repo_id, file_path,
                               file_name=name, collide=collide)
        except UnsafePathError as exc:
            log.warning("路径不安全，拒绝处理：%s/%s（%s）", repo_id, file_path, exc)
            return None

    def already_satisfied(self, repo_id: str, f: CatalogFile) -> tuple[bool, Path | None, str]:
        """返回 (是否已满足, 路径, 原因)。"""
        dest = self.local_path(repo_id, f.path, f.file_name, f.size)
        if dest is None:
            return False, None, "路径不安全"
        if not dest.exists():
            return False, dest, "尚未下载"

        res = verify_file(dest, expected_size=f.size,
                          expected_sha256=f.sha256,
                          mode=self.verify_mode,
                          require_gguf=(f.kind == KIND_GGUF))
        if res.ok:
            return True, dest, res.describe()
        return False, dest, f"已存在但{res.reason}"

    def preflight(self, f: CatalogFile) -> tuple[bool, str]:
        need = int(f.size * DISK_HEADROOM) if f.size else 0
        free = disk_free_bytes(self.cfg.model_dir)
        if need and free < need:
            return False, (f"磁盘空间不足：需要 {human_size(need)}"
                           f"（含 10% 余量），可用 {human_size(free)}")
        return True, ""

    # ------------------------------------------------------------- 主流程
    def fetch(self, repo_id: str, f: CatalogFile, *,
              progress: Callable[[DownloadTask], None] | None = None,
              cancel: Callable[[], bool] | None = None,
              purge_on_cancel: bool = False,
              url: str | None = None) -> DownloadTask:
        """下载单个文件。

        url 非空表示走用户自定义直链：链接内容可能与清单不一致（换镜像、
        换量化、别人分享的直链），因此不比对清单体积与 sha256，但仍然校验
        GGUF 文件头；落盘名依旧按清单取，保证后续本地库能认出来。
        """
        custom = bool(url)
        task = DownloadTask(repo_id=repo_id, file=f,
                            bytes_total=0 if custom else f.size)

        def emit() -> None:
            if progress:
                try:
                    progress(task)
                except Exception:
                    log.debug("进度回调异常", exc_info=True)

        # 1. 已满足
        ok, dest, why = self.already_satisfied(repo_id, f)
        if ok:
            task.status = STATUS_SKIPPED
            task.final_path = dest
            task.detail = why
            task.bytes_done = task.bytes_total
            emit()
            return task

        # 2. 磁盘预检
        can, why_not = (True, '') if custom else self.preflight(f)
        if not can:
            task.status = STATUS_FAILED
            task.detail = why_not
            emit()
            return task

        if dest is None:
            task.status = STATUS_FAILED
            task.detail = why
            emit()
            return task

        # 3. 临时路径
        try:
            tmp = part_path(self.cfg.incoming_dir, repo_id, f.path)
        except UnsafePathError as exc:
            task.status = STATUS_FAILED
            task.detail = f"临时路径不安全：{exc}"
            emit()
            return task

        task.final_path = dest
        task.part_path = tmp
        task.status = STATUS_DOWNLOADING
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp.parent.mkdir(parents=True, exist_ok=True)

        # 默认源（没给 url）时：主源失败自动换备选源再试（auto 模式才有 >1 个）。
        if url:
            src_urls = [url]
        else:
            src_urls = [download_url(repo_id, f.path, b) for b in self.base_urls]
            if not src_urls:
                src_urls = [download_url(repo_id, f.path, self.base_url)]
        src_url = src_urls[0]
        started = time.monotonic()
        last_tick = [started, 0]

        def on_bytes(done: int, total: int) -> None:
            task.bytes_done = done
            if total:
                task.bytes_total = total
            now = time.monotonic()
            dt = now - last_tick[0]
            if dt >= 0.3:
                task.speed_bps = (done - last_tick[1]) / dt
                last_tick[0] = now
                last_tick[1] = done
                emit()

        # 4. 下载（主源失败且未取消 → 换备选源再试）
        exc: HttpError | None = None
        for _i, src_url in enumerate(src_urls):
            try:
                log.info("下载 %s → %s（%s）", src_url, tmp.name,
                         human_size(f.size) if not custom else "自定义直链")
                self.http.download_file(src_url, tmp,
                                        expected_size=(None if custom else
                                                        (f.size or None)),
                                        progress=on_bytes,
                                        cancel=cancel)
                exc = None
                break
            except HttpError as err:
                exc = err
                cancelled_now = ((cancel is not None and cancel())
                                 or "被取消" in str(err))
                if cancelled_now or _i + 1 >= len(src_urls):
                    break
                # 还有备选源：提示一下，继续下一个 base
                task.detail = f"主源失败，换备选源重试（{err}）"
                emit()
                log.warning("下载源失败，换备选：%s（%s）", src_urls[_i + 1], err)
        if exc is not None:
            task.elapsed = time.monotonic() - started
            was_cancelled = (cancel is not None and cancel()) or "被取消" in str(exc)
            # 分段并行下各块被掏断时，on_bytes 可能还没来得及上报，
            # 从 .state 里把真实进度补回来（否则会显示「残留 0字节」）。
            prog = segmented_progress(tmp)
            if prog and prog[0] > task.bytes_done:
                task.bytes_done = prog[0]
                if prog[1]:
                    task.bytes_total = prog[1]

            if was_cancelled:
                if purge_on_cancel and tmp.exists():
                    size = tmp.stat().st_size
                    try:
                        tmp.unlink()
                        _prune_empty_dirs(tmp.parent, self.cfg.incoming_dir)
                        task.detail = f"已取消，删除残留 {human_size(size)}"
                    except OSError as rm_err:
                        task.detail = f"已取消，但残留删除失败：{rm_err}"
                else:
                    kept = human_size(tmp.stat().st_size) if tmp.exists() else ""
                    prog = segmented_progress(tmp)
                    if prog and prog[0] > (tmp.stat().st_size if tmp.exists() else 0):
                        kept = human_size(prog[0])
                    task.detail = f"已取消，保留 .part（{kept}）可续传"
                task.status = STATUS_CANCELLED
                log.info("下载已取消：%s", task.detail)
                emit()
                return task

            task.status = STATUS_FAILED
            kept = tmp.exists()
            task.detail = f"下载失败：{exc}" + ("；已保留 .part 可续传" if kept else "")
            log.warning(task.detail)
            emit()
            return task

        task.elapsed = time.monotonic() - started
        # 分段并行写文件会留空洞：st_size 不等于已完成字节。
        # 下载函数返回时已保证 bytes_total 全部到位，直接取总数。
        task.bytes_done = tmp.stat().st_size if tmp.exists() else 0
        if task.bytes_total:
            task.bytes_done = max(task.bytes_done, task.bytes_total)
        emit()

        # 5. 校验（绝不跳过）
        res = verify_file(tmp,
                          expected_size=None if custom else f.size,
                          expected_sha256="" if custom else f.sha256,
                          mode=self.verify_mode,
                          require_gguf=(f.kind == KIND_GGUF))
        if not res.ok:
            task.status = STATUS_FAILED
            task.detail = f"校验失败：{res.reason}；已保留 .part：{tmp}"
            log.warning("校验失败 %s：%s", tmp, res.reason)
            emit()
            return task

        # 6. 原子落盘
        try:
            os.replace(tmp, dest)
        except OSError as exc:
            log.info("os.replace 失败（%s），改用复制", exc)
            staging = dest.with_name(dest.name + ".movetmp")
            shutil.copyfile(tmp, staging)
            os.replace(staging, dest)
            tmp.unlink(missing_ok=True)

        _prune_empty_dirs(tmp.parent, self.cfg.incoming_dir)

        task.status = STATUS_VERIFIED
        task.detail = res.describe()
        task.bytes_done = task.bytes_total
        emit()
        log.info("落盘完成：%s", dest)
        return task

    # ------------------------------------------------------------- 批量
    def fetch_many(self, items: list[tuple[str, CatalogFile]], *,
                   progress: Callable[[DownloadTask], None] | None = None,
                   cancel: Callable[[], bool] | None = None,
                   purge_on_cancel: bool = False) -> DownloadReport:
        report = DownloadReport()
        for repo_id, f in items:
            if cancel and cancel():
                log.info("批量下载被取消")
                break
            report.tasks.append(self.fetch(repo_id, f, progress=progress,
                                           cancel=cancel,
                                           purge_on_cancel=purge_on_cancel))
        return report


def purge_partial(cfg: Config, repo_id: str, f: CatalogFile) -> tuple[bool, str]:
    """删除某个文件的 .part 与可能已落盘的成品。

    返回 (是否做了删除, 说明)。用于 Ctrl+C 之后确认清理。
    """
    from .layout import NameIndex, part_path, target_path
    from .paths import UnsafePathError

    names = NameIndex()
    name = f.file_name or Path(f.path).name
    collide = names.collides(repo_id, name, f.size)

    removed: list[str] = []
    for maker, root in ((part_path, cfg.incoming_dir), (target_path, cfg.model_dir)):
        try:
            if maker is part_path:
                path = maker(root, repo_id, f.path)
            else:
                path = maker(root, repo_id, f.path, file_name=name, collide=collide)
        except UnsafePathError:
            continue
        if path.exists():
            try:
                # 分段下载会留 <part>.state，必须一并删掉；
                # 否则下次只凭 state 续传，而我们的字节已经没了。
                state = path.with_name(path.name + ".state")
                state.unlink(missing_ok=True)
                size = path.stat().st_size
                path.unlink()
                removed.append(f"{path.name}（{human_size(size)}）")
                if maker is part_path:
                    _prune_empty_dirs(path.parent, cfg.incoming_dir)
            except OSError:
                pass
    if removed:
        return True, "已删除 " + "、".join(removed)
    return False, "没有残留文件"


def cleanup_incomplete(cfg: Config) -> tuple[int, int]:
    """清空整个 .incomplete（含其中的空目录）。返回 (删除文件数, 释放字节数)。"""
    import shutil as _shutil

    root = cfg.incoming_dir
    if not root.is_dir():
        return 0, 0

    count = 0
    total = 0
    for p in root.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
                count += 1
            except OSError:
                pass

    try:
        _shutil.rmtree(root, ignore_errors=True)
    except OSError:
        pass
    cfg.ensure_dirs()
    return count, total


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    """自 start 向上删除空目录，到 stop 为止（stop 本身保留）。"""
    stop = stop.resolve()
    cur = start.resolve()
    while cur != stop and stop in cur.parents:
        if not cur.is_dir():
            cur = cur.parent
            continue
        try:
            # 有内容就停
            for _ in cur.iterdir():
                return
        except OSError:
            return
        try:
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent


def report_line(task: DownloadTask) -> str:
    icon = {
        STATUS_VERIFIED: "✓",
        STATUS_SKIPPED: "=",
        STATUS_FAILED: "✗",
        STATUS_CANCELLED: "⊘",
        STATUS_DOWNLOADING: "…",
        STATUS_PENDING: "·",
    }.get(task.status, "?")

    line = f" {icon} {task.repo_id} :: {task.file.path} [{human_size(task.file.size)}]"

    if task.status == STATUS_VERIFIED and task.final_path:
        line += f"\n    路径: {task.final_path}"
        if task.file.kind == KIND_GGUF:
            line += f"\n    启动: {llama_server_hint(task.final_path)}"
        else:
            line += ("\n    注意: 原始权重（非 GGUF），需 convert_hf_to_gguf.py 转换后使用")
    elif task.status == STATUS_SKIPPED and task.final_path:
        line += f"\n    已存在: {task.final_path}"
    elif task.detail:
        line += f"\n    {task.detail}"

    return line