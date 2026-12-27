#!/usr/bin/env python3
"""v0.4.2 回归：TTY 索引进度真的能出来 / CLI 计数走预聚合 / lmarun 路径候选。

背景（v0.4.1 的两个 bug）：
  A. `catindex.build_index` 的「正在建立本地索引…」只在 `progress is None` 时才生效，
     但 `CatalogStore.load()` 永远会造一个 progress 闭包，`load_catalog_file` 也
     会再造一层 → build_index 收到的永远是「非 None」→ 一行都不打 → 静默黑屏。
  B. `ggufmm list` 家族表用 `len(f.models)`，对 SQLite 索引会把 21.5 万个模型
     全捞出来逐个 json.loads(deps)（实测 17.7s）；模型表的 `len(m.files)` /
     `len(m.quant_labels())` 更是每个模型一次 SQL（4 万模型 40 秒）。
  C. lmarun 把 llama.cpp 目录和模型目录写死成 `~/llama-cpp/build/bin`、`~/models`，
     另一台设备是 `~/llama.cpp/build/bin`、`~/model` → 永远找不到。
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ggufmm import catalog_store as cs      # noqa: E402
from ggufmm import catindex                 # noqa: E402
from ggufmm.config import Config            # noqa: E402
from ggufmm import cli                      # noqa: E402

passed = 0
failed = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


def section(t: str) -> None:
    print(f"\n--- {t} ---")


RAW = {
    "schema": 1, "generated_at": "t", "source": "s",
    "stats": {"models": 2, "families": 1, "files": 2, "gguf_files": 2},
    "families": [{"name": "F", "downloads": 1, "models": [
        {"repo_id": f"a/m{i}", "downloads": 1, "likes": 0,
         "last_modified": "t", "sha": "s", "kind": "chat",
         "arch": ["transformer"], "openness": "open-weights",
         "files": [{"path": f"x{i}.gguf", "file_name": f"x{i}.gguf",
                    "size": 10, "kind": "gguf",
                    "quant_label": "Q4_K_M", "quant_raw": "Q4_K_M",
                    "sha256": "aa"}]}
        for i in range(2)]}]}

with tempfile.TemporaryDirectory() as td:
    TMP = Path(td)
    jp = TMP / "catalog.json"
    jp.write_text(json.dumps(RAW), encoding="utf-8")

    # ---------------------------------------------------------------- A
    section("A. progress=None 一路透传到 build_index（TTY 进度才可能生效）")

    seen = {}
    orig_build = catindex.build_index

    def fake_build(json_path, index_path, *, progress=None):
        seen["progress"] = progress
        raise SystemExit(0)

    catindex.build_index = fake_build
    cs.LARGE_CATALOG_BYTES = 1
    try:
        try:
            cs.load_catalog_file(jp, origin="cache", progress=None)
        except SystemExit:
            pass
        check("load_catalog_file(progress=None) → build_index 收到的 progress 是 None",
              seen.get("progress") is None, repr(seen.get("progress")))

        seen.clear()
        got = []
        try:
            cs.load_catalog_file(jp, origin="cache", progress=got.append)
        except SystemExit:
            pass
        check("有 progress 时仍会包一层（带 phase=index）",
              seen.get("progress") is not None)
    finally:
        catindex.build_index = orig_build
        cs.LARGE_CATALOG_BYTES = 32 << 20

    cfg = Config(model_dir=TMP / "model", cache_dir=TMP / "cache",
                 config_dir=TMP / "conf")
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    (cfg.cache_dir / "catalog.json").write_text(json.dumps(RAW), encoding="utf-8")
    store = cs.CatalogStore(cfg)
    captured = {}
    orig_lcf = cs.load_catalog_file

    def spy(path, **kw):
        captured["progress"] = kw.get("progress", "MISSING")
        raise SystemExit(0)

    cs.load_catalog_file = spy
    try:
        try:
            store.load()
        except SystemExit:
            pass
    finally:
        cs.load_catalog_file = orig_lcf
    check("CatalogStore.load() 没有 on_progress 时，传给 load_catalog_file 的是 None",
          captured.get("progress", "MISSING") is None,
          repr(captured.get("progress")))

    # 真 build_index + 伪造 TTY
    class FakeErr(io.StringIO):
        def isatty(self):
            return True

    err = FakeErr()
    old_err = sys.stderr
    sys.stderr = err
    try:
        catindex.build_index(jp, TMP / "big.json.idx", progress=None)
    finally:
        sys.stderr = old_err
    out = err.getvalue()
    check("TTY + progress=None → 打印了「正在建立本地索引」",
          "正在建立本地索引" in out, repr(out[:120]))
    check("TTY 进度带百分号", "%" in out, repr(out[:120]))

    class PipeErr(io.StringIO):
        def isatty(self):
            return False

    err2 = PipeErr()
    sys.stderr = err2
    try:
        catindex.build_index(jp, TMP / "big2.json.idx", progress=None)
    finally:
        sys.stderr = old_err
    check("非 TTY 不打印", "正在建立本地索引" not in err2.getvalue(),
          repr(err2.getvalue()[:120]))

    # ---------------------------------------------------------------- B
    section("B. CLI 家族/模型计数走预聚合（不触发全量加载）")

    idx_path = TMP / "cat.idx"
    catindex.build_index(jp, idx_path)
    indexed = catindex.load_indexed_catalog(jp, index_path=idx_path)

    class NoLoadFamily:
        """把 models 属性设成炸雷：CLI 不应碰它。"""

        def __init__(self, f):
            self._f = f
            self.name = f.name
            self.file_count = f.file_count
            self.gguf_count = f.gguf_count
            self.total_size = f.total_size
            self.model_count = f.model_count

        @property
        def models(self):
            raise AssertionError("CLI 不该访问 fam.models（会全量加载 21.5 万模型）")

    fams = list(indexed.families)
    fake_fam = NoLoadFamily(fams[0])

    import ggufmm.query as q
    orig_lf = cli.list_families
    cli.list_families = lambda cat, flt=None: [fake_fam]
    old_stdout = sys.stdout
    buf = io.StringIO()
    sys.stdout = buf
    try:
        rc = cli.cmd_list(type("A", (), {
            "family": "", "repo": "", "quant": "", "kind": "", "capability": "",
            "arch": "", "openness": "", "taxonomy": False, "grep": "",
            "gguf_only": False, "models": False, "files": False,
            "offline": False, "verbose": False, "config": None,
            "model_dir": None, "cache_dir": None, "catalog_url": None,
        })(), Config(model_dir=TMP / "model", cache_dir=TMP / "cache",
                     config_dir=TMP / "conf"))
    finally:
        sys.stdout = old_stdout
        cli.list_families = orig_lf
    check("家族层不碰 fam.models 也能打印（走 model_count）", rc == 0, str(rc))
    check("家族层行里有模型数 2", "2" in buf.getvalue())

    pairs = []
    for s in indexed.select_models(q.Filter()):
        pairs.append(indexed.pair(s))
    m = pairs[0][1]
    check("IndexedModel.file_count 正确", m.file_count == 1, str(m.file_count))
    check("IndexedModel.quant_count 正确", m.quant_count == 1, str(m.quant_count))
    check("与 len(m.files) 一致（未加载 files 时也成立）",
          m.file_count == len(m.files))

    # ---------------------------------------------------------------- C
    section("C. lmarun 路径候选（两台设备目录命名不同）")
    import importlib.machinery
    import importlib.util

    target = str(ROOT / "tools" / "lmarun")
    loader = importlib.machinery.SourceFileLoader("lm_v042", target)
    spec = importlib.util.spec_from_loader("lm_v042", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lm_v042"] = mod
    loader.exec_module(mod)

    check("有 _pick_dir 辅助函数", hasattr(mod, "_pick_dir"))
    tmp2 = TMP / "dev1"
    (tmp2 / "llama.cpp" / "build" / "bin").mkdir(parents=True)
    (tmp2 / "llama.cpp" / "build" / "bin" / "llama-cli").write_text("x")
    (tmp2 / "model").mkdir()
    (tmp2 / "model" / "m.gguf").write_text("x")
    home = tmp2
    pick = mod._pick_dir("LMARUN_TEST_UNSET", [home / "llama-cpp/build/bin",
                                               home / "llama.cpp/build/bin"],
                         lambda c: (c / "llama-cli").exists())
    check("只有 llama.cpp/build/bin 时能挑到它", pick == home / "llama.cpp/build/bin",
          str(pick))
    pick2 = mod._pick_dir("LMARUN_TEST_UNSET", [home / "models", home / "model"],
                          lambda c: c.is_dir() and any(c.glob("*.gguf")))
    check("只有 model/ 时能挑到它", pick2 == home / "model", str(pick2))
    import os
    os.environ["LMARUN_TEST_SET"] = str(home / "custom")
    pick3 = mod._pick_dir("LMARUN_TEST_SET", [home / "models"], lambda c: True)
    os.environ.pop("LMARUN_TEST_SET", None)
    check("环境变量优先于候选", pick3 == home / "custom", str(pick3))

print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
