"""三级下钻 TUI（curses，零第三方依赖）。

层级：families → models → quants → files
  Enter  进入下一层 / 打开下载设置页
  ←/h    返回上一层
  ↑↓jk   移动
  g/G    首/尾
  /      搜索（当前层过滤）
  Space  标记（文件层多选）
  d      下载（已标记则批量，否则当前项）
  r      刷新 catalog
  ?      帮助
  q      退出（文件层多选时先清标记）

业务逻辑全部走 query / download / catalog_store，TUI 自身不重新解析任何数据。
"""

from __future__ import annotations

import curses
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .catindex import IndexBuildCancelled
from .catalog_store import (CatalogError, CatalogStore, FetchResult,
                            purge_catalog_partial)
from .config import DOWNLOAD_SOURCES, Config, save_download_base
from .download import (Downloader, DownloadTask, download_url,
                       STATUS_CANCELLED, STATUS_FAILED, STATUS_PENDING,
                       STATUS_SKIPPED, STATUS_VERIFIED)
from .logs import get_logger
from .models import Catalog, CatalogFile, CatalogModel
from .layout import index_for
from .library import LocalLibrary
from .query import Filter, list_families, list_models, model_quants
from .about import LINKS, open_url
from .quant_desc import short_desc
from .taxonomy import (arch_desc, arch_label, arch_text, arch_warning,
                       capability_desc, capability_label, capability_mark,
                       openness_desc, openness_label, openness_mark)
from .tui_draw import (bar, breadcrumb, human_size, human_speed, pad, spinner,
                       text_width, truncate, two_col)

log = get_logger("tui")

LEVEL_FAMILIES = "families"
LEVEL_MODELS = "models"
LEVEL_QUANTS = "quants"
LEVEL_FILES = "files"

#: 量化标签列的固定宽度，保证描述纵向对齐
QUANT_TAG_WIDTH = 12
#: 模型层每页吐多少行（4.4 万模型的家族一次全超出来要 5~6 秒）
MODEL_PAGE = 200

HELP_TEXT = [
    ("ggufmm 帮助", ""),
    ("", ""),
    ("导航", ""),
    ("  Enter", "进入下一层（文件层＝打开下载设置页）"),
    ("  ← / h / Backspace", "返回上一层"),
    ("  ↑ ↓ / k j", "上下移动"),
    ("  PgUp / PgDn", "翻页"),
    ("  g / G", "跳到首行 / 末行"),
    ("  [ / ]", "模型层上一页 / 下一页（每页 %d 条）"),
    ("", ""),
    ("操作", ""),
    ("  /", "搜索（当前层过滤，Esc 取消）"),
    ("  f", "按能力/架构/开源度筛选（循环切换维度）"),
    ("  F", "清除全部分类筛选"),
    ("  Space", "标记/取消标记（文件层多选）"),
    ("  a", "标记当前列表全部（文件层）"),
    ("  c", "清空标记"),
    ("  d", "打开下载设置页（有标记则批量）"),
    ("  p", "依赖补全（模型缺 vae/text_encoder/mmproj 时列候选）"),
    ("  Esc（下载中）", "立即中断，并自动删除本次残留"),
    ("  r", "更新索引（先进来源设置页：默认源 / 自定义链接）"),
    ("  s", "设置（更新索引 / 打开仓库与主页）"),
    ("  i", "查看当前项详情"),
    ("", ""),
    ("退出", ""),
    ("  q / Esc", "返回上一层；在 families 层退出"),
    ("  Q", "直接退出"),
    ("", ""),
    ("按任意键返回", ""),
]


def settings_items() -> list[tuple[str, str, str]]:
    """设置页条目：(kind, 标题, 参数)。

    kind = refresh：需要阻塞联网的动作（由主循环执行，先重画再跑）
    kind = link   ：参数是 URL，直接交给系统打开
    """
    items: list[tuple[str, str, str]] = [
        ("refresh", "手动更新索引",
         "先选来源（默认源/自定义链接），再拉 catalog.json"),
        ("download_source", "下载源",
         "镜像源 / 官方源 / 自动（切换后写进 config.toml 的 download_base）"),
    ]
    for name, url in LINKS:
        items.append(("link", f"打开{name}", url))
    return items


@dataclass(slots=True)
class Row:
    """列表里的一行，携带跳转所需的原始对象。"""
    label: str
    right: str = ""
    payload: object | None = None


@dataclass(slots=True)
class DownloadJob:
    """后台下载任务。"""
    items: list[tuple[str, CatalogFile]]
    tasks: list[DownloadTask] = field(default_factory=list)
    current: int = 0
    done: bool = False
    cancelled: bool = False
    error: str = ""
    #: 非空表示走自定义直链（只对单文件有意义）
    custom_url: str = ""

    def total_bytes(self) -> tuple[int, int]:
        """聚合字节进度 (已下, 总量)。未开始的任务按文件声明大小计。"""
        done = 0
        total = 0
        for t in self.tasks:
            full = t.bytes_total or (t.file.size or 0)
            total += full
            done += min(t.bytes_done, full) if full else t.bytes_done
        return done, total


@dataclass(slots=True)
class ProgressJob:
    """独立进度页的后台任务：索引更新 / 下载 共用同一套双进度条。"""
    kind: str = "catalog"           # catalog | download
    phase: str = ""                 # download | index
    title: str = "正在更新索引"
    step: str = "准备中…"            # 阶段说明（拉取/解析/收尾）
    #: 第一条：当前项
    cur_done: int = 0
    cur_total: int = 0
    cur_label: str = ""
    cur_speed: float = 0.0
    cur_name: str = "当前项"
    #: 第二条：总进度
    tot_done: int = 0
    tot_total: int = 0
    tot_unit: str = ""              # "" = 字节；"个模型" = 计数
    tot_name: str = "总进度"
    tot_note: str = ""              # 总进度右侧的阶段说明（下载 40% · 解析 0%）
    #: catalog.json 总字节数：下载 + 解析 用同一把尺（各处理 S 字节）
    span: int = 0

    done: bool = False
    cancelled: bool = False
    ok: bool = False
    message: str = ""
    #: 起始时刻（monotonic），用于显示已用时间
    started: float = field(default_factory=time.monotonic)

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self.started)

    def cur_ratio(self) -> float:
        if self.cur_total <= 0:
            return 0.0
        return min(1.0, max(0.0, self.cur_done / self.cur_total))

    def tot_ratio(self) -> float:
        if self.tot_total <= 0:
            return 0.0
        return min(1.0, max(0.0, self.tot_done / self.tot_total))


