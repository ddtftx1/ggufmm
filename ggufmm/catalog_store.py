"""catalog 存储层：拉取、缓存、TTL、三级兜底。

三级兜底顺序（严格按需求）：
  1. 本地缓存，若未过期（cache_ttl_days 内）→ 直接返回，完全不联网
  2. 远程 catalog_url（GitHub Releases latest）
  3. 内置 seed_catalog.json

超大 catalog（≥ LARGE_CATALOG_BYTES）不再整体 json.loads：
  * 走 catindex（mmap 流式扫描 → SQLite 索引）→ IndexedCatalog
  * 远程下载也流式落盘（download_file 分块 + Range 续传），不把整个响应读进内存

红线：
  * 远程拉取失败 **不清空** 本地缓存
  * 本地缓存损坏时保留原文件（改名留档），再走远程/种子
  * 写缓存一律原子替换，绝不出现写了一半的 catalog.json
"""

from __future__ import annotations

import hashlib
import json
import mmap
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

from . import catindex, jsonstream
from .catindex import IndexBuildCancelled
from .config import SEED_CATALOG_PATH, Config
from .logs import get_logger
from .models import Catalog
from .net import HttpClient, HttpError, atomic_write_bytes, human_size

log = get_logger("catalog")

MAX_CATALOG_BYTES = 2 << 30           # 2GiB，流式下载后的兜底上限

#: 超过这个大小就走 SQLite 索引，不再整体 json.loads。
#: 317MB 的实测 json.loads 峰值 >1GB；32MiB 是保守的分界线。
LARGE_CATALOG_BYTES = 32 << 20


class CatalogError(RuntimeError):
    """三层兜底全失败。"""


@dataclass(slots=True)
class FetchResult:
    catalog: Any
    origin: str            # cache / remote / seed
    age_days: float        # 缓存年龄；remote 与 seed 为 0
    detail: str = ""       # 给用户看的说明

    @property
    def origin_label(self) -> str:
        return {
            "cache": "本地缓存",
            "remote": "远程更新",
            "seed": "内置种子",
        }.get(self.origin, self.origin)


def _age_days(path: Path) -> float:
    try:
        return max(0.0, (time.time() - path.stat().st_mtime) / 86400.0)
    except OSError:
        return float("inf")


def _read_json(path: Path) -> dict:
    raw = path.read_bytes()
    if not raw.strip():
        raise ValueError("文件为空")
    return json.loads(raw.decode("utf-8"))


#: 坏档留存的上限：超过就直接删，不让几百 MB 的废文件堆满缓存。
QUARANTINE_KEEP_BYTES = 64 << 20


def _quarantine(path: Path, reason: str) -> None:
    """把损坏的缓存改名留档，不直接删除。

    但很大的下载残片（几百 MB）留着没意义：占空间、没人看。
    超过 QUARANTINE_KEEP_BYTES 就直接删。
    """
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size > QUARANTINE_KEEP_BYTES:
        try:
            path.unlink()
            log.warning("缓存损坏（%s），%d MB 太大不留档，已删除",
                        reason, size >> 20)
            return
        except OSError as exc:
            log.warning("删除大坏档失败：%s", exc)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bad = path.with_name(f"{path.name}.bad-{stamp}")
    try:
        path.replace(bad)
        log.warning("缓存损坏（%s），已留档为 %s", reason, bad.name)
    except OSError as exc:
        log.warning("缓存损坏（%s），留档失败：%s", reason, exc)


# ============================================================ 分片（catalog > 2 GB）
#
# gguf-catalog 2026-12 起：catalog.json 超过 1.9 GB 会按 family 切成
# catalog.part-0001.json …，而 catalog.json 变成一份「索引」：
#   {"split": true, "part_count": N, "parts": [{file, size, sha256, models, families}],
#    "families": [{name, downloads, models(计数), parts}]}
# 索引里的 families 不带 models 正文，正文在各分片里。
#
# 客户端的做法：先拉 catalog.json；看是不是索引（split:true）；是就拉全部分片，
# 再按字节拼回一份完整 catalog.json。合并用字节拷贝，不整体反序列化（手机 OOM）。


