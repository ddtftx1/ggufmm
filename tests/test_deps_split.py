#!/usr/bin/env python3
"""catalog 2026-12 新增字段适配测试：role / deps / component / 分片。

覆盖：
  A. jsonstream：dependency_index 丢弃 repo_ids；top_level_ranges
  B. models：files[].role、models[].deps 与便捷属性（含旧 catalog 向后兼容）
  C. catindex：SQLite 存取 role / deps（索引 schema 2）
  D. taxonomy：component 能力类型
  E. CLI/TUI：_dep_line / dep_warning
  F. 分片：peek_split / merge_split_parts / purge 临时分片
"""

from __future__ import annotations

import json
import mmap
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm import catindex, jsonstream                        # noqa: E402
from ggufmm.catalog_store import (merge_split_parts,            # noqa: E402
                                  peek_split, purge_catalog_partial,
                                  split_part_paths)
from ggufmm.cli import _dep_line                                # noqa: E402
from ggufmm.config import Config                                # noqa: E402
from ggufmm.models import Catalog, CatalogFile, CatalogModel    # noqa: E402
from ggufmm.taxonomy import (CAPABILITY_ORDER, capability_label,  # noqa: E402
                             capability_mark, capability_sort_key)
from ggufmm.tui import dep_warning                              # noqa: E402

passed = failed = 0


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


TMP = Path(tempfile.mkdtemp(prefix="ggufmm_depssplit_"))


# ---------------------------------------------------------------- A
section("A. jsonstream")

RAW = {
    "schema": 1,
    "generated_at": "t",
    "stats": {"models": 1},
    "dependency_index": {
        "roles": {"vae": {"name": "VAE", "count": 1, "downloads": 5,
                          "repo_ids": ["a/b", "c/d"]}},
        "kinds": {"image-gen": {"total": 1, "complete": 0, "incomplete": 1,
                               "standalone": 0, "component_only": 0,
                               "missing_slots": {"text_encoder": 1}}},
    },
    "taxonomy_index": {"kinds": {"chat": {"name": "对话", "count": 1,
                                           "repo_ids": ["a/b"]}}},
    "families": [{"name": "F", "downloads": 5, "models": [
        {"repo_id": "a/b", "kind": "chat", "arch": ["transformer"],
         "openness": "open-weights", "pipeline_tag": "text-generation",
         "deps": {"required": ["vae"], "provided": ["vae"], "missing": [],
                  "complete": True, "standalone": True,
                  "component_only": False},
         "files": [{"path": "x.gguf", "file_name": "x.gguf", "size": 10,
                    "kind": "gguf", "quant_label": "Q4_K_M",
                    "quant_raw": "Q4_K_M", "sha256": "ab", "role": "main"}]}
    ]}],
}

jp = TMP / "c.json"
jp.write_text(json.dumps(RAW, ensure_ascii=False, indent=1), encoding="utf-8")

with open(jp, "rb") as fh:
    mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    events: list = []
    jsonstream.scan_catalog(mm, lambda ev: events.append(ev))
    rng = jsonstream.top_level_ranges(mm)
    mm.close()

meta = {e[1]: e[2] for e in events if e[0] == "meta"}
check("meta 有 dependency_index", "dependency_index" in meta)
di = meta.get("dependency_index") or {}
check("dependency_index 保留 roles", "vae" in (di.get("roles") or {}))
check("dependency_index 保留 kinds", "image-gen" in (di.get("kinds") or {}))
check("dependency_index 丢弃 repo_ids",
      "repo_ids" not in ((di.get("roles") or {}).get("vae") or {}),
      str((di.get("roles") or {}).get("vae")))
check("taxonomy_index 仍丢 repo_ids",
      "repo_ids" not in (((meta.get("taxonomy_index") or {}).get("kinds") or {})
                         .get("chat") or {}))
check("meta 保留 schema/generated_at",
      meta.get("schema") == 1 and meta.get("generated_at") == "t")
mods = [e for e in events if e[0] == "model"]
check("模型事件正常", len(mods) == 1 and mods[1 - 1][1]["repo_id"] == "a/b")
check("top_level_ranges 覆盖顶层键",
      {"schema", "stats", "dependency_index", "families"} <= set(rng))

# ---------------------------------------------------------------- B
section("B. models role / deps")

