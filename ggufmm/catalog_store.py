"""catalog 存储层：拉取、缓存、TTL、三级兜底。

三级兜底顺序（严格按需求）：
  1. 本地缓存，若未过期（cache_ttl_days 内）→ 直接返回，完全不联网
  2. 远程 catalog_url（GitHub Releases latest）
  3. 内置 seed_catalog.json

红线：
  * 远程拉取失败 **不清空** 本地缓存
  * 本地缓存损坏时保留原文件（改名留档），再走远程/种子
  * 写缓存一律原子替换，绝不出现写了一半的 catalog.json
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import SEED_CATALOG_PATH, Config
from .logs import get_logger
from .models import Catalog
from .net import HttpClient, HttpError, atomic_write_bytes

log = get_logger("catalog")

MAX_CATALOG_BYTES = 128 << 20      # 128MiB，超出视为异常响应


class CatalogError(RuntimeError):
    """三层兜底全失败。"""


@dataclass(slots=True)
class FetchResult:
    catalog: Catalog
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


def _quarantine(path: Path, reason: str) -> None:
    """把损坏的缓存改名留档，不直接删除。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bad = path.with_name(f"{path.name}.bad-{stamp}")
    try:
        path.replace(bad)
        log.warning("缓存损坏（%s），已留档为 %s", reason, bad.name)
    except OSError as exc:
        log.warning("缓存损坏（%s），留档失败：%s", reason, exc)


class CatalogStore:
    def __init__(self, cfg: Config, http: HttpClient | None = None) -> None:
        self.cfg = cfg
        self.http = http or HttpClient(cfg.user_agent, cfg.http_timeout, cfg.max_retries)

    # ------------------------------------------------------------ 对外入口
    def load(self, *, force_refresh: bool = False,
             offline: bool = False,
             on_status: Callable[[str], None] | None = None) -> FetchResult:
        """按三级兜底取 catalog。

        force_refresh=True 时跳过 TTL 检查（但仍保留缓存）。
        offline=True 时完全不发网络请求。
        """
        def status(msg: str) -> None:
            if on_status:
                try:
                    on_status(msg)
                except Exception:
                    log.debug("状态回调异常", exc_info=True)

        cache = self.cfg.catalog_path
        age = _age_days(cache)

        # ---- 1. 缓存命中 ----
        if cache.exists() and not force_refresh:
            if age <= self.cfg.cache_ttl_days:
                try:
                    cat = Catalog.from_json(_read_json(cache), origin="cache")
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
                cat = self._fetch_remote()
                status("远程 catalog 已更新")
                return FetchResult(cat, "remote", 0.0, "来自远程发布")
            except (HttpError, ValueError, json.JSONDecodeError, OSError) as exc:
                log.warning("远程拉取失败：%s", exc)
                status(f"远程失败（{exc}），尝试本地缓存")
                # 远程失败 → 退回过期缓存（关键：不清空）
                if cache.exists():
                    try:
                        cat = Catalog.from_json(_read_json(cache), origin="cache")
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
    def _fetch_remote(self) -> Catalog:
        url = self.cfg.catalog_url
        log.info("GET %s", url)
        body = self.http.get_bytes(url, limit=MAX_CATALOG_BYTES)

        if not body.strip():
            raise ValueError("远程返回空响应")

        # 先验证是合法 JSON 再落盘，避免写入半截内容
        raw = json.loads(body.decode("utf-8"))
        cat = Catalog.from_json(raw, origin="remote")

        try:
            atomic_write_json_meta(self.cfg.catalog_meta_path, {
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "url": url,
                "bytes": len(body),
                "generated_at": cat.generated_at,
                "source": cat.source,
                "stats": cat.stats,
            })
        except OSError as exc:
            log.debug("写 meta 失败：%s", exc)

        # 原子落盘
        atomic_write_bytes(self.cfg.catalog_path, body)
        log.info("catalog 已缓存：%d 字节，%d 家族 / %d 模型 / %d 文件",
                 len(body), len(cat.families), cat.model_count, cat.file_count)
        return cat

    # ------------------------------------------------------------ 种子
    def _load_seed(self) -> FetchResult:
        seed = SEED_CATALOG_PATH
        if not seed.exists():
            raise CatalogError(
                f"远程不可用且找不到内置种子：{seed}\n"
                "请检查网络，或确认安装包完整（ggufmm/data/seed_catalog.json）"
            )
        try:
            cat = Catalog.from_json(_read_json(seed), origin="seed")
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