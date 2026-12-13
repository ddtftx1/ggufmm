"""查询层：family / quant / 关键词过滤。CLI 与 TUI 共用。

设计原则：**只过滤，不重新解析**。
family 名、quant_label、kind 全部直接用 catalog 里的值做等值/子串匹配，
本模块不包含任何"从 repo 名猜家族"或"从文件名猜量化"的逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import (UNKNOWN_QUANT, Catalog, CatalogFamily, CatalogFile,
                     CatalogModel, quant_sort_key)


@dataclass(slots=True)
class Filter:
    family: str = ""          # 空 = 全部；支持大小写不敏感子串
    quant: str = ""           # 空 = 全部；等值匹配 quant_label
    kind: str = ""            # 空 = 全部；gguf / raw
    keyword: str = ""         # 空 = 全部；匹配 repo_id 或 file_name
    gguf_only: bool = False   # 只要 kind == gguf

    def is_empty(self) -> bool:
        return not any((self.family, self.quant, self.kind, self.keyword, self.gguf_only))


def family_matches(fam: CatalogFamily, pattern: str) -> bool:
    if not pattern:
        return True
    p = pattern.strip().lower()
    return p in fam.name.lower()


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
    if flt.keyword and flt.keyword.strip().lower() in model.repo_id.lower():
        # 仓库名命中即整模型入选，文件层不再按 keyword 二次筛
        rest = Filter(family=flt.family, quant=flt.quant,
                      kind=flt.kind, gguf_only=flt.gguf_only)
        return any(file_matches(f, rest) for f in model.files) or rest.is_empty()
    if flt.quant or flt.kind or flt.gguf_only or flt.keyword:
        return any(file_matches(f, flt, model.repo_id) for f in model.files)
    return True


def matched_files(model: CatalogModel, flt: Filter) -> tuple[CatalogFile, ...]:
    if flt.keyword and flt.keyword.strip().lower() in model.repo_id.lower():
        rest = Filter(family=flt.family, quant=flt.quant,
                      kind=flt.kind, gguf_only=flt.gguf_only)
        return tuple(f for f in model.files if file_matches(f, rest))
    return tuple(f for f in model.files if file_matches(f, flt, model.repo_id))


# ---------------------------------------------------------------- 文件级查询
def query_files(cat: Catalog, flt: Filter) -> list[tuple[CatalogFamily, CatalogModel, CatalogFile]]:
    """返回所有满足条件的 (family, model, file) 三元组。"""
    out: list[tuple[CatalogFamily, CatalogModel, CatalogFile]] = []
    for fam in cat.families:
        if not family_matches(fam, flt.family):
            continue
        for model in fam.models:
            if flt.quant or flt.kind or flt.gguf_only or flt.keyword:
                if not model_has_match(model, flt):
                    continue
                for f in matched_files(model, flt):
                    out.append((fam, model, f))
            else:
                for f in model.files:
                    out.append((fam, model, f))
    return out


# ---------------------------------------------------------------- 家族列表
def list_families(cat: Catalog, flt: Filter | None = None) -> list[CatalogFamily]:
    flt = flt or Filter()
    out = []
    for fam in cat.families:
        if not family_matches(fam, flt.family):
            continue
        if flt.is_empty() or not (flt.quant or flt.kind or flt.gguf_only or flt.keyword):
            out.append(fam)
            continue
        # 有条件时，只保留至少有 1 个文件命中的家族
        if any(model_has_match(m, flt) for m in fam.models):
            out.append(fam)
    return out


def list_models(cat: Catalog, flt: Filter) -> list[tuple[CatalogFamily, CatalogModel]]:
    out: list[tuple[CatalogFamily, CatalogModel]] = []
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
    # 量化层始终展示该模型的全部量化；keyword 只在模型层/文件层生效，
    # 否则搜索仓库名会导致量化层变空。
    for f in model.files:
        if flt.kind and f.kind != flt.kind:
            continue
        if flt.gguf_only and f.kind != "gguf":
            continue
        buckets.setdefault(f.quant_label, []).append(f)

    ordered = sorted(buckets.keys(), key=quant_sort_key)
    return [(q, tuple(buckets[q])) for q in ordered]


# ---------------------------------------------------------------- 统计摘要
def summarize(cat: Catalog) -> str:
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