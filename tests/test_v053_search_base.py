#!/usr/bin/env python3
"""v0.5.3：搜索返回先清筛选 + 下载源可配 + 分片快路径。"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ggufmm.config import Config, load_config          # noqa: E402
from ggufmm.download import resolve_download_base       # noqa: E402
from ggufmm.models import Catalog, CatalogFile          # noqa: E402
from ggufmm.tui import App, LEVEL_MODELS, LEVEL_FAMILIES  # noqa: E402

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


# ---- 小 fixture：两个家族、4 个模型 ----
RAW = {
    "schema": 1, "generated_at": "t", "source": "hf-mirror",
    "endpoint": "https://hf-mirror.com",
    "stats": {"families": 2, "models": 4},
    "families": [
        {"name": "Qwen", "downloads": 100, "models": [
            {"repo_id": "o/qwen-1b-GGUF", "downloads": 10, "likes": 1,
             "last_modified": "t", "sha": "s", "kind": "chat",
             "arch": ["transformer"], "openness": "open-weights",
             "pipeline_tag": "", "files": [
                 {"path": "Q4_K_M/a.gguf", "file_name": "a.gguf", "size": 100,
                  "kind": "gguf", "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                  "sha256": "aa", "role": "main"}]},
            {"repo_id": "o/qwen-7b-GGUF", "downloads": 20, "likes": 1,
             "last_modified": "t", "sha": "s", "kind": "chat",
             "arch": ["transformer"], "openness": "open-weights",
             "pipeline_tag": "", "files": [
                 {"path": "Q4_K_M/b.gguf", "file_name": "b.gguf", "size": 200,
                  "kind": "gguf", "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                  "sha256": "bb", "role": "main"}]}]},
        {"name": "Gemma", "downloads": 50, "models": [
            {"repo_id": "o/gemma-2b-GGUF", "downloads": 5, "likes": 1,
             "last_modified": "t", "sha": "s", "kind": "chat",
             "arch": ["transformer"], "openness": "open-weights",
             "pipeline_tag": "", "files": [
                 {"path": "Q4_K_M/g.gguf", "file_name": "g.gguf", "size": 300,
                  "kind": "gguf", "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                  "sha256": "cc", "role": "main"}]},
            {"repo_id": "o/gemma-9b-GGUF", "downloads": 1, "likes": 1,
             "last_modified": "t", "sha": "s", "kind": "chat",
             "arch": ["transformer"], "openness": "open-weights",
             "pipeline_tag": "", "files": [
                 {"path": "Q4_K_M/h.gguf", "file_name": "h.gguf", "size": 400,
                  "kind": "gguf", "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                  "sha256": "dd", "role": "main"}]}]}]}

TMP = Path(tempfile.mkdtemp(prefix="ggufmm_v053_"))
CFG = Config(model_dir=TMP / "model", cache_dir=TMP / "cache",
             config_dir=TMP / "conf")
CFG.ensure_dirs()


class _Fr:
    def __init__(self, cat):
        self.catalog = cat
        self.origin = "cache"
        self.origin_label = "本地缓存"
        self.detail = ""
        self.age_days = 0.0


def mkapp():
    a = App(CFG, offline=True)
    a.fetch = _Fr(Catalog.from_json(RAW))
    a.rebuild()
    return a


# ============================================================ A
print("--- A. 搜索后返回：先清筛选，再退一层 ---")
app = mkapp()
app.enter()                         # 进 Qwen
app.search_buf = "1b"
app.apply_search()
check("搜到 1 个模型", len(app.rows) == 1, str(len(app.rows)))
check("有搜索过滤", app.has_search_filter() is True)
app.cursor = 0
app.enter()                         # 进量化层
check("进了量化层", app.level != LEVEL_MODELS)
r = app.back()
check("量化层 back → 模型层", r and app.level == LEVEL_MODELS)
check("回到模型层筛选还在", app.filter.keyword == "1b", app.filter.keyword)
r = app.back()
check("模型层 back → 先清搜索，不切层", r and app.level == LEVEL_MODELS)
check("搜索被清掉", app.filter.keyword == "" and app.search_buf == "")
check("清完显示全部 2 个", len(app.rows) == 2, str(len(app.rows)))
r = app.back()
check("再 back → 才回家族层", r and app.level == LEVEL_FAMILIES)
check("家族层 2 个", len(app.rows) == 2)

# 家族层搜索：fam_kw
app2 = mkapp()
app2.search_buf = "qwen"
app2.apply_search()
check("家族层搜 qwen → 1 个", len(app2.rows) == 1, str(len(app2.rows)))
check("家族层 has_search_filter", app2.has_search_filter() is True)
r = app2.back()
check("家族层 back 先清搜索、不退出", r is True and app2.level == LEVEL_FAMILIES)
check("fam_kw 已清", app2.fam_kw == "" and len(app2.rows) == 2)
check("清完 back 才 False", app2.back() is False)

# 搜索只挂分类筛选时，back 应该直接回上一层（不拦）
app3 = mkapp()
app3.enter()
app3.filter.capability = "chat"
app3.rebuild()
check("无搜索过滤", app3.has_search_filter() is False)
check("back 直接回家族层", app3.back() and app3.level == LEVEL_FAMILIES)

# ============================================================ B
print("--- B. 下载源可配置 ---")
c = Config()
check("默认 download_base 为空", c.download_base == "")
check("空 → 跟 catalog.endpoint", resolve_download_base(c, Catalog(endpoint="https://huggingface.co")) == "https://huggingface.co")
check("空 + 无 endpoint → hf-mirror", resolve_download_base(c, None) == "https://hf-mirror.com")
c2 = Config(download_base="https://huggingface.co/")
check("config 的 download_base 优先", resolve_download_base(c2, Catalog(endpoint="https://hf-mirror.com")) == "https://huggingface.co")

# config.toml 读得到
cfgp = TMP / "config.toml"
cfgp.write_text('download_base = "https://huggingface.co"\n', encoding="utf-8")
loaded = load_config(cfgp, ensure_dirs=False)
check("config.toml 里 download_base 生效", loaded.download_base == "https://huggingface.co", loaded.download_base)

# TUI 的默认直链跟着走
app4 = mkapp()
f = CatalogFile(path="Q4_K_M/a.gguf", file_name="a.gguf", size=1, kind="gguf",
                quant_label="Q4_K_M", quant_raw="Q4_K_M", sha256="")
url = app4.default_download_url("o/qwen-1b-GGUF", f)
check("TUI 默认直链用 catalog.endpoint", url.startswith("https://hf-mirror.com/"), url)
app4.cfg = Config(model_dir=TMP / "model", cache_dir=TMP / "cache",
                  config_dir=TMP / "conf", download_base="https://huggingface.co")
url2 = app4.default_download_url("o/qwen-1b-GGUF", f)
check("设了 download_base 后直链切到 huggingface", url2.startswith("https://huggingface.co/"), url2)

# ============================================================ C
print("--- C. 分片 peek_split 快路径 ---")
from ggufmm.catalog_store import peek_split  # noqa: E402

sp = TMP / "idx.json"
idx = {"schema": 1, "generated_at": "t", "split": True, "part_count": 2,
       "parts": [{"file": "catalog.part-0001.json", "size": 1,
                  "sha256": "aa"}],
       "families": [{"name": "F1", "downloads": 1, "models": 1,
                     "parts": ["catalog.part-0001.json"]}]}
sp.write_text(json.dumps(idx, indent=1), encoding="utf-8")
info = peek_split(sp)
check("peek_split 认出 split:true", info is not None and info["part_count"] == 2, str(info))
check("peek_split 带 parts", len(info["parts"]) == 1)

# 普通大文件（>8MB）直接 None，不扫盘
big = TMP / "big.json"
big.write_text('{"a": 1, "split": true}', encoding="utf-8")
# 写大一点让它超 8MB
with open(big, "ab") as fh:
    fh.write(b" " * (9 << 20))
check("大文件 peek_split 立刻 None", peek_split(big) is None)

# 普通小文件（无 split）→ None
plain = TMP / "plain.json"
plain.write_text('{"a": 1}', encoding="utf-8")
check("无 split 小文件 → None", peek_split(plain) is None)

print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