def _top_key_pos(mm, key: bytes, start: int = 0):
    """找顶层键 "key": 的引号位置；找不到返回 None。

    只看「这一行前面只有空白」的匹配（json.dumps(indent=1) 顶层缩进 1 格，
    嵌套对象的键缩进更深），避免命中 tags 里同名的字符串或被嵌套的键。
    """
    pat = b'"' + key + b'":'
    pos = start
    while True:
        i = mm.find(pat, pos)
        if i < 0:
            return None
        nl = mm.rfind(b"\n", max(0, i - 64), i)
        head = mm[(nl + 1 if nl >= 0 else 0):i]
        if not head.strip(b" \t"):
            return i
        pos = i + 1


def _json_value_after(mm, i: int, limit: int = 4 << 20):
    """从 i（键的引号位置）出发，解出该键的小 JSON 值（parts/part_count 这类）。"""
    j = mm.find(b":", i)
    if j < 0:
        return None
    j += 1
    while j < len(mm) and mm[j:j + 1] in (b" ", b"\t", b"\r", b"\n"):
        j += 1
    chunk = bytes(mm[j:j + limit]).decode("utf-8", "replace")
    try:
        val, _end = json.JSONDecoder().raw_decode(chunk)
        return val
    except ValueError:
        return None


def peek_split(path: Path) -> dict | None:
    """如果是分片索引（split:true），返回 {"parts": [...], "part_count": N}；否则 None。

    快路径：不再 top_level_ranges 全盘扫（1.7GB 上要几分钟），改用
    mm.find 定位顶层 "split": / "part_count": / "parts": 三个键。
    """
    try:
        # 分片索引只是「family 名 + 计数 + parts 列表」的小文件（几十~几百 KB）；
        # 完整 catalog 动辄上百 MB。先按大小排掉大文件，省掉整盘找 "split": 的 9s。
        if path.stat().st_size > (8 << 20):
            return None
        with open(path, "rb") as fh:
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                i = _top_key_pos(mm, b"split")
                if i is None:
                    return None
                j = mm.find(b":", i) + 1
                while j < len(mm) and mm[j:j + 1] in (b" ", b"\t", b"\r", b"\n"):
                    j += 1
                if not (mm[j:j + 4] == b"true" or mm[j:j + 1] == b"1"):
                    return None
                parts: list = []
                pi = _top_key_pos(mm, b"parts", i)
                if pi is not None:
                    val = _json_value_after(mm, pi)
                    if isinstance(val, list):
                        parts = val
                pc = 0
                ci = _top_key_pos(mm, b"part_count", i)
                if ci is not None:
                    val = _json_value_after(mm, ci)
                    try:
                        pc = int(val or 0)
                    except (TypeError, ValueError):
                        pc = 0
                return {"parts": parts, "part_count": pc or len(parts)}
            finally:
                mm.close()
    except (OSError, ValueError):
        return None


def _part_families_range(mm) -> tuple[int, int] | None:
    """分片里 families 数组的 (start, end) 字节区间。

    快路径：split_catalog.py 写分片时 families 是 payload 的最后一个键，
    所以从顶层 "families" 一直量到文件尾就够了（不用 top_level_ranges 全盘扫
    —— 1.9GB 的分片那要几分钟）。快路径不成立就回落到 top_level_ranges。
    """
    i = _top_key_pos(mm, b"families")
    if i is not None:
        j = mm.find(b":", i) + 1
        while j < len(mm) and mm[j:j + 1] in (b" ", b"\t", b"\r", b"\n"):
            j += 1
        if mm[j:j + 1] == b"[":
            # 结尾形如：... ] 换行 } 换行 —— 只倒着看字节，不复制整个分片
            end = len(mm)
            while end > j and mm[end - 1:end] in (b" ", b"\t", b"\r", b"\n"):
                end -= 1
            if mm[end - 1:end] == b"}":
                end -= 1
                while end > j and mm[end - 1:end] in (b" ", b"\t", b"\r", b"\n"):
                    end -= 1
            if mm[end - 1:end] == b"]":
                return j, end
    try:
        rng = jsonstream.top_level_ranges(mm)
    except ValueError:
        return None
    return rng.get("families")


