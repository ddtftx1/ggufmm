"""落盘布局：平铺到 model_dir，不再创建 owner__repo 子目录。

设计背景
--------
用户要求：下载完的文件直接躺在 ~/models 里，不要再套一层文件夹。

但直接平铺有两个现实问题，必须处理：

  1. **重名**：catalog 里 9937 个文件中有 641 个文件名重复
     （如 Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf 出现在两个仓库）。
     纯按原名平铺会互相覆盖。
  2. **未完成的半截文件**：如果 .part 也躺在 ~/models 里，
     用户 ls 时会把下载中的残片当成正式模型。

方案
----
  * 正式文件：MODEL_DIR/<file_name>                    平铺
  * 重名时：  MODEL_DIR/<owner>__<file_name>           加 owner 前缀消歧
  * 临时文件：MODEL_DIR/.incomplete/<owner>__<repo>/<path>  点目录，ls 不可见

判定「算不算重名」需要全量 catalog，所以这里提供一个函数，
由调用方传入已有的名字表。
"""

from __future__ import annotations

import re
from pathlib import Path

from .paths import UnsafePathError, sanitize_segment, safe_join

#: 临时文件目录名（点开头，默认 ls 看不到）
INCOMING_DIRNAME = ".incomplete"


def flat_name(repo_id: str, file_name: str) -> str:
    """正式文件的默认平铺名。"""
    return sanitize_segment(file_name)


def disambiguated_name(repo_id: str, file_name: str) -> str:
    """重名时的消歧名：owner__<file_name>。"""
    owner = str(repo_id).split("/")[0] if "/" in str(repo_id) else "unknown"
    stem = sanitize_segment(file_name)
    prefix = sanitize_segment(owner)
    return f"{prefix}__{stem}"


def target_path(model_dir: Path, repo_id: str, file_path: str,
                file_name: str = "", *, collide: bool = False) -> Path:
    """正式落盘路径。

    collide=True 表示该文件名在不同仓库间重复，需要加 owner 前缀。
    """
    name = file_name or Path(str(file_path).replace("\\", "/")).name
    if not name:
        raise UnsafePathError(f"无法从 {file_path!r} 取出文件名")

    flat = disambiguated_name(repo_id, name) if collide else flat_name(repo_id, name)
    return safe_join(model_dir, flat)


def part_path(incoming_dir: Path, repo_id: str, file_path: str) -> Path:
    """临时路径。仍按 owner__repo/原始路径 分层，便于同仓库多分片共处。"""
    from .paths import repo_dir_name, sanitize_relative_path

    segs = sanitize_relative_path(file_path)
    return safe_join(incoming_dir, repo_dir_name(repo_id), *segs)


def incoming_dir_of(model_dir: Path) -> Path:
    return Path(model_dir) / INCOMING_DIRNAME


# ---------------------------------------------------------------- 重名检测
class NameIndex:
    """判定「这个文件平铺会不会撞车」。

    关键：不能只看文件名。实测 catalog 里 747 个同名文件，其中 278 个
    大小完全一致（同一个文件放在多个镜像仓库），这类共用原名不会丢东西；
    只有 469 个大小不同，才真的会互相覆盖。

    所以用 (file_name, size) 作为身份：
      * 同名字 + 同大小 → 视为同一份文件，不加前缀
      * 同名字 + 不同大小 → 冲突，加 owner 前缀
    """

    def __init__(self) -> None:
        #: file_name -> {(size, repo_id), ...}
        self._entries: dict[str, set[tuple[int, str]]] = {}

    def add(self, repo_id: str, file_name: str, size: int = 0) -> None:
        if not file_name:
            return
        self._entries.setdefault(file_name, set()).add((int(size or 0), str(repo_id)))

    def collides(self, repo_id: str, file_name: str, size: int = 0) -> bool:
        """是否存在「同名但不同大小」的别的仓库文件。"""
        entries = self._entries.get(file_name)
        if not entries:
            return False
        sz = int(size or 0)
        for other_size, other_repo in entries:
            if other_size == sz:
                continue          # 大小一致 → 同一份内容，不冲突
            if other_repo == str(repo_id):
                continue          # 同仓库的不同量化，本来就不同名
            return True
        return False

    @classmethod
    def from_catalog(cls, catalog) -> "NameIndex":
        idx = cls()
        for _, model in catalog.iter_models():
            for f in model.files:
                idx.add(model.repo_id, f.file_name or Path(f.path).name, f.size)
        return idx

    def __len__(self) -> int:
        return len(self._entries)


#: 全局索引缓存（按 catalog 对象 id 记，避免重复构建）
_INDEX_CACHE: dict[int, NameIndex] = {}


def index_for(catalog):
    """拿 catalog 的文件名索引。

    IndexedCatalog（超大 catalog 的 SQLite 视图）自带 collides()，
    直接返回它——不去遍历几十万个文件建 Python 字典。
    """
    maker = getattr(catalog, "name_index", None)
    if callable(maker):
        return maker()
    key = id(catalog)
    idx = _INDEX_CACHE.get(key)
    if idx is None:
        idx = NameIndex.from_catalog(catalog)
        _INDEX_CACHE.clear()      # 只留最新一份，避免内存堆积
        _INDEX_CACHE[key] = idx
    return idx
