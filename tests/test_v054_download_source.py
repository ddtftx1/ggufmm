#!/usr/bin/env python3
"""v0.5.4：下载源选择（设置页 mirror/official/auto）+ 主源失败换备源 + 默认 catalog 失败换最近资产。"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ggufmm.config import (Config, load_config, save_download_base,
                           _norm_download_base)
from ggufmm.download import Downloader, download_bases, resolve_download_base
from ggufmm.models import Catalog
from ggufmm import catalog_store as cs
from ggufmm import tui

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f" ✓ {name}")
    else:
        failed += 1
        print(f" ✗ {name}" + (f"  [{extra}]" if extra else ""))


TMP = Path(tempfile.mkdtemp(prefix="ggufmm_v054_"))

# ============================================================ A
print("--- A. download_bases / resolve_download_base ---")
c = Config()
check("空 download_base → 主源跟 catalog.endpoint",
      resolve_download_base(c, Catalog(endpoint="https://huggingface.co")) == "https://huggingface.co")
b = download_bases(c, Catalog(endpoint="https://huggingface.co"))
check("auto：主 hf 官方 → 备 hf-mirror", b == ["https://huggingface.co", "https://hf-mirror.com"], str(b))
b2 = download_bases(c, Catalog(endpoint="https://hf-mirror.com"))
check("auto：主 hf-mirror → 备 huggingface", b2[0] == "https://hf-mirror.com" and b2[1] == "https://huggingface.co", str(b2))
b3 = download_bases(c, None)
check("auto 无 catalog → 主 hf-mirror", b3[0] == "https://hf-mirror.com", str(b3))

c_mirror = Config(download_base="https://hf-mirror.com")
check("钉了镜像 → 只这一个 base", download_bases(c_mirror, None) == ["https://hf-mirror.com"])
c_off = Config(download_base="https://huggingface.co")
check("钉了官方 → 只这一个 base", download_bases(c_off, None) == ["https://huggingface.co"])

# ============================================================ B
print("--- B. Downloader.base_urls ---")
cfg_auto = Config(model_dir=TMP / "m", cache_dir=TMP / "c", config_dir=TMP / "conf")
cfg_auto.ensure_dirs()
dl = Downloader(cfg_auto)
check("auto 时 base_urls 有两个", dl.base_urls == ["https://hf-mirror.com", "https://huggingface.co"], str(dl.base_urls))
dl2 = Downloader(Config(download_base="https://huggingface.co"))
check("钉官方时 base_urls 只有一个", dl2.base_urls == ["https://huggingface.co"], str(dl2.base_urls))
dl3 = Downloader(cfg_auto, base_url="http://127.0.0.1:1")
check("显式 base_url 时第一个是它", dl3.base_urls[0] == "http://127.0.0.1:1", str(dl3.base_urls))
check("显式 base_url 时仍有备选", len(dl3.base_urls) >= 2, str(dl3.base_urls))

# ============================================================ C
print("--- C. 设置页下载源子菜单 ---")
conf_dir = TMP / "conf"
conf_dir.mkdir(parents=True, exist_ok=True)
cfgp = conf_dir / "config.toml"
cfgp.write_text('model_dir = "~/models"\n', encoding="utf-8")

cfg = load_config(None, dict(model_dir=str(TMP / "model"),
                             cache_dir=str(TMP / "cache")), ensure_dirs=True)
cfg.config_dir = conf_dir
app = tui.App(cfg, offline=True)
app.fetch = type("FR", (), {"catalog": Catalog(), "origin": "seed",
                             "origin_label": "种子", "detail": "", "age_days": 0.0})()
app.rebuild()

items = tui.settings_items()
check("settings_items 第 2 项是 download_source",
      [k for k, _, _ in items][:2] == ["refresh", "download_source"],
      str([k for k, _, _ in items]))
check("download_source 行有标题「下载源」",
      "下载源" in items[1][1], items[1][1])

app.show_settings = True
app.settings_cursor = 1
app.activate_setting()
check("Enter 在下载源 → 开子菜单", app.dlsrc_pick is True)
check("子菜单三行", len(app.dlsrc_rows) == 3, str(len(app.dlsrc_rows)))
check("行是 mirror/official/auto",
      [r[0] for r in app.dlsrc_rows] == ["mirror", "official", "auto"],
      str([r[0] for r in app.dlsrc_rows]))
check("当前是 auto → 游标记在 auto", app.dlsrc_cursor == 2, str(app.dlsrc_cursor))

# ↓ 到 mirror 并 Enter
tui._handle_key(app, curses_up := 0)  # placeholder no-op


import curses  # noqa: E402

def key(app, ch):
    return tui._handle_key(app, ch)


key(app, curses.KEY_UP)
key(app, curses.KEY_UP)
check("↑↑ 到 mirror", app.dlsrc_cursor == 0, str(app.dlsrc_cursor))
key(app, 10)
check("Enter → 关子菜单", app.dlsrc_pick is False)
check("cfg.download_base 变 mirror", app.cfg.download_base == "https://hf-mirror.com", app.cfg.download_base)
check("写进 config.toml", 'download_base = "https://hf-mirror.com"' in cfgp.read_text(encoding="utf-8"),
      cfgp.read_text(encoding="utf-8"))
check("原 model_dir 行还在", 'model_dir = "~/models"' in cfgp.read_text(encoding="utf-8"))
check("状态提示含 镜像源", "镜像源" in app.status, app.status)

# 再切 official
app.show_settings = True
app.settings_cursor = 1
app.activate_setting()
check("重开子菜单：游标在 mirror", app.dlsrc_cursor == 0, str(app.dlsrc_cursor))
key(app, curses.KEY_DOWN)
key(app, 10)
check("切到 official", app.cfg.download_base == "https://huggingface.co", app.cfg.download_base)
check("config.toml 更新到官方", 'download_base = "https://huggingface.co"' in cfgp.read_text(encoding="utf-8"))

# 再切 auto（写空串）
app.show_settings = True
app.settings_cursor = 1
app.activate_setting()
key(app, curses.KEY_DOWN)
key(app, curses.KEY_DOWN)
key(app, 10)
check("切回 auto → download_base 空", app.cfg.download_base == "", repr(app.cfg.download_base))

# Esc 关闭子菜单
app.show_settings = True
app.settings_cursor = 1
app.activate_setting()
key(app, 27)
check("Esc 关子菜单", app.dlsrc_pick is False)
check("Esc 不动 config", app.cfg.download_base == "")

# ============================================================ D
print("--- D. _norm_download_base / save_download_base ---")
check("preset mirror → URL", _norm_download_base("mirror") == "https://hf-mirror.com")
check("preset official → URL", _norm_download_base("official") == "https://huggingface.co")
check("空 → 空串", _norm_download_base("") == "")
check("URL 尾斜杠去掉", _norm_download_base("https://x.com/") == "https://x.com")

cd = TMP / "saveconf"
check("新目录 save 成功", save_download_base(cd, "https://hf-mirror.com") is True)
check("新文件只有一行", (cd / "config.toml").read_text(encoding="utf-8").strip()
      == 'download_base = "https://hf-mirror.com"')
save_download_base(cd, "")
txt = (cd / "config.toml").read_text(encoding="utf-8")
check("改空：行数不膨胀", txt.count("download_base") == 1, txt)

# ============================================================ E
print("--- E. 主源失败换备源（本地 HTTP） ---")
import http.server, threading

BODY = b"GGUF" + b"\x00" * 4092
hits = {"good": 0}


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/bad/"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        hits["good"] += 1
        rng = self.headers.get("Range")
        start = 0
        if rng and rng.startswith("bytes="):
            try:
                start = int(rng.split("=")[1].split("-")[0])
            except ValueError:
                start = 0
        chunk = BODY[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(chunk)))
        if start:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, len(BODY) - 1, len(BODY)))
        self.end_headers()
        self.wfile.write(chunk)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

from ggufmm.models import CatalogFile
from ggufmm.download import Downloader, STATUS_VERIFIED

cfg2 = Config(model_dir=TMP / "m2", cache_dir=TMP / "c2")
cfg2.ensure_dirs()
dl = Downloader(cfg2)
f = CatalogFile(path="a.gguf", file_name="a.gguf", size=len(BODY), kind="gguf",
                quant_label="Q4_K_M", quant_raw="Q4_K_M", sha256="")
# 主源 404（/bad/...），备源是“好”的 —— 但 base 是 URL 前缀，得用本地服务器两路径
# 改成两个 base：主 = http://127.0.0.1:port/bad ；备 = http://127.0.0.1:port
dl.base_urls = [f"http://127.0.0.1:{port}/bad", f"http://127.0.0.1:{port}"]
dl.base_url = dl.base_urls[0]
task = dl.fetch("o/r", f)
check("主源 404 → 换备源后成功", task.status == STATUS_VERIFIED, task.status + " " + task.detail)
check("备源确实被请求过", hits["good"] > 0, str(hits))

# 取消时不要换源重试
task2 = dl.fetch("o/r2", CatalogFile(path="b.gguf", file_name="b.gguf", size=len(BODY),
                                    kind="gguf", quant_label="Q4_K_M",
                                    quant_raw="Q4_K_M", sha256=""),
                  cancel=lambda: True)
check("取消不重试备源", task2.status in ("cancelled", "skipped"), task2.status)

srv.shutdown()

print()
print("=" * 50)
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