m = CatalogModel.from_json(RAW["families"][0]["models"][0])
check("file.role 读入", m.files[0].role == "main", m.files[0].role)
check("model.deps 读入", isinstance(m.deps, dict) and m.deps.get("standalone") is True)
check("deps_known True", m.deps_known is True)
check("standalone True", m.standalone is True)
check("missing_slots 空", m.missing_slots() == ())
check("required_slots", m.required_slots() == ("vae",))
check("files_of_role 命中", len(m.files_of_role("main")) == 1)

m_miss = CatalogModel.from_json({
    "repo_id": "a/vlm", "files": [],
    "deps": {"required": ["mmproj"], "missing": ["mmproj"],
             "complete": False, "standalone": False, "component_only": False},
})
check("缺 mmproj → missing_slots", m_miss.missing_slots() == ("mmproj",))
check("缺 mmproj → standalone False", m_miss.standalone is False)

m_comp = CatalogModel.from_json({
    "repo_id": "a/lora", "files": [],
    "deps": {"standalone": False, "component_only": True},
})
check("component_only True", m_comp.component_only is True)
check("component standalone False", m_comp.standalone is False)

m_base = CatalogModel.from_json({
    "repo_id": "a/ad", "files": [],
    "deps": {"standalone": False, "component_only": False,
             "base_model": {"repo_id": "x/base", "relation": "adapter", "hard": True}},
})
check("base_model 读入", m_base.base_model().get("repo_id") == "x/base")

# 旧 catalog（无 deps / 无 role）向后兼容
m_old = CatalogModel.from_json({
    "repo_id": "o/old",
    "files": [{"path": "a.gguf", "file_name": "a.gguf", "size": 1,
               "kind": "gguf", "quant_label": "Q4_0", "quant_raw": "Q4_0",
               "sha256": ""}],
})
check("旧数据 role 空串", m_old.files[0].role == "")
check("旧数据 deps_known False", m_old.deps_known is False)
check("旧数据 standalone 默认 True", m_old.standalone is True)
check("旧数据 missing_slots 空", m_old.missing_slots() == ())
check("旧数据 base_model 空", m_old.base_model() == {})

cat = Catalog.from_json(RAW)
check("Catalog.dependency_index 读入", "roles" in cat.dependency_index)
check("Catalog 旧数据 dependency_index 空",
      Catalog.from_json({"families": []}).dependency_index == {})

cf = CatalogFile.from_json({"path": "p", "file_name": "p", "size": 1,
                            "kind": "gguf", "quant_label": "Q4_0",
                            "quant_raw": "Q4_0", "sha256": "", "role": "mmproj"})
check("CatalogFile.role", cf.role == "mmproj")

# ---------------------------------------------------------------- C
section("C. catindex 存 role / deps")

idx = TMP / "c.json.idx"
catindex.build_index(jp, idx)
check("索引已生成", idx.exists())
check("index_schema 已升到 2", catindex.INDEX_SCHEMA == 2, str(catindex.INDEX_SCHEMA))
loaded = catindex.load_indexed_catalog(jp, index_path=idx)
fam, im = next(loaded.iter_models())
check("索引模型 deps 读回", im.deps.get("standalone") is True, str(im.deps))
check("索引模型 deps_known", im.deps_known is True)
check("索引模型 required_slots", im.required_slots() == ("vae",))
check("索引模型 standalone", im.standalone is True)
check("索引文件 role 读回", im.files[0].role == "main", im.files[0].role)
check("索引 model missing_slots 空", im.missing_slots() == ())
check("索引加载 dependency_index",
      "vae" in (loaded.dependency_index.get("roles") or {}))

idx_old = TMP / "old.idx"
old_meta = {"index_schema": 1, "json_size": jp.stat().st_size,
            "json_mtime_ns": jp.stat().st_mtime_ns}
con = sqlite3.connect(str(idx_old))
con.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
for k, v in old_meta.items():
    con.execute("INSERT INTO meta VALUES (?,?)", (k, json.dumps(v)))
con.commit()
con.close()
check("旧 schema 索引判为不新鲜", catindex.is_fresh(jp, idx_old) is False)

# ---------------------------------------------------------------- D
section("D. taxonomy component")

check("component 在 CAPABILITY_ORDER 里", "component" in CAPABILITY_ORDER)
check("component 排在 other 之前",
      CAPABILITY_ORDER.index("component") < CAPABILITY_ORDER.index("other"))
check("component 中文名", capability_label("component") == "组件",
      capability_label("component"))
check("component 标记 K", capability_mark("component") == "K")
check("component 排序键在 other 之前",
      capability_sort_key("component") < capability_sort_key("other"))
