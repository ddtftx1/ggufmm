"""新功能测试：本地已下载检测 + 量化描述。

覆盖：
  1. LocalLibrary 三种命中（规范路径 / 平铺 / 子目录）
  2. 大小不符标记为 size-diff，不算已下载
  3. .part / .incomplete 不算已下载
  4. 索引 TTL 与 invalidate
  5. 量化描述长度全部 ≤ 16 显示宽度
  6. 未知标签返回空串
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm.library import (MATCH_CANONICAL, MATCH_FLAT, MATCH_NESTED,
                            MATCH_SIZE_DIFF, LocalLibrary)
from ggufmm.models import CatalogFile
from ggufmm.layout import target_path
from ggufmm.quant_desc import MAX_DESC_WIDTH, all_lengths, describe_quant, short_desc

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


TMP = Path(tempfile.mkdtemp())
MODEL_DIR = TMP / "models"
MODEL_DIR.mkdir(parents=True)
(cfg_incomplete := MODEL_DIR / ".incomplete").mkdir()

REPO = "owner/repo"
SIZE = 1024


def mkfile(path: Path, size: int = SIZE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + b"\x00" * (size - 4))
    return path


def cf(path="Q4_K_M/m.gguf", name="m.gguf", size=SIZE) -> CatalogFile:
    return CatalogFile(path, name, size, "gguf", "Q4_K_M", "Q4_K_M", "")


# ------------------------------------------------------------ 1. 三种命中
section("1. LocalLibrary 三种命中")

# 规范路径
canonical = target_path(MODEL_DIR, REPO, "Q4_K_M/m.gguf", file_name="m.gguf")
mkfile(canonical)
lib = LocalLibrary(MODEL_DIR)
hit = lib.lookup(REPO, cf())
check("规范路径命中 canonical", hit is not None and hit.kind == MATCH_CANONICAL,
      hit.kind if hit else "None")
check("is_downloaded 为真", lib.is_downloaded(REPO, cf()))

# 平铺
TMP2 = Path(tempfile.mkdtemp())
MD2 = TMP2 / "models"
MD2.mkdir()
mkfile(MD2 / "flat.gguf")
lib2 = LocalLibrary(MD2)
# 注意：新布局下 canonical 也平铺到 MD2/flat.gguf，
# 所以这里命中 canonical 而非 flat —— 两者最终都是「已下载」，
# flat 分支只在该文件不在 canonical 位置时才走。
hit2 = lib2.lookup(REPO, cf(name="flat.gguf"))
check("平铺名命中（canonical 即平铺）",
      hit2 is not None and hit2.kind in (MATCH_FLAT, MATCH_CANONICAL),
      hit2.kind if hit2 else "None")
check("平铺算已下载", lib2.is_downloaded(REPO, cf(name="flat.gguf")))

# 子目录
TMP3 = Path(tempfile.mkdtemp())
MD3 = TMP3 / "models"
MD3.mkdir()
mkfile(MD3 / "subdir" / "nested.gguf")
lib3 = LocalLibrary(MD3)
hit3 = lib3.lookup(REPO, cf(name="nested.gguf"))
check("子目录命中 nested", hit3 is not None and hit3.kind == MATCH_NESTED,
      hit3.kind if hit3 else "None")
check("子目录算已下载", lib3.is_downloaded(REPO, cf(name="nested.gguf")))

# ------------------------------------------------------------ 2. 大小不符
section("2. 大小不符")

hit4 = lib2.lookup(REPO, cf(name="flat.gguf", size=SIZE + 500))
check("大小不符标 size-diff",
      hit4 is not None and hit4.kind == MATCH_SIZE_DIFF,
      hit4.kind if hit4 else "None")
check("大小不符不算已下载",
      not lib2.is_downloaded(REPO, cf(name="flat.gguf", size=SIZE + 500)))
check("size-diff 的 label 说明",
      "不同" in hit4.label() if hit4 else False, hit4.label() if hit4 else "")

# ------------------------------------------------------------ 3. .part 不计
section("3. .part 与 .incomplete 不计入")

TMP5 = Path(tempfile.mkdtemp())
MD5 = TMP5 / "models"
MD5.mkdir()
(MD5 / ".incomplete").mkdir()
# 只有 .part
mkfile(MD5 / ".incomplete" / "partial.gguf.part")
lib5 = LocalLibrary(MD5)
check(".part 不算已下载", not lib5.is_downloaded(REPO, cf(name="partial.gguf")))
check(".part 不被索引", lib5.file_count == 0, str(lib5.file_count))

# 正式文件 + .part 共存时只认正式文件
mkfile(MD5 / "real.gguf")
lib5.invalidate()
lib5.rebuild()
check("正式文件被索引", lib5.file_count == 1, str(lib5.file_count))
check("正式文件算已下载", lib5.is_downloaded(REPO, cf(name="real.gguf")))

# ------------------------------------------------------------ 4. TTL / invalidate
section("4. 索引刷新")

TMP6 = Path(tempfile.mkdtemp())
MD6 = TMP6 / "models"
MD6.mkdir()
lib6 = LocalLibrary(MD6)
lib6.rebuild()
check("空目录 0 文件", lib6.file_count == 0)

mkfile(MD6 / "new.gguf")
check("TTL 内不复扫（仍 0）", lib6.file_count == 0, str(lib6.file_count))

lib6.invalidate()
check("invalidate 后重建", lib6.file_count == 1, str(lib6.file_count))

# ------------------------------------------------------------ 5. 描述长度
section("5. 量化描述")

lengths = all_lengths()
too_long = {k: v for k, v in lengths.items() if v > MAX_DESC_WIDTH}
check(f"全部描述 ≤ {MAX_DESC_WIDTH} 列", not too_long, str(too_long))
check("描述条数 ≥ 30", len(lengths) >= 30, str(len(lengths)))
print(f"   （最长 {max(lengths.values())} 列，共 {len(lengths)} 条）")

check("Q4_K_M 有描述", "推荐" in describe_quant("Q4_K_M"), describe_quant("Q4_K_M"))
check("Q8_0 有描述", describe_quant("Q8_0") != "")
check("小写输入也认", describe_quant("q4_k_m") == describe_quant("Q4_K_M"))
check("F32 有描述", describe_quant("F32") != "")

# ------------------------------------------------------------ 6. 未知标签
section("6. 未知标签")

check("未知标签返回空串", describe_quant("XYZ_NOT_A_QUANT") == "")
check("short_desc 未知返回空", short_desc("XYZ") == "")
check("short_desc 不超宽",
      all(len([1 for c in short_desc(k)]) <= MAX_DESC_WIDTH for k in lengths))

# ------------------------------------------------------------ 7. 模型的整体状态
section("7. 仓库级状态汇总")

TMP7 = Path(tempfile.mkdtemp())
MD7 = TMP7 / "models"
MD7.mkdir()
mkfile(MD7 / "a.gguf")
mkfile(MD7 / "b.gguf")
lib7 = LocalLibrary(MD7)

files = (cf(name="a.gguf"), cf(name="b.gguf"), cf(name="c.gguf"))
done, total = lib7.model_status(REPO, files)
check("model_status 统计正确", (done, total) == (2, 3), f"{done}/{total}")

qd, qt = lib7.quant_status(REPO, files[:2])
check("quant_status 统计正确", (qd, qt) == (2, 2), f"{qd}/{qt}")

# ------------------------------------------------------------ 清理
for d in (TMP, TMP2, TMP3, TMP5, TMP6, TMP7):
    shutil.rmtree(d, ignore_errors=True)

print(f"\n{'=' * 50}")
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)