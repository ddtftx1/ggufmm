"""流式读取超大 catalog.json（v3）。

设计要点（都是踩过的坑）：

1. **不整体 json.loads**：317MB → 1GB 级文件在手机上必然 OOM。
2. **用 mmap 映射，不读入内存**：RSS 只有几 MB。
3. **模型层用 raw_decode（C 实现）一次跳到结尾**：v1 逐 token 扫括号
   用了 207 秒；v2 改 raw_decode 后快一个量级。
4. **raw_decode 从 idx 0 起就必须是值**（不跳空白）。调用前必须先 skip_ws，
   否则会进入「加倍缓冲 → 直到 OOM」的死循环（实测把整个进程打挂了）。
5. **严格 UTF-8 解码**：用 errors="ignore" 会丢字节，字符偏移换算回字节
   会错位。这里用 strict，切到半个多字节字符时多读一点即可。
6. **taxonomy_index 里的 repo_ids 白占 8MB，客户端用不到**：边扫边丢。
"""

from __future__ import annotations

import json
import re

_WS_RE = re.compile(rb"[ \t\r\n]*")
_STRING_RE = re.compile(rb'"(?:[^"\\]|\\.)*"')
_SCALAR_RE = re.compile(rb"[^,\]\}\s]+")


def skip_ws(mm, i: int) -> int:
    return _WS_RE.match(mm, i).end()


def read_string(mm, i: int):
    i = skip_ws(mm, i)
    m = _STRING_RE.match(mm, i)
    if not m:
        raise ValueError("位置 %d 不是字符串" % i)
    return json.loads(m.group(0)), m.end()


def _decode_at(mm, i: int, start_chunk: int = 1 << 16):
    """解码位置 i 的 JSON 值，返回 (obj, end_byte)。"""
    i = skip_ws(mm, i)
    dec = json.JSONDecoder()
    n = start_chunk
    total = len(mm)
    while True:
        end_try = min(total, i + n)
        try:
            text = mm[i:end_try].decode("utf-8")
        except UnicodeDecodeError:
            # 切到了多字节字符中间；多读一点再来
            if end_try >= total:
                text = mm[i:total].decode("utf-8", "replace")
            else:
                n *= 2
                continue
        try:
            obj, end = dec.raw_decode(text)
            consumed = len(text[:end].encode("utf-8"))
            return obj, i + consumed
        except json.JSONDecodeError:
            if end_try >= total:
                raise
            n *= 2


def _skip_raw(mm, i: int) -> int:
    """纯字节级跳过任意 JSON 值（不构造对象）。用于 repo_ids 这类大数组。"""
    i = skip_ws(mm, i)
    c = mm[i:i + 1]
    if c == b'"':
        m = _STRING_RE.match(mm, i)
        if not m:
            raise ValueError("位置 %d 字符串未闭合" % i)
        return m.end()
    if c in (b"{", b"["):
        depth = 0
        j = i
        while True:
            # 只找字符串或括号
            m = _TOKEN_RE.search(mm, j)
            if not m:
                raise ValueError("括号未闭合")
            tok = m.group(0)
            if tok[:1] == b'"':
                j = m.end()
                continue
            if tok in (b"{", b"["):
                depth += 1
            else:
                depth -= 1
            j = m.end()
            if depth == 0:
                return j
    m = _SCALAR_RE.match(mm, i)
    if not m:
        raise ValueError("位置 %d 不是合法 JSON 值" % i)
    return m.end()


_TOKEN_RE = re.compile(rb'"(?:[^"\\]|\\.)*"|[{}\[\]]')


def skip_value(mm, i: int) -> int:
    """公开版：纯字节级跳过一个 JSON 值，返回结束字节下标。"""
    return _skip_raw(mm, i)


def top_level_ranges(mm) -> dict:
    """顶层每个字段的值在 mmap 里的字节区间：{key: (start, end)}。

    纯字节级跳过（不构造对象）—— 用来给「分片索引」这种只需要看
    split / parts 的场景探路，不用把 30MB 的 taxonomy_index 解析成 Python 对象。
    """
    out: dict = {}
    i = skip_ws(mm, 0)
    if mm[i:i + 1] != b"{":
        raise ValueError("catalog 顶层不是 JSON 对象")
    i += 1
    while True:
        i = skip_ws(mm, i)
        c = mm[i:i + 1]
        if c == b"}":
            return out
        if c == b",":
            i += 1
            continue
        key, i = read_string(mm, i)
        i = skip_ws(mm, i)
        if mm[i:i + 1] != b":":
            raise ValueError("字段 %s 后缺少冒号" % key)
        i = skip_ws(mm, i + 1)
        start = i
        i = _skip_raw(mm, i)
        out[key] = (start, i)


def scan_catalog(mm, emit) -> None:
    """扫描顶层，按事件回调。

    emit(("meta", key, value))
    emit(("family", name, downloads))
    emit(("model", model_dict, None))
    emit(("family_end", None, None))
    """
    i = skip_ws(mm, 0)
    if mm[i:i + 1] != b"{":
        raise ValueError("catalog 顶层不是 JSON 对象")
    i += 1
    while True:
        i = skip_ws(mm, i)
        c = mm[i:i + 1]
        if c == b"}":
            return
        if c == b",":
            i += 1
            continue
        key, i = read_string(mm, i)
        i = skip_ws(mm, i)
        if mm[i:i + 1] != b":":
            raise ValueError("字段 %s 后缺少冒号" % key)
        i += 1
        if key == "families":
            i = _scan_families(mm, i, emit)
        elif key == "taxonomy_index":
            i = _scan_taxonomy(mm, i, emit)
        elif key in _SLIM_KEYS:
            # dependency_index 等嵌套结构：只把 repo_ids 这类大数组丢掉
            val, i = _skim(mm, i)
            emit(("meta", key, val))
        else:
            val, i = _decode_at(mm, i)
            emit(("meta", key, val))


