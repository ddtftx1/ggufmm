"""纯逻辑测试：不联网、不建真终端。

覆盖：
  1. Catalog 解析与字段原样保留（不重新解析 family/quant/kind）
  2. query 过滤：family / quant / kind / keyword
  3. 三级导航状态机（家族→模型→量化→文件）非空
  4. 路径清洗与穿越防护
  5. verify 的 magic / size 判定
  6. catalog_store 三级兜底：远程失败不清缓存
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


def section(title: str) -> None:
    print(f"\n--- {title} ---")


# ---------------------------------------------------------------- fixtures
from ggufmm.models import (Catalog, CatalogFamily, CatalogFile, CatalogModel,
                           UNKNOWN_QUANT)


def make_catalog() -> Catalog:
    files_qwen = (
        CatalogFile("Q4_K_M/a.gguf", "a.gguf", 1000, "gguf", "Q4_K_M", "Q4_K_M", "aa" * 32),
        CatalogFile("Q4_K_M/a-00002.gguf", "a-00002.gguf", 2000, "gguf", "Q4_K_M", "Q4_K_M", "bb" * 32),
        CatalogFile("Q8_0/b.gguf", "b.gguf", 3000, "gguf", "Q8_0", "Q8_0", "cc" * 32),
        CatalogFile("raw/model.safetensors", "model.safetensors", 4000, "raw", "UNKNOWN", "", ""),
    )
    files_glm = (
        CatalogFile("IQ2_XXS/g.gguf", "g.gguf", 5000, "gguf", "IQ2_XXS", "IQ2_XXS", "dd" * 32),
    )
    return Catalog(
        families=(
            CatalogFamily("Qwen", 100, (
                CatalogModel("owner/qwen-7b-GGUF", 999, 10, "2026-01-01", "sha1", files_qwen),
            )),
            CatalogFamily("GLM", 50, (
                CatalogModel("owner/glm-9b-GGUF", 555, 5, "2026-01-02", "sha2", files_glm),
            )),
            CatalogFamily("空家族", 0, ()),
        ),
        generated_at="2026-12-13T00:00:00Z",
        source="hf-mirror",
        origin="seed",
    )


CAT = make_catalog()


# ---------------------------------------------------------------- 1. 模型层
section("1. Catalog 解析与字段保真")

check("family 名来自 catalog（不重新分组）",
      [f.name for f in CAT.families] == ["Qwen", "GLM", "空家族"])
check("quant_label 原样保留",
      [f.quant_label for f in CAT.families[0].models[0].files]
      == ["Q4_K_M", "Q4_K_M", "Q8_0", UNKNOWN_QUANT])
check("kind 原样保留",
      [f.kind for f in CAT.families[0].models[0].files]
      == ["gguf", "gguf", "gguf", "raw"])
check("model_count 统计正确", CAT.model_count == 2, str(CAT.model_count))
check("file_count 统计正确", CAT.file_count == 5, str(CAT.file_count))
check("gguf_count 排除 raw", CAT.gguf_count == 4, str(CAT.gguf_count))

qwen = CAT.families[0].models[0]
check("quant_labels 按固定顺序去重",
      qwen.quant_labels() == ["Q4_K_M", "Q8_0", UNKNOWN_QUANT], str(qwen.quant_labels()))
check("files_of_quant 只返回该量化",
      len(qwen.files_of_quant("Q4_K_M")) == 2)

raw = {
    "schema": 1, "generated_at": "x", "source": "s",
    "stats": {"families": 1},
    "families": [{
        "name": "A", "downloads": 1,
        "models": [{
            "repo_id": "o/r", "downloads": 2, "likes": 3,
            "last_modified": "t", "sha": "s",
            "files": [{"path": "p.gguf", "file_name": "p.gguf", "size": 7,
                       "kind": "gguf", "quant_label": "Q4_0",
                       "quant_raw": "Q4_0", "sha256": "zz"}],
        }],
    }],
}
rt = Catalog.from_json(raw, origin="remote")
check("from_json 完整还原", rt.families[0].models[0].files[0].sha256 == "zz")
check("origin 被记录", rt.origin == "remote")

bad = dict(raw, schema=99)
try:
    Catalog.from_json(bad)
    check("schema 不匹配应报错", False)
except ValueError:
    check("schema 不匹配报错", True)

# ---------------------------------------------------------------- 2. query
section("2. query 过滤")

from ggufmm.query import (Filter, list_families, list_models, model_quants,
                          query_files)

check("无过滤：全部家族", len(list_families(CAT, Filter())) == 3)
check("family 子串匹配（大小写不敏感）",
      [f.name for f in list_families(CAT, Filter(family="qw"))] == ["Qwen"])
check("family 精确不存在 → 空",
      list_families(CAT, Filter(family="llama")) == [])

rows = query_files(CAT, Filter(quant="Q4_K_M"))
check("quant 过滤命中 2 个文件", len(rows) == 2, str(len(rows)))
check("quant 过滤全部标签正确",
      all(f.quant_label == "Q4_K_M" for _, _, f in rows))

rows = query_files(CAT, Filter(kind="raw"))
check("kind=raw 过滤命中 1 个", len(rows) == 1 and rows[0][2].kind == "raw")

rows = query_files(CAT, Filter(gguf_only=True))
check("gguf_only 命中 4 个", len(rows) == 4, str(len(rows)))

rows = query_files(CAT, Filter(keyword="00002"))
check("keyword 命中分片文件", len(rows) == 1 and "00002" in rows[0][2].path)

rows = query_files(CAT, Filter(keyword="qwen-7b"))
check("keyword 匹配仓库名", len(rows) > 0 and all("qwen-7b" in r[1].repo_id for r in rows),
      str(len(rows)))

models = list_models(CAT, Filter(quant="Q8_0"))
check("模型层按量化过滤只留匹配模型",
      [m.repo_id for _, m in models] == ["owner/qwen-7b-GGUF"])

quants = model_quants(CAT, "owner/qwen-7b-GGUF")
check("model_quants 返回 3 组", len(quants) == 3, str(len(quants)))
check("model_quants 顺序固定",
      [q for q, _ in quants] == ["Q4_K_M", "Q8_0", UNKNOWN_QUANT])

# ---------------------------------------------------------------- 3. 导航状态机
section("3. 三级导航状态机")

from ggufmm.config import Config
from ggufmm.tui import LEVEL_FAMILIES, LEVEL_FILES, LEVEL_MODELS, LEVEL_QUANTS, App


TMP = Path(tempfile.mkdtemp())
CFG = Config(model_dir=TMP / "model", cache_dir=TMP / "cache")
CFG.ensure_dirs()

app = App(CFG)
app.fetch = type("FR", (), {"catalog": CAT, "origin": "seed",
                            "origin_label": "内置种子", "detail": "",
                            "age_days": 0.0})()
app.rebuild()

check("家族层非空", len(app.rows) == 3, str(len(app.rows)))

app.cursor = 0
app.enter()
check("进入 Qwen 模型层", app.level == LEVEL_MODELS and app.family == "Qwen")
check("模型层非空", len(app.rows) == 1, str(len(app.rows)))

app.enter()
check("进入量化层", app.level == LEVEL_QUANTS and app.repo == "owner/qwen-7b-GGUF")
check("量化层非空（3 组）", len(app.rows) == 3, str(len(app.rows)))

app.cursor = 0
app.enter()
check("进入文件层", app.level == LEVEL_FILES and app.quant == "Q4_K_M")
check("文件层非空（2 个分片）", len(app.rows) == 2, str(len(app.rows)))

app.marks.add(App._key("owner/qwen-7b-GGUF", "Q4_K_M/a.gguf"))
app.rebuild()
check("标记后行前缀 ●", app.rows[0].label.startswith("●"), app.rows[0].label)
check("selected_files 返回标记项", len(app.selected_files()) == 1)

check("back 文件层→量化层", app.back() and app.level == LEVEL_QUANTS)
check("back 量化层→模型层", app.back() and app.level == LEVEL_MODELS)
check("back 模型层→家族层", app.back() and app.level == LEVEL_FAMILIES)
check("家族层 back 为 False", app.back() is False)

app.enter()
app.search_buf = "7b"
app.apply_search()
check("搜索仓库名过滤到 1 个模型", len(app.rows) == 1, str([r.label for r in app.rows]))

app.search_buf = ""
app.apply_search()
check("清空搜索恢复", len(app.rows) == 1, str(len(app.rows)))

app2 = App(CFG)
app2.fetch = app.fetch
app2.level = LEVEL_QUANTS
app2.repo = "不存在的仓库"
app2.rebuild()
check("不存在的 repo 量化层为空且不崩", len(app2.rows) == 0)

# ---------------------------------------------------------------- 4. 路径安全
section("4. 路径清洗与穿越防护")

from ggufmm.paths import (UnsafePathError, part_path, repo_dir_name,
                          sanitize_segment, target_path)

check("repo_id 变单层目录",
      repo_dir_name("owner/name") == "owner__name", repo_dir_name("owner/name"))
check("非法字符被替换", sanitize_segment('a<b>c') == "a_b_c", sanitize_segment('a<b>c'))

for bad_path in ["../etc/passwd", "/etc/passwd", "a/../../b"]:
    try:
        target_path(TMP, "o/r", bad_path)
        check(f"拒绝 {bad_path!r}", False)
    except UnsafePathError:
        check(f"拒绝 {bad_path!r}", True)

p = target_path(TMP, "o/r", "sub/f.gguf")
check("正常路径落在 model_dir 内", TMP.resolve() in p.parents, str(p))

part = part_path(TMP / ".incomplete", "o/r", "sub/f.gguf")
check(".part 在 .incomplete 下", (TMP / ".incomplete").resolve() in part.parents)

# ---------------------------------------------------------------- 5. verify
section("5. verify")

import hashlib

from ggufmm.verify import verify_file

good = TMP / "good.gguf"
good.write_bytes(b"GGUF" + b"\x00" * 60)

check("magic+size 通过", verify_file(good, expected_size=64, mode="quick").ok)

res = verify_file(good, expected_size=999, mode="quick")
check("size 不符被拒", not res.ok and "字节数" in res.reason, res.reason)

bad_magic = TMP / "bad.gguf"
bad_magic.write_bytes(b"XXXX" + b"\x00" * 60)
res = verify_file(bad_magic, expected_size=64, mode="quick")
check("magic 不符被拒", not res.ok and "GGUF" in res.reason, res.reason)

digest = hashlib.sha256(good.read_bytes()).hexdigest()
check("strict sha256 通过",
      verify_file(good, expected_size=64, expected_sha256=digest, mode="strict").ok)
res = verify_file(good, expected_size=64, expected_sha256="00" * 32, mode="strict")
check("strict sha256 不符被拒", not res.ok and "sha256" in res.reason, res.reason)

# ---------------------------------------------------------------- 6. 三级兜底
section("6. catalog_store 三级兜底")

from ggufmm.catalog_store import CatalogStore
from ggufmm.net import HttpError


def make_cfg(tmp: Path) -> Config:
    return Config(
        model_dir=tmp / "model",
        cache_dir=tmp / "cache",
        catalog_url="https://invalid.example/catalog.json",
    )


def failing(*a, **k):
    raise HttpError("网络错误：模拟失败")


def boom(*a, **k):
    raise AssertionError("不应该发起网络请求")


t1 = Path(tempfile.mkdtemp())
cfg1 = make_cfg(t1)
cfg1.ensure_dirs()
store1 = CatalogStore(cfg1)
store1.http = type("H", (), {"get_bytes": failing})()
fr = store1.load()
check("远程失败且无缓存 → 种子", fr.origin == "seed", fr.origin)
check("种子有家族", len(fr.catalog.families) > 0)
check("远程失败不写缓存", not cfg1.catalog_path.exists())

t2 = Path(tempfile.mkdtemp())
cfg2 = make_cfg(t2)
cfg2.ensure_dirs()
cfg2.catalog_path.write_text(json.dumps(raw), encoding="utf-8")
store2 = CatalogStore(cfg2)
store2.http = type("H", (), {"get_bytes": boom})()
check("TTL 内命中缓存不联网", store2.load().origin == "cache")

t3 = Path(tempfile.mkdtemp())
cfg3 = make_cfg(t3)
cfg3.ensure_dirs()
cfg3.catalog_path.write_text(json.dumps(raw), encoding="utf-8")
old = time.time() - 30 * 86400
os.utime(cfg3.catalog_path, (old, old))
store3 = CatalogStore(cfg3)
store3.http = type("H", (), {"get_bytes": failing})()
fr = store3.load()
check("过期但远程失败 → 沿用旧缓存", fr.origin == "cache", fr.origin)
check("旧缓存文件未丢", cfg3.catalog_path.exists())

t4 = Path(tempfile.mkdtemp())
cfg4 = make_cfg(t4)
cfg4.ensure_dirs()
cfg4.catalog_path.write_text("{ not json", encoding="utf-8")
store4 = CatalogStore(cfg4)
store4.http = type("H", (), {"get_bytes": failing})()
fr = store4.load()
check("损坏缓存 → 种子", fr.origin == "seed", fr.origin)
archived = list(cfg4.cache_dir.glob("catalog.json.bad-*"))
check("损坏缓存改名留档", len(archived) == 1, str(archived))

t5 = Path(tempfile.mkdtemp())
cfg5 = make_cfg(t5)
cfg5.ensure_dirs()
store5 = CatalogStore(cfg5)
store5.http = type("H", (), {"get_bytes": boom})()
check("--offline 不发请求", store5.load(offline=True).origin == "seed")

# ---------------------------------------------------------------- 汇总
for d in (TMP, t1, t2, t3, t4, t5):
    shutil.rmtree(d, ignore_errors=True)

print(f"\n{'=' * 50}")
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)