"""超大 catalog.json 的 SQLite 磁盘索引。

背景（2026-12 实测）：
  catalog.json 已经 317MB（53,865 模型 / 846,986 文件），还会继续涨。
  整包 json.loads 的内存峰值 ≥1GB —— 手机必 OOM。

做法：
  1. 用 mmap + jsonstream 流式扫描整份 json，内存只占「一个模型」；
  2. 摘要落进 SQLite：families / models / files 三张表；
  3. 之后所有查询走 SQL，不再碰 json。

索引文件与 json 的一致性由 meta 里的 json_size / json_mtime_ns 判定。
json 变了（或索引 schema 变了）→ 重建。
"""

from __future__ import annotations

import json
import mmap
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .jsonstream import scan_catalog
from .logs import get_logger

log = get_logger("catindex")

INDEX_SCHEMA = 2


class IndexBuildCancelled(RuntimeError):
    """进度回调主动要求中止建索引（TUI 里按 Esc）。"""


#: 进度回调的节流间隔（秒）。53865 个模型若每次回调都重画会拖死终端。
PROGRESS_INTERVAL = 0.1

_SCHEMA_SQL = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE families(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    downloads INTEGER NOT NULL DEFAULT 0,
    n_models INTEGER NOT NULL DEFAULT 0,
    n_files INTEGER NOT NULL DEFAULT 0,
    n_gguf INTEGER NOT NULL DEFAULT 0,
    total_size INTEGER NOT NULL DEFAULT 0,
    caps TEXT NOT NULL DEFAULT ''
);
CREATE TABLE models(
    id INTEGER PRIMARY KEY,
    family_id INTEGER NOT NULL,
    repo_id TEXT NOT NULL,
    downloads INTEGER NOT NULL DEFAULT 0,
    likes INTEGER NOT NULL DEFAULT 0,
    last_modified TEXT NOT NULL DEFAULT '',
    sha TEXT NOT NULL DEFAULT '',
    capability TEXT NOT NULL DEFAULT 'other',
    arch TEXT NOT NULL DEFAULT '',
    openness TEXT NOT NULL DEFAULT 'unknown',
    pipeline_tag TEXT NOT NULL DEFAULT '',
    series TEXT NOT NULL DEFAULT '{}',
    n_files INTEGER NOT NULL DEFAULT 0,
    n_quants INTEGER NOT NULL DEFAULT 0,
    n_gguf INTEGER NOT NULL DEFAULT 0,
    total_size INTEGER NOT NULL DEFAULT 0,
    deps TEXT NOT NULL DEFAULT ''
);
CREATE TABLE files(
    model_id INTEGER NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT '',
    quant_label TEXT NOT NULL DEFAULT 'UNKNOWN',
    quant_raw TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT ''
);
"""


def _escape_like(s: str) -> str:
    r"""LIKE 转义：\ % _"""
    return str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class IndexBuildError(ValueError):
    """建索引失败（json 损坏 / 结构不对）。"""


@dataclass(slots=True)
class FamilySummary:
    id: int
    name: str
    downloads: int
    n_models: int
    n_files: int
    n_gguf: int
    total_size: int
    caps: tuple[str, ...]


@dataclass(slots=True)
class ModelSummary:
    id: int
    family_id: int
    repo_id: str
    downloads: int
    likes: int
    last_modified: str
    sha: str
    capability: str
    arch: tuple[str, ...]
    openness: str
    pipeline_tag: str
    series: dict
    n_files: int
    n_quants: int
    n_gguf: int
    total_size: int
    deps: dict


_MODEL_COLS = ("id,family_id,repo_id,downloads,likes,last_modified,sha,"
               "capability,arch,openness,series,n_files,"
               "n_quants,n_gguf,total_size,pipeline_tag,deps")


def _load_series(raw: Any) -> dict:
    """绝大多数模型 series 是 {}，直接跳过 json.loads（53k 次能省好几秒）。"""
    text = raw
    if text is None or text == "" or text == "{}":
        return {}
    try:
        out = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _load_deps(raw: Any) -> dict:
    """deps 列是 JSON 文本；空串/坏数据一律 {}（旧索引没有这列）。"""
    text = raw
    if not text:
        return {}
    if isinstance(text, dict):
        return text
    try:
        out = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _row_to_model(r: Any) -> ModelSummary:
    arch = tuple(a for a in str(r[8] or "").split(",") if a)
    return ModelSummary(
        id=int(r[0]), family_id=int(r[1]), repo_id=str(r[2]),
        downloads=int(r[3]), likes=int(r[4]), last_modified=str(r[5]),
        sha=str(r[6]), capability=str(r[7]), arch=arch,
        openness=str(r[9]), pipeline_tag=str(r[15]),
        series=_load_series(r[10]),
        n_files=int(r[11]), n_quants=int(r[12]), n_gguf=int(r[13]),
        total_size=int(r[14]),
        deps=_load_deps(r[16]),
    )


def build_index(json_path: Path, index_path: Path, *,
                progress: Callable[[dict], None] | None = None) -> None:
    """流式扫描 json，写一份临时 sqlite，完成后原子替换。

    progress 收到的字典：
      stage  : "prepare" | "index" | "finalize" | "done"
      done   : 已处理模型数
      total  : 模型总数（来自 meta.stats.models，可能为 0）
      offset : 当前模型在 json 里的起始字节
      size   : json 总字节数
      label  : 当前模型的 repo_id
    回调抛 IndexBuildCancelled 即中止（临时库会被删掉，旧索引不受影响）。
    """
    json_path = Path(json_path)
    index_path = Path(index_path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = index_path.with_name(index_path.name + ".building")
    for p in (tmp, Path(str(tmp) + "-journal")):
        try:
            p.unlink()
        except OSError:
            pass

    st = json_path.stat()
    t0 = time.time()
    con = sqlite3.connect(str(tmp))
    try:
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute("PRAGMA cache_size=-40000")
        con.executescript(_SCHEMA_SQL)
        cur = con.cursor()

        meta: dict[str, Any] = {}
        fams: list[tuple] = []
        mrows: list[tuple] = []
        frows: list[tuple] = []
        cur_family: dict | None = None
        fid = 0
        mid = 0

        size_total = int(st.st_size)
        total_models = 0
        last_report = [0.0]

        last_stage = [""]

        # 没传 progress 且是交互终端时，往 stderr 打一行进度：
        # 215930 个模型首次建索引要 ~3 分钟，静默黑屏看起来像卡死。
        _ti = getattr(sys.stderr, "isatty", None)
        _tty = progress is None and bool(_ti and _ti())
        _tty_last = [0.0]

        def _tty_report(stage: str, done: int, offset: int) -> None:
            if not _tty:
                return
            now = time.monotonic()
            if stage != "finalize" and now - _tty_last[0] < 1.0:
                return
            _tty_last[0] = now
            if total_models > 0:
                pct = min(100, done * 100 // total_models)
                msg = "\r" + f"正在建立本地索引… {pct}%  ({done}/{total_models} 个模型)"
            elif size_total > 0:
                pct = min(100, offset * 100 // size_total)
                msg = "\r" + f"正在建立本地索引… {pct}%"
            else:
                msg = "\r" + f"正在建立本地索引… {done}"
            try:
                sys.stderr.write(msg)
                sys.stderr.flush()
            except OSError:
                pass

        def report(stage: str, done: int, offset: int = 0,
                   label: str = "", force: bool = False) -> None:
            if progress is None:
                if stage in ("index", "finalize"):
                    _tty_report(stage, done, offset)
                return
            now = time.monotonic()
            # 阶段切换必须立刻上报（否则 prepare→index 的首个事件会被节流吞掉）
            if stage != last_stage[0]:
                last_stage[0] = stage
                last_report[0] = now
                force = True
            # index 阶段每次都报：开销远小于一次 json 解码，
            # 进度页需要连续的「当前模型」；重绘频率由 TUI 主循环控制。
            if not force and stage != "index" \
                    and (now - last_report[0]) < PROGRESS_INTERVAL:
                return
            last_report[0] = now
            progress({"stage": stage, "done": int(done),
                      "total": int(total_models), "offset": int(offset),
                      "size": size_total, "label": label})

        def flush_files() -> None:
            nonlocal frows
            if frows:
                cur.executemany(
                    "INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?)", frows)
                frows = []

        def flush_models() -> None:
            nonlocal mrows
            if mrows:
                cur.executemany(
                    "INSERT INTO models VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", mrows)
                mrows = []
            flush_files()

        def close_family() -> None:
            nonlocal cur_family
            if cur_family is None:
                return
            fams.append((cur_family["id"], cur_family["name"], cur_family["downloads"],
                         cur_family["n_models"], cur_family["n_files"],
                         cur_family["n_gguf"], cur_family["total_size"],
                         ",".join(sorted(cur_family["caps"]))))
            cur_family = None

        def emit(ev: Any) -> None:
            nonlocal fid, mid, cur_family, total_models
            kind, a, b = ev
            if kind == "family":
                fid += 1
                cur_family = dict(id=fid, name=str(a or ""), downloads=int(b or 0),
                                  n_models=0, n_files=0, n_gguf=0,
                                  total_size=0, caps=set())
            elif kind == "model":
                obj = a
                start_offset = int(b or 0)
                files = obj.get("files") or []
                n_gguf = 0
                total = 0
                labels: set[str] = set()
                for x in files:
                    sz = int(x.get("size") or 0)
                    total += sz
                    kd = str(x.get("kind") or "")
                    if kd == "gguf":
                        n_gguf += 1
                    ql = str(x.get("quant_label") or "UNKNOWN")
                    labels.add(ql)
                    fn = str(x.get("file_name") or "")
                    pa = str(x.get("path") or "")
                    if not fn:
                        fn = pa.rsplit("/", 1)[-1]
                    frows.append((mid, pa, fn, sz, kd, ql,
                                  str(x.get("quant_raw") or ""),
                                  str(x.get("sha256") or ""),
                                  str(x.get("role") or "")))
                cap = str(obj.get("kind") or "other")
                arch = ",".join(str(v) for v in (obj.get("arch") or ()))
                mrows.append((mid, fid, str(obj.get("repo_id") or ""),
                              int(obj.get("downloads") or 0),
                              int(obj.get("likes") or 0),
                              str(obj.get("last_modified") or ""),
                              str(obj.get("sha") or ""),
                              cap, arch,
                              str(obj.get("openness") or "unknown"),
                              str(obj.get("pipeline_tag") or ""),
                              json.dumps(obj.get("series") or {},
                                         ensure_ascii=False),
                              len(files), len(labels), n_gguf, total,
                              json.dumps(obj.get("deps") or {},
                                         ensure_ascii=False)
                              if obj.get("deps") else ""))
                if cur_family is not None:
                    cur_family["n_models"] += 1
                    cur_family["n_files"] += len(files)
                    cur_family["n_gguf"] += n_gguf
                    cur_family["total_size"] += total
                    if cap:
                        cur_family["caps"].add(cap)
                mid += 1
                report("index", mid, start_offset, str(obj.get("repo_id") or ""))
                if len(frows) >= 50000:
                    flush_models()
            elif kind == "family_end":
                close_family()
            elif kind == "meta":
                meta[str(a)] = b
                if a == "stats" and isinstance(b, dict):
                    try:
                        total_models = int(b.get("models") or 0)
                    except (TypeError, ValueError):
                        total_models = 0

        with open(json_path, "rb") as fh:
            try:
                mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            except ValueError as exc:
                raise IndexBuildError("catalog 文件为空：%s" % json_path) from exc
            report("prepare", 0, 0, "", force=True)
            try:
                scan_catalog(mm, emit)
            except (ValueError, KeyError, IndexError) as exc:
                raise IndexBuildError("catalog JSON 解析失败：%s" % exc) from exc
            finally:
                mm.close()

        report("finalize", mid, size_total, "", force=True)
        flush_models()
        close_family()
        if fams:
            cur.executemany("INSERT INTO families VALUES (?,?,?,?,?,?,?,?)", fams)

        meta["json_size"] = int(st.st_size)
        meta["json_mtime_ns"] = int(st.st_mtime_ns)
        meta["index_schema"] = INDEX_SCHEMA
        meta["indexed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        for k, v in meta.items():
            cur.execute("INSERT INTO meta VALUES (?,?)",
                        (k, json.dumps(v, ensure_ascii=False)))
        con.commit()

        cur.execute("CREATE INDEX idx_models_repo ON models(repo_id)")
        cur.execute("CREATE INDEX idx_models_family ON models(family_id)")
        cur.execute("CREATE INDEX idx_files_model ON files(model_id)")
        cur.execute("CREATE INDEX idx_files_name ON files(file_name)")
        cur.execute("CREATE INDEX idx_files_quant ON files(quant_label)")
        con.commit()
    except Exception:
        con.close()
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    con.close()
    report("done", mid, size_total, "", force=True)
    if _tty:
        try:
            sys.stderr.write("\r" + " " * 70 + "\r")
            sys.stderr.flush()
        except OSError:
            pass
    os.replace(tmp, index_path)
    log.info("索引已建：%s（%d 模型，%.1fs）", index_path.name, mid, time.time() - t0)


class CatalogIndex:
    """SQLite 索引的只读视图。所有查询走 SQL，不再读取 json 全文。"""

    def __init__(self, path: Path, conn: sqlite3.Connection, meta: dict,
                 json_path: Path) -> None:
        self.path = Path(path)
        self.json_path = Path(json_path)
        self._conn = conn
        self.meta = meta
        self._families: list[FamilySummary] | None = None
        self._models_cache: dict[int, list[ModelSummary]] = {}

    # ---------------------------------------------------------------- 打开/关闭
    @classmethod
    def open(cls, index_path: Path, json_path: Path) -> "CatalogIndex":
        index_path = Path(index_path)
        conn = sqlite3.connect(str(index_path), check_same_thread=False)
        conn.execute("PRAGMA query_only=ON")
        meta = {}
        for k, v in conn.execute("SELECT k, v FROM meta"):
            try:
                meta[str(k)] = json.loads(v)
            except (TypeError, ValueError):
                meta[str(k)] = v
        return cls(index_path, conn, meta, json_path)

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def __del__(self) -> None:
        self.close()

    # ---------------------------------------------------------------- 摘要
    def count_models(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM models").fetchone()[0])

    def count_files(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])

    def count_gguf(self) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM files WHERE kind='gguf'").fetchone()[0])

    def count_unknown_quant(self) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM files WHERE quant_label='UNKNOWN'").fetchone()[0])

    def all_quant_labels(self) -> list[str]:
        return [str(r[0]) for r in self._conn.execute(
            "SELECT DISTINCT quant_label FROM files")]

    # ---------------------------------------------------------------- 家族/模型
    def family_summaries(self) -> list[FamilySummary]:
        if self._families is None:
            rows = self._conn.execute(
                "SELECT id,name,downloads,n_models,n_files,n_gguf,total_size,caps "
                "FROM families ORDER BY id")
            out = []
            for (i, name, dl, nm, nf, ng, ts, caps) in rows:
                out.append(FamilySummary(
                    int(i), str(name), int(dl), int(nm), int(nf), int(ng),
                    int(ts), tuple(c for c in str(caps or "").split(",") if c)))
            self._families = out
        return self._families

    def models_of_family(self, family_id: int) -> list[ModelSummary]:
        got = self._models_cache.get(family_id)
        if got is None:
            cur = self._conn.execute(
                "SELECT %s FROM models WHERE family_id=? ORDER BY id" % _MODEL_COLS,
                (int(family_id),))
            got = [_row_to_model(r) for r in cur]
            self._models_cache[family_id] = got
        return got

    def model_by_repo(self, repo_id: str) -> ModelSummary | None:
        row = self._conn.execute(
            "SELECT %s FROM models WHERE repo_id=? LIMIT 1" % _MODEL_COLS,
            (str(repo_id),)).fetchone()
        return _row_to_model(row) if row else None

    def repo_ids_like(self, sub: str, limit: int = 5) -> list[str]:
        like = "%" + str(sub).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cur = self._conn.execute(
            "SELECT repo_id FROM models WHERE repo_id LIKE ? ESCAPE '\\' LIMIT ?",
            (like, int(limit)))
        return [str(r[0]) for r in cur]

    def files_of_model(self, model_id: int) -> list[tuple]:
        cur = self._conn.execute(
            "SELECT path,file_name,size,kind,quant_label,quant_raw,sha256,role "
            "FROM files WHERE model_id=? ORDER BY rowid", (int(model_id),))
        return list(cur)

    # ---------------------------------------------------------------- 分类统计
    def _tax_rows(self, dim: str):
        tx = self.meta.get("taxonomy_index")
        if not isinstance(tx, dict):
            return []
        bucket = tx.get(dim) or {}
        if not isinstance(bucket, dict):
            return []
        rows = []
        for key, b in bucket.items():
            if not isinstance(b, dict):
                continue
            rows.append((str(key), int(b.get("count") or 0),
                         int(b.get("downloads") or 0)))
        return rows

    def kind_counts(self):
        rows = self._tax_rows("kinds")
        if rows:
            rows.sort(key=lambda r: (-r[2], r[0]))
            return rows
        cur = self._conn.execute(
            "SELECT capability, COUNT(*), COALESCE(SUM(downloads),0) "
            "FROM models GROUP BY capability")
        rows = [(str(a), int(b), int(c)) for a, b, c in cur]
        rows.sort(key=lambda r: (-r[2], r[0]))
        return rows

    def arch_counts(self):
        rows = self._tax_rows("architectures")
        if rows:
            return [(k, c) for k, c, _ in rows]
        cur = self._conn.execute("SELECT arch FROM models")
        acc: dict[str, int] = {}
        for (a,) in cur:
            for part in str(a or "").split(","):
                if part:
                    acc[part] = acc.get(part, 0) + 1
        return sorted(acc.items(), key=lambda kv: -kv[1])

    def openness_counts(self):
        rows = self._tax_rows("openness")
        if rows:
            return [(k, c) for k, c, _ in rows]
        cur = self._conn.execute(
            "SELECT openness, COUNT(*) FROM models GROUP BY openness")
        return [(str(a), int(b)) for a, b in cur]

    def name_index(self):
        return _IndexNameIndex(self)

    # ---------------------------------------------------------------- 重名判定
    def collides(self, repo_id: str, file_name: str, size: int = 0) -> bool:
        """与 layout.NameIndex.collides 同语义：「同名但不同大小」才算冲突。"""
        rows = self._conn.execute(
            "SELECT f.size, m.repo_id FROM files f "
            "JOIN models m ON m.id = f.model_id WHERE f.file_name = ?",
            (str(file_name),)).fetchall()
        sz = int(size or 0)
        for other_size, other_repo in rows:
            if int(other_size) == sz:
                continue
            if str(other_repo) == str(repo_id):
                continue
            return True
        return False

    # ---------------------------------------------------------------- 过滤
    def family_id_of_name(self, name: str):
        row = self._conn.execute(
            "SELECT id FROM families WHERE name=? LIMIT 1", (str(name),)).fetchone()
        return int(row[0]) if row else None

    def select_models(self, flt, family_name: str | None = None, *,
                     limit: int | None = None, offset: int = 0) -> list[ModelSummary]:
        """按 query.Filter 语义用 SQL 筛模型（与 query.model_has_match 对齐）。"""
        conds: list[str] = []
        args: list[Any] = []

        if family_name:
            fid = self.family_id_of_name(family_name)
            if fid is None:
                return []
            conds.append("m.family_id = ?")
            args.append(fid)

        cap = (flt.capability or "").strip().lower()
        if cap:
            conds.append("m.capability = ?")
            args.append(cap)
        arch = (flt.arch or "").strip().lower()
        if arch:
            conds.append("(',' || LOWER(m.arch) || ',') LIKE ?")
            args.append("%," + _escape_like(arch) + ",%")
        op = (flt.openness or "").strip().lower()
        if op:
            conds.append("m.openness = ?")
            args.append(op)
        fam = (flt.family or "").strip().lower()
        if fam:
            conds.append("m.family_id IN (SELECT id FROM families "
                         "WHERE LOWER(name) LIKE ? ESCAPE '\\')")
            args.append("%" + _escape_like(fam) + "%")

        file_terms: list[str] = []
        file_args: list[Any] = []
        if flt.gguf_only:
            file_terms.append("f.kind = 'gguf'")
        if flt.kind:
            file_terms.append("f.kind = ?")
            file_args.append(str(flt.kind))
        if flt.quant:
            file_terms.append("UPPER(f.quant_label) = ?")
            file_args.append(str(flt.quant).strip().upper())

        kw = (flt.keyword or "").strip().lower()
        if kw:
            klike = "%" + _escape_like(kw) + "%"
            fkw = ("(f.path LIKE ? ESCAPE '\\' "
                   "OR f.file_name LIKE ? ESCAPE '\\' "
                   "OR m.repo_id LIKE ? ESCAPE '\\')")
            base = " ".join(file_terms + [fkw])
            exists_kw = ("EXISTS (SELECT 1 FROM files f WHERE f.model_id = m.id "
                         "AND " + base + ")")
            if file_terms:
                exists_no_kw = ("EXISTS (SELECT 1 FROM files f "
                                "WHERE f.model_id = m.id AND "
                                + " AND ".join(file_terms) + ")")
                conds.append("((m.repo_id LIKE ? ESCAPE '\\' "
                             "AND " + exists_no_kw + ")"
                             " OR " + exists_kw + ")")
                args.append(klike)                     # repo match
                args.extend(file_args)                  # exists_no_kw
                args.extend(file_args)                  # exists_kw file terms
                args.extend([klike, klike, klike])      # fkw 3 个占位
            else:
                conds.append("(m.repo_id LIKE ? ESCAPE '\\' "
                             "OR " + exists_kw + ")")
                args.extend([klike, klike, klike, klike])
        elif file_terms:
            conds.append(
                "EXISTS (SELECT 1 FROM files f WHERE f.model_id = m.id AND "
                + " AND ".join(file_terms) + ")")
            args.extend(file_args)

        sql = "SELECT %s FROM models m" % _MODEL_COLS
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY m.id"
        extra: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            extra.append(int(limit))
            if offset:
                sql += " OFFSET ?"
                extra.append(int(offset))
        cur = self._conn.execute(sql, args + extra)
        return [_row_to_model(r) for r in cur]

    def count_models_matching(self, flt, family_name: str | None = None) -> int:
        """同 select_models 的条件，只数个数（TUI 分页标题用）。"""
        conds: list[str] = []
        args: list[Any] = []
        if family_name:
            fid = self.family_id_of_name(family_name)
            if fid is None:
                return 0
            conds.append("m.family_id = ?")
            args.append(fid)
        cap = (flt.capability or "").strip().lower()
        if cap:
            conds.append("m.capability = ?")
            args.append(cap)
        arch = (flt.arch or "").strip().lower()
        if arch:
            conds.append("(',' || LOWER(m.arch) || ',') LIKE ?")
            args.append("%," + _escape_like(arch) + ",%")
        op = (flt.openness or "").strip().lower()
        if op:
            conds.append("m.openness = ?")
            args.append(op)
        fam = (flt.family or "").strip().lower()
        if fam:
            conds.append("m.family_id IN (SELECT id FROM families "
                         "WHERE LOWER(name) LIKE ? ESCAPE '\\')")
            args.append("%" + _escape_like(fam) + "%")
        file_terms: list[str] = []
        file_args: list[Any] = []
        if flt.gguf_only:
            file_terms.append("f.kind = 'gguf'")
        if flt.kind:
            file_terms.append("f.kind = ?")
            file_args.append(str(flt.kind))
        if flt.quant:
            file_terms.append("UPPER(f.quant_label) = ?")
            file_args.append(str(flt.quant).strip().upper())
        kw = (flt.keyword or "").strip()
        if kw:
            klike = "%" + _escape_like(kw) + "%"
            fkw = ("(f.path LIKE ? ESCAPE '\\' "
                   "OR f.file_name LIKE ? ESCAPE '\\' "
                   "OR m.repo_id LIKE ? ESCAPE '\\')")
            base = " ".join(file_terms + [fkw])
            exists_kw = ("EXISTS (SELECT 1 FROM files f WHERE f.model_id = m.id "
                         "AND " + base + ")")
            if file_terms:
                exists_no_kw = ("EXISTS (SELECT 1 FROM files f "
                                "WHERE f.model_id = m.id AND "
                                + " AND ".join(file_terms) + ")")
                conds.append("(m.repo_id LIKE ? ESCAPE '\\' "
                             "OR " + exists_kw + ")")
                args.append(klike)
                args.extend(file_args)
                args.extend([klike, klike, klike])
            else:
                conds.append("(m.repo_id LIKE ? ESCAPE '\\' OR " + exists_kw + ")")
                args.extend([klike, klike, klike, klike])
        elif file_terms:
            conds.append(
                "EXISTS (SELECT 1 FROM files f WHERE f.model_id = m.id AND "
                + " AND ".join(file_terms) + ")")
            args.extend(file_args)
        sql = "SELECT COUNT(*) FROM models m"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        return int(self._conn.execute(sql, args).fetchone()[0])

    def family_ids_matching(self, flt) -> set[int]:
        return {s.family_id for s in self.select_models(flt)}

    def files_by_name(self, file_name: str) -> list[tuple]:
        """按文件名找候选文件（cmd_verify 用）。返回 (repo_id, path, size, sha256, kind)。"""
        cur = self._conn.execute(
            "SELECT m.repo_id, f.path, f.size, f.sha256, f.kind "
            "FROM files f JOIN models m ON m.id = f.model_id "
            "WHERE f.file_name = ?", (str(file_name),))
        return list(cur)


class _IndexNameIndex:
    """layout.index_for() 的索引后端：collides() 直接查 SQL。"""

    __slots__ = ("_index",)

    def __init__(self, index: CatalogIndex) -> None:
        self._index = index

    def collides(self, repo_id: str, file_name: str, size: int = 0) -> bool:
        return self._index.collides(repo_id, file_name, size)


# ===================================================================== 惰性对象


class IndexedFamily:
    """CatalogFamily 的索引版：模型列表按需加载。"""

    __slots__ = ("index", "s", "_models")

    def __init__(self, index: CatalogIndex, s: FamilySummary) -> None:
        self.index = index
        self.s = s
        self._models: list[IndexedModel] | None = None

    @property
    def id(self) -> int:
        return self.s.id

    @property
    def name(self) -> str:
        return self.s.name

    @property
    def downloads(self) -> int:
        return self.s.downloads

    @property
    def model_count(self) -> int:
        return self.s.n_models

    @property
    def file_count(self) -> int:
        return self.s.n_files

    @property
    def gguf_count(self) -> int:
        return self.s.n_gguf

    @property
    def total_size(self) -> int:
        return self.s.total_size

    @property
    def caps(self) -> tuple[str, ...]:
        return self.s.caps

    @property
    def models(self) -> list:
        if self._models is None:
            self._models = [IndexedModel(self.index, m)
                            for m in self.index.models_of_family(self.s.id)]
        return self._models

    def __repr__(self) -> str:
        return "IndexedFamily(%r, %d models)" % (self.s.name, self.s.n_models)


class IndexedModel:
    """CatalogModel 的索引版：files 按需从索引读出。"""

    __slots__ = ("index", "s", "_files")

    def __init__(self, index: CatalogIndex, s: ModelSummary) -> None:
        self.index = index
        self.s = s
        self._files: tuple | None = None

    @property
    def id(self) -> int:
        return self.s.id

    @property
    def repo_id(self) -> str:
        return self.s.repo_id

    @property
    def downloads(self) -> int:
        return self.s.downloads

    @property
    def likes(self) -> int:
        return self.s.likes

    @property
    def last_modified(self) -> str:
        return self.s.last_modified

    @property
    def sha(self) -> str:
        return self.s.sha

    @property
    def capability(self) -> str:
        return self.s.capability

    @property
    def arch(self) -> tuple[str, ...]:
        return self.s.arch

    @property
    def openness(self) -> str:
        return self.s.openness

    @property
    def pipeline_tag(self) -> str:
        return self.s.pipeline_tag

    @property
    def series(self) -> dict:
        return self.s.series

    @property
    def deps(self) -> dict:
        return self.s.deps

    @property
    def deps_known(self) -> bool:
        return bool(self.s.deps)

    @property
    def standalone(self) -> bool:
        if not self.s.deps:
            return True
        return bool(self.s.deps.get("standalone", True))

    @property
    def component_only(self) -> bool:
        if not self.s.deps:
            return False
        return bool(self.s.deps.get("component_only", False))

    def missing_slots(self) -> tuple:
        return tuple(str(x) for x in (self.s.deps.get("missing") or ()))

    def required_slots(self) -> tuple:
        return tuple(str(x) for x in (self.s.deps.get("required") or ()))

    def base_model(self) -> dict:
        bm = self.s.deps.get("base_model")
        return dict(bm) if isinstance(bm, dict) else {}

    def files_of_role(self, role: str) -> tuple:
        return tuple(f for f in self.files if f.role == role)

    @property
    def repo_name(self) -> str:
        return self.repo_id.split("/")[-1]

    @property
    def owner(self) -> str:
        return self.repo_id.split("/")[0] if "/" in self.repo_id else ""

    @property
    def file_count(self) -> int:
        return self.s.n_files

    @property
    def quant_count(self) -> int:
        return self.s.n_quants

    @property
    def gguf_count(self) -> int:
        return self.s.n_gguf

    def total_size(self) -> int:
        return self.s.total_size

    @property
    def files(self) -> tuple:
        if self._files is None:
            from .models import CatalogFile
            rows = self.index.files_of_model(self.s.id)
            self._files = tuple(
                CatalogFile(path=str(r[0]), file_name=str(r[1]),
                            size=int(r[2] or 0), kind=str(r[3] or ""),
                            quant_label=str(r[4] or "UNKNOWN"),
                            quant_raw=str(r[5] or ""),
                            sha256=str(r[6] or ""),
                            role=str(r[7] or "") if len(r) > 7 else "")
                for r in rows)
        return self._files

    def gguf_files(self) -> tuple:
        return tuple(f for f in self.files if f.is_gguf)

    def quant_labels(self) -> list[str]:
        from .models import quant_sort_key
        seen = {f.quant_label for f in self.files}
        return sorted(seen, key=quant_sort_key)

    def files_of_quant(self, label: str) -> tuple:
        return tuple(f for f in self.files if f.quant_label == label)

    def __repr__(self) -> str:
        return "IndexedModel(%r)" % self.s.repo_id


# ===================================================================== 打开/校验

def _read_meta(index_path: Path) -> dict | None:
    try:
        conn = sqlite3.connect(str(index_path))
        try:
            meta = {}
            for k, v in conn.execute("SELECT k, v FROM meta"):
                try:
                    meta[str(k)] = json.loads(v)
                except (TypeError, ValueError):
                    meta[str(k)] = v
            return meta
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def is_fresh(json_path: Path, index_path: Path) -> bool:
    """索引存在、schema 一致、且与 json 的 size/mtime 对得上。"""
    try:
        if not index_path.exists() or not json_path.exists():
            return False
        meta = _read_meta(index_path)
        if not meta or int(meta.get("index_schema", 0)) != INDEX_SCHEMA:
            return False
        st = json_path.stat()
        return (int(meta.get("json_size", -1)) == st.st_size
                and int(meta.get("json_mtime_ns", -1)) == st.st_mtime_ns)
    except OSError:
        return False


def open_or_build(json_path: Path, index_path: Path, *,
                  progress: Callable[[dict], None] | None = None) -> CatalogIndex:
    """索引新鲜就直接开；否则流式重建。"""
    json_path = Path(json_path)
    index_path = Path(index_path)
    if is_fresh(json_path, index_path):
        try:
            return CatalogIndex.open(index_path, json_path)
        except sqlite3.Error as exc:
            log.warning("索引打不开（%s），重建：%s", exc, index_path.name)
    build_index(json_path, index_path, progress=progress)
    return CatalogIndex.open(index_path, json_path)


def probe(path: Path) -> bool:
    """轻量校验：只查首尾字节，不做全量解析（给 cli doctor 用）。"""
    try:
        size = path.stat().st_size
        if size < 2:
            return False
        with open(path, "rb") as fh:
            head = fh.read(64).lstrip()
            fh.seek(-64, 2)
            tail = fh.read(64).rstrip()
        return head[:1] == b"{" and tail[-1:] == b"}"
    except OSError:
        return False


# ===================================================================== 兼容层

class IndexedCatalog:
    """与 models.Catalog 同 API，但家族/模型/文件全部惰性来自 SQLite 索引。"""

    __slots__ = ("_index", "origin", "generated_at", "source", "stats",
                 "endpoint", "taxonomy_index", "dependency_index",
                 "_families", "_fam_by_id")

    def __init__(self, index: CatalogIndex, *, origin: str = "cache") -> None:
        self._index = index
        self.origin = origin
        meta = index.meta
        self.generated_at = str(meta.get("generated_at") or "")
        self.source = str(meta.get("source") or "")
        st = meta.get("stats")
        self.stats = dict(st) if isinstance(st, dict) else {}
        self.endpoint = str(meta.get("endpoint") or "")
        tx = meta.get("taxonomy_index")
        self.taxonomy_index = dict(tx) if isinstance(tx, dict) else {}
        di = meta.get("dependency_index")
        self.dependency_index = dict(di) if isinstance(di, dict) else {}
        self._families: list | None = None
        self._fam_by_id: dict[int, IndexedFamily] | None = None

    # ---- 家族 ----
    @property
    def families(self) -> list:
        if self._families is None:
            idx = self._index
            self._families = [IndexedFamily(idx, s)
                              for s in idx.family_summaries()]
            self._fam_by_id = {f.id: f for f in self._families}
        return self._families

    def family_names(self) -> list[str]:
        return [f.name for f in self.families]

    def select_models(self, flt, family_name: str | None = None, *,
                     limit: int | None = None, offset: int = 0):
        return self._index.select_models(flt, family_name=family_name,
                                         limit=limit, offset=offset)

    def count_models_matching(self, flt, family_name: str | None = None) -> int:
        return self._index.count_models_matching(flt, family_name=family_name)

    def pair(self, summary):
        return self._family_of(summary.family_id), IndexedModel(self._index, summary)

    def unknown_quant_count(self) -> int:
        return self._index.count_unknown_quant()

    def name_index(self):
        return self._index.name_index()

    def family(self, name: str):
        for f in self.families:
            if f.name == name:
                return f
        return None

    def _family_of(self, family_id: int):
        self.families  # noqa: B018  确保缓存已建
        assert self._fam_by_id is not None
        hit = self._fam_by_id.get(int(family_id))
        if hit is None:
            hit = IndexedFamily(self._index, FamilySummary(
                int(family_id), "", 0, 0, 0, 0, 0, ()))
        return hit

    # ---- 模型 ----
    def iter_models(self):
        for fam in self.families:
            for m in fam.models:
                yield fam, m

    def find_model(self, repo_id: str):
        s = self._index.model_by_repo(repo_id)
        if s is None:
            return None
        return self._family_of(s.family_id), IndexedModel(self._index, s)

    def find_file(self, repo_id: str, file_path: str):
        hit = self.find_model(repo_id)
        if not hit:
            return None
        _, model = hit
        for f in model.files:
            if f.path == file_path or f.file_name == file_path:
                return f
        return None

    # ---- 统计 ----
    @property
    def model_count(self) -> int:
        return self._index.count_models()

    @property
    def file_count(self) -> int:
        return self._index.count_files()

    @property
    def gguf_count(self) -> int:
        return self._index.count_gguf()

    def all_quant_labels(self) -> list[str]:
        from .models import quant_sort_key
        return sorted(self._index.all_quant_labels(), key=quant_sort_key)

    def __repr__(self) -> str:
        return "IndexedCatalog(%d families, %d models)" % (
            len(self.families), self.model_count)


def _index_path_of(json_path: Path) -> Path:
    return Path(str(json_path) + ".idx")


def load_indexed_catalog(json_path: Path, *, origin: str = "cache",
                         index_path: Path | None = None,
                         progress: Callable[[dict], None] | None = None) -> IndexedCatalog:
    """打开（必要时重建）索引，并包成 IndexedCatalog。"""
    json_path = Path(json_path)
    index_path = Path(index_path) if index_path else _index_path_of(json_path)
    idx = open_or_build(json_path, index_path, progress=progress)
    meta = idx.meta
    schema = meta.get("schema")
    if schema is not None:
        from .models import SCHEMA_VERSION
        if int(schema) > SCHEMA_VERSION:
            idx.close()
            raise ValueError(
                "catalog schema 版本过新：%s（本程序支持到 %d）" % (schema, SCHEMA_VERSION))
    return IndexedCatalog(idx, origin=origin)


def is_large(path: Path, threshold: int) -> bool:
    try:
        return Path(path).stat().st_size >= threshold
    except OSError:
        return False


def index_needs_build(path: Path) -> bool:
    return not is_fresh(Path(path), _index_path_of(Path(path)))
