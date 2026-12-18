"""项目链接与「在浏览器打开」。

设置页要能直达仓库原址和作者主页，所以 URL 集中放这里，不散落在 TUI 里。
打开方式按平台探测：Termux 用 termux-open-url，Linux 用 xdg-open，
macOS 用 open，Windows 用 os.startfile，最后回落 webbrowser。
"""

from __future__ import annotations

#: 本项目仓库
PROJECT_URL = "https://github.com/ddtftx1/ggufmm"
#: 索引（catalog.json）仓库
CATALOG_REPO_URL = "https://github.com/ddtftx1/gguf-catalog"
#: 作者主页
AUTHOR_URL = "https://github.com/ddtftx1"

#: 设置页里列出的链接：(名称, URL)
LINKS: tuple[tuple[str, str], ...] = (
    ("项目仓库", PROJECT_URL),
    ("索引仓库", CATALOG_REPO_URL),
    ("作者主页", AUTHOR_URL),
)


def open_url(url: str) -> tuple[bool, str]:
    """用系统方式打开 URL。返回 (是否成功, 给人看的说明)。

    在 TUI 里调用也没问题：子进程的 stdin/stdout/stderr 全接 /dev/null，
    并且 start_new_session=True，不会抢终端控制权。
    """
    import os
    import shutil
    import subprocess

    # Windows
    if hasattr(os, "startfile"):
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True, f"已打开：{url}"
        except OSError:
            pass

    for cmd in ("termux-open-url", "xdg-open", "open"):
        exe = shutil.which(cmd)
        if not exe:
            continue
        try:
            subprocess.Popen(
                [exe, url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, f"已用 {cmd} 打开：{url}"
        except OSError:
            continue

    try:
        import webbrowser

        if webbrowser.open(url):
            return True, f"已打开：{url}"
    except Exception:            # noqa: BLE001 - 打不开就回落成手动提示
        pass

    return False, f"没有可用的打开方式，请手动访问：{url}"