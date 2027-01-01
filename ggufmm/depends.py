"""模型依赖候选：从 catalog 的 dependency_index 找「补哪个」。

catalog 2026-12 的 `dependency_index.roles.<role>.repo_ids` 列了「哪些仓库提供
该槽位的文件」（vae / text_encoder / mmproj / codec ...）。但 ggufmm 建
SQLite 索引时把 repo_ids 瘦掉了（jsonstream._skim，省 1MB+），所以这里按需从
catalog.json 现取一次，缓存成 cache_dir/dependency_index.json。

排序是启发式：仓库名 token 重合数当主键（Qwen-Image-2.1-Turbo 这种同系列
仓库会自然排前面），下载量做次序。只是**候选**，不保证就是配套的那份。
"""

from __future__ import annotations

import json
import mmap
import os
import re
from pathlib import Path

from . import jsonstream
from .logs import get_logger

log = get_logger("depends")

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)*")
#: repo 名里太通用的词，不参与匹配
_STOP_TOKENS = {"gguf", "repo", "model", "models", "hf"}
#: 槽位同义词（repo 名里出现就加分）——text_encoder 惯写 encoder / t5 / clip
_SLOT_SYNONYMS = {
    "text_encoder": {"encoder", "t5", "umt5", "clip", "text", "llm", "vl"},
    "vae": {"vae"},
    "mmproj": {"mmproj"},
    "codec": {"codec", "vocoder", "audio"},
    "clip_vision": {"clip", "vision"},
}

#: 缓存文件名（放 cache_dir，跟 catalog.json.idx 平级）
CACHE_NAME = "dependency_index.json"


def name_tokens(text) -> set:
    out = {t for t in _TOKEN_RE.findall(str(text or "").lower()) if len(t) > 1}
    return out - _STOP_TOKENS


def has_repo_ids(di) -> bool:
    roles = (di or {}).get("roles") or {}
    return any(isinstance(v, dict) and v.get("repo_ids") for v in roles.values())


def extract_dependency_index(json_path: Path) -> dict | None:
    """从 catalog.json 里抠出带 repo_ids 的 dependency_index。

    不整读 JSON：mmap 找 "dependency_index" 这个 key，再用 jsonstream 的
    字节级 skip 找到值区间，只 json.loads 这一段（实测 ~1.3MB）。
    """
    json_path = Path(json_path)
    with open(json_path, "rb") as fh:
        try:
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:
            return None
        try:
            pos = 0
            while True:
                i = mm.find(b'"dependency_index"', pos)
                if i < 0:
                    return None
                pos = i + 1
                j = jsonstream.skip_ws(mm, i + len(b'"dependency_index"'))
                if mm[j:j + 1] != b":":
                    continue
                j = jsonstream.skip_ws(mm, j + 1)
                if mm[j:j + 1] != b"{":
                    continue
                try:
                    end = jsonstream.skip_value(mm, j)
                    obj = json.loads(mm[j:end].decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("roles"), dict):
                    return obj
        finally:
            mm.close()


def load_dependency_index(cfg) -> dict | None:
    """带 repo_ids 的 dependency_index；按 catalog.json 的 size/mtime 缓存。"""
    jp = cfg.catalog_path
    cache = cfg.cache_dir / CACHE_NAME
    try:
        st = jp.stat()
    except OSError:
        return None
    try:
        blob = json.loads(cache.read_text(encoding="utf-8"))
        if (blob.get("json_size") == st.st_size
                and blob.get("json_mtime_ns") == st.st_mtime_ns):
            di = blob.get("dependency_index")
            if isinstance(di, dict):
                return di
    except (OSError, ValueError):
        pass
    di = extract_dependency_index(jp)
    if not isinstance(di, dict):
        return None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(cache.name + ".tmp")
        tmp.write_text(json.dumps(
            {"json_size": st.st_size, "json_mtime_ns": st.st_mtime_ns,
             "dependency_index": di}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache)
    except OSError as exc:
        log.debug("写依赖候选缓存失败：%s", exc)
    return di


def dependency_index_for(cfg, cat=None) -> dict | None:
    """先看 catalog 对象自身；索引版把 repo_ids 瘦掉了，再回落到文件里取。"""
    di = getattr(cat, "dependency_index", None)
    if has_repo_ids(di):
        return di
    return load_dependency_index(cfg)


def rank_providers(cat, di, slot: str, repo_id: str,
                   base_repo: str = "", limit: int = 3) -> list[dict]:
    """给缺的槽位找候选仓库（启发式：名字 token 重合 → 下载量）。"""
    roles = (di or {}).get("roles") or {}
    bucket = roles.get(slot) or {}
    cands = [str(x) for x in (bucket.get("repo_ids") or ())]
    if not cands:
        return []
    mine = name_tokens(repo_id) | name_tokens(base_repo)
    owner = repo_id.split("/")[0].lower() if "/" in repo_id else ""
    # 槽位名/同义词出现在 repo 名里 → 加分（专门放 text_encoder / vae / mmproj 的仓库）
    slot_words = {slot} | _SLOT_SYNONYMS.get(slot, set())
    scored = []
    for rid in cands:
        if rid == repo_id:
            continue
        overlap = len(mine & name_tokens(rid))
        if overlap <= 0:
            continue
        bonus = 0.5 if (owner and rid.split("/")[0].lower() == owner) else 0.0
        if slot_words & name_tokens(rid):
            bonus += 1.0
        scored.append((overlap + bonus, rid))
    if not scored:
        return []
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for score, rid in scored[:max(1, limit) * 4]:
        hit = cat.find_model(rid)
        if not hit:
            continue
        _fam, m = hit
        files = [f for f in m.files if getattr(f, "role", "") == slot]
        if not files:
            continue
        out.append({"repo_id": rid, "score": score,
                    "downloads": m.downloads, "files": files})
    out.sort(key=lambda x: (-x["score"], -x["downloads"]))
    return out[:limit]


def pick_files(files, n: int = 2) -> list:
    """候选文件排序：GGUF 优先（能直接给 llama.cpp 用），再按体积小的在前。"""
    def key(f):
        return (0 if getattr(f, "kind", "") == "gguf" else 1, int(f.size or 0))
    return sorted(files, key=key)[:n]


def candidates(cat, cfg, model, limit: int = 3) -> list:
    """缺槽位 → [(槽位, [候选])]；无缺/无依赖索引时返回 []。

    候选排序：仓库名 token 重合数（同系列靠前）→ 下载量。
    只是「候选」，不保证就是配套那一份。
    """
    miss = list(model.missing_slots()) if hasattr(model, "missing_slots") else []
    if not miss:
        return []
    di = dependency_index_for(cfg, cat)
    if not di:
        return []
    bm = model.base_model() if hasattr(model, "base_model") else {}
    base_repo = str(bm.get("repo_id") or "")
    out = []
    for slot in miss:
        rows = rank_providers(cat, di, slot, model.repo_id,
                              base_repo=base_repo, limit=limit)
        out.append((slot, rows))
    return out