#: 顶层里需要「瘦身」的嵌套对象（内含 repo_ids 大数组）
_SLIM_KEYS = frozenset({"dependency_index"})


def _skim(mm, i: int):
    """解析 JSON 值，但整段跳过 repo_ids 这类大数组。返回 (obj, end)。"""
    i = skip_ws(mm, i)
    c = mm[i:i + 1]
    if c == b"{":
        i += 1
        out: dict = {}
        while True:
            i = skip_ws(mm, i)
            c = mm[i:i + 1]
            if c == b"}":
                return out, i + 1
            if c == b",":
                i += 1
                continue
            k, i = read_string(mm, i)
            i = skip_ws(mm, i)
            i += 1                                   # ':'
            i = skip_ws(mm, i)
            if k == "repo_ids":
                i = _skip_raw(mm, i)                 # 丢掉，不解析
                continue
            v, i = _skim(mm, i)
            out[k] = v
    if c == b"[":
        i += 1
        arr: list = []
        while True:
            i = skip_ws(mm, i)
            c = mm[i:i + 1]
            if c == b"]":
                return arr, i + 1
            if c == b",":
                i += 1
                continue
            v, i = _skim(mm, i)
            arr.append(v)
    return _decode_at(mm, i)


def _scan_taxonomy(mm, i: int, emit) -> int:
    """边走边丢 repo_ids —— 那是 AGENTS 不需要的大数组。

    taxonomy_index 的结构：{dim: {key: {"name":..,"count":..,"downloads":..,"repo_ids":[...]}}}
    """
    i = skip_ws(mm, i)
    if mm[i:i + 1] != b"{":
        raise ValueError("taxonomy_index 不是对象")
    i += 1
    slim: dict = {}
    while True:
        i = skip_ws(mm, i)
        c = mm[i:i + 1]
        if c == b"}":
            emit(("meta", "taxonomy_index", slim))
            return i + 1
        if c == b",":
            i += 1
            continue
        dim, i = read_string(mm, i)
        i = skip_ws(mm, i)
        i += 1                                   # ':'
        i = skip_ws(mm, i)
        if mm[i:i + 1] != b"{":
            val, i = _decode_at(mm, i)
            slim[dim] = val
            continue
        i += 1
        buckets: dict = {}
        while True:
            i = skip_ws(mm, i)
            c = mm[i:i + 1]
            if c == b"}":
                i += 1
                break
            if c == b",":
                i += 1
                continue
            key, i = read_string(mm, i)
            i = skip_ws(mm, i)
            i += 1                               # ':'
            i = skip_ws(mm, i)
            if mm[i:i + 1] != b"{":
                _, i = _skip_raw(mm, i)          # 非标准结构，直接跳过
                continue
            i += 1
            bucket: dict = {}
            while True:
                i = skip_ws(mm, i)
                c = mm[i:i + 1]
                if c == b"}":
                    i += 1
                    break
                if c == b",":
                    i += 1
                    continue
                k, i = read_string(mm, i)
                i = skip_ws(mm, i)
                i += 1                           # ':'
                if k == "repo_ids":
                    i = _skip_raw(mm, i)          # 丢掉，不解析
                else:
                    v, i = _decode_at(mm, i)
                    bucket[k] = v
            buckets[key] = bucket
        slim[dim] = buckets


def _scan_families(mm, i: int, emit) -> int:
    i = skip_ws(mm, i)
    if mm[i:i + 1] != b"[":
        raise ValueError("families 不是数组")
    i += 1
    while True:
        i = skip_ws(mm, i)
        c = mm[i:i + 1]
        if c == b"]":
            return i + 1
        if c == b",":
            i += 1
            continue
        if c != b"{":
            raise ValueError("families 元素不是对象")
        i = _scan_family(mm, i, emit)


def _scan_family(mm, i: int, emit) -> int:
    i += 1                                    # 跳过 '{'
    name = ""
    downloads = 0
    started = False
    while True:
        i = skip_ws(mm, i)
        c = mm[i:i + 1]
        if c == b"}":
            if not started:
                emit(("family", name, downloads))
                emit(("family_end", None, None))
            return i + 1
        if c == b",":
            i += 1
            continue
        key, i = read_string(mm, i)
        i = skip_ws(mm, i)
        if mm[i:i + 1] != b":":
            raise ValueError("family 字段缺少冒号")
        i += 1
        if key == "models":
            if not started:
                emit(("family", name, downloads))
                started = True
            i = _scan_models(mm, i, emit)
        else:
            val, i = _decode_at(mm, i)
            if key == "name":
                name = str(val or "")
            elif key == "downloads":
                try:
                    downloads = int(val or 0)
                except (TypeError, ValueError):
                    downloads = 0


def _scan_models(mm, i: int, emit) -> int:
    i = skip_ws(mm, i)
    if mm[i:i + 1] != b"[":
        raise ValueError("models 不是数组")
    i += 1
    while True:
        i = skip_ws(mm, i)
        c = mm[i:i + 1]
        if c == b"]":
            emit(("family_end", None, None))
            return i + 1
        if c == b",":
            i += 1
            continue
        if c != b"{":
            raise ValueError("models 元素不是对象")
        start = i          # 对象起始字节偏移，供索引层回读
        obj, i = _decode_at(mm, i, start_chunk=1 << 12)
        emit(("model", obj, start))