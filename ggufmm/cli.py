"""ggufmm 命令行入口。

子命令：
  list     列出 family / model / file（支持 --family --repo --quant --kind --grep）
  get      按 --repo + --file 精确下载（或 --repo + --quant 批量）
  verify   校验本地文件
  refresh  强制刷新 catalog
  doctor   环境自检
  config   查看生效配置
  tui      进入三级下钻界面（无参数时默认）
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from . import __version__
from .catalog_store import CatalogError, CatalogStore
from .config import CONFIG_EXAMPLE, Config, load_config
from .download import Downloader, report_line
from .layout import index_for
from .library import LocalLibrary
from .logs import get_logger, setup_logging
from .quant_desc import short_desc
from .taxonomy import (arch_label, arch_text, arch_warning, capability_desc,
                       capability_label, capability_mark, openness_desc,
                       openness_label, openness_mark, CAPABILITY_ORDER)
from .query import (arch_counts, capability_counts, openness_counts)
from .tui_draw import pad as _pad, text_width as _w
from .models import KIND_GGUF, CatalogFile
from .net import human_size
from .paths import UnsafePathError, target_path
from .query import (Filter, list_families, list_models, model_quants,
                    query_files, summarize)
from .verify import verify_file

log = get_logger("cli")


# ---------------------------------------------------------------- 工具
def _print_header(cfg: Config, fr) -> None:
    print(f"ggufmm {__version__}  ·  {fr.origin_label}")
    print(f"  {summarize(fr.catalog)}")
    meta_bits = []
    if fr.catalog.generated_at:
        meta_bits.append(f"生成于 {fr.catalog.generated_at}")
    if fr.catalog.source:
        meta_bits.append(f"源 {fr.catalog.source}")
    if fr.detail:
        meta_bits.append(fr.detail)
    if meta_bits:
        print("  " + "  ·  ".join(meta_bits))
    print(f"  模型目录 {cfg.model_dir}")
    print()


def _filter_from_args(args) -> Filter:
    return Filter(
        family=getattr(args, "family", "") or "",
        quant=getattr(args, "quant", "") or "",
        kind=getattr(args, "kind", "") or "",
        keyword=getattr(args, "grep", "") or "",
        gguf_only=bool(getattr(args, "gguf_only", False)),
        capability=getattr(args, "capability", "") or "",
        arch=getattr(args, "arch", "") or "",
        openness=getattr(args, "openness", "") or "",
    )


def _load(args, cfg: Config, *, force: bool = False):
    store = CatalogStore(cfg)
    try:
        return store.load(force_refresh=force, offline=getattr(args, "offline", False))
    except CatalogError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc


# ---------------------------------------------------------- 分类概览
def _print_taxonomy(cat) -> int:
    """打印能力类型 / 架构 / 开源度三个维度的分布。

    直接读 catalog 的 taxonomy_index（作者算好的），不自己遍历统计。
    """
    print("=== 能力类型 ===")
    kw = 12
    print(_pad("类型", kw) + _pad("说明", 20)
          + _pad("模型", 6, "right") + _pad("下载", 14, "right"))
    print("-" * (kw + 20 + 6 + 14))
    for key, count, downloads in capability_counts(cat):
        print(_pad(capability_label(key), kw) + _pad(capability_desc(key) or "-", 20)
              + _pad(str(count), 6, "right")
              + _pad(f"{downloads:,}", 14, "right"))

    arch = arch_counts(cat)
    if arch:
        print()
        print("=== 推理架构 ===")
        for key, count in arch:
            note = "" if key in ("transformer", "moe") else "  ⚠ 需逐模型适配"
            print(_pad(arch_label(key), 16) + _pad(str(count), 6, "right") + note)

    op = openness_counts(cat)
    if op:
        print()
        print("=== 开源透明度 ===")
        for key, count in op:
            print(_pad(openness_label(key), 12) + _pad(str(count), 6, "right"))

    print()
    print("按能力筛：ggufmm list --capability vision-chat --gguf-only --models")
    print("按架构筛：ggufmm list --arch moe --gguf-only --models")
    return 0


# ---------------------------------------------------------------- list
def _dep_line(model) -> str:
    """一行依赖说明：必需/缺什么/能否独立跑。旧 catalog（无 deps）返回空串。"""
    deps = getattr(model, "deps", None) or {}
    if not deps:
        return ""
    miss = [str(x) for x in (deps.get("missing") or ())]
    req = [str(x) for x in (deps.get("required") or ())]
    opt = [str(x) for x in (deps.get("optional") or ())]
    parts = []
    if req:
        parts.append("必需 " + "+".join(req))
    if opt:
        parts.append("可选 " + "+".join(opt))
    if miss:
        parts.append("⚠缺 " + "+".join(miss))
    elif deps.get("component_only"):
        parts.append("⚠仅组件（需配主模型）")
    elif deps.get("standalone") is False:
        bm = deps.get("base_model") or {}
        if bm.get("repo_id"):
            parts.append(f"⚠需配 {bm.get('repo_id')}")
        else:
            parts.append("⚠不能独立运行")
    elif deps.get("standalone") is True:
        parts.append("可独立运行")
    return "  ·  ".join(parts)


def cmd_list(args, cfg: Config) -> int:
    fr = _load(args, cfg)
    cat = fr.catalog
    flt = _filter_from_args(args)
    _print_header(cfg, fr)

    # ---- 三重分类概览 ----
    if getattr(args, "taxonomy", False):
        return _print_taxonomy(cat)

    # ---- 单仓库：量化分组视图 ----
    if getattr(args, "repo", ""):
        hit = cat.find_model(args.repo)
        if not hit:
            if callable(getattr(cat, "select_models", None)):
                from .query import Filter as _F
                hits = [s.repo_id for s in cat.select_models(
                    _F(keyword=args.repo))][:5]
            else:
                hits = [m.repo_id for _, m in cat.iter_models()
                        if args.repo.lower() in m.repo_id.lower()][:5]
            print(f"没有精确匹配的仓库 {args.repo}")
            if hits:
                print("相近的：" + "、".join(hits[:5]))
            return 2
        fam, model = hit
        print(f"[{fam.name}] {model.repo_id}")
        print(f"  {len(model.files)} 文件  {human_size(model.total_size())}  "
              f"下载 {model.downloads}  喜欢 {model.likes}")
        print(f"  更新时间 {model.last_modified}")
        # 三重分类
        cap = model.capability
        bits = [f"能力 {capability_label(cap)}"]
        if capability_desc(cap):
            bits[-1] += f"（{capability_desc(cap)}）"
        at = arch_text(model.arch)
        if at:
            bits.append(f"架构 {at}")
        bits.append(f"开源度 {openness_label(model.openness)}")
        print("  " + "  ·  ".join(bits))
        dep = _dep_line(model)
        if dep:
            print("  依赖 " + dep)
        print()
        quants = model_quants(cat, model.repo_id, flt)
        if not quants:
            print("  （没有可用量化）")
            return 0

        lib = LocalLibrary(cfg.model_dir, names=index_for(cat))
        # 按显示宽度对齐：中文占 2 列，f-string 的 :<N 按字符数算会歪
        qw, dw = 12, 18
        print(_pad("量化", qw) + _pad("说明", dw)
              + _pad("文件", 5, "right") + _pad("体积", 10, "right") + "  状态")
        print("-" * (qw + dw + 5 + 10 + 8))
        for label, files in quants:
            size = sum(f.size for f in files)
            done, total = lib.quant_status(model.repo_id, files)
            desc = short_desc(label) or "-"
            state = f"✓全 {total}" if done == total else (f"{done}/{total}" if done else "")
            print(_pad(label, qw) + _pad(desc, dw)
                  + _pad(str(len(files)), 5, "right")
                  + _pad(human_size(size), 10, "right") + "  " + state)
        print(f"\n共 {len(quants)} 个量化组。")
        _print_deps_candidates(cat, cfg, model)
        print(f"下载：ggufmm get --repo {model.repo_id} --quant <标签> --yes")
        return 0

    # ---- 文件层：--files（明细）----
    if args.files:
        rows = query_files(cat, flt)
        if not rows:
            print("没有匹配的文件。")
            return 0
        if flt.quant:
            print(f"{'仓库':<50}{'量化':<12}{'类型':<7}{'体积':>10}")
            print("-" * 80)
            for _, model, f in rows:
                print(f"{model.repo_id:<50}{f.quant_label:<12}{f.kind:<7}"
                      f"{human_size(f.size):>10}")
        else:
            for fam, model, f in rows:
                print(f"[{fam.name}] {model.repo_id}  {f.quant_label}")
                print(f"    {f.path}")
                print(f"    {human_size(f.size)}  kind={f.kind}  "
                      f"sha256={(f.sha256[:16] or '-')}")
        print(f"\n共 {len(rows)} 个文件。")
        print("下载：ggufmm get --repo <repo> --file <path>")
        return 0

    # ---- 模型层：--models 或 指定了 --family / --quant / --grep ----
    if args.models or any((flt.family, flt.quant, flt.kind, flt.keyword,
                           flt.capability, flt.arch, flt.openness)):
        models = list_models(cat, flt)
        if not models:
            print("没有匹配的模型。")
            return 0
        # 表头加了「类型」列，用显示宽度对齐（中文占 2 列）
        rw, dw, fw, qw, sw = 52, 10, 6, 6, 10
        print(_pad("标记", 6) + _pad("仓库", rw) + _pad("下载", dw, "right")
              + _pad("文件", fw, "right") + _pad("量化", qw, "right")
              + _pad("体积", sw, "right"))
        print("-" * (6 + rw + dw + fw + qw + sw))
        for fam, m in models:
            # [能力] 架构 开源度
            tag = f"[{capability_mark(m.capability)}]"
            at = arch_text(m.arch)
            bits = [tag]
            if at:
                bits.append(at)
            om = openness_mark(m.openness)
            if om:
                bits.append(om)
            if _dep_line(m):
                bits.append("⚠")
            mark = " ".join(bits)
            n_files = getattr(m, "file_count", None)
            if n_files is None:
                n_files = len(m.files)
            n_quants = getattr(m, "quant_count", None)
            if n_quants is None:
                n_quants = len(m.quant_labels())
            print(_pad(mark, 6) + _pad(m.repo_id, rw)
                  + _pad(str(m.downloads), dw, "right")
                  + _pad(str(n_files), fw, "right")
                  + _pad(str(n_quants), qw, "right")
                  + _pad(human_size(m.total_size()), sw, "right"))
        print(f"\n共 {len(models)} 个模型。")
        print("用法：--files 看文件明细；get --repo <repo> --quant <标签> 下载")
        print("标记：[C]对话 [V]识图 [I]生图 [D]生视频 [A]语音识别 [T]语音合成")
        print("      [U]音频对话 [E]向量检索 [X]全模态 [K]组件 [?]其他；★完全开源 ☆开放权重")
        print("      ⚠ 依赖不全或不能独立运行（见 --repo 详情）")
        return 0

    # ---- 家族层（默认）----
    fams = list_families(cat, flt)
    if not fams:
        print("没有匹配的家族。")
        return 0
    width = max(len(f.name) for f in fams) + 2
    print(f"{'家族'.ljust(width)}{'模型':>6}{'文件':>8}{'GGUF':>8}{'体积':>12}")
    print("-" * (width + 36))
    for f in fams:
        # 索引版家族有预聚合计数；len(f.models) 会把 20 万模型全捞出来（实测 17.7s）
        n_models = getattr(f, "model_count", None)
        if n_models is None:
            n_models = len(f.models)
        print(f"{f.name.ljust(width)}{n_models:>6}{f.file_count:>8}"
              f"{f.gguf_count:>8}{human_size(f.total_size):>12}")
    print(f"\n共 {len(fams)} 个家族。")
    print("用法：--models 展开模型；--files 展开文件；--family Qwen 过滤")
    return 0


# ---------------------------------------------------------------- get
def _resolve_targets(args, cfg: Config) -> list[tuple[str, CatalogFile]]:
    # 精确指定
    if args.repo and args.file:
        fr = _load(args, cfg)
        cat = fr.catalog
        hit = cat.find_model(args.repo)
        if not hit:
            raise SystemExit(f"catalog 里没有仓库 {args.repo}")
        _, model = hit
        for f in model.files:
            if f.path == args.file or f.file_name == args.file:
                return [(model.repo_id, f)]
        raise SystemExit(f"仓库 {args.repo} 里没有文件 {args.file}")

    if not args.repo:
        raise SystemExit("get 需要 --repo（可配合 --file 或 --quant）")

    fr = _load(args, cfg)
    cat = fr.catalog
    hit = cat.find_model(args.repo)
    if not hit:
        raise SystemExit(f"catalog 里没有仓库 {args.repo}")
    _, model = hit

    if args.quant:
        files = model.files_of_quant(args.quant.upper())
        if not files:
            labels = ", ".join(model.quant_labels()[:12])
            raise SystemExit(f"{args.repo} 没有量化 {args.quant}；可选：{labels}")
        if args.kind:
            files = tuple(f for f in files if f.kind == args.kind)
        if args.gguf_only:
            files = tuple(f for f in files if f.kind == KIND_GGUF)
        if not files:
            raise SystemExit("过滤后没有文件")
        return [(model.repo_id, f) for f in files]

    # 未指定量化 → 列出来让用户选，不擅自下载整个仓库
    labels = model.quant_labels()
    print(f"{model.repo_id} 有 {len(labels)} 个量化：", file=sys.stderr)
    for q in labels:
        n = len(model.files_of_quant(q))
        print(f"  {q:<12} {n} 文件", file=sys.stderr)
    raise SystemExit("请加 --quant <标签> 或 --file <路径> 精确指定")


def deps_candidates(cat, cfg: Config, model, limit: int = 3) -> list:
    """缺槽位 → [(槽位, [候选])]（实现在 depends.candidates）。"""
    from . import depends
    return depends.candidates(cat, cfg, model, limit)


def _print_deps_candidates(cat, cfg: Config, model) -> None:
    """`list --repo` 里缺依赖时列出候选补全包。"""
    groups = deps_candidates(cat, cfg, model)
    if not groups:
        return
    from . import depends
    print("")
    print("缺的槽位可以这样补（候选，未必是配套那一份）：")
    any_row = False
    for slot, rows in groups:
        if not rows:
            print("  %s: catalog 里没有候选" % slot)
            continue
        any_row = True
        for i, r in enumerate(rows, 1):
            files = depends.pick_files(r["files"], 2)
            picks = "、".join("%s（%s）" % (f.file_name or f.path, human_size(f.size))
                             for f in files)
            print("  %s [%d] %s  下载 %d" % (slot, i, r["repo_id"], r["downloads"]))
            print("      %s" % picks)
    if any_row:
        print("  补全：ggufmm get --repo <候选仓库> --file <文件名> --yes")


def _model_of_target(cat, repo: str):
    hit = cat.find_model(repo) if cat is not None else None
    return hit[1] if hit else None


def _add_dep_targets(cat, cfg, repo: str, targets: list) -> list:
    """--with-deps：把缺的槽位用候选的第一个文件补上。"""
    from . import depends
    model = _model_of_target(cat, repo)
    if model is None or not getattr(model, "deps_known", False):
        return targets
    seen = {(r, f.path) for r, f in targets}
    for slot, cands in depends.candidates(cat, cfg, model, limit=1):
        if not cands:
            print(f"  ⚠ {slot}：没找到候选，需手动补", file=sys.stderr)
            continue
        c = cands[0]
        files = depends.pick_files(c["files"], 1)
        if not files:
            continue
        f = files[0]
        key = (c["repo_id"], f.path)
        if key in seen:
            continue
        seen.add(key)
        targets.append((c["repo_id"], f))
        print(f"  + 自动补依赖 [{slot}] {c['repo_id']} :: {f.file_name or f.path}（{human_size(f.size)}）",
              file=sys.stderr)
    return targets


def cmd_get(args, cfg: Config) -> int:
    targets = _resolve_targets(args, cfg)
    _with_deps = bool(getattr(args, "with_deps", False))

    # 本地已有的一律先剔除，避免重复下载
    # 先取 catalog 才能建名字索引（判定平铺路径是否需要 owner 前缀）
    try:
        _cat = _load(args, cfg).catalog
    except SystemExit:
        _cat = None
    _names = index_for(_cat) if _cat is not None else None
    if _cat is not None and targets:
        _m = _model_of_target(_cat, targets[0][0])
        if _m is not None and getattr(_m, "deps_known", False) and _m.missing_slots():
            if _with_deps:
                targets = _add_dep_targets(_cat, cfg, targets[0][0], list(targets))
            else:
                miss = "+".join(_m.missing_slots())
                print(f"  ⚠ 这个模型缺依赖：{miss}（可加 --with-deps 自动补候选）",
                      file=sys.stderr)
    lib = LocalLibrary(cfg.model_dir, names=_names)
    pending = []
    for repo, f in targets:
        hit = lib.lookup(repo, f)
        if hit is not None and hit.is_complete:
            print(f"  跳过（已存在）：{repo} :: {f.file_name or f.path}")
            print(f"    → {hit.path}")
            continue
        if hit is not None:
            print(f"  注意：{f.file_name} 在本地有同名文件但大小不同，将重下")
            print(f"    本地 {human_size(hit.size)} vs 清单 {human_size(f.size)}")
        pending.append((repo, f))

    if not pending:
        print(f"\n全部 {len(targets)} 个文件都已在本地，无需下载。")
        return 0

    skipped = len(targets) - len(pending)
    targets = pending
    total = sum(f.size for _, f in targets)

    print(f"\n准备下载 {len(targets)} 个文件，共 {human_size(total)}"
          + (f"（跳过 {skipped} 个已存在）" if skipped else ""))
    for repo, f in targets:
        print(f"  {repo}")
        print(f"    {f.path}  [{f.quant_label}] {human_size(f.size)}")

    if not args.yes:
        try:
            ans = input("\n确认下载？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if ans not in ("y", "yes"):
            print("已取消。")
            return 1

    # 磁盘预检（合计）
    from .net import disk_free_bytes
    free = disk_free_bytes(cfg.model_dir)
    if total and free < total * 1.10:
        print(f"错误：磁盘空间不足。需要 {human_size(int(total*1.1))}，可用 {human_size(free)}",
              file=sys.stderr)
        return 2

    # ---- 下载：支持 Ctrl+C 优雅中断 ----
    import signal
    import threading

    stop = threading.Event()
    old_handler = None

    def on_sigint(signum, frame):
        stop.set()
        raise KeyboardInterrupt

    try:
        old_handler = signal.signal(signal.SIGINT, on_sigint)
    except (ValueError, OSError):
        old_handler = None

    from .download import resolve_download_base
    dl = Downloader(cfg, names=_names,
                    base_url=resolve_download_base(cfg, _cat))
    print()
    interrupted = False
    report = None
    current_holder: list = []

    try:
        # 逐个下载，以便记录「正在下哪个」，中断时知道要清哪个
        from .download import DownloadReport, purge_partial

        report = DownloadReport()
        for repo, f in targets:
            if stop.is_set():
                break
            current_holder.append((repo, f))
            task = dl.fetch(repo, f, cancel=stop.is_set)
            report.tasks.append(task)
            current_holder.clear()
            print(report_line(task), flush=True)
    except KeyboardInterrupt:
        interrupted = True
        stop.set()
    finally:
        if old_handler is not None:
            try:
                signal.signal(signal.SIGINT, old_handler)
            except (ValueError, OSError):
                pass

    if interrupted:
        print("\n\n已中断下载。")
        from .download import cleanup_incomplete, purge_partial

        # 找出 .incomplete 下的残留
        inc = cfg.incoming_dir
        leftovers: list[Path] = []
        freed = 0
        if inc.is_dir():
            for q in inc.rglob("*"):
                if q.is_file():
                    try:
                        freed += q.stat().st_size
                        leftovers.append(q)
                    except OSError:
                        pass

        if not leftovers:
            print("没有残留文件。")
            return 130

        print(f"残留 {len(leftovers)} 个文件，共 {human_size(freed)}：")
        for q in leftovers[:5]:
            print(f"  {q.relative_to(inc)}")
        if len(leftovers) > 5:
            print(f"  … 另有 {len(leftovers) - 5} 个")
        print(f"位置：{inc}")

        try:
            ans = input("\n删除这些残留？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            ans = "n"

        if ans in ("y", "yes"):
            n, freed2 = cleanup_incomplete(cfg)
            print(f"已删除 {n} 个文件，释放 {human_size(freed2)}。")
        else:
            print("已保留残留，下次运行会自动续传。")
            print(f"如需清理：ggufmm cleanup --yes")
        return 130

    if report is None:
        return 2

    print(f"\n{report.summary()}")
    return 0 if report.all_ok else 3


# ---------------------------------------------------------------- deps

def cmd_deps(args, cfg: Config) -> int:
    """看某个仓库缺什么依赖、以及候选补全包。"""
    fr = _load(args, cfg)
    cat = fr.catalog
    hit = cat.find_model(args.repo)
    if not hit:
        print(f"catalog 里没有仓库 {args.repo}", file=sys.stderr)
        return 2
    _fam, model = hit
    if not getattr(model, "deps_known", False):
        print(f"{model.repo_id}：这份 catalog 没有依赖信息（旧版）")
        return 0
    deps = model.deps
    req = list(deps.get("required") or [])
    prov = list(deps.get("provided") or [])
    miss = list(deps.get("missing") or [])
    print(f"{model.repo_id}")
    print(f"  必需 {','.join(req) or '-'}  已有 {','.join(prov) or '-'}"
          f"  缺 {','.join(miss) or '无'}")
    if deps.get("standalone") is False:
        bm = deps.get("base_model") or {}
        print(f"  不能独立运行" + (f"（需配主模型 {bm.get('repo_id')}）" if bm.get('repo_id') else ""))
    _print_deps_candidates(cat, cfg, model)
    return 0


# ---------------------------------------------------------------- cleanup
def cmd_cleanup(args, cfg: Config) -> int:
    """清理 .incomplete 目录里的所有残留。"""
    from .download import cleanup_incomplete

    inc = cfg.incoming_dir
    files: list[Path] = []
    total = 0
    if inc.is_dir():
        for q in inc.rglob("*"):
            if q.is_file():
                try:
                    total += q.stat().st_size
                    files.append(q)
                except OSError:
                    pass

    if not files:
        print(f"没有残留文件。\n  位置：{inc}")
        return 0

    print(f"残留 {len(files)} 个文件，共 {human_size(total)}：")
    for q in files:
        try:
            print(f"  {human_size(q.stat().st_size):>10}  {q.relative_to(inc)}")
        except OSError:
            pass
    print(f"\n位置：{inc}")

    if not args.yes:
        try:
            ans = input("\n确认删除？[y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if ans not in ("y", "yes"):
            print("已取消。")
            return 1

    n, freed = cleanup_incomplete(cfg)
    print(f"\n已删除 {n} 个文件，释放 {human_size(freed)}。")
    return 0


# ---------------------------------------------------------------- verify
def cmd_verify(args, cfg: Config) -> int:
    path = Path(args.path).expanduser()
    if not path.exists():
        print(f"文件不存在：{path}", file=sys.stderr)
        return 2

    # 尽量从 catalog 找到期望值
    expected_size = None
    expected_sha = ""
    require_gguf = True
    try:
        fr = CatalogStore(cfg).load(offline=True)
        cat = fr.catalog
        found = False
        if callable(getattr(cat, "select_models", None)):
            # 索引版：按文件名定位候选，不遍历全量模型
            target_name = path.name
            for repo_id, fpath, fsize, fsha, fkind in cat._index.files_by_name(target_name):
                try:
                    cand = target_path(cfg.model_dir, repo_id, fpath)
                except UnsafePathError:
                    continue
                if cand == path.resolve():
                    expected_size = int(fsize or 0)
                    expected_sha = str(fsha or "")
                    require_gguf = (fkind == KIND_GGUF)
                    print(f"清单匹配：{repo_id} :: {fpath}")
                    found = True
                    break
        else:
            for fam, model in cat.iter_models():
                for f in model.files:
                    try:
                        cand = target_path(cfg.model_dir, model.repo_id, f.path)
                    except UnsafePathError:
                        continue
                    if cand == path.resolve():
                        expected_size = f.size
                        expected_sha = f.sha256
                        require_gguf = (f.kind == KIND_GGUF)
                        print(f"清单匹配：{model.repo_id} :: {f.path}")
                        found = True
                        break
                if found:
                    break
    except CatalogError:
        pass

    mode = "strict" if getattr(args, "strict", False) else cfg.verify_mode
    res = verify_file(path, expected_size=expected_size,
                      expected_sha256=expected_sha,
                      mode=mode, require_gguf=require_gguf,
                      progress=_sha_progress if mode == "strict" else None)
    print(f"\n{path}")
    print(f"  校验模式：{mode}")
    print(f"  结果：{res.describe()}")
    return 0 if res.ok else 3


def _sha_progress(done: int, total: int) -> None:
    if not total:
        return
    pct = done * 100 // total
    sys.stderr.write(f"\r  sha256 {pct:3d}%  {human_size(done)}/{human_size(total)}")
    if done >= total:
        sys.stderr.write("\n")
    sys.stderr.flush()


# ---------------------------------------------------------------- refresh
def cmd_refresh(args, cfg: Config) -> int:
    fr = _load(args, cfg, force=True)
    print(f"已刷新：{fr.origin_label}")
    print(f"  {summarize(fr.catalog)}")
    if fr.catalog.generated_at:
        print(f"  生成于 {fr.catalog.generated_at}")
    print(f"  缓存 {cfg.catalog_path}（{human_size(cfg.catalog_path.stat().st_size)}）")
    return 0


# ---------------------------------------------------------------- doctor
def cmd_doctor(args, cfg: Config) -> int:
    print(f"ggufmm {__version__}")
    print(f"Python {sys.version.split()[0]} @ {sys.executable}")

    ok = True

    def check(label: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        print(f"  {'✓' if cond else '✗'} {label}" + (f"  {detail}" if detail else ""))
        if not cond:
            ok = False

    check("tomllib 可用", _has_tomllib())
    check("model_dir 可写", _writable(cfg.model_dir), str(cfg.model_dir))
    check("cache_dir 可写", _writable(cfg.cache_dir), str(cfg.cache_dir))

    from .config import SEED_CATALOG_PATH
    check("内置种子存在", SEED_CATALOG_PATH.exists(),
          f"{human_size(SEED_CATALOG_PATH.stat().st_size) if SEED_CATALOG_PATH.exists() else ''}")

    cache = cfg.catalog_path
    if cache.exists():
        age = CatalogStore(cfg).cache_age_days()
        check("本地缓存可解析", _cache_ok(cache), f"{age:.1f} 天前")
    else:
        print("  · 本地缓存  尚未拉取")

    base = cfg.model_dir if cfg.model_dir.exists() else cfg.cache_dir
    free = shutil.disk_usage(base).free
    print(f"  · 可用空间  {human_size(free)}")

    try:
        import curses  # noqa: F401
        print("  ✓ curses TUI 可用")
    except ImportError:
        print("  ✗ curses 不可用（TUI 无法启动，CLI 仍可用）")

    print()
    print("结论：" + ("全部通过" if ok else "有项目未通过，见上"))
    return 0 if ok else 3


def _has_tomllib() -> bool:
    try:
        import tomllib  # noqa: F401
        return True
    except ModuleNotFoundError:
        return False


def _writable(p: Path) -> bool:
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".ggufmm_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _cache_ok(p: Path) -> bool:
    """本地缓存是否可解析。大文件不走 json.loads，改成轻量探测。"""
    try:
        from . import catindex
        from .catalog_store import LARGE_CATALOG_BYTES
        if catindex.is_large(p, LARGE_CATALOG_BYTES):
            return catindex.probe(p)
        from .catalog_store import _read_json
        from .models import Catalog
        Catalog.from_json(_read_json(p))
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- config
def cmd_config(args, cfg: Config) -> int:
    if args.example:
        print(CONFIG_EXAMPLE)
        return 0
    print(f"model_dir        {cfg.model_dir}")
    print(f"cache_dir        {cfg.cache_dir}")
    print(f"catalog_url      {cfg.catalog_url}")
    print(f"download_base    {cfg.download_base or '（跟随 catalog endpoint / 默认 hf-mirror.com）'}")
    print(f"cache_ttl_days   {cfg.cache_ttl_days:g}")
    print("connections      32（固定，不可配置）")
    print(f"verify_mode      {cfg.verify_mode}")
    print(f"http_timeout     {cfg.http_timeout:g}s")
    print(f"user_agent       {cfg.user_agent}")
    return 0


# ---------------------------------------------------------------- tui
def cmd_tui(args, cfg: Config) -> int:
    try:
        from .tui import run_tui
    except ImportError as exc:
        print(f"TUI 不可用：{exc}", file=sys.stderr)
        return 2
    return run_tui(cfg, force_refresh=getattr(args, "refresh", False),
                   offline=getattr(args, "offline", False))


# ---------------------------------------------------------------- build parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ggufmm",
        description="GGUF 模型管理器：只消费静态 catalog.json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="无子命令时默认进入 TUI。",
    )
    p.add_argument("-V", "--version", action="version", version=f"ggufmm {__version__}")
    p.add_argument("--config", metavar="PATH", help="指定配置文件")
    p.add_argument("--model-dir", metavar="PATH", help="模型落盘目录")
    p.add_argument("--cache-dir", metavar="PATH", help="缓存目录")
    p.add_argument("--catalog-url", metavar="URL", help="覆盖 catalog 地址")
    p.add_argument("--offline", action="store_true", help="完全不联网")
    p.add_argument("-v", "--verbose", action="store_true", help="日志输出到终端")

    sub = p.add_subparsers(dest="cmd")

    # list
    ls = sub.add_parser("list", help="列出家族/模型/文件")
    ls.add_argument("--family", "-f", default="", help="家族名（子串匹配）")
    ls.add_argument("--repo", "-r", default="", help="单仓库精确名，查看其量化分组")
    ls.add_argument("--quant", "-q", default="", help="量化标签（等值，如 Q4_K_M）")
    ls.add_argument("--kind", default="", choices=["", "gguf", "raw", "other"],
                    help="文件类型 gguf/raw/other")
    ls.add_argument("--capability", "--cap", dest="capability", default="",
                    choices=["", *CAPABILITY_ORDER],
                    help="能力类型（对话/识图/生图/生视频/语音识别/语音合成/音频对话/向量检索/全模态/组件/其他）")
    ls.add_argument("--arch", default="", help="推理架构，如 moe / mamba / rwkv")
    ls.add_argument("--openness", default="",
                    choices=["", "fully-open", "open-weights", "unknown"],
                    help="开源透明度")
    ls.add_argument("--taxonomy", action="store_true",
                    help="只看三重分类概览，不列模型")
    ls.add_argument("--grep", "-g", default="", help="仓库名或文件名关键词")
    ls.add_argument("--gguf-only", action="store_true", help="只要 GGUF")
    ls.add_argument("--models", action="store_true", help="展开到模型层")
    ls.add_argument("--files", action="store_true", help="展开到文件层")
    ls.set_defaults(func=cmd_list)

    # get
    g = sub.add_parser("get", help="下载模型文件")
    g.add_argument("--repo", "-r", required=True, help="精确仓库 owner/name")
    g.add_argument("--file", "-F", default="", help="精确文件路径或文件名")
    g.add_argument("--quant", "-q", default="", help="量化标签（下载该量化全部文件）")
    g.add_argument("--kind", default="", choices=["", "gguf", "raw"])
    g.add_argument("--gguf-only", action="store_true")
    g.add_argument("--yes", "-y", action="store_true", help="跳过确认")
    g.add_argument("--with-deps", action="store_true",
                   help="缺 vae/text_encoder/mmproj 时自动补候选（每槽位取第 1 个）")
    g.set_defaults(func=cmd_get)

    # deps
    dpp = sub.add_parser("deps", help="看某个仓库缺什么依赖 + 候选补全包")
    dpp.add_argument("repo", help="精确仓库 owner/name")
    dpp.set_defaults(func=cmd_deps)

    # cleanup
    cl = sub.add_parser("cleanup", help="清理未完成的下载残留")
    cl.add_argument("--yes", "-y", action="store_true", help="跳过确认")
    cl.set_defaults(func=cmd_cleanup)

    # verify
    v = sub.add_parser("verify", help="校验本地文件")
    v.add_argument("path", help="文件路径")
    v.add_argument("--strict", action="store_true", help="额外校验 sha256")
    v.set_defaults(func=cmd_verify)

    # refresh
    r = sub.add_parser("refresh", help="强制刷新 catalog")
    r.set_defaults(func=cmd_refresh)

    # doctor
    d = sub.add_parser("doctor", help="环境自检")
    d.set_defaults(func=cmd_doctor)

    # config
    c = sub.add_parser("config", help="查看当前生效配置")
    c.add_argument("--example", action="store_true", help="打印配置示例")
    c.set_defaults(func=cmd_config)

    # tui
    t = sub.add_parser("tui", help="进入 TUI")
    t.add_argument("--refresh", action="store_true", help="进入前强制刷新 catalog")
    t.set_defaults(func=cmd_tui)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    overrides = {}
    if getattr(args, "model_dir", None):
        overrides["model_dir"] = args.model_dir
    if getattr(args, "cache_dir", None):
        overrides["cache_dir"] = args.cache_dir
    if getattr(args, "catalog_url", None):
        overrides["catalog_url"] = args.catalog_url

    try:
        cfg = load_config(getattr(args, "config", None), overrides)
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2

    setup_logging(cfg.log_path, "DEBUG" if getattr(args, "verbose", False) else "INFO",
                  console=getattr(args, "verbose", False))

    # 无子命令 → TUI（受 tui_default 控制）
    if not getattr(args, "cmd", None):
        if cfg.tui_default:
            return cmd_tui(args, cfg)
        parser.print_help()
        return 0

    try:
        return args.func(args, cfg)
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0