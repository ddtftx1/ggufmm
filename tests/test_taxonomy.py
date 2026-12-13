#!/usr/bin/env python3
"""三重分类（kind / arch / openness）测试。

覆盖：
  A. taxonomy 查表：标签、说明、排序、未知键兜底
  B. 数据模型：新字段解析、缺失字段的向后兼容
  C. 查询层：单独筛选、组合筛选、与文件层条件的正交性
  D. 统计：taxonomy_index 优先、缺失时回落
  E. TUI：三个维度菜单都能打开（防 import 缺失这类只在某分支触发的崩溃）
  F. 旧 catalog 兼容：完全没有 taxonomy 字段也能跑
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ggufmm import query as Q                # noqa: E402
from ggufmm import taxonomy as T             # noqa: E402
from ggufmm.models import Catalog            # noqa: E402

passed = failed = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


# ---------------------------------------------------------------- 测试数据
RAW_V2 = {
    "schema": 1,
    "generated_at": "2026-12-13T11:55:51Z",
    "source": "hf-mirror",
    "endpoint": "https://hf-mirror.com",
    "stats": {"models": 6, "files": 6},
    "taxonomy_index": {
        "kinds": {
            "chat": {"count": 2, "downloads": 300, "repo_ids": ["a/c1", "a/c2"]},
            "vision-chat": {"count": 1, "downloads": 200, "repo_ids": ["b/v1"]},
            "asr": {"count": 1, "downloads": 100, "repo_ids": ["c/a1"]},
            "image-gen": {"count": 1, "downloads": 50, "repo_ids": ["d/i1"]},
            "other": {"count": 1, "downloads": 10, "repo_ids": ["e/o1"]},
        },
        "architectures": {
            "transformer": {"count": 5, "downloads": 0, "repo_ids": []},
            "moe": {"count": 2, "downloads": 0, "repo_ids": []},
        },
        "openness": {
            "open-weights": {"count": 4, "downloads": 0, "repo_ids": []},
            "unknown": {"count": 2, "downloads": 0, "repo_ids": []},
        },
    },
    "families": [
        {
            "name": "Fam",
            "downloads": 660,
            "models": [
                {
                    "repo_id": "a/c1", "downloads": 200, "likes": 1,
                    "last_modified": "2026-01-01", "sha": "s1",
                    "kind": "chat", "arch": ["transformer"],
                    "openness": "open-weights", "pipeline_tag": "text-generation",
                    "tags": [],
                    "files": [
                        {"path": "q4.gguf", "file_name": "q4.gguf", "size": 100,
                         "kind": "gguf", "quant_label": "Q4_K_M",
                         "quant_raw": "Q4_K_M", "sha256": "h1"},
                    ],
                },
                {
                    "repo_id": "a/c2", "downloads": 100, "likes": 0,
                    "last_modified": "2026-01-01", "sha": "s2",
                    "kind": "chat", "arch": ["transformer", "moe"],
                    "openness": "unknown", "pipeline_tag": "",
                    "tags": [], "series": {"name": "Fam", "org": "X"},
                    "files": [
                        {"path": "q8.gguf", "file_name": "q8.gguf", "size": 200,
                         "kind": "gguf", "quant_label": "Q8_0",
                         "quant_raw": "Q8_0", "sha256": "h2"},
                    ],
                },
                {
                    "repo_id": "b/v1", "downloads": 200, "likes": 5,
                    "last_modified": "2026-01-01", "sha": "s3",
                    "kind": "vision-chat", "arch": ["transformer"],
                    "openness": "open-weights", "pipeline_tag": "image-text-to-text",
                    "tags": [],
                    "files": [
                        {"path": "v.gguf", "file_name": "v.gguf", "size": 300,
                         "kind": "gguf", "quant_label": "Q4_K_M",
                         "quant_raw": "Q4_K_M", "sha256": "h3"},
                    ],
                },
                {
                    "repo_id": "c/a1", "downloads": 100, "likes": 2,
                    "last_modified": "2026-01-01", "sha": "s4",
                    "kind": "asr", "arch": ["transformer"],
                    "openness": "open-weights", "pipeline_tag": "automatic-speech-recognition",
                    "tags": [],
                    "files": [
                        {"path": "a.bin", "file_name": "a.bin", "size": 50,
                         "kind": "raw", "quant_label": "F32",
                         "quant_raw": "F32", "sha256": "h4"},
                    ],
                },
                {
                    "repo_id": "d/i1", "downloads": 50, "likes": 0,
                    "last_modified": "2026-01-01", "sha": "s5",
                    "kind": "image-gen", "arch": ["transformer"],
                    "openness": "open-weights", "pipeline_tag": "",
                    "tags": [],
                    "files": [
                        {"path": "i.safetensors", "file_name": "i.safetensors",
                         "size": 400, "kind": "other", "quant_label": "UNKNOWN",
                         "quant_raw": "", "sha256": "h5"},
                    ],
                },
                {
                    "repo_id": "e/o1", "downloads": 10, "likes": 0,
                    "last_modified": "2026-01-01", "sha": "s6",
                    "kind": "other", "arch": ["transformer", "moe"],
                    "openness": "unknown", "pipeline_tag": "",
                    "tags": [],
                    "files": [
                        {"path": "o.gguf", "file_name": "o.gguf", "size": 60,
                         "kind": "gguf", "quant_label": "F16",
                         "quant_raw": "F16", "sha256": "h6"},
                    ],
                },
            ],
        }
    ],
}

#: 旧版 catalog：完全没有 kind / arch / openness / taxonomy_index
RAW_V1 = {
    "schema": 1,
    "generated_at": "2026-11-01T00:00:00Z",
    "source": "hf-mirror",
    "families": [
        {
            "name": "Old",
            "downloads": 1,
            "models": [
                {
                    "repo_id": "x/y", "downloads": 1, "likes": 0,
                    "last_modified": "", "sha": "s",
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


print("--- A. taxonomy 查表 ---")
check("chat 中文名", T.capability_label("chat") == "对话")
check("vision-chat 中文名", T.capability_label("vision-chat") == "识图")
check("未知能力键原样返回", T.capability_label("wat") == "wat")
check("已知能力有说明", T.capability_desc("asr") != "")
check("未知能力无说明", T.capability_desc("wat") == "")
check("能力标记非空", T.capability_mark("embedding") == "E")
check("未知能力标记为?", T.capability_mark("wat") == "?")
check("能力排序 chat 在最前",
      T.capability_sort_key("chat") < T.capability_sort_key("other"))
check("未知能力排最后",
      T.capability_sort_key("zzz")[0] == len(T.CAPABILITY_ORDER))

check("arch_label moe", T.arch_label("moe") == "MoE")
check("arch_text 单 transformer 不显示", T.arch_text(["transformer"]) == "")
check("arch_text transformer+moe", T.arch_text(["transformer", "moe"]) == "Transformer+MoE")
check("arch_text 空数组为空串", T.arch_text([]) == "")
check("arch_text 仅 moe", T.arch_text(["moe"]) == "MoE")
check("moe 无兼容警告", T.arch_warning(["transformer", "moe"]) == "")
check("mamba 有兼容警告", "适配" in T.arch_warning(["mamba"]))
check("rwkv 有兼容警告", "适配" in T.arch_warning(["rwkv"]))

check("openness open-weights", T.openness_label("open-weights") == "开放权重")
check("openness fully-open 标记★", T.openness_mark("fully-open") == "★")
check("openness unknown 无标记", T.openness_mark("unknown") == "")
check("openness 排序 fully-open 最前",
      T.openness_sort_key("fully-open") < T.openness_sort_key("unknown"))


print("--- B. 数据模型解析 ---")
cat = Catalog.from_json(RAW_V2)
check("endpoint 解析", cat.endpoint == "https://hf-mirror.com")
check("taxonomy_index 解析", set(cat.taxonomy_index) == {
    "kinds", "architectures", "openness"})
m = cat.find_model("a/c2")[1]
check("capability 解析", m.capability == "chat")
check("arch 解析为 tuple", m.arch == ("transformer", "moe"))
check("openness 解析", m.openness == "unknown")
check("series 解析", m.series.get("org") == "X")
check("pipeline_tag 解析", cat.find_model("b/v1")[1].pipeline_tag
      == "image-text-to-text")
check("文件 kind 与模型 capability 不冲突",
      m.files[0].kind == "gguf" and m.capability == "chat")


print("--- C. 查询层 ---")
only_chat = Q.list_models(cat, Q.Filter(capability="chat"))
check("按能力筛 chat = 2", len(only_chat) == 2)
check("按能力筛 vision-chat = 1",
      len(Q.list_models(cat, Q.Filter(capability="vision-chat"))) == 1)
check("按能力筛 not-exist = 0",
      len(Q.list_models(cat, Q.Filter(capability="nope"))) == 0)

only_moe = Q.list_models(cat, Q.Filter(arch="moe"))
check("按架构筛 moe = 2", len(only_moe) == 2)
check("按架构筛 transformer = 6（全部）",
      len(Q.list_models(cat, Q.Filter(arch="transformer"))) == 6)

only_open = Q.list_models(cat, Q.Filter(openness="unknown"))
check("按开源度筛 unknown = 2", len(only_open) == 2)

combo = Q.list_models(cat, Q.Filter(capability="chat", arch="moe"))
check("能力+架构组合 = 1", len(combo) == 1 and combo[0][1].repo_id == "a/c2")

combo2 = Q.list_models(cat, Q.Filter(capability="chat", gguf_only=True))
check("能力+gguf_only 仍然 2 个模型", len(combo2) == 2)

# 关键：模型层条件不该把文件筛空
files = Q.matched_files(cat.find_model("a/c2")[1], Q.Filter(capability="chat"))
check("模型层条件不会筛掉文件", len(files) == 1)

# 文件层条件仍然生效
files2 = Q.matched_files(cat.find_model("a/c2")[1], Q.Filter(quant="Q4_K_M"))
check("文件层条件仍然生效", len(files2) == 0)

# 分类条件 + 关键词
both = Q.list_models(cat, Q.Filter(capability="chat", keyword="c2"))
check("分类+关键词组合", len(both) == 1 and both[0][1].repo_id == "a/c2")

# 家族层
fams = Q.list_families(cat, Q.Filter(capability="asr"))
check("家族层按能力过滤后只剩 1", len(fams) == 1)
check("空 filter 时家族全在", len(Q.list_families(cat, Q.Filter())) == 1)


print("--- D. 统计 ---")
cc = Q.capability_counts(cat)
check("能力统计按下载降序", [r[0] for r in cc][0] == "chat")
check("能力统计条目数 = 5", len(cc) == 5)
check("能力统计 chat 计数 = 2", dict((r[0], r[1]) for r in cc)["chat"] == 2)

ac = Q.arch_counts(cat)
check("架构统计 transformer = 5", dict(ac)["transformer"] == 5)
check("架构统计 moe = 2", dict(ac)["moe"] == 2)

oc = Q.openness_counts(cat)
check("开源度统计 open-weights = 4", dict(oc)["open-weights"] == 4)


print("--- E. TUI 三个维度菜单（防 import 缺失）---")
# 这里不启真 curses，只调 App.open_picker，正是崩过的那条路径
from ggufmm.config import Config                     # noqa: E402
from ggufmm.tui import App                            # noqa: E402


class _FakeFetch:
    def __init__(self, c):
        self.catalog = c
        self.origin_label = "test"
        self.detail = ""


app = App(Config())
app.fetch = _FakeFetch(cat)
app.rebuild()

for kind in ("capability", "arch", "openness"):
    try:
        app.open_picker(kind)
        ok = app.picking and len(app.pick_rows) > 1
        check(f"打开 {kind} 菜单", ok, f"rows={len(app.pick_rows)}")
    except Exception as exc:          # noqa: BLE001
        check(f"打开 {kind} 菜单", False, f"{type(exc).__name__}: {exc}")
    app.picking = False

# 选中项要能真正写进 filter
app.open_picker("capability")
app.pick_cursor = [r[0] for r in app.pick_rows].index("vision-chat")
app.apply_pick()
check("菜单选择写入 filter.capability", app.filter.capability == "vision-chat")
check("菜单选择后列表被过滤", len(app.rows) == 1)

# 清空项应能清除
app.open_picker("capability")
app.pick_cursor = 0
app.apply_pick()
check("菜单选「全部」清除筛选", app.filter.capability == "")

# 搜索不该丢掉分类条件（回归测试）
# 注意要切到模型层：家族层按设计不消费 keyword（直接用名字过滤 rows）
from ggufmm.tui import LEVEL_MODELS                  # noqa: E402
app.level = LEVEL_MODELS
app.filter = Q.Filter(capability="chat")
app.search_buf = "c2"
app.apply_search()
check("搜索保留分类条件", app.filter.capability == "chat")
check("搜索关键词已生效", app.filter.keyword == "c2")


print("--- F. 旧 catalog 兼容 ---")
old = Catalog.from_json(RAW_V1)
check("旧 catalog 能解析", old.model_count == 1)
check("旧 catalog taxonomy_index 为空", old.taxonomy_index == {})
oldm = old.families[0].models[0]
check("旧 catalog capability 兜底为 other", oldm.capability == "other")
check("旧 catalog arch 为空", oldm.arch == ())
check("旧 catalog openness 兜底 unknown", oldm.openness == "unknown")
# 统计必须回落到遍历，且不崩
check("旧 catalog 能力统计不崩", len(Q.capability_counts(old)) == 1)
check("旧 catalog 架构统计为空", Q.arch_counts(old) == [])
check("旧 catalog 开源度统计 = 1", len(Q.openness_counts(old)) == 1)
check("旧 catalog 筛选仍可用",
      len(Q.list_models(old, Q.Filter(capability="other"))) == 1)

# schema 更高的才拒
try:
    Catalog.from_json({"schema": 99, "families": []})
    check("schema 过新高拒绝", False)
except ValueError:
    check("schema 过新高拒绝", True)


print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)