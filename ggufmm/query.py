"""查询层：family / quant / 能力 / 架构 / 开源度 / 关键词过滤。CLI 与 TUI 共用。

设计原则：**只过滤，不重新解析**。
family 名、quant_label、capability、arch、openness 全部直接用 catalog 里的值
做等值/子串匹配，本模块不包含任何「从 repo 名猜家族」或「从文件名猜量化」的逻辑。

两层过滤要分清：
  * 文件层条件（quant / file_kind / gguf_only）→ 落到单个文件
  * 模型层条件（capability / arch / openness）→ 落到整个模型

模型层条件不参与「文件是否命中」的判定，否则会把模型的所有文件筛掉。
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import (UNKNOWN_QUANT, Catalog, CatalogFamily, CatalogFile,
                     CatalogModel, quant_sort_key)


@dataclass(slots=True)
class Filter:
    family: str = ""          # 空 = 全部；支持大小写不敏感子串
    quant: str = ""           # 空 = 全部；等值匹配 quant_label
    kind: str = ""            # 空 = 全部；**文件类型** gguf / raw / other
    keyword: str = ""         # 空 = 全部；匹配 repo_id 或 file_name
    gguf_only: bool = False   # 只要文件 kind == gguf
    # ---- 模型层三重分类 ----
    capability: str = ""      # 空 = 全部；**能力类型** chat / vision-chat / ...
    arch: str = ""            # 空 = 全部；**推理架构**，匹配 arch 数组任一元素
    openness: str = ""        # 空 = 全部；open-weights / fully-open / unknown

    def is_empty(self) -> bool:
        return not any((self.family, self.quant, self.kind, self.keyword,
                        self.gguf_only, self.capability, self.arch, self.openness))

    def has_file_condition(self) -> bool:
        """是否存在「落到单个文件」的条件。"""
        return bool(self.quant or self.kind or self.gguf_only)

    def has_model_condition(self) -> bool:
        """是否存在「落到整个模型」的条件（含关键词）。"""
        return bool(self.has_file_condition() or self.keyword
                    or self.capability or self.arch or self.openness)

    def without_keyword(self) -> "Filter":
        """去掉 keyword 的副本，用于「仓库名已命中」时避免二次筛文件。"""
        return Filter(family=self.family, quant=self.quant, kind=self.kind,
                      gguf_only=self.gguf_only, capability=self.capability,
                      arch=self.arch, openness=self.openness)


def family_matches(fam: CatalogFamily, pattern: str) -> bool:
    if not pattern:
        return True
    p = pattern.strip().lower()
    return p in fam.name.lower()


def model_matches(model: CatalogModel, flt: Filter) -> bool:
    """模型层三重分类判定。任一不满足即整模型出局。"""
    if flt.capability and model.capability != flt.capability.strip().lower():
        return False
    if flt.arch and flt.arch.strip().lower() not in model.arch:
        return False
    if flt.openness and model.openness != flt.openness.strip().lower():
        return False
    return True


def file_matches(f: CatalogFile, flt: Filter, repo_id: str = "") -> bool:
    if flt.gguf_only and f.kind != "gguf":
        return False
    if flt.kind and f.kind != flt.kind:
        return False
    if flt.quant and f.quant_label.upper() != flt.quant.strip().upper():
        return False
    if flt.keyword:
        k = flt.keyword.strip().lower()
        hit = (k in f.path.lower() or k in f.file_name.lower()
               or (repo_id and k in repo_id.lower()))
        if not hit:
            return False
    return True


def model_has_match(model: CatalogModel, flt: Filter) -> bool:
    if not model_matches(model, flt):
        return False
    if flt.keyword and flt.keyword.strip().lower() in model.repo_id.lower():
        # 仓库名命中即整模型入选，文件层不再按 keyword 二次筛
        rest = flt.without_keyword()
        return any(file_matches(f, rest) for f in model.files) or rest.is_empty()
    if flt.has_model_condition():
        return any(file_matches(f, flt, model.repo_id) for f in model.files)
    return True


def matched_files(model: CatalogModel, flt: Filter) -> tuple[CatalogFile, ...]:
    if not model_matches(model, flt):
        return ()
    if flt.keyword and flt.keyword.strip().lower() in model.repo_id.lower():
        rest = flt.without_keyword()
        return tuple(f for f in model.files if file_matches(f, rest))
    return tuple(f for f in model.files if file_matches(f, flt, model.repo_id))


# ---------------------------------------------------------------- 文件级查询
def _is_indexed(cat) -> bool:
    """IndexedCatalog（超大 catalog 的 SQLite 索引视图）吗？"""
    return callable(getattr(cat, "select_models", None))


def query_files(cat, flt: Filter) -> list[tuple]:
    """返回所有满足条件的 (family, model, file) 三元组。"""
    out: list[tuple] = []
    if _is_indexed(cat):
        # 走 SQL：先用过滤条件挑出命中的模型，再取文件
        for summary in cat.select_models(flt):
            fam, model = cat.pair(summary)
            if flt.has_model_condition():
                for f in matched_files(model, flt):
                    out.append((fam, model, f))
            else:
                for f in model.files:
                    out.append((fam, model, f))
        return out
    for fam in cat.families:
        if not family_matches(fam, flt.family):
            continue
        for model in fam.models:
            if flt.has_model_condition():
                if not model_has_match(model, flt):
                    continue
                for f in matched_files(model, flt):
                    out.append((fam, model, f))
            else:
                for f in model.files:
                    out.append((fam, model, f))
    return out


# ---------------------------------------------------------------- 家族列表
def list_families(cat, flt: Filter | None = None) -> list:
    flt = flt or Filter()
    if _is_indexed(cat):
        fams = cat.families
        if flt.is_empty() or not flt.has_model_condition():
            return [f for f in fams if family_matches(f, flt.family)]
        # 有条件：SQL 找出命中的家族
        hit = {s.family_id for s in cat.select_models(flt)}
        return [f for f in fams if f.id in hit]
    out = []
    for fam in cat.families:
        if not family_matches(fam, flt.family):
            continue
        if flt.is_empty() or not flt.has_model_condition():
            out.append(fam)
            continue
        # 有条件时，只保留至少有 1 个模型/文件命中的家族
        if any(model_has_match(m, flt) for m in fam.models):
            out.append(fam)
    return out


def list_models(cat, flt: Filter) -> list[tuple]:
    if _is_indexed(cat):
        return [cat.pair(s) for s in cat.select_models(flt)]
    out: list[tuple] = []
    for fam in cat.families:
        if not family_matches(fam, flt.family):
            continue
        for model in fam.models:
            if not model_has_match(model, flt):
                continue
            out.append((fam, model))
    return out


def model_quants(cat: Catalog, repo_id: str,
                 flt: Filter | None = None) -> list[tuple[str, tuple[CatalogFile, ...]]]:
    """某模型下的量化分组，按固定顺序。"""
    flt = flt or Filter()
    hit = cat.find_model(repo_id)
    if not hit:
        return []
    _, model = hit

    buckets: dict[str, list[CatalogFile]] = {}
    # 量化层始终展示该模型的全部量化；keyword / 分类条件只在模型层生效，
    # 否则搜索仓库名会导致量化层变空。
    for f in model.files:
        if flt.kind and f.kind != flt.kind:
            continue
        if flt.gguf_only and f.kind != "gguf":
            continue
        buckets.setdefault(f.quant_label, []).append(f)

    ordered = sorted(buckets.keys(), key=quant_sort_key)
    return [(q, tuple(buckets[q])) for q in ordered]


# ---------------------------------------------------------------- 分类统计
def capability_counts(cat: Catalog) -> list[tuple[str, int, int]]:
    """按能力类型统计：(capability, 模型数, 总下载数)，按 download 降序。

    优先用 catalog 自带的 taxonomy_index（作者已算好，不必自己遍历）；
    缺失时回落到遍历，保证旧 catalog 也能用。
    """
    if _is_indexed(cat):
        rows = cat._index.kind_counts()
        if rows:
            return rows
    idx = cat.taxonomy_index.get("kinds") or {}
    if idx:
        rows = []
        for key, bucket in idx.items():
            if not isinstance(bucket, dict):
                continue
            rows.append((str(key),
                         int(bucket.get("count") or 0),
                         int(bucket.get("downloads") or 0)))
        rows.sort(key=lambda r: (-r[2], r[0]))
        return rows
    # 回落：自己数
    acc: dict[str, list[int]] = {}
    for fam in cat.families:
        for m in fam.models:
            slot = acc.setdefault(m.capability, [0, 0])
            slot[0] += 1
            slot[1] += m.downloads
    rows = [(k, v[0], v[1]) for k, v in acc.items()]
    rows.sort(key=lambda r: (-r[2], r[0]))
    return rows


def arch_counts(cat: Catalog) -> list[tuple[str, int]]:
    """按推理架构统计模型数。一个模型可计入多个架构。"""
    if _is_indexed(cat):
        rows = cat._index.arch_counts()
        if rows:
            return rows
    idx = cat.taxonomy_index.get("architectures") or {}
    if idx:
        rows = []
        for key, bucket in idx.items():
            if not isinstance(bucket, dict):
                continue
            rows.append((str(key), int(bucket.get("count") or 0)))
        return rows
    acc: dict[str, int] = {}
    for fam in cat.families:
        for m in fam.models:
            for a in m.arch:
                acc[a] = acc.get(a, 0) + 1
    return list(acc.items())


def openness_counts(cat: Catalog) -> list[tuple[str, int]]:
    if _is_indexed(cat):
        rows = cat._index.openness_counts()
        if rows:
            return rows
    idx = cat.taxonomy_index.get("openness") or {}
    if idx:
        rows = []
        for key, bucket in idx.items():
            if not isinstance(bucket, dict):
                continue
            rows.append((str(key), int(bucket.get("count") or 0)))
        return rows
    acc: dict[str, int] = {}
    for fam in cat.families:
        for m in fam.models:
            acc[m.openness] = acc.get(m.openness, 0) + 1
    return list(acc.items())


# ---------------------------------------------------------------- 统计摘要
def summarize(cat) -> str:
    if _is_indexed(cat):
        unknown = cat.unknown_quant_count()
    else:
        unknown = sum(
            1 for fam in cat.families for m in fam.models
            for f in m.files if f.quant_label == UNKNOWN_QUANT
        )
    parts = [
        f"{len(cat.families)} 家族",
        f"{cat.model_count} 模型",
        f"{cat.file_count} 文件",
        f"{cat.gguf_count} GGUF",
    ]
    if unknown:
        parts.append(f"{unknown} 未标注量化")
    return " / ".join(parts)