class App:
    def __init__(self, cfg: Config, *, force_refresh: bool = False,
                 offline: bool = False) -> None:
        self.cfg = cfg
        self.force_refresh = force_refresh
        self.offline = offline

        self.store = CatalogStore(cfg)
        #: 本地模型库，用来判断「这个文件是不是已经下过了」
        #: names 索引要等 catalog 加载后才能建，见 load_catalog()
        self.library = LocalLibrary(cfg.model_dir)
        self.fetch: FetchResult | None = None
        self.status = "正在加载 catalog…"
        self.fatal = ""

        self.level = LEVEL_FAMILIES
        self.family: str = ""
        self.repo: str = ""
        self.quant: str = ""

        self.filter = Filter()
        self.searching = False
        self.search_buf = ""
        #: 家族层搜索的关键字（family 层不走 filter.keyword，这里单独记）
        self.fam_kw = ""
        #: 分类筛选菜单（按 f 打开）
        self.picking = False
        self.pick_kind = ""       # "capability" | "arch" | "openness"
        self.pick_rows: list[tuple[str, str, str]] = []   # (key, 标签, 说明)
        self.pick_cursor = 0
        #: 菜单刚关闭时要丢弃的后续字节数。
        #: 方向键被终端拆成 ESC + '[' + 'B' 时，Esc 会先关掉菜单，
        #: 剩下的 '[' 'B' 若继续透传，就会在主界面里触发别的动作。
        self.swallow = 0

        self.rows: list[Row] = []
        self.cursor = 0
        self.offset = 0
        #: 模型层分页（一次只取 MODEL_PAGE 行，翻页用 [ ] / PgDn）
        self.page = 0
        self.page_has_next = False
        self.page_total: int | None = None
        #: 需要“先画一帧再跑”的阻塞操作（搜索、筛选）
        self.pending_work = None
        self.busy_text = ""
        self.marks: set[str] = set()      # (repo|path) 形式

        self.job: DownloadJob | None = None
        self.job_q: queue.Queue = queue.Queue()
        self.job_thread: threading.Thread | None = None

        #: 设置页（s 打开）：手动更新索引 + 打开仓库/作者主页
        self.show_settings = False
        self.settings_cursor = 0
        #: 设置页里「下载源」子菜单（镜像源 / 官方源 / 自动）
        self.dlsrc_pick = False
        self.dlsrc_rows: list[tuple[str, str, str]] = []
        self.dlsrc_cursor = 0
        #: 主循环看到它就先重画再阻塞刷新，避免界面看着像卡死
        self.pending_refresh = False
        self.show_help = False
        self.tick = 0
        #: 索引来源设置页：r / 手动更新索引 先到这里，不立即联网
        self.idx_setup = False
        self.idx_sel = 0
        self.idx_url = ""

        #: 下载设置页：文件层 Enter 先到这里，不立即下载
        self.dl_setup = False
        self.dl_sel = 0
        self.dl_url = ""
        self.dl_targets: list[tuple[str, CatalogFile]] = []

        #: 独立进度页：非 None 时就占满全屏（索引更新 / 下载）
        self.prog: ProgressJob | None = None
        self.prog_q: queue.Queue = queue.Queue()
        self.prog_thread: threading.Thread | None = None
        #: 进度事件入队节流状态
        self._prog_last = 0.0
        self._prog_stage = ""

        #: 当前后台下载器（取消时用它掐断连接）
        self._active_dl = None

        #: 取消下载后询问「是否删除残留」的中间态
        self.confirm_purge = False
        #: 依赖补全页（p 打开）：模型缺槽位时列出候选补全包
        self.deps_setup = False
        self.deps_rows: list = []      # [(slot, repo_id, file, model)]
        self.deps_cursor = 0
        self.deps_repo = ""
        #: 记住被取消的任务，供清理确认使用
        self.cancelled_tasks: list[DownloadTask] = []

    # ---------------------------------------------------------- catalog
    def load_catalog(self, force_refresh: bool | None = None) -> None:
        force = self.force_refresh if force_refresh is None else force_refresh
        try:
            self.fetch = self.store.load(force_refresh=force,
                                         offline=self.offline,
                                         on_status=self._on_status)
            # catalog 到手后才能判定「哪些文件名跨仓库重复」
            self.library.names = index_for(self.fetch.catalog)
            self.library.invalidate()
            self.fatal = ""
            self.status = f"{self.fetch.origin_label} · {self.fetch.detail}"
        except CatalogError as exc:
            self.fatal = str(exc)
            self.status = "catalog 加载失败"

    # ---------------------------------------------------- 独立进度页
    def open_progress(self, kind: str, title: str = "") -> ProgressJob:
        """建立并显示独立进度页。"""
        if kind == "download":
            pj = ProgressJob(kind="download", phase="download",
                             title=title or "正在下载",
                             cur_name="当前文件", tot_name="总进度",
                             step="排队中…")
        else:
            pj = ProgressJob(kind="catalog", phase="download",
                             title=title or "正在更新索引",
                             cur_name="当前下载", tot_name="总进度",
                             step="正在拉取远程 catalog…")
        self.prog = pj
        return pj

    def close_progress(self) -> None:
        self.prog = None
        self.prog_q = queue.Queue()

    def start_catalog_refresh(self, url: str = "") -> None:
        """把「强制刷新 catalog」扔到后台线程，界面留在进度页。

        url 非空则用这个自定义地址拉取（索引来源设置页填的链接）。
        """
        if self.offline:
            self.status = "离线模式（--offline），未发起索引更新"
            return
        if self.prog_thread is not None and self.prog_thread.is_alive():
            self.status = "已有索引更新在进行中"
            return

        pj = self.open_progress("catalog")
        if url:
            # 标题留在整段过程里：step / cur_label 会被进度事件覆写
            pj.title = "正在更新索引（自定义来源）"
            pj.cur_label = url
            pj.message = f"来源：{url}"

        def on_status(msg: str) -> None:
            self.prog_q.put(("status", msg))

        def on_progress(ev: dict) -> None:
            if pj.cancelled:
                raise IndexBuildCancelled("用户中断索引更新")
            # 入队节流：实测 30000 模型 / 18.4s ≈ 1631 事件/秒，
            # 全塞队列会白白吃掉主循环时间；进度条 8 帧/秒足够。
            now = time.monotonic()
            stage = ev.get("stage") or ""
            if stage != self._prog_stage or stage in ("done", "finalize"):
                self._prog_stage = stage
                self._prog_last = 0.0
            if now - self._prog_last < 0.12:
                return
            self._prog_last = now
            self.prog_q.put(("progress", ev))

        def worker() -> None:
            kw = {"url": url} if url else {}
            try:
                fr = self.store.load(force_refresh=True, offline=False,
                                     on_status=on_status,
                                     on_progress=on_progress, **kw)
            except IndexBuildCancelled:
                self.prog_q.put(("cancelled", None))
                return
            except CatalogError as exc:
                self.prog_q.put(("error", str(exc)))
                return
            except Exception as exc:          # 兜住，别让线程静默死
                log.exception("索引更新线程异常")
                self.prog_q.put(("error", str(exc)))
                return
            self.prog_q.put(("fetch", fr))

        self.prog_thread = threading.Thread(target=worker, daemon=True)
        self.prog_thread.start()

    def drain_progress(self) -> None:
        """把后台进度事件合入 self.prog。"""
        pj = self.prog
        while True:
            try:
                kind, payload = self.prog_q.get_nowait()
            except queue.Empty:
                return
            if pj is None:
                continue                     # 页面已关，丢弃
            if kind == "status":
                pj.step = str(payload)
            elif kind == "progress":
                self._apply_progress_event(pj, payload)
            elif kind == "fetch":
                self._finish_catalog_refresh(pj, payload)
            elif kind == "cancelled":
                pj.done = True
                pj.cancelled = True
                pj.ok = False
                pj.step = "已中断索引更新"
                # 就像 Esc 停模型下载一样：中断就把本次残留删干净，
                # 否则下次进度页会把上次没下完的几十 MB 当成已下。
                freed_msg = ""
                try:
                    n, freed = purge_catalog_partial(self.cfg)
                    if n:
                        freed_msg = f"，已清理残留 {human_size(freed)}"
                except Exception:
                    log.debug("清理 catalog 残留失败", exc_info=True)
                pj.message = ("已中断；索引未改动（临时库已丢弃"
                              + freed_msg + "）")
                self.status = pj.message
            elif kind == "error":
                pj.done = True
                pj.ok = False
                pj.step = "索引更新失败"
                # 失败也不留半截文件：下次重拉就行，
                # 否则那些残留会在下次被当成「已下好的字节」续上去。
                freemsg = ""
                try:
                    n, freed = purge_catalog_partial(self.cfg)
                    if n:
                        freemsg = f"（已清理残留 {human_size(freed)}）"
                except Exception:
                    log.debug("清理 catalog 残留失败", exc_info=True)
                pj.message = f"索引更新失败：{payload}{freemsg}"
                self.status = pj.message

    def _apply_progress_event(self, pj: ProgressJob, ev: dict) -> None:
        phase = ev.get("phase") or pj.phase
        pj.phase = phase
        if phase == "download":
            # 第 1 条：当前下载的 catalog.json（单项）
            pj.step = "正在拉取远程 catalog.json…"
            pj.cur_name = "当前下载"
            pj.cur_done = int(ev.get("done") or 0)
            pj.cur_total = int(ev.get("total") or 0)
            pj.cur_label = str(ev.get("label") or "catalog.json")
            # 第 2 条：整段（下载 + 解析）的总进度。
            # 两个阶段各自处理同一份 S 字节，所以总工作量 = 2S：
            # 下载阶段算 [0, S)，解析阶段接着算 [S, 2S)。
            # 分片下载（标签形如 "catalog.part-0001.json (1/3)"）不重置 span，
            # 否则每片都会把尺子重新量一遍。
            if pj.cur_total > 0 and "(" not in pj.cur_label:
                pj.span = pj.cur_total
            s_total = pj.span
            pj.tot_name = "总进度（下载→解析）"
            pj.tot_unit = ""
            if s_total > 0:
                pj.tot_done = min(pj.cur_done, s_total)
                pj.tot_total = 2 * s_total
                dpct = pj.tot_done * 100 // s_total
                pj.tot_note = f"下载 {dpct}% · 解析未开始"
            else:
                pj.tot_done = 0
                pj.tot_total = 0
                pj.tot_note = ""
        else:
            # 第 1 条：正在解析的那个模型（字节偏移 / 文件大小）
            pj.step = "正在解析并写入索引…"
            pj.cur_name = "当前解析的模型"
            pj.cur_label = str(ev.get("label") or "")
            size = int(ev.get("size") or 0)
            off = int(ev.get("offset") or 0)
            pj.cur_done = off
            pj.cur_total = size
            # 已知道路的总字节数（下载阶段设的）优先；从缓存直接解析时用当前 size
            if pj.span <= 0 and size > 0:
                pj.span = size
            s_total = pj.span or size
            # 第 2 条：下载已完成 = 走过 S，解析按字节偏移推进
            pj.tot_name = "总进度（下载→解析）"
            pj.tot_unit = ""
            if s_total > 0:
                prow = min(max(off, 0), s_total)
                pj.tot_done = s_total + prow
                pj.tot_total = 2 * s_total
                ppct = prow * 100 // s_total
                pj.tot_note = f"下载 100% · 解析 {ppct}%"
            else:
                pj.tot_done = 0
                pj.tot_total = 0
                pj.tot_note = ""

    def _finish_catalog_refresh(self, pj: ProgressJob, fr: FetchResult) -> None:
        self.fetch = fr
        self.library.names = index_for(fr.catalog)
        self.library.invalidate()
        self.fatal = ""
        self.rebuild()
        pj.done = True
        pj.ok = fr.origin == "remote"
        if fr.origin == "remote":
            pj.step = "索引已更新"
            self.status = f"索引已更新 · {fr.detail}"
        else:
            pj.step = "更新未成功"
            self.status = f"更新未成功，仍用{fr.origin_label} · {fr.detail}"
        pj.message = self.status

    def cancel_progress(self) -> None:
        """进度页按 Esc：中断后台任务。"""
        pj = self.prog
        if pj is None or pj.done:
            return
        pj.cancelled = True
        pj.step = "正在中断…"
        # 下载也走同一套取消：worker 在下一个 chunk 退出
        if pj.kind == "download" and self.job and not self.job.done:
            self.job.cancelled = True
            self.status = "正在中断下载…"
            self._abort_active()

    def refresh_catalog(self) -> None:
        """手动更新索引：强制联网拉取，失败时保留当前视图。

        由主循环在 pending_refresh 时调用（先重画再阻塞）。
        """
        if self.offline:
            self.status = "离线模式（--offline），未发起索引更新"
            return
        self.status = "正在更新索引…"
        try:
            fr = self.store.load(force_refresh=True, offline=False,
                                 on_status=self._on_status)
        except CatalogError as exc:
            self.status = f"索引更新失败：{exc}"
            return
        self.fetch = fr
        self.library.names = index_for(fr.catalog)
        self.library.invalidate()
        self.fatal = ""
        self.rebuild()
        if fr.origin == "remote":
            self.status = f"索引已更新 · {fr.detail}"
        else:
            # load() 拉取失败时会静默回落到旧缓存/种子，不算成功。
            self.status = f"更新未成功，仍用{fr.origin_label} · {fr.detail}"

    def _on_status(self, msg: str) -> None:
        self.status = msg

    def activate_setting(self) -> None:
        """执行设置页当前选中项。"""
        items = settings_items()
        if not (0 <= self.settings_cursor < len(items)):
            return
        kind, _label, arg = items[self.settings_cursor]
        if kind == "refresh":
            # 先进来源设置页（默认源 / 自定义链接），Enter 后才联网
            self.show_settings = False
            self.open_index_setup()
        elif kind == "download_source":
            self.open_download_source_pick()
        elif kind == "link":
            _ok, msg = open_url(arg)
            self.status = msg

    @property
    def catalog(self) -> Catalog:
        return self.fetch.catalog if self.fetch else Catalog()

    # ---------------------------------------------------------- 列表构建
    def rebuild(self) -> None:
        cat = self.catalog
        rows: list[Row] = []

        if self.level == LEVEL_FAMILIES:
            for fam in list_families(cat, self.filter):
                # IndexedFamily 有预聚合字段，不走 fam.models（会把上万模型全加载）
                n_models = getattr(fam, "model_count", None)
                if n_models is None:
                    n_models = len(fam.models)
                right = (f"{n_models} 模型  "
                         f"{fam.file_count} 文件  {human_size(fam.total_size)}")
                # 这个家族里出现了哪些能力类型（去重，最多 3 个标记）
                caps = getattr(fam, "caps", None)
                if caps is None:
                    tags = []
                    for m in fam.models:
                        mk = capability_mark(m.capability)
                        if mk not in tags:
                            tags.append(mk)
                else:
                    tags = []
                    for c in caps:
                        mk = capability_mark(c)
                        if mk not in tags:
                            tags.append(mk)
                label = fam.name + ("  " + "".join(tags[:3]) if tags else "")
                rows.append(Row(label, right, fam))

        elif self.level == LEVEL_MODELS:
            # 进入某个家族后：把家族名下推给 SQL，且只取一页
            if callable(getattr(cat, "select_models", None)):
                off = max(0, self.page) * MODEL_PAGE
                sums = cat.select_models(
                    self.filter, family_name=self.family or None,
                    limit=MODEL_PAGE + 1, offset=off)
                self.page_has_next = len(sums) > MODEL_PAGE
                pairs = [cat.pair(x) for x in sums[:MODEL_PAGE]]
                # 总数：无关键词时 COUNT 很便宜；带关键词会扫全表，不算
                cnt = getattr(cat, "count_models_matching", None)
                if cnt is not None and not self.filter.keyword:
                    self.page_total = cnt(self.filter,
                                         family_name=self.family or None)
                else:
                    self.page_total = None
            else:
                pairs = list_models(cat, self.filter)
                self.page_has_next = False
                self.page_total = len(pairs)
            for fam, m in pairs:
                if self.family and fam.name != self.family:
                    continue
                n_files = getattr(m, "file_count", None)
                if n_files is None:
                    n_files = len(m.files)
                n_quants = getattr(m, "quant_count", None)
                if n_quants is None:
                    n_quants = len(m.quant_labels())
                right = (f"{n_files} 文件  "
                         f"{n_quants} 量化  {human_size(m.total_size())}")
                # 能力标记 + 架构 + 开源度：窄屏也能一眼看出这模型干什么的
                prefix = f"[{capability_mark(m.capability)}] "
                at = arch_text(m.arch)
                if at:
                    prefix += f"{at} "
                om = openness_mark(m.openness)
                if om:
                    prefix += f"{om} "
                # 依赖：缺槽位 / 不能独立跑 → 加一个 ⚠（catalog 2026-12 新增）
                if dep_warning(m):
                    prefix += "⚠ "
                rows.append(Row(f"{prefix}{m.repo_id}", right, m))

        elif self.level == LEVEL_QUANTS:
            for label, files in model_quants(cat, self.repo, self.filter):
                size = sum(f.size for f in files)
                done, total = self.library.quant_status(self.repo, files)
                desc = short_desc(label)

                # 右列：体积 [+ 已下载进度]
                bits = [human_size(size)]
                if done:
                    bits.append(f"已下{done}/{total}")
                right = "  ".join(bits)

                # 标签列定宽，让描述纵向对齐；窄屏时描述由右列挤压自然截断
                tag = pad(label, QUANT_TAG_WIDTH)
                rows.append(Row(f"{tag}{desc}", right, (label, files)))

        elif self.level == LEVEL_FILES:
            hit = cat.find_model(self.repo)
            if hit:
                _, model = hit
                files = model.files_of_quant(self.quant)
                for f in files:
                    mark = "●" if self._key(self.repo, f.path) in self.marks else "○"
                    local = self.library.lookup(self.repo, f)

                    if local is None:
                        state = ""
                    elif local.is_complete:
                        state = "✓已下载"
                    else:
                        state = "⚠大小不同"

                    right = "  ".join(x for x in (human_size(f.size), state) if x)

                    name = f.file_name or f.path
                    if local is not None and local.is_complete:
                        name = f"{name}  [{local.label()}]"

                    rows.append(Row(f"{mark} {name}", right, f))

        self.rows = rows
        self.cursor = min(self.cursor, max(0, len(rows) - 1))
        if self.cursor < 0:
            self.cursor = 0

    @staticmethod
    def _key(repo: str, path: str) -> str:
        return f"{repo}|{path}"

    # ---------------------------------------------------------- 分页
    def next_page(self) -> bool:
        """模型层：下一页。"""
        if self.level != LEVEL_MODELS or not self.page_has_next:
            return False
        self.page += 1
        self.cursor = 0
        self.rebuild()
        return True

    def prev_page(self) -> bool:
        """模型层：上一页。"""
        if self.level != LEVEL_MODELS or self.page <= 0:
            return False
        self.page -= 1
        self.cursor = 0
        self.rebuild()
        return True

    # ---------------------------------------------------------- 面包屑
    def crumbs(self) -> list[str]:
        parts = ["全部模型"]
        if self.family:
            parts.append(self.family)
        if self.repo:
            parts.append(self.repo.split("/")[-1])
        if self.quant:
            parts.append(self.quant)
        if self.level == LEVEL_MODELS and (self.page > 0 or self.page_has_next):
            parts.append("第 %d 页" % (self.page + 1))
        if self.has_search_filter():
            parts.append("搜「%s」" % (self.filter.keyword or self.fam_kw))
        return parts

    # ---------------------------------------------------------- 导航
    def enter(self) -> None:
        if not self.rows:
            return
        row = self.rows[self.cursor]

        if self.level == LEVEL_FAMILIES:
            # label 现在带能力标记，真正的家族名从 payload 取
            self.family = getattr(row.payload, "name", row.label)
            self.level = LEVEL_MODELS
            self.cursor = 0
            self.page = 0
            self.rebuild()

        elif self.level == LEVEL_MODELS:
            self.repo = getattr(row.payload, "repo_id", row.label)
            self.level = LEVEL_QUANTS
            self.cursor = 0
            self.rebuild()

        elif self.level == LEVEL_QUANTS:
            # label 现在是「补空格的标签+描述」，量化名要从 payload 里取
            if isinstance(row.payload, tuple) and row.payload:
                self.quant = row.payload[0]
            else:
                self.quant = row.label
            self.level = LEVEL_FILES
            self.cursor = 0
            self.rebuild()

        elif self.level == LEVEL_FILES:
            # 不立即下载：先进下载设置页（默认源 / 自定义直链）
            self.open_download_setup()

    def has_search_filter(self) -> bool:
        """当前层是否挂着搜索过滤。

        只在真正被搜索影响的两层算：模型层看 filter.keyword、家族层看 fam_kw。
        量化/文件层里 keyword 不参与过滤（model_quants 忽略 keyword），
        那两层按背退就是普通返回上一层，不要拦。
        """
        if self.level == LEVEL_MODELS:
            return bool(self.filter.keyword)
        if self.level == LEVEL_FAMILIES:
            return bool(self.fam_kw)
        return False

    def clear_search(self) -> None:
        """清掉搜索过滤（保留能力/架构/开源度筛选）。"""
        self.filter.keyword = ""
        self.fam_kw = ""
        self.search_buf = ""
        self.page = 0
        self.cursor = 0
        self.rebuild()
        self.status = "已清除搜索过滤"

    def back(self) -> bool:
        """返回上一层。返回 False 表示已在顶层。

        有搜索过滤时，第一次按「返回」先清掉搜索（回未筛选的列表），
        再按一次才真的往上退一层 —— 否则搜索 → 进模型 → 退出来时
        还挂着筛选，再退就直接跳回家族页，而不是关掉搜索结果。
        """
        if self.has_search_filter():
            self.clear_search()
            return True
        if self.level == LEVEL_FILES:
            self.level = LEVEL_QUANTS
            self.quant = ""
            self.cursor = 0
            self.rebuild()
            return True
        if self.level == LEVEL_QUANTS:
            self.level = LEVEL_MODELS
            self.repo = ""
            self.cursor = 0
            self.rebuild()          # 保留 page：从哪页进去就回哪页
            return True
        if self.level == LEVEL_MODELS:
            self.level = LEVEL_FAMILIES
            self.family = ""
            self.cursor = 0
            self.page = 0
            self.rebuild()
            return True
        return False

    # ------------------------------------------------------ 索引来源设置页
    def open_index_setup(self) -> None:
        """r / 手动更新索引：先选来源（默认源 / 自定义链接），再联网。"""
        if self.prog_thread is not None and self.prog_thread.is_alive():
            self.status = "已有索引更新在进行中"
            return
        if self.offline:
            self.status = "离线模式（--offline），未发起索引更新"
            return
        self.idx_setup = True
        self.idx_sel = 0
        self.idx_url = ""
        self.status = "索引来源：Enter 开始，可改用自定义链接"

    def custom_index_hints(self) -> list[str]:
        """自定义索引链接可以填什么：镜像/官方两个 flavor 的 catalog.json。"""
        return [
            "可填：镜像 catalog catalog-YYYYMMDD（releases/latest/download/catalog.json）",
            "可填：官方 catalog-hf-YYYYMMDD 的 catalog.json（同路径名，标签带 -hf 后缀）",
        ]

    def close_index_setup(self) -> None:
        self.idx_setup = False
        self.idx_sel = 0
        self.idx_url = ""
        self.swallow = 1

    def start_index_refresh_from_setup(self) -> None:
        """设置页里按 Enter：校验选择后真正开始拉取。"""
        url = ""
        if self.idx_sel == 1:
            url = self.idx_url.strip()
            if not url:
                self.status = "自定义链接为空：输入链接，或切回「默认源」"
                return
            if not (url.startswith("http://") or url.startswith("https://")):
                self.status = "自定义链接必须以 http:// 或 https:// 开头"
                return
        self.close_index_setup()
        self.start_catalog_refresh(url=url)

    # ------------------------------------------------------ 下载设置页
    # ------------------------------------------------------ 下载源（设置页）
    def download_source_mode(self) -> str:
        """当前下载源模式：mirror / official / auto（config.download_base 空=自动）。"""
        b = str(getattr(self.cfg, "download_base", "") or "").strip()
        if not b:
            return "auto"
        return "official" if "huggingface" in b else (
            "mirror" if "hf-mirror" in b else b)

    def download_source_rows(self) -> list[tuple[str, str, str]]:
        """设置页「下载源」子菜单的三行：(key, 标签, 说明)。"""
        mode = self.download_source_mode()
        return [
            ("mirror", "镜像源",
             "https://hf-mirror.com" + ("  ← 当前" if mode == "mirror" else "")),
            ("official", "官方源",
             "https://huggingface.co" + ("  ← 当前" if mode == "official" else "")),
            ("auto", "自动",
             "跟随 catalog 的 endpoint，失败换另一个源重试"
             + ("  ← 当前" if mode == "auto" else "")),
        ]

    def open_download_source_pick(self) -> None:
        """设置页 Enter 在「下载源」项：打开三选一子菜单。"""
        self.dlsrc_rows = self.download_source_rows()
        cur = self.download_source_mode()
        self.dlsrc_cursor = 0
        for i, (k, _l, _d) in enumerate(self.dlsrc_rows):
            if k == cur:
                self.dlsrc_cursor = i
                break
        self.dlsrc_pick = True
        self.status = "下载源：↑↓选  Enter确定  Esc返回"

    def close_download_source_pick(self) -> None:
        self.dlsrc_pick = False
        self.dlsrc_rows = []
        self.dlsrc_cursor = 0
        self.swallow = 1

    def apply_download_source(self) -> None:
        """子菜单 Enter：把选中的源写进 config.toml，并立刻用在当前进程。"""
        if not self.dlsrc_rows:
            self.close_download_source_pick()
            return
        key, label, _desc = self.dlsrc_rows[self.dlsrc_cursor]
        url = ""
        for k, _n, u in DOWNLOAD_SOURCES:
            if k == key:
                url = u
                break
        ok = save_download_base(self.cfg.config_dir, url)
        self.cfg.download_base = url
        self.close_download_source_pick()
        eff = url or "自动（跟随 catalog 的 endpoint）"
        if ok:
            self.status = f"下载源已设为 {label}（{eff}）"
        else:
            self.status = f"下载源已设为 {label}，但写入 config.toml 失败（本次仍生效）"

    def download_base(self) -> str:
        """下载源：config.download_base → catalog.endpoint → hf-mirror。"""
        from .download import resolve_download_base
        return resolve_download_base(self.cfg, self.catalog)

    def custom_download_hints(self) -> list[str]:
        """下载设置页里「自定义直链」可以填什么。"""
        out = ["可填 HF 直链：<源>/<owner>/<repo>/resolve/main/<文件路径>",
               "  镜像 https://hf-mirror.com ／ 官方 https://huggingface.co"]
        if self.dl_targets:
            repo, f = self.dl_targets[0]
            out.append("例：%s/%s/resolve/main/%s"
                       % (self.download_base(), repo, f.path))
        return out

    def default_download_url(self, repo_id: str, f: CatalogFile) -> str:
        """默认直链：与 Downloader 的 base_url 一致。"""
        return download_url(repo_id, f.path, self.download_base())

    def open_download_setup(self) -> None:
        """文件层 Enter/单选 d 进入这里：选源之后才开始下载。"""
        if self.job and not self.job.done:
            self.status = "已有下载在进行中"
            return
        items = self.selected_files()
        if not items:
            self.status = "当前没有可下载的项（在文件层选择）"
            return
        pending = [(r, f) for r, f in items
                   if not self.library.is_downloaded(r, f)]
        if not pending:
            self.status = f"{len(items)} 个文件都已在本地，无需下载"
            return
        self.dl_targets = pending
        self.dl_sel = 0
        self.dl_url = ""
        self.dl_setup = True
        self.status = "下载设置：Enter 开始，可改用自定义直链"

    def close_download_setup(self) -> None:
        self.dl_setup = False
        self.dl_targets = []
        self.dl_url = ""
        self.dl_sel = 0
        self.swallow = 1

    def start_download_from_setup(self) -> None:
        """设置页里按 Enter：校验选择后真正开始下载。"""
        if not self.dl_targets:
            self.close_download_setup()
            return
        url = ""
        if self.dl_sel == 1:
            url = self.dl_url.strip()
            if not url:
                self.status = ("自定义链接为空：输入直链，或切回「默认源」")
                return
            if not (url.startswith("http://") or url.startswith("https://")):
                self.status = "自定义链接必须以 http:// 或 https:// 开头"
                return
            if len(self.dl_targets) > 1:
                self.status = "自定义链接只能用于单文件（当前是批量多选）"
                return
        targets = list(self.dl_targets)
        self.close_download_setup()
        self.download_current(url=url, override=targets)

    # ------------------------------------------------------ 依赖补全
    def _deps_for_current(self):
        """当前模型（量化层用 self.repo）的候选补全包。"""
        repo = self.repo or self.deps_repo
        if not repo:
            return None, []
        hit = self.catalog.find_model(repo)
        if not hit:
            return None, []
        _, model = hit
        if not getattr(model, "deps_known", False):
            return model, []
        from . import depends
        groups = depends.candidates(self.catalog, self.cfg, model, limit=3)
        rows = []
        for slot, cands in groups:
            for r in cands:
                for f in depends.pick_files(r["files"], 2):
                    rows.append((slot, r["repo_id"], f, model))
        return model, rows

    def open_deps_setup(self) -> None:
        """依赖补全页：模型缺 vae/text_encoder/mmproj 时列出候选。"""
        if self.job and not self.job.done:
            self.status = "已有下载在进行中"
            return
        if self.level not in (LEVEL_QUANTS, LEVEL_FILES):
            self.status = "在模型/量化层才能看依赖补全"
            return
        self.deps_repo = self.repo
        model, rows = self._deps_for_current()
        if model is None:
            self.status = "没有当前模型"
            return
        if not getattr(model, "deps_known", False):
            self.status = "这份 catalog 没有依赖信息"
            return
        if not model.missing_slots():
            self.status = "这个模型不缺依赖"
            return
        if not rows:
            self.status = "依赖索引里没找到候选（缺 %s）" % "+".join(model.missing_slots())
            return
        self.deps_rows = rows
        self.deps_cursor = 0
        self.deps_setup = True
        self.status = "依赖补全：选择候选文件，Enter 下载"

    def close_deps_setup(self) -> None:
        self.deps_setup = False
        self.deps_rows = []
        self.deps_cursor = 0
        self.deps_repo = ""
        self.swallow = 1

    def start_deps_download(self) -> None:
        """依赖补全页按 Enter：下载选中的候选文件。"""
        if not self.deps_rows:
            self.close_deps_setup()
            return
        cur = max(0, min(self.deps_cursor, len(self.deps_rows) - 1))
        slot, repo, f, _model = self.deps_rows[cur]
        items = [(repo, f)]
        self.close_deps_setup()
        self.download_current(override=items)

    # ---------------------------------------------------------- 下载
    def selected_files(self) -> list[tuple[str, CatalogFile]]:
        if self.marks and self.repo:
            hit = self.catalog.find_model(self.repo)
            if not hit:
                return []
            _, model = hit
            out = []
            for f in model.files:
                if self._key(self.repo, f.path) in self.marks:
                    out.append((self.repo, f))
            return out
        if self.level == LEVEL_FILES and self.rows:
            row = self.rows[self.cursor]
            if isinstance(row.payload, CatalogFile):
                return [(self.repo, row.payload)]
        return []

    def download_current(self, *, url: str = "",
                         override: list[tuple[str, CatalogFile]] | None = None) -> None:
        if self.job and not self.job.done:
            self.status = "已有下载在进行中"
            return
        items = list(override) if override else self.selected_files()
        if not items:
            self.status = "当前没有可下载的项（在文件层选择）"
            return

        # 全部已在本地 → 不排队，直接告诉用户
        pending = [(r, f) for r, f in items
                   if not self.library.is_downloaded(r, f)]
        if not pending:
            self.status = f"{len(items)} 个文件都已在本地，无需下载"
            return
        skipped = len(items) - len(pending)
        items = pending

        self.job = DownloadJob(items=items, custom_url=url)
        self.job.tasks = [DownloadTask(repo_id=r, file=f) for r, f in items]

        # 进入独立进度页：当前文件 / 总进度 两条进度条
        pj = self.open_progress("download", f"正在下载 {len(items)} 个文件")
        _d, _t = self.job.total_bytes()
        pj.tot_done, pj.tot_total = _d, _t
        note = f"开始下载 {len(items)} 个文件"
        if url:
            note += "（自定义直链）"
        if skipped:
            note += f"（跳过 {skipped} 个已存在）"
        self.status = note

        self.job_thread = threading.Thread(target=self._worker, args=(self.job,),
                                           daemon=True)
        self.job_thread.start()

    def _sync_download_progress(self) -> None:
        """把 DownloadJob 的状态投影到独立进度页的两条进度条上。"""
        pj = self.prog
        job = self.job
        if pj is None or job is None or pj.kind != "download":
            return
        pj.phase = "download"
        n = len(job.tasks)
        cur = job.current
        task = job.tasks[cur] if 0 <= cur < n else None
        if task is not None:
            pj.cur_name = f"当前文件 [{cur + 1}/{n}]"
            pj.cur_label = task.display_name
            pj.cur_done = task.bytes_done
            pj.cur_total = task.bytes_total or task.file.size or 0
            pj.cur_speed = task.speed_bps
            pj.step = task.detail or "下载中…"
        done, total = job.total_bytes()
        pj.tot_done, pj.tot_total = done, total
        pj.tot_name = f"总进度（共 {n} 个文件）"
        pj.tot_unit = ""
        pj.tot_note = ""
        if job.done:
            pj.done = True
            pj.cancelled = job.cancelled
            pj.ok = not job.error and not job.cancelled
            pj.step = self._job_summary()
            pj.message = pj.step

    def _worker(self, job: DownloadJob) -> None:
        dl = Downloader(self.cfg, names=self.library.names,
                       base_url=self.download_base())
        # 供 request_cancel / cancel_progress 立即掐断在途连接
        self._active_dl = dl

        def on_progress(task: DownloadTask) -> None:
            self.job_q.put(("progress", task))

        try:
            for i, (repo, f) in enumerate(job.items):
                if job.cancelled:
                    break
                job.current = i
                task = dl.fetch(repo, f, progress=on_progress,
                                cancel=lambda: job.cancelled,
                                url=job.custom_url or None)
                job.tasks[i] = task
                self.job_q.put(("task_done", task))
        except Exception as exc:  # 兜住，避免线程静默死掉
            log.exception("下载线程异常")
            job.error = str(exc)
        finally:
            job.done = True
            self.job_q.put(("job_done", None))

    def drain_queue(self) -> None:
        while True:
            try:
                kind, payload = self.job_q.get_nowait()
            except queue.Empty:
                return
            if kind == "progress" and self.job:
                idx = self.job.current
                if 0 <= idx < len(self.job.tasks):
                    self.job.tasks[idx] = payload
                self._sync_download_progress()
            elif kind == "job_done" and self.job:
                # 下载完可能新增了文件，让本地索引下次重建
                self.library.invalidate()
                self.rebuild()
                self.status = self._job_summary()

                # 有被取消的任务 → 主动弹清理确认，
                # 不能等用户按键才问，否则界面就卡在「下载结束」不动了
                self._sync_download_progress()

                if any(t.status == STATUS_CANCELLED for t in self.job.tasks):
                    self.auto_purge_cancelled()

    def _job_summary(self) -> str:
        if not self.job:
            return ""
        tasks = self.job.tasks

        # 四种状态分开统计。漏掉 cancelled 会导致「成功 0，失败 0」这种
        # 什么都不显示的结果 —— 用户看不出到底发生了什么。
        ok = sum(1 for t in tasks if t.status in (STATUS_VERIFIED, STATUS_SKIPPED))
        cancel = sum(1 for t in tasks if t.status == STATUS_CANCELLED)
        fail = sum(1 for t in tasks if t.status == STATUS_FAILED)
        pending = sum(1 for t in tasks if t.status == STATUS_PENDING)

        if self.job.error:
            return f"下载线程出错：{self.job.error}"

        bits = [f"成功 {ok}"]
        if cancel:
            bits.append(f"已取消 {cancel}")
        if fail:
            bits.append(f"失败 {fail}")
        if pending:
            bits.append(f"未开始 {pending}")
        bits.append(f"共 {len(tasks)}")

        prefix = "下载已中断：" if cancel else "下载结束："
        return prefix + "，".join(bits)

    # ---------------------------------------------------------- 取消
    def request_cancel(self) -> None:
        """请求中断当前下载。worker 会在下一个 chunk 检查到并退出。"""
        if not self.job or self.job.done:
            self.status = "当前没有进行中的下载"
            return
        self.job.cancelled = True
        self.status = "正在中断下载…"
        # 立刻掐断 TCP：慢速链路下不掐就得等到当前块读完
        self._abort_active()

    def _abort_active(self) -> None:
        """立即掐断在途下载连接（Esc 不再等慢速网络把块读完）。"""
        dl = self._active_dl
        if dl is None:
            return
        try:
            n = dl.abort()
            if n:
                log.info("已掐断 %d 个在途连接", n)
        except Exception:
            log.debug("abort 失败", exc_info=True)

    def auto_purge_cancelled(self) -> None:
        """用户主动按 Esc 取消：立即删掉本次所有残留，不再二次询问。

        理由：会按 Esc 的人就是因为速度太慢想立刻止损，
        再弹一个「删不删」只是多一道阻断，且残留本来就该清掉。
        注意：只清 canceled 的任务，已 successful 的不动。
        """
        if not self.job:
            return
        self.cancelled_tasks = [t for t in self.job.tasks
                                if t.status == STATUS_CANCELLED]
        if not self.cancelled_tasks:
            return
        self.do_purge(True)

    def ask_purge(self) -> None:
        """保留的旧入口：现在等同于自动清理（不弹确认）。"""
        self.auto_purge_cancelled()

    def do_purge(self, delete: bool) -> None:
        """按用户选择删除或保留 .part。"""
        from .download import purge_partial

        if not delete:
            self.confirm_purge = False
            self.status = "已保留 .part，下次可续传"
            self.cancelled_tasks = []
            return

        removed = 0
        freed = 0
        for t in self.cancelled_tasks:
            ok, msg = purge_partial(self.cfg, t.repo_id, t.file)
            if ok:
                removed += 1
                freed += t.bytes_done
            log.info("清理 %s：%s", t.file.file_name, msg)

        self.confirm_purge = False
        self.cancelled_tasks = []
        self.library.invalidate()
        if removed:
            self.status = (f"已中断并删除 {removed} 个残留"
                           f"（释放 {human_size(freed)}）")
        else:
            self.status = "已中断下载（没有需要清理的残留）"

    # ------------------------------------------------------ 分类筛选
    def open_picker(self, kind: str) -> None:
        """打开分类筛选菜单。kind = capability / arch / openness。"""
        from .query import (arch_counts, capability_counts, openness_counts)
        cat = self.catalog
        rows: list[tuple[str, str, str]] = []
        if kind == "capability":
            for key, count, _dl in capability_counts(cat):
                rows.append((key, capability_label(key),
                             f"{capability_desc(key)}  ({count})"))
        elif kind == "arch":
            for key, count in sorted(arch_counts(cat), key=lambda r: -r[1]):
                rows.append((key, arch_label(key), f"{arch_desc(key)}  ({count})"))
        elif kind == "openness":
            for key, count in sorted(openness_counts(cat), key=lambda r: -r[1]):
                rows.append((key, openness_label(key), f"{openness_desc(key)}  ({count})"))
        if not rows:
            self.status = "该分类维度没有数据（catalog 旧版缺少该字段）"
            return
        # 首项永远是「全部」
        rows.insert(0, ("", "全部", "清除该维度筛选"))
        self.picking = True
        self.pick_kind = kind
        self.pick_rows = rows
        self.pick_cursor = 0

    def apply_pick(self) -> None:
        """确认菜单选择，写进 filter。"""
        if not self.pick_rows:
            self.picking = False
            return
        key = self.pick_rows[self.pick_cursor][0]
        if self.pick_kind == "capability":
            self.filter.capability = key
        elif self.pick_kind == "arch":
            self.filter.arch = key
        elif self.pick_kind == "openness":
            self.filter.openness = key
        self.picking = False
        self.swallow = 1
        self.cursor = 0
        self.page = 0
        self.rebuild()
        if key:
            self.status = f"已按 {self.pick_kind} = {key} 筛选 → {len(self.rows)} 项"
        else:
            self.status = f"已清除 {self.pick_kind} 筛选 → {len(self.rows)} 项"

    # ---------------------------------------------------------- 搜索
    def apply_search(self) -> None:
        kw = self.search_buf.strip()
        # 保留已有的分类条件，只改 keyword——否则一搜索就把能力筛选丢了
        keep = dict(capability=self.filter.capability, arch=self.filter.arch,
                    openness=self.filter.openness)
        if self.level == LEVEL_FAMILIES:
            self.filter = Filter(keyword="", **keep)
            # 家族层不用 keyword，改用本身名字过滤：直接过滤 rows
            self.fam_kw = kw
        else:
            self.filter = Filter(keyword=kw, **keep)
            self.fam_kw = ""
        self.page = 0
        self.rebuild()
        if self.level == LEVEL_FAMILIES and kw:
            self.rows = [r for r in self.rows if kw.lower() in r.label.lower()]
            self.cursor = 0
        self.status = f"过滤「{kw}」→ {len(self.rows)} 项" if kw else "已清除过滤"


