"""校验：GGUF magic、字节数、可选全量 sha256。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from .logs import get_logger

log = get_logger("verify")

GGUF_MAGIC = b"GGUF"


@dataclass(slots=True)
class VerifyResult:
    ok: bool
    reason: str = ""
    sha256: str = ""
    size: int = 0
    magic: str = ""

    def describe(self) -> str:
        if self.ok:
            extra = f"，sha256={self.sha256[:16]}…" if self.sha256 else ""
            return f"通过（{self.size} 字节{extra}）"
        return f"失败：{self.reason}"


def read_magic(path: Path) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read(4)
    except OSError as exc:
        raise RuntimeError(f"无法读取文件头: {exc}") from exc


def sha256_file(path: Path, chunk: int = 4 << 20, progress=None) -> str:
    h = hashlib.sha256()
    total = path.stat().st_size
    done = 0
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(chunk)
            if not buf:
                break
            h.update(buf)
            done += len(buf)
            if progress:
                progress(done, total)
    return h.hexdigest()


def verify_file(path: Path, *, expected_size: int | None = None,
                expected_sha256: str = "",
                mode: str = "quick",
                require_gguf: bool = True,
                progress=None) -> VerifyResult:
    """quick = magic + size；strict = 再加全量 sha256（清单有才做）。"""
    if not path.exists():
        return VerifyResult(False, "文件不存在")

    size = path.stat().st_size

    if require_gguf:
        magic = read_magic(path)
        if magic != GGUF_MAGIC:
            preview = (magic.decode("ascii", "replace")
                       if all(32 <= b < 127 for b in magic) else magic.hex())
            return VerifyResult(False, f"文件头不是 GGUF（读到 {preview!r}，期望 'GGUF'）",
                                size=size, magic=magic.hex())

    if expected_size and expected_size > 0 and size != expected_size:
        return VerifyResult(
            False,
            f"字节数不符：本地 {size}，清单 {expected_size}（差 {size - expected_size:+d}）",
            size=size,
        )

    digest = ""
    if mode == "strict":
        if not expected_sha256:
            log.warning("请求严格校验但清单无 sha256，退化为 magic+size：%s", path.name)
        else:
            log.info("计算 sha256：%s（%d 字节）", path.name, size)
            digest = sha256_file(path, progress=progress)
            if digest.lower() != expected_sha256.lower():
                return VerifyResult(
                    False,
                    f"sha256 不匹配：本地 {digest[:16]}…，清单 {expected_sha256[:16]}…",
                    sha256=digest, size=size,
                )

    return VerifyResult(True, "", sha256=digest, size=size)