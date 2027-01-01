#!/usr/bin/env python3
"""v0.5 依赖补全：depends.py + CLI deps/get --with-deps + TUI 补全页。"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ggufmm import depends
from ggufmm.config import Config
from ggufmm.models import Catalog, CatalogFile, CatalogModel

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


print("--- A. name_tokens ---")
check("token 小写化", depends.name_tokens("Qwen-Image-2.1-Turbo") == {"qwen", "image", "2.1", "turbo"},
      str(depends.name_tokens("Qwen-Image-2.1-Turbo")))
check("gguf 这种通用词不计", "gguf" not in depends.name_tokens("x/y-GGUF"))

print("--- B. rank_providers ---")


def mk():
    raw = {
        "schema": 1, "generated_at": "t", "stats": {"models": 3},
        "dependency_index": {
            "roles": {
                "vae": {"name": "VAE", "count": 2, "downloads": 1,
                         "repo_ids": ["a/turbo-Quantized", "x/unrelated"]},
                "text_encoder": {"name": "TE", "count": 2, "downloads": 1,
                                  "repo_ids": ["a/turbo-Quantized", "b/turbo-te-only"]},
            },
            "kinds": {},
        },
        "families": [{"name": "A", "downloads": 1, "models": [
            {"repo_id": "g/turbo-GGUF", "downloads": 100, "likes": 1,
             "last_modified": "t", "sha": "s", "kind": "image-gen",
             "arch": ["transformer"], "openness": "open-weights",
             "pipeline_tag": "text-to-image",
             "deps": {"required": ["vae", "text_encoder"], "provided": [],
                      "missing": ["vae", "text_encoder"], "complete": False,
                      "standalone": False, "component_only": False,
                      "base_model": {"repo_id": "q/turbo", "relation": "base", "hard": False}},
             "files": [{"path": "t.gguf", "file_name": "t.gguf", "size": 100,
                        "kind": "gguf", "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                        "sha256": "aa", "role": "denoiser"}]},
            {"repo_id": "a/turbo-Quantized", "downloads": 50, "likes": 1,
             "last_modified": "t", "sha": "s", "kind": "image-gen",
             "arch": ["transformer"], "openness": "open-weights",
             "pipeline_tag": "text-to-image",
             "deps": {"required": ["vae", "text_encoder"], "provided": ["vae", "text_encoder"],
                      "missing": [], "complete": True, "standalone": True, "component_only": False},
             "files": [
                 {"path": "vae.safetensors", "file_name": "vae.safetensors", "size": 500,
                  "kind": "raw", "quant_label": "BF16", "quant_raw": "BF16",
                  "sha256": "bb", "role": "vae"},
                 {"path": "te.gguf", "file_name": "te.gguf", "size": 800,
                  "kind": "gguf", "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                  "sha256": "cc", "role": "text_encoder"}]},
            {"repo_id": "b/turbo-te-only", "downloads": 5, "likes": 1,
             "last_modified": "t", "sha": "s", "kind": "component",
             "arch": ["transformer"], "openness": "open-weights",
             "pipeline_tag": "",
             "deps": {"standalone": False, "component_only": True},
             "files": [{"path": "te2.gguf", "file_name": "te2.gguf", "size": 900,
                        "kind": "gguf", "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                        "sha256": "dd", "role": "text_encoder"}]},
        ]}]}
    return Catalog.from_json(raw)


cat = mk()
di = cat.dependency_index
hit = cat.find_model("g/turbo-GGUF")
model = hit[1]
rows = depends.candidates(cat, Config(), model, limit=3)
check("candidates 返回两个缺槽位", [s for s, _ in rows] == ["vae", "text_encoder"], str([s for s, _ in rows]))
vae_rows = rows[0][1]
check("vae 有候选", len(vae_rows) >= 1, str(len(vae_rows)))
check("vae 首选同名系列 a/turbo-Quantized",
      vae_rows[0]["repo_id"] == "a/turbo-Quantized", str([r["repo_id"] for r in vae_rows]))
check("vae 候选文件是 vae.safetensors",
      vae_rows[0]["files"][0].file_name == "vae.safetensors")
te_rows = rows[1][1]
check("text_encoder 候选含两个仓库",
      {r["repo_id"] for r in te_rows} >= {"a/turbo-Quantized", "b/turbo-te-only"},
      str([r["repo_id"] for r in te_rows]))

print("--- C. pick_files ---")
f = depends.pick_files(vae_rows[0]["files"], 2)
check("pick_files 不超过 limit", len(f) <= 2)
check("pick_files 优先 gguf",
      depends.pick_files([x for x in cat.find_model("a/turbo-Quantized")[1].files
                          if x.role == "text_encoder"], 1)[0].kind == "gguf")

print("--- D. has_repo_ids / dependency_index_for ---")
check("has_repo_ids(di) True", depends.has_repo_ids(di) is True)
check("has_repo_ids({}) False", depends.has_repo_ids({}) is False)

print("--- E. deps CLI ---")
from ggufmm import cli  # noqa: E402

class FakeFr:
    def __init__(self, catalog):
        self.catalog = catalog
        self.origin_label = "测试"
        self.detail = ""

_orig_load = cli._load
cli._load = lambda args, cfg: FakeFr(cat)

buf = io.StringIO()
old_out = sys.stdout
sys.stdout = buf
try:
    rc = cli.cmd_deps(type("A", (), {"repo": "g/turbo-GGUF"})(), Config())
finally:
    sys.stdout = old_out
out = buf.getvalue()
check("cmd_deps 返回 0", rc == 0, str(rc))
check("cmd_deps 打缺字", "缺 vae,text_encoder" in out, out[:200])
check("cmd_deps 列候选", "a/turbo-Quantized" in out)
check("cmd_deps 列文件名", "vae.safetensors" in out)

# --with-deps 加到 targets
added = cli._add_dep_targets(cat, Config(), "g/turbo-GGUF", [])
names = [f.file_name for _, f in added]
check("--with-deps 补两个文件", names == ["vae.safetensors", "te.gguf"], str(names))

cli._load = _orig_load

print("--- F. TUI deps 页 ---")
from ggufmm import tui  # noqa: E402
cfg = Config()
app = tui.App(cfg, offline=True)

class _Fr:
    catalog = cat
    origin_label = "测试"
    detail = ""

app.fetch = _Fr()
app.level = tui.LEVEL_QUANTS
app.repo = "g/turbo-GGUF"
app.rebuild()
app.open_deps_setup()
check("open_deps_setup 打开", app.deps_setup is True, str(app.status))
check("deps_rows 非空", len(app.deps_rows) >= 2, str(len(app.deps_rows)))
check("deps_rows 第一行是 vae", app.deps_rows[0][0] == "vae", str(app.deps_rows[0][0]))
# 按 j 移动光标
_handle = tui._handle_key
_handle(app, ord("j"))
check("deps 页 j 移动光标", app.deps_cursor == 1, str(app.deps_cursor))
_handle(app, 27)
check("deps 页 Esc 关闭", app.deps_setup is False)

# 不缺依赖的模型：不打开
app.repo = "a/turbo-Quantized"
app.rebuild()
app.open_deps_setup()
check("不缺依赖 → 不开页", app.deps_setup is False and "不缺" in app.status, app.status)

print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
