#! /usr/bin/env python3
"""超大 catalog 兼容测试：流式扫描 + SQLite 索引。

覆盖：
  A. jsonstream 流式扫描（与 json.loads 结果对照）
  B. catindex 建索引 / 统计一致
  C. find_model / files 一致
  D. 过滤语义一致（capability/arch/openness/quant/keyword/gguf_only/复合）
  E. 家族过滤一致
  F. 索引失效重建（json 变了 → 自动重建）
  G. name_index().collides 一致
  H. taxonomy 统计一致（有 taxonomy_index / 无 taxonomy_index）
  I. schema 过新拒绝
  J. LARGE_CATALOG_BYTES 分流：小文件照旧走 Catalog.from_json
  K. probe 轻量校验
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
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


def section(t: str) -> None:
    print(f"\n--- {t} ---")


# ---------------------------------------------------------------- fixture
RAW = {
    "schema": 1,
    "generated_at": "2026-12-14T16:13:29Z",
    "source": "hf-mirror",
    "endpoint": "https://hf-mirror.com",
    "stats": {"families": 2, "models": 4, "files": 6, "gguf_files": 5},
    "taxonomy_index": {
        "kinds": {
            "chat": {"name": "对话模型", "count": 2, "downloads": 300,
                     "repo_ids": ["a/q1", "a/q2"]},
            "other": {"name": "其他", "count": 1, "downloads": 10,
                      "repo_ids": ["b/o1"]},
        },
        "architectures": {
            "transformer": {"name": "Transformer", "count": 3},
            "moe": {"name": "MoE", "count": 1},
        },
        "openness": {
            "open-weights": {"name": "开放权重", "count": 2},
            "unknown": {"name": "未知", "count": 1},
        },
    },
    "families": [
        {
            "name": "Qwen",
            "downloads": 100,
            "models": [
                {
                    "repo_id": "a/q1", "downloads": 50, "likes": 1,
                    "last_modified": "2026-01-01", "sha": "s1",
                    "kind": "chat", "arch": ["transformer"],
                    "openness": "open-weights", "pipeline_tag": "text-generation",
                    "series": {"name": "Qwen", "org": "阿里"},
                    "files": [
                        {"path": "Q4_K_M/a.gguf", "file_name": "a.gguf",
                         "size": 1000, "kind": "gguf", "quant_label": "Q4_K_M",
                         "quant_raw": "Q4_K_M", "sha256": "aa" * 32},
                        {"path": "Q8_0/b.gguf", "file_name": "b.gguf",
                         "size": 2000, "kind": "gguf", "quant_label": "Q8_0",
                         "quant_raw": "Q8_0", "sha256": "bb" * 32},
                    ],
                },
                {
                    "repo_id": "a/q2", "downloads": 150, "likes": 2,
                    "last_modified": "2026-01-02", "sha": "s2",
                    "kind": "chat", "arch": ["transformer", "moe"],
                    "openness": "open-weights", "pipeline_tag": "",
                    "files": [
                        {"path": "Q4_K_M/c.gguf", "file_name": "c.gguf",
                         "size": 3000, "kind": "gguf", "quant_label": "Q4_K_M",
                         "quant_raw": "Q4_K_M", "sha256": "cc" * 32},
                        {"path": "raw/x.safetensors", "file_name": "x.safetensors",
                         "size": 4000, "kind": "raw", "quant_label": "UNKNOWN",
                         "quant_raw": "", "sha256": "dd" * 32},
                    ],
                },
            ],
        },
        {
            "name": "GLM",
            "downloads": 40,
            "models": [
                {
                    "repo_id": "b/g1", "downloads": 20, "likes": 0,
                    "last_modified": "", "sha": "s3",
                    "kind": "vision-chat", "arch": ["transformer"],
                    "openness": "unknown", "pipeline_tag": "image-text-to-text",
                    "files": [
                        {"path": "Q4_K_M/g.gguf", "file_name": "g.gguf",
                         "size": 1500, "kind": "gguf", "quant_label": "Q4_K_M",
                         "quant_raw": "q4_k_m", "sha256": "ee" * 32},
                    ],
                },
                {
                    "repo_id": "b/o1", "downloads": 10, "likes": 0,
                    "last_modified": "", "sha": "s4",
                    "kind": "other", "arch": ["transformer"],
                    "openness": "unknown", "pipeline_tag": "",
                    "files": [
                        {"path": "helper.gguf", "file_name": "helper.gguf",
                         "size": 900, "kind": "gguf", "quant_label": "Q4_0",
                         "quant_raw": "Q4_0", "sha256": "ff" * 32},
                    ],
                },
            ],
        },
    ],
}

#: 旧版：没有 taxonomy_index、没有分类字段
RAW_V1 = {
    "schema": 1,
    "generated_at": "x",
    "source": "hf-mirror",
    "families": [
        {
            "name": "Old",
            "downloads": 12,
            "models": [
                {
                    "repo_id": "x/y", "downloads": 12, "likes": 0,
                    "last_modified": "", "sha": "",
                    "files": [
                        {"path": "m.gguf", "file_name": "m.gguf", "size": 10,
                         "kind": "gguf", "quant_label": "Q4_0",
                         "quant_raw": "q4_0", "sha256": "h"},
                    ],
                }
            ],
        }
    ],
}

TMP = Path(tempfile.mkdtemp(prefix="ggufmm_bigcat_"))
JSON = TMP / "catalog.json"
JSON.write_text(json.dumps(RAW), encoding="utf-8")


# ---------------------------------------------------------------- A
section("A. jsonstream 流式扫描")

from ggufmm.jsonstream import scan_catalog  # noqa: E402
import mmap  # noqa: E402

events = []
with open(JSON, "rb") as fh:
    mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    scan_catalog(mm, lambda ev: events.append(ev))
    mm.close()

meta = {a: b for k, a, b in events if k == "meta"}
models_seen = [a for k, a, _ in events if k == "model"]
fams_seen = [a for k, a, _ in events if k == "family"]
check("扫到 2 个家族", fams_seen == ["Qwen", "GLM"], str(fams_seen))
check("扫到 4 个模型", len(models_seen) == 4, str(len(models_seen)))
check("meta endpoint", meta.get("endpoint") == "https://hf-mirror.com", str(meta.get("endpoint")))
check("meta taxonomy_index 已剥离 repo_ids",
      "kinds" in meta.get("taxonomy_index", {})
      and "repo_ids" not in (meta["taxonomy_index"].get("kinds", {}).get("chat") or {}),
      str(meta.get("taxonomy_index", {}).get("kinds", {}).get("chat")))
check("meta stats 原样", meta.get("stats", {}).get("models") == 4)


# ---------------------------------------------------------------- B
section("B. catindex 建索引 / 统计一致")

from ggufmm import catindex  # noqa: E402
from ggufmm.models import Catalog  # noqa: E402
from ggufmm.query import (Filter, arch_counts, capability_counts,  # noqa: E402
                          list_families, list_models, model_quants,
                          openness_counts, query_files, summarize)

plain = Catalog.from_json(json.loads(JSON.read_text(encoding="utf-8")),
                          origin="cache")
idx = catindex.open_or_build(JSON, TMP / "catalog.json.idx")
indexed = catindex.IndexedCatalog(idx, origin="cache")

check("IndexedCatalog 是索引版", isinstance(indexed, catindex.IndexedCatalog))
check("家族名一致",
      [f.name for f in indexed.families] == [f.name for f in plain.families],
      str([f.name for f in indexed.families]))
check("model_count 一致", indexed.model_count == plain.model_count == 4,
      f"{indexed.model_count} vs {plain.model_count}")
check("file_count 一致", indexed.file_count == plain.file_count == 6)
check("gguf_count 一致", indexed.gguf_count == plain.gguf_count == 5)
check("all_quant_labels 一致",
      indexed.all_quant_labels() == plain.all_quant_labels(),
      f"{indexed.all_quant_labels()} vs {plain.all_quant_labels()}")
check("summarize 一致", summarize(indexed) == summarize(plain),
      f"{summarize(indexed)} != {summarize(plain)}")
check("generated_at 一致", indexed.generated_at == plain.generated_at)
check("source 一致", indexed.source == plain.source)
check("endpoint 一致", indexed.endpoint == plain.endpoint)
check("taxonomy_index 一致（repo_ids 被剥离）",
      set(indexed.taxonomy_index) == set(plain.taxonomy_index)
      and "repo_ids" not in indexed.taxonomy_index["kinds"]["chat"]
      and "repo_ids" in plain.taxonomy_index["kinds"]["chat"])

qwen_f = indexed.family("Qwen")
check("family() 找到 Qwen", qwen_f is not None and qwen_f.name == "Qwen")
check("IndexedFamily 预聚合：model_count == 2", qwen_f.model_count == 2,
      str(qwen_f.model_count))
check("IndexedFamily 预聚合：file_count == 4", qwen_f.file_count == 4)
check("IndexedFamily 预聚合：gguf_count == 3", qwen_f.gguf_count == 3)
check("IndexedFamily 预聚合：total_size == 10000", qwen_f.total_size == 10000,
      str(qwen_f.total_size))
check("IndexedFamily caps 有 chat", "chat" in qwen_f.caps, str(qwen_f.caps))


# ---------------------------------------------------------------- C
section("C. find_model / files 一致")

hit = indexed.find_model("a/q2")
ph = plain.find_model("a/q2")
check("find_model 命中", hit is not None)
fam_i, m_i = hit
fam_p, m_p = ph
check("family 一致", fam_i.name == fam_p.name)
check("repo_id 一致", m_i.repo_id == m_p.repo_id)
check("downloads/likes 一致",
      m_i.downloads == m_p.downloads and m_i.likes == m_p.likes)
check("capability 一致", m_i.capability == m_p.capability)
check("arch 一致", m_i.arch == m_p.arch)
check("openness 一致", m_i.openness == m_p.openness)
check("series 一致", m_i.series == m_p.series)
check("pipeline_tag 一致", m_i.pipeline_tag == m_p.pipeline_tag)
check("files 数量一致", len(m_i.files) == len(m_p.files) == 2)
check("files 字段一致",
      [(f.path, f.file_name, f.size, f.kind, f.quant_label, f.quant_raw,
        f.sha256) for f in m_i.files]
      == [(f.path, f.file_name, f.size, f.kind, f.quant_label, f.quant_raw,
           f.sha256) for f in m_p.files])
check("quant_labels 一致", m_i.quant_labels() == m_p.quant_labels())
check("files_of_quant 一致",
      len(m_i.files_of_quant("Q4_K_M")) == len(m_p.files_of_quant("Q4_K_M")))
check("total_size() 一致", m_i.total_size() == m_p.total_size())
check("not found 返回 None", indexed.find_model("no/such") is None)
check("find_file 命中", indexed.find_file("a/q2", "Q4_K_M/c.gguf") is not None)


# ---------------------------------------------------------------- D
section("D. 过滤语义一致")

CASES = [
    ("capability=chat", Filter(capability="chat")),
    ("capability=vision-chat", Filter(capability="vision-chat")),
    ("arch=moe", Filter(arch="moe")),
    ("arch=transformer", Filter(arch="transformer")),
    ("openness=open-weights", Filter(openness="open-weights")),
    ("openness=unknown", Filter(openness="unknown")),
    ("quant=Q4_K_M", Filter(quant="Q4_K_M")),
    ("kind=raw", Filter(kind="raw")),
    ("gguf_only", Filter(gguf_only=True)),
    ("keyword=c.gguf", Filter(keyword="c.gguf")),
    ("keyword=q2", Filter(keyword="q2")),
    ("keyword=Q8_0 q4", Filter(keyword="Q8_0")),
    ("capability+arch", Filter(capability="chat", arch="moe")),
    ("capability+gguf_only", Filter(capability="chat", gguf_only=True)),
    ("keyword+capability", Filter(keyword="q", capability="chat")),
    ("openness+quant", Filter(openness="unknown", quant="Q4_0")),
]

for name, flt in CASES:
    got = sorted(m.repo_id for _, m in list_models(indexed, flt))
    want = sorted(m.repo_id for _, m in list_models(plain, flt))
    check(f"list_models [{name}] 一致", got == want, f"{got} vs {want}")

for name, flt in CASES[:4] + [("capability+arch", CASES[12][1])]:
    got = sorted(f.name for f in list_families(indexed, flt))
    want = sorted(f.name for f in list_families(plain, flt))
    check(f"list_families [{name}] 一致", got == want, f"{got} vs {want}")

qf_i = sorted((fam.name, m.repo_id, f.path)
              for fam, m, f in query_files(indexed, Filter(gguf_only=True)))
qf_p = sorted((fam.name, m.repo_id, f.path)
              for fam, m, f in query_files(plain, Filter(gguf_only=True)))
check("query_files gguf_only 一致", qf_i == qf_p, f"{len(qf_i)} vs {len(qf_p)}")

q_i = model_quants(indexed, "a/q2")
q_p = model_quants(plain, "a/q2")
check("model_quants 一致",
      [(k, len(v)) for k, v in q_i] == [(k, len(v)) for k, v in q_p],
      f"{q_i} vs {q_p}")

for fn in (capability_counts,):
    pass
check("capability_counts 一致",
      capability_counts(indexed) == capability_counts(plain),
      f"{capability_counts(indexed)} vs {capability_counts(plain)}")


# ---------------------------------------------------------------- E
section("E. 家族过滤一致")

for pat in ("qw", "glm", "zzz"):
    gi = [f.name for f in list_families(indexed, Filter(family=pat))]
    gp = [f.name for f in list_families(plain, Filter(family=pat))]
    check(f"family='{pat}' 一致", gi == gp, f"{gi} vs {gp}")


# ---------------------------------------------------------------- F
section("F. 索引失效重建")

idx_path = TMP / "catalog.json.idx"
check("建完索引后 fresh", catindex.is_fresh(JSON, idx_path))

# 改 json 内容 → mtime 变 → fresh 失败
raw2 = json.loads(json.dumps(RAW))
raw2["families"][0]["name"] = "QwenNew"
JSON.write_text(json.dumps(raw2), encoding="utf-8")
check("json 变了 → is_fresh False", not catindex.is_fresh(JSON, idx_path))

idx2 = catindex.open_or_build(JSON, idx_path)
cat2 = catindex.IndexedCatalog(idx2, origin="cache")
check("重建后拿到新家族名",
      [f.name for f in cat2.families][0] == "QwenNew",
      str([f.name for f in cat2.families])[:60])
check("重建后再 fresh", catindex.is_fresh(JSON, idx_path))
cat2._index.close()

# 恢复原内容
JSON.write_text(json.dumps(RAW), encoding="utf-8")
indexed = catindex.IndexedCatalog(catindex.open_or_build(JSON, idx_path))


# ---------------------------------------------------------------- G
section("G. name_index().collides 一致")

from ggufmm.layout import index_for  # noqa: E402

ni = index_for(indexed)
check("index_for(IndexedCatalog) 走索引版",
      hasattr(ni, "collides") and ni.__class__.__name__ != "NameIndex",
      ni.__class__.__name__)
check("collides 同名同大小 False",
      ni.collides("a/q1", "a.gguf", 1000) is False)
check("collides 未知名 False",
      ni.collides("a/q1", "nope.gguf", 1) is False)
# 扩充 fixture 中的冲突：同名不同大小
raw3 = json.loads(json.dumps(RAW))
raw3["families"][1]["models"][0]["files"][0]["file_name"] = "a.gguf"
raw3["families"][1]["models"][0]["files"][0]["size"] = 9999
JSON3 = TMP / "conflict.json"
JSON3.write_text(json.dumps(raw3), encoding="utf-8")
idx3 = catindex.IndexedCatalog(catindex.open_or_build(JSON3, TMP / "conflict.json.idx"))
ni3 = index_for(idx3)
check("collides 同名不同大小 → True",
      ni3.collides("a/q1", "a.gguf", 1000) is True)
check("collides 反方向也 True",
      ni3.collides("b/g1", "a.gguf", 9999) is True)


# ---------------------------------------------------------------- H
section("H. taxonomy 统计一致")

check("capability_counts 走 taxonomy_index",
      [r[0] for r in capability_counts(indexed)][:1] == ["chat"],
      str(capability_counts(indexed)[:2]))
check("taxonomy kinds 计数保留原样",
      dict((k, (c, d)) for k, c, d in capability_counts(indexed)).get("chat")
      == (2, 300),
      str(capability_counts(indexed)))

# 无 taxonomy_index 的旧 catalog：SQL 聚合兜底
JSON_V1 = TMP / "v1.json"
JSON_V1.write_text(json.dumps(RAW_V1), encoding="utf-8")
idx_v1 = catindex.IndexedCatalog(catindex.open_or_build(JSON_V1, TMP / "v1.json.idx"))
plain_v1 = Catalog.from_json(RAW_V1)
check("旧 catalog 建索引 OK", idx_v1.model_count == 1)
check("旧 catalog capability_counts 兜底一致",
      capability_counts(idx_v1) == capability_counts(plain_v1),
      f"{capability_counts(idx_v1)} vs {capability_counts(plain_v1)}")

# 架构 / 开源度统计也要一致（走 taxonomy_index 与 SQL 兜底两条路）
check("arch_counts 走 taxonomy_index 一致",
      sorted(arch_counts(indexed)) == sorted(arch_counts(plain)),
      f"{arch_counts(indexed)} vs {arch_counts(plain)}")
check("openness_counts 走 taxonomy_index 一致",
      sorted(openness_counts(indexed)) == sorted(openness_counts(plain)),
      f"{openness_counts(indexed)} vs {openness_counts(plain)}")
check("旧 catalog arch_counts 兜底一致",
      sorted(arch_counts(idx_v1)) == sorted(arch_counts(plain_v1)),
      f"{arch_counts(idx_v1)} vs {arch_counts(plain_v1)}")
check("旧 catalog openness_counts 兜底一致",
      sorted(openness_counts(idx_v1)) == sorted(openness_counts(plain_v1)),
      f"{openness_counts(idx_v1)} vs {openness_counts(plain_v1)}")


# ---------------------------------------------------------------- I
section("I. schema 过新拒绝")

bad = json.loads(json.dumps(RAW))
bad["schema"] = 99
JSON_BAD = TMP / "bad.json"
JSON_BAD.write_text(json.dumps(bad), encoding="utf-8")
catindex.build_index(JSON_BAD, TMP / "bad.json.idx")
try:
    catindex.load_indexed_catalog(JSON_BAD)
    check("schema 过新应抛 ValueError", False)
except ValueError:
    check("schema 过新抛 ValueError", True)


# ---------------------------------------------------------------- J
section("J. LARGE_CATALOG_BYTES 分流")

from ggufmm import catalog_store  # noqa: E402

check("阈值是 32MiB", catalog_store.LARGE_CATALOG_BYTES == 32 << 20,
      str(catalog_store.LARGE_CATALOG_BYTES))
check("小文件走 Catalog.from_json 路径",
      isinstance(catalog_store.load_catalog_file(JSON), Catalog))
check("MAX_CATALOG_BYTES 已放宽到 2GiB",
      catalog_store.MAX_CATALOG_BYTES >= (2 << 30) - 1,
      str(catalog_store.MAX_CATALOG_BYTES))

idx3._index.close()
idx_v1._index.close()


# ---------------------------------------------------------------- K
section("K. probe 轻量校验")

check("好 json probe True", catindex.probe(JSON) is True)
BAD2 = TMP / "trunc.json"
BAD2.write_text('{"schema": 1, "families": [', encoding="utf-8")
check("截断 json probe False", catindex.probe(BAD2) is False)
EMPTY = TMP / "empty.json"
EMPTY.write_text("", encoding="utf-8")
check("空文件 probe False", catindex.probe(EMPTY) is False)

# 清理
for p in TMP.glob("*.idx"):
    try:
        p.unlink()
    except OSError:
        pass
shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{'=' * 50}")
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)
