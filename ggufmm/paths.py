"""落盘路径与安全清洗。

最终目录： MODEL_DIR/<repo_dir>/<file_path>

repo_id / file.path 都来自远端 JSON，必须当作不可信输入：
  * 拒绝 .. / 绝对路径 / 盘符 / NUL
  * 逐段清洗非法字符
  * 最终用 resolve() + relative_to() 二次确认没有逃出根目录
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

#: 控制字符与常见非法字符
_ILLEGAL = re.compile(r'[\x00-\x1f<>:"\\|?*]')
#: 保留但容易出事的名字（Windows 兼容）
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}

MAX_SEGMENT = 120


class UnsafePathError(ValueError):
    """远端给出的路径不能被安全地映射到本地。"""


def sanitize_segment(segment: str, *, fallback: str = "unnamed") -> str:
    """清洗单个路径段。空或危险时抛 UnsafePathError。"""
    if segment is None:
        raise UnsafePathError("路径段为空")

    seg = unicodedata.normalize("NFC", str(segment)).strip()
    seg = _ILLEGAL.sub("_", seg)
    seg = seg.replace("/", "_").replace("\\", "_")

    if seg in ("", ".", ".."):
        raise UnsafePathError(f"非法路径段: {segment!r}")

    seg = seg.strip(" .")
    if not seg:
        raise UnsafePathError(f"清洗后为空: {segment!r}")

    if seg.upper().split(".")[0] in _RESERVED:
        seg = "_" + seg

    if len(seg) > MAX_SEGMENT:
        stem, dot, ext = seg.rpartition(".")
        if dot and len(ext) <= 12:
            seg = stem[: MAX_SEGMENT - len(ext) - 1] + "." + ext
        else:
            seg = seg[:MAX_SEGMENT]

    return seg or fallback


def sanitize_relative_path(path: str) -> list[str]:
    """把远端 file.path 拆成安全的分段列表。空段被丢弃。"""
    raw = str(path).replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise UnsafePathError(f"不接受绝对路径: {path!r}")
    parts: list[str] = []
    for seg in raw.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise UnsafePathError(f"路径包含 ..: {path!r}")
        parts.append(sanitize_segment(seg))
    if not parts:
        raise UnsafePathError(f"路径清洗后为空: {path!r}")
    return parts


def safe_join(root: Path, *segments: str) -> Path:
    """在 root 下安全拼接，并确认结果仍在 root 内。"""
    root = root.resolve()
    candidate = root
    for seg in segments:
        if seg in ("", ".", ".."):
            raise UnsafePathError(f"非法段: {seg!r}")
        candidate = candidate / seg

    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise UnsafePathError(f"目标路径逃出模型目录: {resolved}") from exc
    return resolved


def repo_dir_name(repo_id: str) -> str:
    """owner/repo → owner__repo（单层目录，避免 owner 目录被塞满）。"""
    return sanitize_segment(str(repo_id).replace("/", "__"), fallback="repo")


def target_path(model_dir: Path, repo_id: str, file_path: str) -> Path:
    """MODEL_DIR / <repo_dir> / <file segments>"""
    segs = sanitize_relative_path(file_path)
    return safe_join(model_dir, repo_dir_name(repo_id), *segs)


def part_path(incoming_dir: Path, repo_id: str, file_path: str) -> Path:
    """临时文件放 MODEL_DIR/.incomplete/ 下，保持同样分层，便于续传。"""
    segs = sanitize_relative_path(file_path)
    return safe_join(incoming_dir, repo_dir_name(repo_id), *segs)


def llama_server_hint(path: Path, *, ctx: int = 4096) -> str:
    return f"llama-server -m {shell_quote(str(path))} -c {ctx}"


def shell_quote(text: str) -> str:
    if re.fullmatch(r"[\w@%+=:,./-]+", str(text)):
        return str(text)
    return "'" + str(text).replace("'", "'\"'\"'") + "'"