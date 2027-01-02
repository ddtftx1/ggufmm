"""配置：TOML 优先，回落 JSON；环境变量与命令行覆盖。

v2 只消费静态 catalog，因此不再有 sources / pages / rate limit 之类的爬取参数。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

try:  # Python 3.11+
    import tomllib as _toml_reader  # type: ignore
except ModuleNotFoundError:  # pragma: no cover
    _toml_reader = None  # type: ignore

DEFAULT_CONFIG_NAME = "config.toml"

#: 首选发布地址（GitHub Releases 的 latest 重定向）
DEFAULT_CATALOG_URL = (
    "https://github.com/ddtftx1/gguf-catalog/releases/latest/download/catalog.json"
)

#: 模型文件的下载源（拼 resolve 直链用）。默认走国内镜像；
#: 国外/直连用户可在 config.toml 里改成 https://huggingface.co
DEFAULT_DOWNLOAD_BASE = "https://hf-mirror.com"

#: 下载源的两个预设（设置页里可一键切换，写进 config.toml 的 download_base）
DOWNLOAD_SOURCES = (
    ("mirror", "镜像源", "https://hf-mirror.com"),
    ("official", "官方源", "https://huggingface.co"),
)

PACKAGE_DIR = Path(__file__).resolve().parent
#: 内置种子（断网也能打开 TUI）
SEED_CATALOG_PATH = PACKAGE_DIR / "data" / "seed_catalog.json"


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(value)))


def default_model_dir() -> Path:
    return Path(_expand(os.environ.get("GGUFMM_MODEL_DIR") or "~/model"))


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or "~/.cache"
    return Path(_expand(os.path.join(base, "ggufmm")))


def default_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(_expand(os.path.join(base, "ggufmm")))


@dataclass(slots=True)
class Config:
    model_dir: Path = field(default_factory=default_model_dir)
    cache_dir: Path = field(default_factory=default_cache_dir)
    config_dir: Path = field(default_factory=default_config_dir)

    #: 静态索引来源
    catalog_url: str = DEFAULT_CATALOG_URL
    #: 模型文件下载源（resolve 直链的 base）。空 = 用 catalog 里的 endpoint，
    #: 再不行回落 DEFAULT_DOWNLOAD_BASE。
    download_base: str = ""
    #: 本地清单有效期（天）。未过期完全不联网。
    cache_ttl_days: float = 7.0
    #: 连接数固定 32，不可配置（见 net.CONNECTIONS）。
    #: 旧版的 max_concurrent 实际从未生效，已删除，以免误导。
    #: quick = magic + size；strict = 再加 sha256
    verify_mode: str = "quick"

    http_timeout: float = 30.0
    max_retries: int = 3
    user_agent: str = "ggufmm/0.2 (+llama.cpp; termux)"

    # ---- TUI ----
    tui_default: bool = True
    tui_confirm_before_download: bool = True

    # ---- 派生路径 ----
    @property
    def catalog_path(self) -> Path:
        """本地清单缓存。"""
        return self.cache_dir / "catalog.json"

    @property
    def catalog_meta_path(self) -> Path:
        """附带元数据：抓取时间、来源 URL、generated_at。"""
        return self.cache_dir / "catalog.meta.json"

    @property
    def log_path(self) -> Path:
        return self.cache_dir / "ggufmm.log"

    @property
    def incoming_dir(self) -> Path:
        """断点续传用的 .part 所在目录。"""
        return self.model_dir / ".incomplete"

    def ensure_dirs(self) -> None:
        for p in (self.model_dir, self.cache_dir, self.config_dir, self.incoming_dir):
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise RuntimeError(
                    f"无法创建目录 {p}: {exc}（检查 --model-dir / --cache-dir）"
                ) from exc

    def replace(self, **kwargs: Any) -> "Config":
        return replace(self, **kwargs)


def _load_raw(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text) or {}
    if _toml_reader is not None:
        return _toml_reader.loads(text)
    raise RuntimeError(
        "当前 Python 不支持 tomllib 解析 TOML，请改用 config.json 或升级到 Python 3.11+"
    )


#: config.toml 里可能写预设名（mirror / official）或直写 URL
_DOWNLOAD_PRESETS = {k: url for k, _name, url in DOWNLOAD_SOURCES}


def _norm_download_base(value: Any) -> str:
    """把 download_base 归一成 URL；预设名（mirror/official）改成对应 URL。"""
    text = str(value or "").strip()
    if not text:
        return ""
    low = text.lower()
    if low in _DOWNLOAD_PRESETS:
        return _DOWNLOAD_PRESETS[low]
    return text.rstrip("/")


def save_download_base(config_dir: Path, url: str) -> bool:
    """把 download_base 写回 config.toml（设置页切换下载源用）。

    没有 config.toml 就新建一个只带 download_base 的；已有就只改/加这一行，
    其它行原样保留。返回是否成功。
    """
    path = Path(config_dir) / DEFAULT_CONFIG_NAME
    url = str(url or "").strip()
    line = 'download_base = "%s"' % url
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            lines = path.read_text(encoding="utf-8").splitlines()
            out = []
            done = False
            for ln in lines:
                stripped = ln.split("#", 1)[0].strip()
                if stripped.startswith("download_base"):
                    if not done:
                        out.append(line)
                        done = True
                    continue
                out.append(ln)
            if not done:
                out.append(line)
            path.write_text("\n".join(out) + "\n", encoding="utf-8")
        else:
            path.write_text(line + "\n", encoding="utf-8")
        return True
    except OSError:
        return False


def _as_int(raw: Any, key: str, default: int) -> int:
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"配置项 {key} 必须是整数，收到 {raw!r}") from exc


def _as_float(raw: Any, key: str, default: float) -> float:
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"配置项 {key} 必须是数字，收到 {raw!r}") from exc


def load_config(explicit_path: str | os.PathLike[str] | None = None,
                overrides: dict[str, Any] | None = None,
                *, ensure_dirs: bool = True) -> Config:
    """优先级：默认值 < 配置文件 < 环境变量 < 命令行覆盖。"""
    config_dir = default_config_dir()
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(_expand(str(explicit_path))))
    else:
        candidates.extend([
            config_dir / "config.toml",
            config_dir / "config.json",
            Path.cwd() / DEFAULT_CONFIG_NAME,
        ])

    raw: dict[str, Any] = {}
    for cand in candidates:
        if cand.exists():
            raw = _load_raw(cand)
            break

    cfg = Config(
        catalog_url=str(raw.get("catalog_url") or DEFAULT_CATALOG_URL),
        download_base=_norm_download_base(raw.get("download_base")),
        cache_ttl_days=_as_float(raw.get("cache_ttl_days"), "cache_ttl_days", 7.0),
        verify_mode=str(raw.get("verify_mode") or "quick").lower(),
        http_timeout=_as_float(raw.get("http_timeout"), "http_timeout", 30.0),
        max_retries=_as_int(raw.get("max_retries"), "max_retries", 3),
        user_agent=str(raw.get("user_agent") or Config.user_agent),
        config_dir=config_dir,
        tui_default=bool(raw.get("tui_default", True)),
        tui_confirm_before_download=bool(raw.get("tui_confirm_before_download", True)),
    )

    if raw.get("model_dir"):
        cfg.model_dir = Path(_expand(str(raw["model_dir"])))
    if raw.get("cache_dir"):
        cfg.cache_dir = Path(_expand(str(raw["cache_dir"])))

    env = os.environ
    if env.get("GGUFMM_MODEL_DIR"):
        cfg.model_dir = Path(_expand(env["GGUFMM_MODEL_DIR"]))
    if env.get("GGUFMM_CACHE_DIR"):
        cfg.cache_dir = Path(_expand(env["GGUFMM_CACHE_DIR"]))
    if env.get("GGUFMM_CATALOG_URL"):
        cfg.catalog_url = env["GGUFMM_CATALOG_URL"]
    if env.get("GGUFMM_DOWNLOAD_BASE"):
        cfg.download_base = _norm_download_base(env["GGUFMM_DOWNLOAD_BASE"])
    if env.get("GGUFMM_TTL_DAYS"):
        cfg.cache_ttl_days = float(env["GGUFMM_TTL_DAYS"])
    if env.get("GGUFMM_VERIFY_MODE"):
        cfg.verify_mode = env["GGUFMM_VERIFY_MODE"].lower()

    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if key in ("model_dir", "cache_dir"):
            setattr(cfg, key, Path(_expand(str(value))))
        elif key == "verify_mode":
            cfg.verify_mode = str(value).lower()
        elif hasattr(cfg, key):
            setattr(cfg, key, value)

    if cfg.verify_mode not in ("quick", "strict"):
        cfg.verify_mode = "quick"
    if cfg.cache_ttl_days < 0:
        cfg.cache_ttl_days = 0.0

    if ensure_dirs:
        cfg.ensure_dirs()
    return cfg


CONFIG_EXAMPLE = """# ggufmm 配置示例 (TOML)
# 位置：$XDG_CONFIG_HOME/ggufmm/config.toml 或当前目录 config.toml

# 模型落盘目录，默认 $HOME/model
model_dir = "~/model"

# 清单缓存目录，默认 $XDG_CACHE_HOME/ggufmm
cache_dir = "~/.cache/ggufmm"

# 静态索引地址。拉取失败时保留旧缓存，不会清空。
catalog_url = "https://github.com/ddtftx1/gguf-catalog/releases/latest/download/catalog.json"

# 清单有效期（天）。未过期时启动完全不联网。
cache_ttl_days = 7

# 模型文件下载源（resolve 直链的 base）。留空 = 跟随 catalog 的 endpoint。
# 国内默认 hf-mirror.com；直连用 https://huggingface.co
download_base = ""

# quick（magic + 大小）| strict（额外全量 sha256）
verify_mode = "quick"

# 网络
http_timeout = 30
max_retries = 3
user_agent = "ggufmm/0.2 (+llama.cpp; termux)"

# 无参数启动时是否直接进入 TUI
tui_default = true
tui_confirm_before_download = true

# 若想改用自建镜像，把它指向你自己的 catalog.json
# catalog_url = "https://example.com/catalog.json"
"""