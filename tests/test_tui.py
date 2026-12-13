"""TUI 测试：无头状态机 + 真 curses 渲染（pty）。

分三部分：
  A. 无头：直接驱动 App 的层级/标记/搜索逻辑（不需要终端）
  B. 绘制工具：宽度/截断/面包屑
  C. 真渲染：在真 pty 里跑一帧，检查不崩溃、各层非空
"""

from __future__ import annotations

import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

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


# ============================================================ A. 无头
section("A. 无头状态机")

from ggufmm.config import Config
from ggufmm.models import Catalog, CatalogFamily, CatalogFile, CatalogModel
from ggufmm.tui import (LEVEL_FAMILIES, LEVEL_FILES, LEVEL_MODELS, LEVEL_QUANTS,
                        App)
from ggufmm.tui_draw import (breadcrumb, human_size, pad, text_width, truncate,
                             two_col)


def sample_catalog() -> Catalog:
    def f(path, size, quant, kind="gguf"):
        return CatalogFile(path, Path(path).name, size, kind, quant, quant, "ab" * 32)

    m1 = CatalogModel("o/qwen-7b-GGUF", 100, 5, "t", "s", (
        f("Q4_K_M/a.gguf", 1000, "Q4_K_M"),
        f("Q4_K_M/a-00002.gguf", 2000, "Q4_K_M"),
        f("Q8_0/b.gguf", 3000, "Q8_0"),
        f("raw/m.safetensors", 4000, "UNKNOWN", "raw"),
    ))
    m2 = CatalogModel("o/qwen-1b-GGUF", 50, 2, "t", "s", (
        f("Q4_K_M/c.gguf", 500, "Q4_K_M"),
    ))
    m3 = CatalogModel("o/glm-9b-GGUF", 20, 1, "t", "s", (
        f("IQ2_XXS/g.gguf", 5000, "IQ2_XXS"),
    ))
    return Catalog(
        families=(
            CatalogFamily("Qwen", 100, (m1, m2)),
            CatalogFamily("GLM", 20, (m3,)),
        ),
        generated_at="2026-12-13T00:00:00Z",
        source="hf-mirror",
        origin="seed",
    )


TMP = Path(tempfile.mkdtemp())
CFG = Config(model_dir=TMP / "model", cache_dir=TMP / "cache")
CFG.ensure_dirs()

app = App(CFG)
app.fetch = type("FR", (), {"catalog": sample_catalog(), "origin": "seed",
                            "origin_label": "内置种子", "detail": "",
                            "age_days": 0.0})()
app.rebuild()

check("初始在家族层", app.level == LEVEL_FAMILIES)
check("家族层 2 行", len(app.rows) == 2, str(len(app.rows)))

app.cursor = 0
app.enter()
check("进入 Qwen 模型层", app.level == LEVEL_MODELS and app.family == "Qwen")
check("Qwen 下 2 个模型", len(app.rows) == 2, str(len(app.rows)))

app.cursor = 0
app.enter()
check("进入量化层", app.level == LEVEL_QUANTS and app.repo == "o/qwen-7b-GGUF")
check("3 个量化组", len(app.rows) == 3, str(len(app.rows)))
# 量化层的 label 现在是「补空格的标签+描述」，纯标签在 payload[0]
check("量化顺序固定",
      [r.payload[0] for r in app.rows] == ["Q4_K_M", "Q8_0", "UNKNOWN"],
      str([r.payload[0] for r in app.rows]))
check("量化层带描述",
      all(any(ord(c) > 0x2E80 for c in r.label) for r in app.rows),
      str([r.label for r in app.rows]))

app.cursor = 0
app.enter()
check("进入文件层", app.level == LEVEL_FILES and app.quant == "Q4_K_M")
check("2 个分片文件", len(app.rows) == 2, str(len(app.rows)))

app.marks.add(App._key("o/qwen-7b-GGUF", "Q4_K_M/a.gguf"))
app.rebuild()
check("标记后行前缀 ●", app.rows[0].label.startswith("●"), app.rows[0].label)
check("selected_files 返回标记项", len(app.selected_files()) == 1)

app.marks.clear()
app.rebuild()
sel = app.selected_files()
check("无标记取当前光标项", len(sel) == 1 and sel[0][1].file_name == "a.gguf")

check("back 文件→量化", app.back() and app.level == LEVEL_QUANTS)
check("back 量化→模型", app.back() and app.level == LEVEL_MODELS)
check("back 模型→家族", app.back() and app.level == LEVEL_FAMILIES)
check("家族层 back 为 False", app.back() is False)

app.enter()
app.search_buf = "1b"
app.apply_search()
check("搜索 '1b' 过滤到 1 个模型", len(app.rows) == 1, str([r.label for r in app.rows]))

app.search_buf = ""
app.apply_search()
check("清空搜索恢复 2 个", len(app.rows) == 2, str(len(app.rows)))

app2 = App(CFG)
app2.fetch = app.fetch
app2.level = LEVEL_QUANTS
app2.repo = "不存在的仓库"
app2.rebuild()
check("不存在的 repo 为空且不崩", len(app2.rows) == 0)

# ============================================================ B. 绘制工具
section("B. 绘制工具")

check("ASCII 宽度", text_width("abc") == 3)
check("中文宽度 2", text_width("中文") == 4, str(text_width("中文")))
check("truncate 不超宽", text_width(truncate("abcdefghij", 5)) <= 5)
check("truncate 加省略号", truncate("abcdefghij", 5).endswith("…"),
      truncate("abcdefghij", 5))
