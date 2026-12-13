"""平铺布局测试。

覆盖：
  1. 正式文件平铺到 model_dir 根下（无 owner__repo 子目录）
  2. 同名字 + 同大小 → 不加前缀（同一份文件的多镜像）
  3. 同名字 + 不同大小 → 加 owner 前缀（真冲突）
  4. 临时文件仍在 .incomplete（点目录，ls 不可见）
  5. 删除残留后不留空目录
  6. 多分片文件的路径处理
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm.layout import (NameIndex, disambiguated_name, flat_name,
                           incoming_dir_of, index_for, part_path,
                           target_path)
from ggufmm.models import Catalog, CatalogFamily, CatalogFile, CatalogModel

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
MD = TMP / "models"
MD.mkdir()

# ------------------------------------------------------------ fixture
def cf(name: str, size: int, path: str = "") -> CatalogFile:
    return CatalogFile(path or f"Q4_K_M/{name}", name, size, "gguf", "Q4_K_M", "Q4_K_M", "")


#: shared.gguf 在两个仓库里大小一致 → 视为同一份文件
#: conflict.gguf 在两个仓库里大小不同 → 必须消歧
cat = Catalog(
    families=(
        CatalogFamily("A", 1, (
            CatalogModel("owner1/repo1", 1, 1, "t", "s", (
                cf("shared.gguf", 1000),
                cf("conflict.gguf", 2000),
                cf("unique1.gguf", 3000),
                cf("big-00001-of-00003.gguf", 4000,
                   "Q4_K_M/big-00001-of-00003.gguf"),
                cf("big-00002-of-00003.gguf", 5000,
                   "Q4_K_M/big-00002-of-00003.gguf"),
            )),
        )),
        CatalogFamily("B", 1, (
            CatalogModel("owner2/repo2", 1, 1, "t", "s", (
                cf("shared.gguf", 1000),       # 同大小
                cf("conflict.gguf", 9999),     # 大小不同
                cf("unique2.gguf", 6000),
            )),
        )),
    ),
)

idx = index_for(cat)

# ------------------------------------------------------------ 1. 平铺
section("1. 正式文件平铺")

p = target_path(MD, "owner1/repo1", "Q4_K_M/unique1.gguf",
                file_name="unique1.gguf", collide=False)
check("直接落在 model_dir 根下", p.parent == MD, str(p))
check("文件名保持原样", p.name == "unique1.gguf", p.name)
check("没有子目录层级", p.relative_to(MD).parts == ("unique1.gguf",),
      str(p.relative_to(MD).parts))

# ------------------------------------------------------------ 2. 同名同大小
section("2. 同名字同大小 → 不加前缀")

c1 = idx.collides("owner1/repo1", "shared.gguf", 1000)
c2 = idx.collides("owner2/repo2", "shared.gguf", 1000)
check("owner1 判定不冲突", c1 is False, str(c1))
check("owner2 判定不冲突", c2 is False, str(c2))

ps = target_path(MD, "owner1/repo1", "Q4_K_M/shared.gguf",
                 file_name="shared.gguf", collide=c1)
check("shared.gguf 用干净原名", ps.name == "shared.gguf", ps.name)
check("无 __ 前缀", "__" not in ps.name)

# ------------------------------------------------------------ 3. 同名不同大小
section("3. 同名字不同大小 → 加前缀")

c3 = idx.collides("owner1/repo1", "conflict.gguf", 2000)
c4 = idx.collides("owner2/repo2", "conflict.gguf", 9999)
check("owner1 判定冲突", c3 is True, str(c3))
check("owner2 判定冲突", c4 is True, str(c4))

pc = target_path(MD, "owner1/repo1", "Q4_K_M/conflict.gguf",
                 file_name="conflict.gguf", collide=c3)
check("冲突文件加 owner 前缀", pc.name == "owner1__conflict.gguf", pc.name)
check("仍在 model_dir 根下", pc.parent == MD)

pc2 = target_path(MD, "owner2/repo2", "Q4_K_M/conflict.gguf",
                  file_name="conflict.gguf", collide=c4)
check("另一 owner 前缀不同", pc2.name == "owner2__conflict.gguf", pc2.name)
check("两个冲突文件不互相覆盖", pc != pc2)

# ------------------------------------------------------------ 4. 唯一文件
section("4. 唯一文件不加前缀")

check("unique1 不冲突",
      idx.collides("owner1/repo1", "unique1.gguf", 3000) is False)
check("unknown 名字不冲突",
      idx.collides("owner1/repo1", "never-seen.gguf", 1) is False)

# ------------------------------------------------------------ 5. 临时路径
section("5. 临时文件仍在 .incomplete")

inc = incoming_dir_of(MD)
check(".incomplete 是点目录", inc.name.startswith("."), inc.name)
pp = part_path(inc, "owner1/repo1", "Q4_K_M/unique1.gguf")
check("临时路径在 .incomplete 下", inc.resolve() in pp.parents)
check("临时路径带 owner__repo",
      "owner1__repo1" in str(pp.relative_to(inc)), str(pp.relative_to(inc)))

# ------------------------------------------------------------ 6. 分片
section("6. 多分片文件")

p1 = target_path(MD, "owner1/repo1", "Q4_K_M/big-00001-of-00003.gguf",
                 file_name="big-00001-of-00003.gguf", collide=False)
p2 = target_path(MD, "owner1/repo1", "Q4_K_M/big-00002-of-00003.gguf",
                 file_name="big-00002-of-00003.gguf", collide=False)
check("分片1 平铺", p1.parent == MD and p1.name == "big-00001-of-00003.gguf")
check("分片2 平铺", p2.parent == MD and p2.name == "big-00002-of-00003.gguf")
check("两个分片不冲突", p1 != p2)

# ------------------------------------------------------------ 7. 删除后无空目录
section("7. 删除残留不留空目录")

from ggufmm.config import Config
from ggufmm.download import cleanup_incomplete

cfg = Config(model_dir=MD, cache_dir=TMP / "cache")
cfg.ensure_dirs()

deep = cfg.incoming_dir / "owner1__repo1" / "Q4_K_M"
deep.mkdir(parents=True, exist_ok=True)
(deep / "x.gguf.part").write_bytes(b"x" * 50)

n, freed = cleanup_incomplete(cfg)
check("删除了 1 个文件", n == 1, str(n))
subdirs = [str(x.relative_to(cfg.incoming_dir)) for x in cfg.incoming_dir.rglob("*")
           if x.is_dir()] if cfg.incoming_dir.is_dir() else []
check("没有残留子目录", not subdirs, str(subdirs))

# ------------------------------------------------------------ 8. 名字清洗
section("8. 名字清洗")

check("非法字符被替换",
      flat_name("o/r", 'a<b>c.gguf') == "a_b_c.gguf",
      flat_name("o/r", 'a<b>c.gguf'))
check("消歧名的格式",
      disambiguated_name("myowner/repo", "m.gguf") == "myowner__m.gguf",
      disambiguated_name("myowner/repo", "m.gguf"))
check("无斜杠的 repo_id 也能处理",
      disambiguated_name("norepo", "m.gguf").endswith("__m.gguf"),
      disambiguated_name("norepo", "m.gguf"))

shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{'=' * 50}")
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)