# ------------------------------------------------------------------ 渲染
def _add(stdscr: curses.window, y: int, x: int, text: str, maxw: int,
         attr: int = 0) -> None:
    """安全写入。

    两个坑（都踩过）：
      1. curses 在「最后一行的最后一列」写入会返回 ERR（终端自动换行机制），
         所以所有贴边绘制都留 1 列，并忽略 ERR 而不是让整帧崩掉。
      2. `addnstr(y, x, s, n)` 的 n 在 UTF-8 终端里按 **字节** 计，不是宽度：
         `█` 占 3 字节、中文占 3 字节，传 maxw 会在第 maxw/3 个字符处
         被硬切开（进度条只剩 1/3 就是这么来的）。
         因此这里先按显示宽度截断，再把 n 给成字节长度，让 curses 不再截。
    """
    if maxw <= 0 or not text:
        return
    if text_width(text) > maxw:
        text = truncate(text, maxw)
    try:
        stdscr.addnstr(y, x, text, len(text.encode("utf-8")), attr)
    except curses.error:
        pass


def draw(stdscr: curses.window, app: App) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < 8 or w < 24:
        _draw_too_small(stdscr, h, w)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if app.prog is not None:
        _draw_progress(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if getattr(app, "idx_setup", False):
        _draw_index_setup(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if getattr(app, "dl_setup", False):
        _draw_download_setup(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if app.confirm_purge:
        _draw_confirm_purge(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if getattr(app, "deps_setup", False):
        _draw_deps_setup(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if getattr(app, "picking", False):
        _draw_picker(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if getattr(app, "dlsrc_pick", False):
        _draw_dlsrc_pick(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if getattr(app, "show_settings", False):
        _draw_settings(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if app.show_help:
        _draw_help(stdscr, h, w)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if app.busy_text:
        _draw_busy(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    if app.fatal:
        _draw_fatal(stdscr, h, w, app)
        try:
            stdscr.refresh()
        except curses.error:
            pass
        return

    # 右边留 1 列，规避最后一列写入 ERR
    usable = w - 1
    top = 0

    # ---- 第 1 行：标题 + 面包屑 ----
    title = f"ggufmm · {app.level}"
    crumb = breadcrumb(app.crumbs(), max(0, usable - text_width(title) - 4))
    _add(stdscr, top, 0, two_col(title, crumb, usable), usable, curses.A_BOLD)
    top += 1

    # ---- 第 2 行：分隔线 ----
    _add(stdscr, top, 0, "─" * usable, usable, curses.A_DIM)
    top += 1

    # ---- 主体 ----
    footer_lines = 3 if app.job else 2
    body_h = max(0, h - top - footer_lines)

    if not app.rows:
        hint = "（空）"
        if app.level == LEVEL_FILES:
            hint = "（该量化下没有文件）"
        elif app.level == LEVEL_QUANTS:
            hint = "（该模型没有可用量化）"
        _add(stdscr, top + 1, 2, hint, max(0, usable - 2), curses.A_DIM)
    else:
        _draw_rows(stdscr, top, body_h, usable, app)

    top += body_h

    # ---- 下载视图 ----
    if app.job:
        top = _draw_job(stdscr, top, usable, app, h)

    # ---- 状态行 ----
    if top < h - 1:
        info = f"缓存 {app.cfg.cache_ttl_days:g}天"
        if app.fetch:
            info = f"{app.fetch.origin_label} · " + info
        if app.level == LEVEL_MODELS and (app.page > 0 or app.page_has_next):
            total = (f" / 共 {app.page_total} 个模型" if app.page_total
                     else " / …, ]下一页")
            info = f"第 {app.page + 1} 页{total} · " + info
        _add(stdscr, top, 0, two_col(app.status, info, usable), usable, curses.A_DIM)
        top += 1

    # ---- 搜索输入框 / 快捷键行 ----
    if top < h:
        if app.searching:
            caret = "_" if (app.tick // 4) % 2 == 0 else " "
            bar = " / " + app.search_buf + caret
            _add(stdscr, top, 0, pad(truncate(bar, usable), usable),
                 usable, curses.A_REVERSE | curses.A_BOLD)
        else:
            keys = _key_hint(app)
            _add(stdscr, top, 0, pad(keys, usable), usable, curses.A_REVERSE)

    try:
        stdscr.refresh()
    except curses.error:
        pass


def dep_warning(model) -> str:
    """依赖警告文案：缺槽位 / 不能独立运行。没信息（旧 catalog）返回空串。"""
    try:
        if not getattr(model, "deps_known", False):
            return ""
        miss = model.missing_slots()
        if miss:
            return "缺 " + "+".join(miss)
        if not model.standalone:
            if model.component_only:
                return "组件（需配主模型）"
            bm = model.base_model()
            if bm.get("repo_id"):
                return f"需配主模型 {bm.get('repo_id')}"
            return "不能独立运行"
    except Exception:
        return ""
    return ""


def _key_hint(app: App) -> str:
    if app.job and not app.job.done:
        return " 下载中…  Esc 立即中断并清理本次残留"
    if app.level == LEVEL_FILES:
        return " Enter下载设置 ←返回 Space标记 a全选 /搜索 s设置 ?帮助 q退出"
    tail = " f筛选 /搜索 d下载 s设置 ?帮助 q退出"
    if app.filter.capability or app.filter.arch or app.filter.openness:
        bits = []
        if app.filter.capability:
            bits.append(capability_label(app.filter.capability))
        if app.filter.arch:
            bits.append(arch_label(app.filter.arch))
        if app.filter.openness:
            bits.append(openness_label(app.filter.openness))
        return f" 筛选中[{'/'.join(bits)}] F清除" + tail
    if app.level == LEVEL_MODELS and (app.page > 0 or app.page_has_next):
        return " Enter进入 [ ]翻页 ←返回" + tail
    return " Enter进入 ←返回 ↑↓移动" + tail


def _draw_rows(stdscr: curses.window, top: int, body_h: int, w: int, app: App) -> None:
    total = len(app.rows)

    # 滚动窗口
    if app.cursor < app.offset:
        app.offset = app.cursor
    elif app.cursor >= app.offset + body_h:
        app.offset = app.cursor - body_h + 1
    app.offset = max(0, min(app.offset, max(0, total - body_h)))

    for i in range(body_h):
        idx = app.offset + i
        if idx >= total:
            break
        row = app.rows[idx]
        selected = (idx == app.cursor)

        label = row.label
        avail = w - text_width(row.right) - 3
        if avail < 6:
            line = truncate(label, w)
        else:
            line = pad(truncate(label, avail), avail) + "  " + row.right
            line = truncate(line, w)

        attr = curses.A_REVERSE if selected else curses.A_NORMAL
        _add(stdscr, top + i, 0, pad(line, w), w, attr)

    # 滚动条（画在最右列 = w，调用方已把 w 设为 usable）
    if total > body_h and body_h > 1:
        thumb_h = max(1, int(body_h * body_h / total))
        max_off = max(1, total - body_h)
        thumb_top = int((body_h - thumb_h) * app.offset / max_off)
        for i in range(body_h):
            if thumb_top <= i < thumb_top + thumb_h:
                _add(stdscr, top + i, w - 1, "█", 1, curses.A_DIM)


def _draw_job(stdscr: curses.window, top: int, w: int, app: App, h: int) -> int:
    job = app.job
    if job is None:
        return top

    _add(stdscr, top, 0, "─" * w, w, curses.A_DIM)
    top += 1

    if top >= h:
        return top

    if job.done:
        _add(stdscr, top, 0, pad(truncate(app._job_summary(), w), w), w, curses.A_BOLD)
        return top + 1

    cur = job.current
    total_n = len(job.tasks)
    task = job.tasks[cur] if 0 <= cur < total_n else None

    if task is None:
        _add(stdscr, top, 0, "准备中…", w, curses.A_DIM)
        return top + 1

    ratio = task.progress_ratio()
    pct = int(ratio * 100)
    spin = spinner(app.tick)

    line1 = f"{spin} [{cur+1}/{total_n}] {truncate(task.display_name, max(10, w - 20))}"
    _add(stdscr, top, 0, pad(line1, w), w, curses.A_BOLD)
    top += 1

    if top >= h:
        return top

    bar_w = max(8, min(w - 34, 40))
    speed = human_speed(task.speed_bps)
    detail = (f"{bar(ratio, bar_w)} {pct:3d}%  "
              f"{human_size(task.bytes_done)}/{human_size(task.bytes_total)}  {speed}")
    _add(stdscr, top, 0, truncate(detail, w), w, curses.A_NORMAL)

    return top + 1


def _draw_confirm_purge(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """下载被取消后，询问是否删除残留。"""
    usable = w - 1
    total = sum(t.bytes_done for t in app.cancelled_tasks)
    n = len(app.cancelled_tasks)

    _add(stdscr, 0, 0, pad("下载已中断", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)
    lines = [
        "",
        f"  已取消 {n} 个文件，残留约 {human_size(total)}",
        "",
        "  删除残留？",
        f"    [y] 删除，释放 {human_size(total)} 空间",
        "    [n] 保留，下次续传（推荐）",
        "",
        f"  位置：{app.cfg.incoming_dir}",
    ]
    for i, line in enumerate(lines, start=2):
        if i >= h - 1:
            break
        _add(stdscr, i, 0, truncate(line, usable), usable)
    _add(stdscr, h - 1, 0, pad(" y删除  n/Esc保留", usable), usable,
         curses.A_REVERSE)


def _draw_index_setup(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """索引来源设置页：先选来源，再拉取 catalog。"""
    usable = w - 1

    _add(stdscr, 0, 0, pad("索引来源", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)

    y = 2
    if y < h - 2:
        _add(stdscr, y, 0, truncate("更新 catalog.json（索引）", usable),
             usable, curses.A_BOLD)
        y += 1
    y += 1

    default_url = str(app.cfg.catalog_url or "")
    options = [
        ("默认源", default_url or "（无）"),
        ("自定义链接", app.idx_url or "（尚未输入，选中后用键盘输入）"),
    ]
    for i, (label, val) in enumerate(options):
        if y >= h - 3:
            break
        selected = (i == app.idx_sel)
        mark = ">> " if selected else "   "
        left = mark + label
        avail = max(4, usable - text_width(left) - 3)
        line = two_col(left, truncate(val, avail), usable)
        _add(stdscr, y, 0, pad(line, usable), usable,
             curses.A_REVERSE if selected else curses.A_NORMAL)
        y += 1

    if app.idx_sel == 1:
        y += 1
        if y < h - 2:
            _add(stdscr, y, 2, "链接：", usable - 2, curses.A_BOLD)
            y += 1
        if y < h - 2:
            cursor = "_" if (app.tick // 4) % 2 == 0 else " "
            _add(stdscr, y, 4, truncate(app.idx_url + cursor, max(4, usable - 6)),
                 max(4, usable - 6), curses.A_UNDERLINE)
            y += 1
        if y < h - 2:
            tip = "支持 http/https；指向 catalog.json 或其等价 json"
            _add(stdscr, y, 2, truncate(tip, usable - 2), usable - 2, curses.A_DIM)
            y += 1
        for link in app.custom_index_hints():
            if y >= h - 2:
                break
            _add(stdscr, y, 4, truncate(link, usable - 4), usable - 4,
                 curses.A_DIM)
            y += 1

    if app.status and y < h - 1:
        _add(stdscr, h - 2, 0, pad(truncate(app.status, usable), usable),
             usable, curses.A_DIM)

    keys = " ↑↓选择  Enter开始  Esc返回"
    if app.idx_sel == 1:
        keys = " 输入链接  Backspace删除  Enter开始  Esc返回"
    _add(stdscr, h - 1, 0, pad(keys, usable), usable, curses.A_REVERSE)


def _draw_download_setup(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """下载设置页：先选源，再下载。"""
    usable = w - 1
    targets = app.dl_targets
    n = len(targets)

    _add(stdscr, 0, 0, pad("下载设置", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)

    y = 2
    head = "待下载 %d 个文件" % n
    if n == 1:
        _repo, f = targets[0]
        head = "待下载：%s  (%s)" % (f.file_name or f.path, human_size(f.size))
    if y < h - 2:
        _add(stdscr, y, 0, truncate(head, usable), usable, curses.A_BOLD)
        y += 1
    if n > 1 and y < h - 2:
        sub = "%s 等 %d 个文件" % (targets[0][0], n)
        _add(stdscr, y, 2, truncate(sub, usable - 2), usable - 2, curses.A_DIM)
        y += 1
    y += 1

    default_url = ""
    if targets:
        default_url = app.default_download_url(*targets[0])

    options = [
        ("默认源", default_url or "（无）"),
        ("自定义直链", app.dl_url or "（尚未输入，选中后用键盘输入）"),
    ]
    for i, (label, val) in enumerate(options):
        if y >= h - 3:
            break
        selected = (i == app.dl_sel)
        mark = ">> " if selected else "   "
        left = mark + label
        avail = max(4, usable - text_width(left) - 3)
        line = two_col(left, truncate(val, avail), usable)
        _add(stdscr, y, 0, pad(line, usable), usable,
             curses.A_REVERSE if selected else curses.A_NORMAL)
        y += 1

    if app.dl_sel == 1:
        y += 1
        if y < h - 2:
            _add(stdscr, y, 2, "直链：", usable - 2, curses.A_BOLD)
            y += 1
        if y < h - 2:
            cursor = "_" if (app.tick // 4) % 2 == 0 else " "
            _add(stdscr, y, 4, truncate(app.dl_url + cursor, max(4, usable - 6)),
                 max(4, usable - 6), curses.A_UNDERLINE)
            y += 1
        if y < h - 2:
            tip = ("支持 http/https 直链；不比对清单体积与 sha256，"
                   "仍校验 GGUF 文件头")
            _add(stdscr, y, 2, truncate(tip, usable - 2), usable - 2, curses.A_DIM)
            y += 1
        for hint in app.custom_download_hints():
            if y >= h - 2:
                break
            _add(stdscr, y, 4, truncate(hint, usable - 4), usable - 4,
                 curses.A_DIM)
            y += 1

    if app.status and y < h - 1:
        _add(stdscr, h - 2, 0, pad(truncate(app.status, usable), usable),
             usable, curses.A_DIM)

    keys = " ↑↓选择  Enter开始  Esc返回"
    if app.dl_sel == 1:
        keys = " 输入直链  Backspace删除  Enter开始  Esc返回"
    _add(stdscr, h - 1, 0, pad(keys, usable), usable, curses.A_REVERSE)


def _draw_progress(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """独立进度页：第 1 条当前项、第 2 条总进度。

    布局（h>=12 才有完整版，窄屏只画两条进度条）：
      y0   标题（反白）
      y2   阶段说明 + 已用时间
      y4   当前项名称
      y5   ████░░░░  xx%   已/总  速度
      y7   总进度名称
      y8   ████░░░░  xx%   已/总
      ...  结果提示（完成后）
      h-1  按键提示（反白）
    """
    pj = app.prog
    if pj is None:
        return
    usable = w - 1
    spin = spinner(app.tick)

    head = pj.title + ("  ·  {}".format(spin) if not pj.done else "")
    _add(stdscr, 0, 0, pad(head, usable), usable, curses.A_BOLD | curses.A_REVERSE)

    y = 2
    if h <= 8:
        # 极窄：只保证两条进度条
        y = 1
    if y < h - 1:
        el = int(pj.elapsed())
        stamp = f"{el // 60:d}:{el % 60:02d}" if el >= 60 else f"{el}s"
        _add(stdscr, y, 0, two_col(pj.step or "", f"已用 {stamp}", usable),
             usable, curses.A_DIM)
        y += 1

    bar_w = max(10, min(usable - 30, 46))

    # ---- 第 1 条：当前项 ----
    for _ in range(1):
        y += 1
        if y >= h - 1:
            break
        label = pj.cur_name
        if pj.cur_label:
            label = f"{label}：{pj.cur_label}"
        _add(stdscr, y, 0, truncate(label, usable), usable, curses.A_BOLD)
        y += 1
        if y >= h - 1:
            break
        r1 = pj.cur_ratio()
        if pj.cur_total <= 0:
            detail1 = f"{bar(0.0, bar_w)}   --  等待数据"
        elif pj.tot_unit:
            detail1 = (f"{bar(r1, bar_w)} {int(r1 * 100):3d}%  "
                       f"{human_size(pj.cur_done)}/{human_size(pj.cur_total)}")
        else:
            sp = f"  {human_speed(pj.cur_speed)}" if pj.cur_speed else ""
            detail1 = (f"{bar(r1, bar_w)} {int(r1 * 100):3d}%  "
                       f"{human_size(pj.cur_done)}/{human_size(pj.cur_total)}{sp}")
        _add(stdscr, y, 0, truncate(detail1, usable), usable)

    # ---- 第 2 条：总进度 ----
    y += 2
    if y < h - 1:
        _add(stdscr, y, 0, truncate(pj.tot_name or "总进度", usable), usable,
             curses.A_BOLD)
        y += 1
    if y < h - 1:
        r2 = pj.tot_ratio()
        if pj.tot_total <= 0:
            detail2 = f"{bar(0.0, bar_w)}   --  等待数据"
        elif pj.tot_note:
            detail2 = (f"{bar(r2, bar_w)} {int(r2 * 100):3d}%  "
                       f"{pj.tot_note}")
        elif pj.tot_unit:
            detail2 = (f"{bar(r2, bar_w)} {int(r2 * 100):3d}%  "
                       f"{pj.tot_done} / {pj.tot_total} {pj.tot_unit}")
        else:
            detail2 = (f"{bar(r2, bar_w)} {int(r2 * 100):3d}%  "
                       f"{human_size(pj.tot_done)}/{human_size(pj.tot_total)}")
        _add(stdscr, y, 0, truncate(detail2, usable), usable)
        y += 1

    # ---- 结果 / 说明 ----
    if pj.done and pj.message and y + 1 < h - 1:
        y += 1
        attr = curses.A_BOLD if pj.ok else curses.A_NORMAL
        _add(stdscr, y, 0, truncate(pj.message, usable), usable, attr)

    # ---- 底栏 ----
    if pj.done:
        keys = " 按任意键返回"
    elif pj.cancelled:
        keys = " 正在中断…（等待当前块结束）"
    else:
        keys = " Esc 立即中断并清理残留"
    _add(stdscr, h - 1, 0, pad(keys, usable), usable, curses.A_REVERSE)


def _draw_busy(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """阻塞操作（搜索/筛选）前的“稍等”页——不然按下去像没反应。"""
    usable = w - 1
    _add(stdscr, 0, 0, pad("ggufmm · 处理中", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)
    _add(stdscr, max(2, h // 2 - 1), 2,
         truncate("  " + (app.busy_text or "正在筛选…"), usable - 4),
         usable - 4, curses.A_BOLD)
    _add(stdscr, h - 1, 0, pad(" 请稍等…", usable), usable, curses.A_REVERSE)


def _draw_deps_setup(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """依赖补全页：模型缺槽位时列出候选补全文件。"""
    usable = w - 1
    _add(stdscr, 0, 0, pad("依赖补全 · %s" % app.deps_repo, usable), usable,
         curses.A_BOLD | curses.A_REVERSE)
    rows = app.deps_rows
    if not rows:
        _add(stdscr, 2, 2, "（没有候选）", usable - 2, curses.A_DIM)
    body_h = max(1, h - 4)
    cur = getattr(app, "deps_cursor", 0)
    start = 0
    if cur >= body_h:
        start = cur - body_h + 1
    for i in range(body_h):
        idx = start + i
        if idx >= len(rows):
            break
        slot, repo, f, _model = rows[idx]
        name = f.file_name or f.path
        right = human_size(f.size)
        mark = "» " if idx == cur else "  "
        left = "%-11s %s" % (slot, name)
        line = "%s%s  %s  %s" % (mark, left, repo.split("/")[0], right)
        attr = curses.A_REVERSE if idx == cur else 0
        _add(stdscr, 2 + i, 0, pad(truncate(line, usable), usable), usable, attr)
    _add(stdscr, h - 1, 0, pad(" ↑↓选择  Enter下载  Esc返回", usable), usable,
         curses.A_REVERSE)


def _draw_picker(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """分类筛选菜单。"""
    usable = w - 1
    titles = {"capability": "按能力类型筛选", "arch": "按推理架构筛选",
              "openness": "按开源透明度筛选"}
    _add(stdscr, 0, 0, pad(titles.get(app.pick_kind, "筛选"), usable), usable,
         curses.A_BOLD | curses.A_REVERSE)

    body_h = max(1, h - 3)
    start = 0
    cur = getattr(app, "pick_cursor", 0)
    if cur >= body_h:
        start = cur - body_h + 1

    for i in range(body_h):
        idx = start + i
        if idx >= len(app.pick_rows):
            break
        key, label, desc = app.pick_rows[idx]
        mark = "» " if idx == cur else "  "
        avail = max(6, usable - 2 - text_width(label) - 2)
        line = f"{mark}{label}  " + truncate(desc, avail)
        attr = curses.A_REVERSE if idx == cur else 0
        _add(stdscr, 2 + i, 0, pad(line, usable), usable, attr)

    _add(stdscr, h - 1, 0, pad(" ↑↓选择  Enter确定  Esc取消", usable), usable,
         curses.A_REVERSE)


def _draw_dlsrc_pick(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """设置页 → 下载源子菜单：镜像源 / 官方源 / 自动。"""
    usable = w - 1
    _add(stdscr, 0, 0, pad("设置 › 下载源", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)

    rows = app.dlsrc_rows
    y = 2
    if y < h - 2:
        _add(stdscr, y, 0, truncate("默认源（resolve 直链）用哪个 base：", usable),
             usable, curses.A_BOLD)
        y += 2
    for i, (key, label, desc) in enumerate(rows):
        if y >= h - 2:
            break
        selected = (i == app.dlsrc_cursor)
        mark = "» " if selected else "  "
        left = f"{mark}{label}"
        avail = max(4, usable - text_width(left) - 2)
        line = two_col(left, truncate(desc, avail), usable)
        _add(stdscr, y, 0, pad(line, usable), usable,
             curses.A_REVERSE if selected else curses.A_NORMAL)
        y += 1

    y += 1
    for tip in ("切换后写进 config.toml 的 download_base",
                "镜像源 = hf-mirror.com（国内）；官方源 = huggingface.co；",
                "自动 = 跟随 catalog 的 endpoint，主源失败换另一个源重试"):
        if y >= h - 2:
            break
        _add(stdscr, y, 2, truncate(tip, usable - 2), usable - 2, curses.A_DIM)
        y += 1

    if app.status and y < h - 1:
        _add(stdscr, h - 2, 0, pad(truncate(app.status, usable), usable),
             usable, curses.A_DIM)
    _add(stdscr, h - 1, 0, pad(" ↑↓选择  Enter确定  Esc返回", usable), usable,
         curses.A_REVERSE)


def _draw_settings(stdscr: curses.window, h: int, w: int, app: App) -> None:
    """设置页：手动更新索引 + 仓库/主页外链，下面列出当前索引与目录信息。"""
    usable = w - 1
    _add(stdscr, 0, 0, pad("设置", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)

    items = settings_items()
    y = 2
    for i, (_kind, label, arg) in enumerate(items):
        if y >= h - 2:
            break
        selected = (i == app.settings_cursor)
        mark = "» " if selected else "  "
        if _kind == "download_source":
            mode = app.download_source_mode()
            cur = {"mirror": "镜像源 hf-mirror.com",
                   "official": "官方源 huggingface.co",
                   "auto": "自动（跟随 catalog endpoint）"}.get(mode, mode)
            arg = cur + "   Enter切换"
        left = f"{mark}{label}"
        avail = max(4, usable - text_width(left) - 2)
        line = two_col(left, truncate(arg, avail), usable)
        _add(stdscr, y, 0, pad(line, usable), usable,
             curses.A_REVERSE if selected else curses.A_NORMAL)
        y += 1

    y += 1
    info: list[str] = []
    if app.fetch:
        info.append(f"当前索引  {app.fetch.origin_label} · {app.fetch.detail}")
    if app.catalog.generated_at:
        info.append(f"索引生成  {app.catalog.generated_at}")
    info.append(f"索引地址  {app.cfg.catalog_url}")
    from .download import resolve_download_base
    info.append(f"下载源    {resolve_download_base(app.cfg, app.catalog)}")
    info.append(f"模型目录  {app.cfg.model_dir}")
    info.append(f"缓存目录  {app.cfg.cache_dir}")

    for line in info:
        if y >= h - 2:
            break
        _add(stdscr, y, 2, truncate(line, max(0, usable - 2)), usable - 2,
             curses.A_DIM)
        y += 1

    if app.status and y < h - 1:
        _add(stdscr, h - 2, 0, pad(truncate(app.status, usable), usable),
             usable, curses.A_BOLD)

    _add(stdscr, h - 1, 0,
         pad(" ↑↓选择  Enter执行  s/Esc返回", usable), usable,
         curses.A_REVERSE)


def _draw_help(stdscr: curses.window, h: int, w: int) -> None:
    usable = w - 1
    _add(stdscr, 0, 0, pad("帮助", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)
    for i, (k, v) in enumerate(HELP_TEXT[1:], start=2):
        if i >= h - 1:
            break
        if not v:
            _add(stdscr, i, 2, truncate(k, usable - 2), usable - 2, curses.A_BOLD)
            continue
        line = pad("  " + k, 24) + v
        _add(stdscr, i, 2, truncate(line, usable - 2), usable - 2)


def _draw_fatal(stdscr: curses.window, h: int, w: int, app: App) -> None:
    usable = w - 1
    _add(stdscr, 0, 0, pad("ggufmm · catalog 加载失败", usable), usable,
         curses.A_BOLD | curses.A_REVERSE)
    lines = str(app.fatal).splitlines() or ["未知错误"]
    for i, line in enumerate(lines[: h - 4], start=2):
        _add(stdscr, i, 2, truncate(line, usable - 2), usable - 2)
    _add(stdscr, h - 2, 2, "按 q 退出；检查网络或 --catalog-url",
         usable - 2, curses.A_DIM)


def _draw_too_small(stdscr: curses.window, h: int, w: int) -> None:
    usable = w - 1
    msg = f"窗口太小（{w}×{h}），至少需要 24×8"
    _add(stdscr, 0, 0, truncate(msg, usable), usable, curses.A_BOLD)
    _add(stdscr, 1, 0, "按 q 退出", usable, curses.A_DIM)


# ------------------------------------------------------------------ 事件循环
#: 方向键序列 ESC [ A/B/C/D 与 ESC [ n ~ 的尾字节。
#: 菜单关闭时若紧跟这些字节，说明原本是方向键，必须丢弃。
_ESC_TAIL_BYTES = frozenset(
    [ord(c) for c in "[ABCD~0123456789"]
)


def _handle_key(app: App, ch: int) -> bool:
    """返回 False 表示退出。下载中的取消逻辑优先级最高。"""
    # ---- 菜单刚关闭：丢弃方向键残尾 ----
    # 只丢「ESC 序列剩余的字节」，不能无差别吞键——
    # 否则用户按 Esc 关菜单后立刻按 f，f 会被白白吃掉。
    if app.swallow > 0 and ch in _ESC_TAIL_BYTES:
        app.swallow -= 1
        return True
    app.swallow = 0        # 来了实义键：立刻结束抑制
    # ---- 索引来源设置页 ----
    # 输入态（idx_sel==1）里 j/k/q 都是链接里的合法字符，不能当快捷键；
    # 只有方向键上下能切回「默认源」。
    if getattr(app, "idx_setup", False):
        if app.idx_sel == 0:
            if ch in (curses.KEY_DOWN, ord("j")):
                app.idx_sel = 1
            elif ch in (10, 13, curses.KEY_ENTER):
                app.start_index_refresh_from_setup()
            elif ch in (27, ord("q"), ord("Q")):
                app.status = "已取消更新索引"
                app.close_index_setup()
        else:
            if ch in (curses.KEY_UP,):
                app.idx_sel = 0
            elif ch in (10, 13, curses.KEY_ENTER):
                app.start_index_refresh_from_setup()
            elif ch == 27:
                app.status = "已取消更新索引"
                app.close_index_setup()
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                app.idx_url = app.idx_url[:-1]
            elif 32 <= ch < 127:
                app.idx_url = app.idx_url + chr(ch)
        return True

    # ---- 依赖补全页 ----
    if getattr(app, "deps_setup", False):
        if ch in (curses.KEY_UP, ord("k")):
            app.deps_cursor = max(0, app.deps_cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            app.deps_cursor = min(len(app.deps_rows) - 1, app.deps_cursor + 1)
        elif ch in (10, 13, curses.KEY_ENTER):
            app.start_deps_download()
        elif ch in (27, ord("q"), ord("Q")):
            app.status = "已取消依赖补全"
            app.close_deps_setup()
        return True

    # ---- 下载设置页 ----
    # 同上：输入态里 j/k/q 是链接合法字符，不可当快捷键
    if getattr(app, "dl_setup", False):
        if app.dl_sel == 0:
            if ch in (curses.KEY_DOWN, ord("j")):
                app.dl_sel = 1
            elif ch in (10, 13, curses.KEY_ENTER):
                app.start_download_from_setup()
            elif ch in (27, ord("q"), ord("Q")):
                app.status = "已取消下载"
                app.close_download_setup()
        else:
            if ch in (curses.KEY_UP,):
                app.dl_sel = 0
            elif ch in (10, 13, curses.KEY_ENTER):
                app.start_download_from_setup()
            elif ch == 27:
                app.status = "已取消下载"
                app.close_download_setup()
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                app.dl_url = app.dl_url[:-1]
            elif 32 <= ch < 127:
                app.dl_url = app.dl_url + chr(ch)
        return True

    # ---- 独立进度页：Esc 中断，完成后任意键返回 ----
    if app.prog is not None:
        pj = app.prog
        if not pj.done:
            if ch in (27, ord("q"), ord("Q")):
                app.cancel_progress()
            return True
        app.close_progress()
        # 被取消的下载还要弹「是否删除残留」
        return True

    # ---- 残留清理确认态 ----
    if app.confirm_purge:
        if ch in (ord("y"), ord("Y")):
            app.do_purge(True)
        elif ch in (ord("n"), ord("N"), 27):
            app.do_purge(False)
        # 其他键忽略，避免误触
        return True

    # ---- 分类筛选菜单 ----
    if getattr(app, "picking", False):
        if ch in (curses.KEY_UP, ord("k")):
            app.pick_cursor = max(0, app.pick_cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            app.pick_cursor = min(len(app.pick_rows) - 1, app.pick_cursor + 1)
        elif ch in (10, 13, curses.KEY_ENTER):
            app.busy_text = "正在应用筛选…"
            app.pending_work = app.apply_pick
        elif ch in (27, ord("q"), ord("Q")):
            app.picking = False
            app.status = "已取消筛选"
            # Esc 很可能是方向键序列的首字节，丢弃紧随其后的 '[' 'X'
            app.swallow = 2
        return True

    # ---- 下载进行中：Esc/q 都用于取消 ----
    if app.job and not app.job.done:
        if ch in (27, ord("q")):
            app.request_cancel()
            return True
        # 取消请求已发出、等待 worker 退出时，允许再按 Esc 立即返回
        if app.job.cancelled and ch in (27, ord("Q")):
            return False
        # 下载中不响应导航，防止状态错乱
        if ch == ord("?"):
            app.show_help = True
        return True

    # ---- 设置页 › 下载源子菜单 ----
    if getattr(app, "dlsrc_pick", False):
        if ch in (curses.KEY_UP, ord("k")):
            app.dlsrc_cursor = max(0, app.dlsrc_cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            app.dlsrc_cursor = min(len(app.dlsrc_rows) - 1, app.dlsrc_cursor + 1)
        elif ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT, ord("l")):
            app.apply_download_source()
        elif ch in (27, ord("q"), ord("Q")):
            app.close_download_source_pick()
            app.status = "已取消切换下载源"
        return True

    # ---- 设置页 ----
    if getattr(app, "show_settings", False):
        items = settings_items()
        if ch in (curses.KEY_UP, ord("k")):
            app.settings_cursor = max(0, app.settings_cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            app.settings_cursor = min(max(0, len(items) - 1),
                                      app.settings_cursor + 1)
        elif ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT, ord("l")):
            app.activate_setting()
        elif ch in (27, ord("q"), ord("Q"), ord("s")):
            app.show_settings = False
            app.swallow = 1
        return True

    if app.show_help:
        app.show_help = False
        app.swallow = 1
        return True

    if app.searching:
        if ch in (27,):                      # Esc
            app.searching = False
            app.search_buf = ""
            app.busy_text = "正在取消搜索…"

            def _cancel_search():
                app.filter = Filter()
                app.fam_kw = ""
                app.page = 0
                app.rebuild()
                app.status = "已取消搜索"

            app.pending_work = _cancel_search
        elif ch in (10, 13, curses.KEY_ENTER):
            kw = app.search_buf.strip()
            app.searching = False
            app.busy_text = f"正在搜索「{kw}」…" if kw else "正在清除搜索…"
            app.pending_work = app.apply_search
        elif ch in (curses.KEY_BACKSPACE, 127, 8):
            app.search_buf = app.search_buf[:-1]
        elif 32 <= ch < 127:
            app.search_buf += chr(ch)
        return True

    if ch in (ord("q"),):
        if app.has_search_filter():
            # 和 back 同一口径：搜索还挂着时先关搜索，不会一按 q 就退出
            app.busy_text = "正在清除搜索…"
            app.pending_work = app.clear_search
            return True
        if app.level == LEVEL_FAMILIES and not app.marks:
            return False
        if app.marks:
            app.marks.clear()
            app.status = "已清空标记"
            app.rebuild()
            return True
        if not app.back():
            return False
        return True

    if ch in (ord("f"),):
        # f 循环：能力 → 架构 → 开源度
        order = ["capability", "arch", "openness"]
        nxt = order[0]
        if app.pick_kind in order:
            nxt = order[(order.index(app.pick_kind) + 1) % len(order)]
        app.open_picker(nxt)
        return True

    if ch in (ord("F"),):
        # Shift+F：一次清掉所有分类条件
        def _clear_filters():
            app.filter.capability = ""
            app.filter.arch = ""
            app.filter.openness = ""
            app.cursor = 0
            app.page = 0
            app.rebuild()
            app.status = f"已清除全部分类筛选 → {len(app.rows)} 项"

        app.busy_text = "正在清除筛选…"
        app.pending_work = _clear_filters
        return True

    if ch in (ord("s"),):
        app.show_settings = True
        app.settings_cursor = 0
        return True

    if ch in (ord("Q"),):
        return False

    if ch in (27, curses.KEY_LEFT, ord("h"), curses.KEY_BACKSPACE, 127):
        if not app.back():
            return False
        return True

    if ch in (curses.KEY_UP, ord("k")):
        app.cursor = max(0, app.cursor - 1)
        return True

    if ch in (curses.KEY_DOWN, ord("j")):
        app.cursor = min(max(0, len(app.rows) - 1), app.cursor + 1)
        return True

    if ch == curses.KEY_PPAGE:
        app.cursor = max(0, app.cursor - 10)
        return True

    if ch == curses.KEY_NPAGE:
        if app.level == LEVEL_MODELS and app.cursor >= len(app.rows) - 1:
            if app.next_page():
                return True
        app.cursor = min(max(0, len(app.rows) - 1), app.cursor + 10)
        return True

    if ch == ord("]"):
        if app.next_page():
            app.status = f"第 {app.page + 1} 页"
        return True

    if ch == ord("["):
        if app.prev_page():
            app.status = f"第 {app.page + 1} 页"
        return True

    if ch == ord("g"):
        app.cursor = 0
        return True

    if ch == ord("G"):
        app.cursor = max(0, len(app.rows) - 1)
        return True

    if ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT, ord("l")):
        app.enter()
        return True

    if ch == ord("/"):
        app.searching = True
        app.search_buf = app.filter.keyword
        return True

    if ch == ord(" "):
        if app.level == LEVEL_FILES and app.rows:
            row = app.rows[app.cursor]
            if isinstance(row.payload, CatalogFile):
                key = App._key(app.repo, row.payload.path)
                if key in app.marks:
                    app.marks.discard(key)
                else:
                    app.marks.add(key)
                app.rebuild()
        return True

    if ch == ord("a"):
        if app.level == LEVEL_FILES:
            for row in app.rows:
                if isinstance(row.payload, CatalogFile):
                    app.marks.add(App._key(app.repo, row.payload.path))
            app.status = f"已标记 {len(app.marks)} 个文件"
            app.rebuild()
        return True

    if ch == ord("c"):
        app.marks.clear()
        app.status = "已清空标记"
        app.rebuild()
        return True

    if ch == ord("p"):
        app.open_deps_setup()
        return True

    if ch == ord("d"):
        # 单文件与批量都先进设置页：默认源对批量同样成立，
        # 自定义直链只对单文件开放（在设置页里拦截）。
        app.open_download_setup()
        return True

    if ch == ord("r"):
        # 先进来源设置页（默认源 / 自定义链接），Enter 后才联网
        app.open_index_setup()
        return True

    if ch in (ord("?"), ord("i")):
        app.show_help = True
        return True

    return True


def _main(stdscr: curses.window, app: App) -> int:
    curses.curs_set(0)
    stdscr.keypad(True)
    try:
        curses.start_color()
        curses.use_default_colors()
    except curses.error:
        pass

    stdscr.timeout(120)     # 非阻塞读，保证进度条能刷新

    while True:
        app.drain_queue()
        app.drain_progress()
        app.tick += 1
        draw(stdscr, app)

        if app.pending_refresh:
            # 起后台线程 + 切到独立进度页（主循环继续转，界面不会卡死）
            app.pending_refresh = False
            app.start_catalog_refresh()
            continue

        if app.pending_work is not None:
            # 先用“处理中”页把这一帧画了，再跑阻塞活（搜索/筛选）。
            # 不这么做的话，用户按下 Enter 后屏幕 5~6 秒毫无动静。
            work = app.pending_work
            app.pending_work = None
            try:
                work()
            except Exception:
                log.exception("pending_work 异常")
            finally:
                app.busy_text = ""
            continue

        try:
            ch = stdscr.getch()
        except curses.error:
            ch = -1

        if ch == -1:
            continue

        if not _handle_key(app, ch):
            if app.job and not app.job.done:
                app.job.cancelled = True
            return 0


def run_tui(cfg: Config, *, force_refresh: bool = False, offline: bool = False) -> int:
    import os
    # 共享存储上的 curses 有时缺少 TERM，退化为 dumb 也能跑
    if not os.environ.get("TERM"):
        os.environ["TERM"] = "xterm-256color"

    app = App(cfg, force_refresh=force_refresh, offline=offline)
    app.load_catalog()
    app.rebuild()

    try:
        return curses.wrapper(_main, app)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if isinstance(exc, curses.error):
            print("TUI 启动失败：当前终端不支持 curses 全屏（TERM 不正确？）")
            print("可以改用 CLI：ggufmm list / ggufmm get")
            return 2
        raise