def merge_split_parts(index_path: Path, part_paths: list[Path], out_path: Path) -> None:
    """把分片索引 + 各分片合成一份完整 catalog.json。

    字节级搬运：索引里除 families 外的字段原样拷，families 用各分片的
    families 数组拼接。不整体 json.loads，内存只占几十 MB。
    """
    index_path = Path(index_path)
    out_path = Path(out_path)
    tmp = out_path.with_name(out_path.name + ".tmp")
    nl = bytes([10])
    with open(index_path, "rb") as fh:
        imm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            rng = jsonstream.top_level_ranges(imm)
            with open(tmp, "wb") as out:
                out.write(b"{" + nl)
                first = True
                for key, (a, b) in rng.items():
                    if key == "families":
                        continue
                    if not first:
                        out.write(b"," + nl)
                    first = False
                    out.write(json.dumps(key).encode("utf-8"))
                    out.write(b": ")
                    out.write(imm[a:b])
                out.write(b"," + nl + b'"families": [')
                first_fam = True
                for p in part_paths:
                    with open(p, "rb") as pfh:
                        pmm = mmap.mmap(pfh.fileno(), 0, access=mmap.ACCESS_READ)
                        try:
                            frange = _part_families_range(pmm)
                            if frange is None:
                                continue
                            fa, fb = frange
                            inner = pmm[fa:fb].strip()
                            if inner[:1] != b"[" or inner[-1:] != b"]":
                                raise ValueError("分片 families 不是数组：%s" % p.name)
                            body = inner[1:-1].strip()
                            if not body:
                                continue
                            if not first_fam:
                                out.write(b",")
                            out.write(nl)
                            out.write(body)
                            first_fam = False
                        finally:
                            pmm.close()
                out.write(nl + b"]" + nl + b"}" + nl)
        finally:
            imm.close()
    os.replace(tmp, out_path)


def split_part_paths(cfg: Config) -> list[Path]:
    """本地可能存在的分片文件（合并前的临时文件）。"""
    d = cfg.catalog_path.parent
    out: list[Path] = []
    try:
        for p in d.iterdir():
            n = p.name
            if n.startswith(cfg.catalog_path.name + ".part-"):
                out.append(p)
    except OSError:
        pass
    return out


def catalog_part_path(cfg: Config) -> Path:
    return cfg.catalog_path.with_name(cfg.catalog_path.name + ".part")


def purge_catalog_partial(cfg: Config) -> tuple[int, int]:
    """删掉 catalog 下载残留（.part / .part.state / .part.tmp）。

    用于索引更新被取消或失败之后：否则下次进度页会把上次没下完的几十 MB 当成已下。
    返回 (删除文件数, 释放字节数)。
    """
    part = catalog_part_path(cfg)
    count = 0
    freed = 0
    extra = list(split_part_paths(cfg)) + [
        part.with_name(part.name + ".merged")]
    for p in [part,
              part.with_name(part.name + ".state"),
              part.with_name(part.name + ".tmp"), *extra]:
        try:
            if p.exists():
                freed += p.stat().st_size
                p.unlink()
                count += 1
        except OSError as exc:
            log.debug("删除残留失败 %s：%s", p, exc)
    if count:
        log.info("已清理 catalog 下载残留 %d 个（%s）",
                 count, human_size(freed))
    return count, freed


def load_catalog_file(path: Path, *, origin: str = "cache",
                      status: Callable[[str], None] | None = None,
                      progress: Callable[[dict], None] | None = None):
    """小文件全量解析；大文件走 SQLite 索引（惰性视图）。"""
    path = Path(path)
    if catindex.is_large(path, LARGE_CATALOG_BYTES):
        if catindex.index_needs_build(path) and status:
            status("正在建立超大索引的本地索引（首次需几十秒）…")

        if progress is None:
            # 没有任何接进度事件的人：保持 None 一路传下去，
            # catindex.build_index 才会走「stderr 是终端就打一行进度」的兜底。
            # （v0.4.1 的静默黑屏 bug：这里造了闭包，build_index 的 _tty 永远 False）
            return catindex.load_indexed_catalog(path, origin=origin,
                                                progress=None)

        def on_index(ev: dict) -> None:
            ev = dict(ev)
            ev["phase"] = "index"
            progress(ev)

        return catindex.load_indexed_catalog(path, origin=origin,
                                            progress=on_index)
    return Catalog.from_json(_read_json(path), origin=origin)