check("truncate 中文按宽度", text_width(truncate("中文中文中文", 6)) <= 6,
      truncate("中文中文中文", 6))
check("pad 补宽度", text_width(pad("ab", 10)) == 10)
check("pad 右对齐", pad("ab", 5, "right") == "   ab")
check("two_col 不超宽", text_width(two_col("左", "右", 20)) <= 20)
check("breadcrumb 单段", breadcrumb(["A"], 40) == "A")
check("breadcrumb 超宽截断", breadcrumb(["A", "B", "C" * 40], 10).startswith("…"),
      breadcrumb(["A", "B", "C" * 40], 10))
check("human_size 0 → ?", human_size(0) == "?")
check("human_size 1KiB", human_size(1024) == "1.0KiB", human_size(1024))

# ============================================================ C. 真 curses
section("C. 真 curses 渲染（pty）")

cat_cache = TMP / "cache" / "catalog.json"
raw = {
    "schema": 1, "generated_at": "2026-12-13T00:00:00Z", "source": "test",
    "stats": {"families": 2},
    "families": [
        {"name": "Qwen", "downloads": 1, "models": [
            {"repo_id": "o/qwen-7b-GGUF", "downloads": 1, "likes": 1,
             "last_modified": "t", "sha": "s", "files": [
                 {"path": "Q4_K_M/a.gguf", "file_name": "a.gguf", "size": 1000,
                  "kind": "gguf", "quant_label": "Q4_K_M",
                  "quant_raw": "Q4_K_M", "sha256": "ab" * 32},
                 {"path": "Q8_0/b.gguf", "file_name": "b.gguf", "size": 2000,
                  "kind": "gguf", "quant_label": "Q8_0",
                  "quant_raw": "Q8_0", "sha256": "cd" * 32},
             ]},
        ]},
        {"name": "GLM", "downloads": 1, "models": [
            {"repo_id": "o/glm-9b-GGUF", "downloads": 1, "likes": 1,
             "last_modified": "t", "sha": "s", "files": [
                 {"path": "IQ2_XXS/g.gguf", "file_name": "g.gguf", "size": 3000,
                  "kind": "gguf", "quant_label": "IQ2_XXS",
                  "quant_raw": "IQ2_XXS", "sha256": "ef" * 32},
             ]},
        ]},
    ],
}
cat_cache.write_text(json.dumps(raw), encoding="utf-8")

driver = TMP / "drive_tui.py"
driver.write_text(f'''
import sys, curses
sys.path.insert(0, {str(ROOT)!r})
from ggufmm.config import load_config
from ggufmm.tui import App, draw

cfg = load_config(None, dict(model_dir={str(TMP / "model")!r},
                            cache_dir={str(TMP / "cache")!r}), ensure_dirs=True)
app = App(cfg, offline=True)
app.load_catalog()
app.rebuild()

def run(stdscr):
    curses.curs_set(0)
    stdscr.keypad(True)
    stages = []
    draw(stdscr, app); stages.append(("families", len(app.rows)))
    app.enter(); draw(stdscr, app); stages.append(("models", len(app.rows)))
    app.enter(); draw(stdscr, app); stages.append(("quants", len(app.rows)))
    app.enter(); draw(stdscr, app); stages.append(("files", len(app.rows)))
    app.show_help = True; draw(stdscr, app); stages.append(("help", 1))
    app.show_help = False
    print("STAGES=" + repr(stages))
    return 0

print("EXIT=" + str(curses.wrapper(run)))
''', encoding="utf-8")


def run_in_pty(script: Path, env: dict, timeout: float = 45.0) -> tuple[int, str]:
    """在真正的 pty 里跑脚本，收集输出。管道会让 curses 阻塞，必须用 pty。"""
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            [sys.executable, str(script)],
            stdin=slave, stdout=slave, stderr=slave,
            env=env, close_fds=True,
        )
        os.close(slave)
        slave = -1

        chunks: list[bytes] = []
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                proc.kill()
                proc.wait(timeout=5)
                return -9, b"".join(chunks).decode("utf-8", "replace")

            r, _, _ = select.select([master], [], [], min(0.5, remaining))
            if r:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)

            if proc.poll() is not None:
                while True:
                    r, _, _ = select.select([master], [], [], 0.1)
                    if not r:
                        break
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        data = b""
                    if not data:
                        break
                    chunks.append(data)
                break

        code = proc.wait(timeout=5)
        return code, b"".join(chunks).decode("utf-8", "replace")
    finally:
        if slave != -1:
            try:
                os.close(slave)
            except OSError:
                pass
        try:
            os.close(master)
        except OSError:
            pass


for cols, rows in ((80, 24), (60, 20), (40, 14), (100, 30)):
    env = dict(os.environ, TERM="xterm-256color",
               LINES=str(rows), COLUMNS=str(cols),
               GGUFMM_CACHE_DIR=str(TMP / "cache"),
               GGUFMM_MODEL_DIR=str(TMP / "model"))
    code, out = run_in_pty(driver, env)
    check(f"{cols}×{rows} 渲染不崩溃", code == 0, f"exit={code} {out[-200:]}")
    if "STAGES=" in out:
        line = [l for l in out.splitlines() if "STAGES=" in l][0]
        data = eval(line.split("STAGES=", 1)[1])
        check(f"{cols}×{rows} 各层非空", all(n > 0 for _, n in data), str(data))
    else:
        check(f"{cols}×{rows} 输出层级统计", False, out[-200:])

shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{'=' * 50}")
print(f"{passed} passed, {failed} failed")
sys.exit(0 if failed == 0 else 1)