check("未知类型仍回原样", capability_label("zzz") == "zzz")
check("未知类型标记仍 ?", capability_mark("zzz") == "?")

# ---------------------------------------------------------------- E
section("E. CLI/TUI 依赖文案")

check("可独立 → CLI 说可独立运行", "可独立运行" in _dep_line(m), _dep_line(m))
check("缺 mmproj → CLI 说缺", "缺 mmproj" in _dep_line(m_miss), _dep_line(m_miss))
check("component → CLI 说仅组件", "仅组件" in _dep_line(m_comp), _dep_line(m_comp))
check("base_model → CLI 说需配", "x/base" in _dep_line(m_base), _dep_line(m_base))
check("旧数据 → CLI 空串", _dep_line(m_old) == "")

check("缺 mmproj → TUI 警告", dep_warning(m_miss) == "缺 mmproj", dep_warning(m_miss))
check("component → TUI 警告含组件", "组件" in dep_warning(m_comp), dep_warning(m_comp))
check("可独立 → TUI 无警告", dep_warning(m) == "", dep_warning(m))
check("旧数据 → TUI 无警告", dep_warning(m_old) == "")

# ---------------------------------------------------------------- F
section("F. 分片")

sd = TMP / "split"
sd.mkdir()
part1 = {"schema": 1, "generated_at": "t", "part": 1, "of": 2,
         "families": [{"name": "F1", "downloads": 10,
                       "models": [{"repo_id": "a/m1", "files": []}]}]}
part2 = {"schema": 1, "generated_at": "t", "part": 2, "of": 2,
         "families": [{"name": "F2", "downloads": 20,
                       "models": [{"repo_id": "b/m2", "files": []}]}]}
(sd / "catalog.part-0001.json").write_text(json.dumps(part1), encoding="utf-8")
(sd / "catalog.part-0002.json").write_text(json.dumps(part2), encoding="utf-8")
sidx = {"schema": 1, "generated_at": "t", "split": True, "part_count": 2,
        "parts": [{"file": "catalog.part-0001.json", "size": 1},
                  {"file": "catalog.part-0002.json", "size": 1}],
        "stats": {"models": 2},
        "taxonomy_index": {"kinds": {}},
        "dependency_index": {"roles": {}},
        "families": [
            {"name": "F1", "downloads": 10, "models": 1,
             "parts": ["catalog.part-0001.json"]},
            {"name": "F2", "downloads": 20, "models": 1,
             "parts": ["catalog.part-0002.json"]}]}
sp = sd / "catalog.json"
sp.write_text(json.dumps(sidx, indent=1), encoding="utf-8")

info = peek_split(sp)
check("peek_split 认出分片索引", info is not None and info["part_count"] == 2,
      str(info))
check("peek_split 带 parts 列表", len(info["parts"]) == 2)
check("普通文件 peek_split 返回 None", peek_split(jp) is None)

merged = sd / "merged.json"
merge_split_parts(sp, [sd / "catalog.part-0001.json", sd / "catalog.part-0002.json"],
                  merged)
mraw = json.loads(merged.read_text(encoding="utf-8"))
check("合并后 families 有 2 个", len(mraw["families"]) == 2, str(len(mraw["families"])))
check("合并后模型齐全",
      [(f["name"], [x["repo_id"] for x in f["models"]]) for f in mraw["families"]]
      == [("F1", ["a/m1"]), ("F2", ["b/m2"])])
check("合并后 stats 保留", mraw["stats"] == {"models": 2})
check("合并后可被 Catalog 解析", Catalog.from_json(mraw).model_count == 2)
check("合并后 dependency_index 保留", "roles" in mraw.get("dependency_index", {}))

cfg = Config(model_dir=TMP / "model", cache_dir=TMP / "cache2")
cfg.ensure_dirs()
cfg.catalog_path.parent.mkdir(parents=True, exist_ok=True)
(cfg.catalog_path.with_name("catalog.json.part-0001.json")).write_text("x")
(cfg.catalog_path.with_name("catalog.json.part-0002.json")).write_text("y")
cfg.catalog_path.with_name("catalog.json.part").write_text("z")
n, freed = purge_catalog_partial(cfg)
check("purge 清掉 .part 与分片临时文件", n == 3, str(n))
check("purge 释放字节", freed == 3, str(freed))
check("purge 后无分片残留", split_part_paths(cfg) == [])

# ---------------------------------------------------------------- 汇总
print("\n" + "=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
