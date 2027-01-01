#!/usr/bin/env python3
"""TUI 大目录性能：模型层分页 + 搜索有反馈（v0.5.1）。

背景（2027-01-01 用户反馈）：
  * 进 Qwen（4.4 万模型）要等 5~6 秒；搜一下要 6 秒，而且屏幕没任何反应，
    只能盲打。
根因：
  * rebuild() 把 select_models() 的 4.4 万行全部 materialize + 每行
    json.loads(series)/json.loads(deps)（实测 4.7s）。
  * 搜索 / 筛选在按键处理里同步跑，curses 还没重画就卡住了。
  * select_models 的 keyword 条件里套了 LOWER(...)，SQLite 走不了任何索引，
    无命中时（zzzz）要扫 384 万条 files ≈ 6.5s；去掉 LOWER 2.7s。
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ggufmm import catindex                      # noqa: E402
from ggufmm.config import Config                 # noqa: E402
from ggufmm.models import Catalog                # noqa: E402
from ggufmm.query import Filter                  # noqa: E402
from ggufmm import tui                           # noqa: E402

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


# ---- 造一个 600 个模型的家族，带 6 个文件/模型 ----
NFAM = 600
raw = {
    "schema": 1, "generated_at": "t", "source": "s",
    "stats": {"families": 1, "models": NFAM, "files": NFAM * 6,
              "gguf_files": NFAM * 6},
    "families": [{"name": "Big", "downloads": 1, "models": [
        {"repo_id": f"o/m{i}-gguf", "downloads": NFAM - i, "likes": 1,
         "last_modified": "t", "sha": "s", "kind": "chat",
         "arch": ["transformer"], "openness": "open-weights",
         "pipeline_tag": "", "deps": {},
         "files": [{"path": f"f{j}.gguf", "file_name": f"f{j}.gguf",
                    "size": 10, "kind": "gguf", "quant_label": "Q4_K_M",
                    "quant_raw": "Q4_K_M", "sha256": "aa"}
                   for j in range(6)]}
        for i in range(NFAM)]}]}

with tempfile.TemporaryDirectory() as td:
    TMP = Path(td)
    jp = TMP / "catalog.json"
    jp.write_text(__import__("json").dumps(raw), encoding="utf-8")
    idx = catindex.load_indexed_catalog(jp, index_path=TMP / "c.idx")

    # ---- A. 分页 API ----
    print("--- A. select_models 分页 ---")
    p0 = idx.select_models(Filter(), limit=50)
    check("limit=50 返回 50", len(p0) == 50, str(len(p0)))
    p1 = idx.select_models(Filter(), limit=50, offset=50)
    check("offset=50 不重叠", p0[0].id != p1[0].id)
    check("分页仍按 id 有序", all(a.id < b.id for a, b in zip(p0, p1)))
    check("limit=None 仍是全部", len(idx.select_models(Filter())) == NFAM)
    check("count_models_matching == NFAM",
          idx.count_models_matching(Filter()) == NFAM,
          str(idx.count_models_matching(Filter())))
    check("count 对 keyword 也准",
          idx.count_models_matching(Filter(keyword="m1"))
          == len(idx.select_models(Filter(keyword="m1"))))

    # ---- B. keyword 无 LOWER ----
    print("--- B. keyword 大小写不敏感仍成立 ---")
    up = [s.repo_id for s in idx.select_models(Filter(keyword="M1"))]
    lo = [s.repo_id for s in idx.select_models(Filter(keyword="m1"))]
    check("大写关键词命中一样多", len(up) == len(lo) and up == lo,
          f"{len(up)} vs {len(lo)}")
    check("keyword 命中列表非空", len(lo) > 0)

    # ---- C. TUI：模型层分页 ----
    print("--- C. TUI 模型层分页 ---")
    cfg = Config(model_dir=TMP / "model", cache_dir=TMP / "cache",
                 config_dir=TMP / "conf")

    class _Fr:
        catalog = idx
        origin_label = "测试"
        detail = ""

    app = tui.App(cfg, offline=True)
    app.fetch = _Fr()
    app.level = tui.LEVEL_FAMILIES
    app.rebuild()
    app.enter()                       # 进 Big 家族
    check("1) 模型层只取一页", len(app.rows) == tui.MODEL_PAGE,
          str(len(app.rows)))
    check("有下一页标记", app.page_has_next is True)
    check("总数已取", app.page_total == NFAM, str(app.page_total))
    check("第 1 行是下载量最高的", "m0" in app.rows[0].label, app.rows[0].label)

    t = time.perf_counter()
    app.next_page()
    check("next_page 很快（<1s）", (time.perf_counter() - t) < 1.0,
          str(time.perf_counter() - t))
    check("第 2 页数据不同", "m0" not in app.rows[0].label, app.rows[0].label)
    check("page == 1", app.page == 1)
    app.prev_page()
    check("prev_page 回 0", app.page == 0 and "m0" in app.rows[0].label)

    # 最后一页
    app.page = (NFAM // tui.MODEL_PAGE) - 1
    app.rebuild()
    check("末页也 200 行", len(app.rows) == tui.MODEL_PAGE)
    check("末页没有下一页", app.page_has_next is False)

    # ---- D. 按键 [ ] 翻页 ----
    print("--- D. 按键翻页 ---")
    app.page = 0
    app.rebuild()
    tui._handle_key(app, ord("]"))
    check("] 进下一页", app.page == 1, str(app.page))
    tui._handle_key(app, ord("["))
    check("[ 回上一页", app.page == 0, str(app.page))

    # ---- E. 搜索变成 pending_work（先画帧再干活） ----
    print("--- E. 搜索 = pending_work（不阻塞按键） ---")
    app.searching = True
    app.search_buf = "m1"
    t0 = time.perf_counter()
    tui._handle_key(app, 10)          # Enter
    dt = time.perf_counter() - t0
    check("Enter 返回很快（不等 SQL）", dt < 0.2, f"{dt:.3f}s")
    check("searching 已退出", app.searching is False)
    check("pending_work 已挂上", callable(app.pending_work))
    check("有 busy_text 提示", bool(app.busy_text), app.busy_text)
    app.pending_work()                # 模拟主循环执行
    app.pending_work = None
    check("执行后 rows 过滤了", len(app.rows) > 0 and len(app.rows) <= NFAM,
          str(len(app.rows)))
    check("搜索后 page 归 0", app.page == 0)
    check("搜索后 filter.keyword 已设", app.filter.keyword == "m1",
          app.filter.keyword)
    check("搜索后 page_total 不查全表（None）", app.page_total is None,
          str(app.page_total))

    # ---- F. draw 时不崩：searching / busy 两屏 ----
    print("--- F. 渲染 ---")
    import curses
    import io
    from ggufmm.tui import _draw_busy, _draw_rows

    class FakeWin:
        """足够 draw() 用的假窗口。"""

        def __init__(self, h=30, w=100):
            self.h, self.w = h, w
            self.cells = []

        def erase(self):
            self.cells = []

        def getmaxyx(self):
            return self.h, self.w

        def addstr(self, y, x, s, attr=0):
            self.cells.append((y, x, s))
            return 0

        def addnstr(self, y, x, s, n, attr=0):
            self.cells.append((y, x, s[:n]))
            return 0

        def refresh(self):
            pass

    win = FakeWin()
    app.busy_text = ""            # 主循环清掉了
    app.searching = True
    app.search_buf = "qwen"
    tui.draw(win, app)
    text = " ".join(c[2] for c in win.cells if isinstance(c[2], str))
    check("搜索框绘制出 / qwen", "/ qwen" in text, text[-200:])

    app.searching = False
    app.busy_text = "正在搜索「m1」…"
    tui.draw(win, app)
    text = " ".join(c[2] for c in win.cells if isinstance(c[2], str))
    check("busy 页有提示", "正在搜索「m1」" in text, text[:200])
    app.busy_text = ""

    # ---- G. 大数据下 200 行 的页面时间 ----
    check("MODEL_PAGE 默认 200", tui.MODEL_PAGE == 200, str(tui.MODEL_PAGE))

print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