def _file_sha256(path: Path) -> str:
    """整文件 sha256（分片落盘后校验用）。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(4 << 20)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


#: 默认 catalog 地址指向 Releases 的 latest 重定向。latest 可能指向任一 flavor
#: （镜像 catalog-YYYYMMDD ／ 官方 catalog-hf-YYYYMMDD），也可能被某个坏资产 404。
#: 失败时用 GitHub API 列出最近几次 Release，逐个试它们的 catalog.json。
RELEASES_API = "https://api.github.com/repos/ddtftx1/gguf-catalog/releases?per_page=8"
RELEASE_DL = ("https://github.com/ddtftx1/gguf-catalog/releases/download/"
              "%s/catalog.json")


def recent_catalog_urls(limit: int = 4) -> list[str]:
    """最近几次 catalog-* Release 的 catalog.json 下载地址（新的在前）。

    只看 catalog 开头、带 catalog.json 资产的 Release；拿不到就返回 []。
    """
    import urllib.request
    try:
        req = urllib.request.Request(RELEASES_API, headers={
            "User-Agent": "ggufmm", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 网络问题一律当作「拿不到」
        log.debug("列 Releases 失败：%s", exc)
        return []
    out: list[str] = []
    if not isinstance(data, list):
        return []
    for rel in data:
        if not isinstance(rel, dict):
            continue
        tag = str(rel.get("tag_name") or "")
        if not tag.startswith("catalog"):
            continue
        assets = rel.get("assets") or []
        if any(isinstance(a, dict) and a.get("name") == "catalog.json"
               for a in assets):
            out.append(RELEASE_DL % tag)
            if len(out) >= limit:
                break
    return out


class CatalogStore:
    def __init__(self, cfg: Config, http: HttpClient | None = None) -> None:
        self.cfg = cfg
        self.http = http or HttpClient(cfg.user_agent, cfg.http_timeout, cfg.max_retries)

    # ------------------------------------------------------------ 对外入口
    def load(self, *, force_refresh: bool = False,
             offline: bool = False,
             on_status: Callable[[str], None] | None = None,
             on_progress: Callable[[dict], None] | None = None,
             url: str | None = None) -> FetchResult:
        """按三级兜底取 catalog。

        force_refresh=True 时跳过 TTL 检查（但仍保留缓存）。
        offline=True 时完全不发网络请求。
        url 非空则本次拉取改用这个地址（TUI 的自定义链接）。
        """
        def status(msg: str) -> None:
            if on_status:
                try:
                    on_status(msg)
                except Exception:
                    log.debug("状态回调异常", exc_info=True)

        if on_progress is None:
            # 同样：别造空壳闭包。否则 load_catalog_file / build_index 一路
            # 收到「非 None」的回调，TTY 进度永远不显示。
            progress = None
        else:
            def progress(ev: dict) -> None:
                """进度事件（dict）。下载阶段 phase=download，建索引阶段 phase=index。"""
                on_progress(ev)

        cache = self.cfg.catalog_path
        age = _age_days(cache)

        # ---- 1. 缓存命中 ----
        if cache.exists() and not force_refresh:
            if age <= self.cfg.cache_ttl_days:
                try:
                    cat = load_catalog_file(cache, origin="cache", status=status,
                                            progress=progress)
                    status(f"使用本地缓存（{age:.1f} 天前）")
                    return FetchResult(cat, "cache", age,
                                       f"缓存 {age:.1f} 天，未超过 {self.cfg.cache_ttl_days:g} 天")
                except (ValueError, json.JSONDecodeError, OSError) as exc:
                    log.warning("缓存解析失败：%s", exc)
                    _quarantine(cache, str(exc))
            else:
                log.info("缓存已 %.1f 天，超过 TTL %.1f 天", age, self.cfg.cache_ttl_days)

        # ---- 2. 远程 ----
        if not offline:
            status("正在拉取远程 catalog…")
            try:
                cat = self._fetch_remote(status=status, progress=progress,
                                         url=url)
                status("远程 catalog 已更新")
                return FetchResult(cat, "remote", 0.0, "来自远程发布")
            except (HttpError, ValueError, json.JSONDecodeError, OSError) as exc:
                log.warning("远程拉取失败：%s", exc)
                status(f"远程失败（{exc}），尝试本地缓存")
                # 远程失败 → 退回过期缓存（关键：不清空）
                if cache.exists():
                    try:
                        cat = load_catalog_file(cache, origin="cache", status=status,
                                                progress=progress)
                        return FetchResult(
                            cat, "cache", age,
                            f"远程不可用，沿用 {age:.1f} 天前的缓存（{exc}）"
                        )
                    except (ValueError, json.JSONDecodeError, OSError) as bad:
                        log.warning("过期缓存也无法使用：%s", bad)
                        _quarantine(cache, str(bad))

        # ---- 3. 种子 ----
        status("使用内置种子 catalog")
        return self._load_seed()

    # ------------------------------------------------------------ 远程
    def _fetch_remote(self, status: Callable[[str], None] | None = None,
                      progress: Callable[[dict], None] | None = None,
                      url: str | None = None):
        url = url or self.cfg.catalog_url
        # 默认地址（没传自定义 url）失败时：换最近几次 Release 的资产再试。
        tried: list[str] = []
        candidates = [url]
        if not url or url == self.cfg.catalog_url:
            for u in recent_catalog_urls():
                if u not in candidates:
                    candidates.append(u)
        last_exc: Exception | None = None
        for i, u in enumerate(candidates):
            try:
                return self._fetch_remote_once(u, status=status, progress=progress)
            except (HttpError, ValueError, OSError) as exc:
                last_exc = exc
                tried.append(u)
                if i + 1 < len(candidates):
                    log.warning("catalog 拉取失败（%s），换下一个资产：%s", exc, u)
                    if status:
                        status(f"远程失败，换最近资产重试（{i + 2}/{len(candidates)}）…")
        if last_exc is not None:
            raise last_exc
        raise ValueError("没有可用的 catalog 地址")

    def _fetch_remote_once(self, url: str,
                           status: Callable[[str], None] | None = None,
                           progress: Callable[[dict], None] | None = None):
        log.info("GET %s", url)
        streamer = getattr(self.http, "download_file", None)
        if callable(streamer):
            cat, size = self._fetch_remote_stream(url, status=status,
                                                  progress=progress)
        else:
            # 测试/自定义 http 只实现了 get_bytes：保留旧路径
            body = self.http.get_bytes(url, limit=MAX_CATALOG_BYTES)
            if not body.strip():
                raise ValueError("远程返回空响应")
            raw = json.loads(body.decode("utf-8"))
            cat = Catalog.from_json(raw, origin="remote")
            size = len(body)
            atomic_write_bytes(self.cfg.catalog_path, body)

        try:
            atomic_write_json_meta(self.cfg.catalog_meta_path, {
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "url": url,
                "bytes": size,
                "generated_at": getattr(cat, "generated_at", ""),
                "source": getattr(cat, "source", ""),
                "stats": getattr(cat, "stats", {}),
            })
        except OSError as exc:
            log.debug("写 meta 失败：%s", exc)

        log.info("catalog 已缓存：%d 字节，%d 家族 / %d 模型 / %d 文件",
                 size, len(cat.families), cat.model_count, cat.file_count)
        return cat

    def _fetch_remote_stream(self, url: str,
                             status: Callable[[str], None] | None = None,
                             progress: Callable[[dict], None] | None = None):
        """流式下载到 .part，完整后再验证/建索引并原子换入。"""
        part = self.cfg.catalog_path.with_name(self.cfg.catalog_path.name + ".part")

        def on_progress(done: int, total: int) -> None:
            # 每 1MiB 一个事件：进度页需要连续数据，主循环自己会节流重绘
            if progress:
                progress({"phase": "download", "done": done, "total": total,
                          "label": "catalog.json"})
            if status and total and done and done % (16 << 20) < (1 << 20):
                try:
                    status(f"正在拉取远程 catalog… {done * 100 // total}%")
                except Exception:
                    pass

        on_index = None
        if progress is not None:
            def on_index(ev: dict) -> None:
                ev = dict(ev)
                ev["phase"] = "index"
                progress(ev)

        try:
            self.http.download_file(url, part, progress=on_progress)
        except IndexBuildCancelled:
            raise                       # 用户取消：直接透给上层，别当网络错误
        except HttpError:
            raise
        except Exception as exc:  # 保底：把未知错误也归到 HttpError
            raise HttpError(f"下载 catalog 失败: {exc}（{url}）", None, url) from exc

        if not part.exists() or part.stat().st_size == 0:
            raise ValueError("远程返回空响应")

        # 分片索引（catalog > 1.9 GB）：先拉齐各分片再拼回一份完整 catalog。
        try:
            sp = peek_split(part)
            if sp is not None:
                nparts = max(int(sp.get("part_count") or 0), len(sp.get("parts") or []))
                if status:
                    status(f"catalog 已分片（共 {nparts} 片），正在拉取分片…")
                paths = self._fetch_split_parts(url, sp, part,
                                               status=status, progress=progress)
                if status:
                    status("正在合并分片…")
                merged = part.with_name(part.name + ".merged")
                merge_split_parts(part, paths, merged)
                for p in paths:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                os.replace(merged, part)
        except (IndexBuildCancelled, HttpError):
            raise
        except (ValueError, OSError) as exc:
            log.warning("分片拉取/合并失败：%s", exc)
            raise

        try:
            if catindex.is_large(part, LARGE_CATALOG_BYTES):
                if status:
                    status("正在校验并建立本地索引…")
                part_idx = catindex._index_path_of(part)
                if not catindex.is_fresh(part, part_idx):
                    catindex.build_index(part, part_idx, progress=on_index)
                # 先把 json 换入，再把索引换入（中途崩溃 → 索引 stale → 自动重建）
                os.replace(part, self.cfg.catalog_path)
                os.replace(part_idx, catindex._index_path_of(self.cfg.catalog_path))
                cat = catindex.load_indexed_catalog(self.cfg.catalog_path,
                                                    origin="remote")
            else:
                raw = json.loads(part.read_text(encoding="utf-8"))
                cat = Catalog.from_json(raw, origin="remote")
                os.replace(part, self.cfg.catalog_path)
        except (ValueError, json.JSONDecodeError, OSError) as exc:
            # 下载到的内容不合法：留档，绝不覆盖现有缓存
            log.warning("远程 catalog 校验失败：%s", exc)
            _quarantine(part, f"远程内容无效: {exc}")
            raise
        return cat, self.cfg.catalog_path.stat().st_size

    def _fetch_split_parts(self, url: str, info: dict, index_part: Path, *,
                           status: Callable[[str], None] | None = None,
                           progress: Callable[[dict], None] | None = None) -> list[Path]:
        """把分片索引里列出的每个分片下载到 index_part 旁边，返回按顺序的路径列表。"""
        base = url.rsplit("/", 1)[0] + "/"
        items = info.get("parts") or []
        out: list[Path] = []
        for i, item in enumerate(items, 1):
            name = str((item or {}).get("file") or "")
            if not name or "/" in name or ".." in name:
                raise ValueError(f"分片文件名非法：{name!r}")
            suffix = name.split("catalog.part-")[-1]
            # 名字要和 split_part_paths() 的约定一致（catalog.json.part-0001.json），
            # 否则 purge_catalog_partial 找不到它们，取消/失败后残留不清。
            dest = index_part.with_name(index_part.name + "-" + suffix)
            want_size = int((item or {}).get("size") or 0)
            want_sha = str((item or {}).get("sha256") or "").strip().lower()
            if dest.exists() and want_size and dest.stat().st_size == want_size:
                if not want_sha or _file_sha256(dest) == want_sha:
                    out.append(dest)
                    continue
                log.warning("分片缓存 sha256 不符，重下：%s", dest.name)
            part_url = urljoin(base, name)
            if status:
                status(f"正在拉取分片 {i}/{len(items)}：{name}")

            def on_prog(done: int, total: int, _i=i, _n=len(items), _name=name) -> None:
                if progress and total:
                    progress({"phase": "download", "done": done, "total": total,
                              "label": f"{_name} ({_i}/{_n})"})

            self.http.download_file(part_url, dest, expected_size=want_size or None,
                                    progress=on_prog)
            if want_sha:
                got = _file_sha256(dest)
                if got != want_sha:
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                    raise ValueError(
                        "分片 sha256 不符：%s（期望 %s…，实得 %s…）"
                        % (name, want_sha[:12], got[:12]))
            out.append(dest)
        return out


    # ------------------------------------------------------------ 种子
    def _load_seed(self) -> FetchResult:
        seed = SEED_CATALOG_PATH
        if not seed.exists():
            raise CatalogError(
                f"远程不可用且找不到内置种子：{seed}\n"
                "请检查网络，或确认安装包完整（ggufmm/data/seed_catalog.json）"
            )
        try:
            cat = load_catalog_file(seed, origin="seed")
        except (ValueError, json.JSONDecodeError, OSError) as exc:
            raise CatalogError(f"内置种子损坏：{exc}") from exc

        log.warning("使用内置种子：%d 家族 / %d 模型", len(cat.families), cat.model_count)
        return FetchResult(cat, "seed", 0.0,
                           "离线/远程不可用，展示内置种子（内容为精简快照）")

    # ------------------------------------------------------------ 元信息
    def meta(self) -> dict:
        try:
            return json.loads(self.cfg.catalog_meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def cache_age_days(self) -> float:
        return _age_days(self.cfg.catalog_path)


def atomic_write_json_meta(path: Path, obj: dict) -> None:
    atomic_write_bytes(path, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))
