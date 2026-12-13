"""本地模型库扫描：判断某个 catalog 文件是否已经在本地存在。

要解决一个现实问题：用户的模型目录里通常混着两种东西
  1. ggufmm 下载的   MODEL_DIR/<owner>__<repo>/<path>           有目录层级
  2. 手工下载的       MODEL_DIR/<任意文件名>.gguf                   平铺

所以「这个文件已经下载了吗」不能只看一个固定路径，要按优先级逐个探测：

  A. 规范路径  MODEL_DIR/<owner>__<repo>/<path>         ← ggufmm 自己下的
  B. 同名平铺  MODEL_DIR/<file_name>                    ← 手工下载常见
  C. 全库同名  MODEL_DIR/**/<file_name>                 ← 手工分了子目录

命中后还要看大小：大小一致视为同一文件；不一致标记为「同名但大小不同」，
让用户自己判断，不要静默当成已下载。

扫描结果按 mtime 缓存，避免每次按键都 stat 几千个文件。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

from .logs import get_logger
from .models import CatalogFile
from .layout import NameIndex, target_path
from .paths import UnsafePathError

log = get_logger("library")

#: 大小判定容差（字节）。手工文件可能被截断，超过这个差值就不认
SIZE_TOLERANCE = 0

#: 扫描结果缓存有效期（秒）
INDEX_TTL = 30.0

MATCH_CANONICAL = "canonical"     # 规范路径命中
MATCH_FLAT = "flat"               # 同名平铺
MATCH_NESTED = "nested"           # 子目录里同名
MATCH_SIZE_DIFF = "size-diff"     # 找到了但大小不符
MATCH_NONE = "none"


@dataclass(slots=True)
class LocalHit:
    """一个本地命中结果。"""
    path: Path
    size: int
    kind: str                  # MATCH_*

    @property
    def is_complete(self) -> bool:
        return self.kind in (MATCH_CANONICAL, MATCH_FLAT, MATCH_NESTED)

    def label(self) -> str:
        if self.kind == MATCH_CANONICAL:
            return "已下载"
        if self.kind == MATCH_FLAT:
            return "已存在（平铺）"
        if self.kind == MATCH_NESTED:
            return "已存在（子目录）"
        return "同名但大小不同"


class LocalLibrary:
    """本地模型目录索引。

    用法：
        lib = LocalLibrary(cfg.model_dir)
        hit = lib.lookup(repo_id, catalog_file)
        if hit.is_complete: ...

    每次 lookup 会自动按需重建索引（TTL 内复用）。
    """

    def __init__(self, model_dir: Path,
                 names: NameIndex | None = None) -> None:
        self.model_dir = Path(model_dir)
        #: 文件名索引，判定平铺路径是否需要 owner 前缀
        self.names = names or NameIndex()
        self._by_name: dict[str, list[Path]] = {}
        self._built_at = 0.0
        self._file_count = 0

    # ------------------------------------------------------------ 索引
    def invalidate(self) -> None:
        """下载完成后调用，让下一次 lookup 重建索引。"""
        self._built_at = 0.0

    def _needs_rebuild(self) -> bool:
        if self._built_at <= 0:
            return True
        return (time.monotonic() - self._built_at) > INDEX_TTL

    def rebuild(self) -> None:
        """遍历 MODEL_DIR，把所有文件按文件名归类。

        跳过 .incomplete（那里是 .part，不算已下载）。
        """
        by_name: dict[str, list[Path]] = {}
        count = 0

        if self.model_dir.is_dir():
            for root, dirs, files in os.walk(self.model_dir, followlinks=False):
                # 不进 .incomplete
                dirs[:] = [d for d in dirs if d != ".incomplete"]
                root_path = Path(root)
                for name in files:
                    if name.endswith(".part") or name.endswith(".movetmp"):
                        continue
                    p = root_path / name
                    try:
                        if not p.is_file():
                            continue
                    except OSError:
                        continue
                    by_name.setdefault(name, []).append(p)
                    count += 1

        self._by_name = by_name
        self._file_count = count
        self._built_at = time.monotonic()
        log.debug("本地索引重建：%d 个文件", count)

    def ensure_fresh(self) -> None:
        if self._needs_rebuild():
            self.rebuild()

    @property
    def file_count(self) -> int:
        self.ensure_fresh()
        return self._file_count

    # ------------------------------------------------------------ 查询
    def lookup(self, repo_id: str, f: CatalogFile) -> LocalHit | None:
        """查找 catalog 文件在本地是否存在。找不到返回 None。"""
        self.ensure_fresh()

        # A. 规范（平铺）路径
        name0 = f.file_name or Path(f.path).name
        collide = self.names.collides(repo_id, name0, f.size)
        try:
            canonical = target_path(self.model_dir, repo_id, f.path,
                                    file_name=name0, collide=collide)
            if canonical.is_file():
                size = canonical.stat().st_size
                if _size_ok(size, f.size):
                    return LocalHit(canonical, size, MATCH_CANONICAL)
                return LocalHit(canonical, size, MATCH_SIZE_DIFF)
        except (UnsafePathError, OSError):
            pass

        # B / C. 按文件名找
        name = f.file_name or Path(f.path).name
        candidates = self._by_name.get(name) or []
        if not candidates:
            return None

        # 优先挑大小对得上的
        for p in candidates:
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if _size_ok(size, f.size):
                # 规范路径已在 A 处理，这里只可能是平铺或子目录
                kind = MATCH_FLAT if p.parent == self.model_dir else MATCH_NESTED
                return LocalHit(p, size, kind)

        # 都大小不符：返回第一个，标记为 size-diff
        p = candidates[0]
        try:
            size = p.stat().st_size
        except OSError:
            return None
        return LocalHit(p, size, MATCH_SIZE_DIFF)

    def is_downloaded(self, repo_id: str, f: CatalogFile) -> bool:
        hit = self.lookup(repo_id, f)
        return bool(hit and hit.is_complete)

    # ------------------------------------------------------------ 汇总
    def model_status(self, repo_id: str, files: tuple[CatalogFile, ...]) -> tuple[int, int]:
        """某仓库下 (已下载数, 总数)。"""
        self.ensure_fresh()
        done = sum(1 for f in files if self.is_downloaded(repo_id, f))
        return done, len(files)

    def quant_status(self, repo_id: str,
                     files: tuple[CatalogFile, ...]) -> tuple[int, int]:
        return self.model_status(repo_id, files)


def _size_ok(local: int, expected: int) -> bool:
    if not expected:
        return True
    return local == expected


def describe_hit(hit: LocalHit | None) -> str:
    """给用户看的一句话。"""
    if hit is None:
        return ""
    if hit.is_complete:
        return hit.label()
    return hit.label()