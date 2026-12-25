"""catalog.json 的只读数据模型。

**不做任何二次解析**：
  * family 名直接取 family["name"]
  * 量化标签直接取 file["quant_label"]
  * 文件类型直接取 file["kind"]

catalog 结构（schema=1）：
{
  "schema": 1, "generated_at": "...", "source": "hf-mirror", "endpoint": "...",
  "stats": {"families":15,"models":498,"files":9937,"gguf_files":8188,...},
  "families": [
     {"name":"Qwen","downloads":224504125,
      "models":[
        {"repo_id":"owner/name","downloads":26277564,"likes":3618,
         "last_modified":"2026-12-09T11:43:14.000Z","sha":"<commit sha>",
         "files":[
           {"path":"UD-IQ2_XXS/x-00001-of-00002.gguf",
            "file_name":"x-00001-of-00002.gguf",
            "size":11876524128,"kind":"gguf",
            "quant_label":"IQ2_XXS","quant_raw":"IQ2_XXS",
            "sha256":"a3279790..."}
         ]}
      ]}
  ]
}
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterator

SCHEMA_VERSION = 1

KIND_GGUF = "gguf"
KIND_RAW = "raw"

#: 量化分组展示顺序：先 GGUF 主流量化，再非 GGUF，最后未知
_QUANT_ORDER = [
    # 极低 bit（1～2 bit）
    "Q1_0", "IQ1_S", "IQ1_M", "TQ1_0",
    "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ2_M", "TQ2_0",
    "Q2_0", "MXFP4", "MXFP4_MOE", "NVFP4",
    # 3～4 bit
    "IQ3_XXS", "IQ3_XS", "IQ3_S", "IQ3_M",
    "IQ4_XS", "IQ4_NL",
    "Q2_K", "Q2_K_S",
    "Q3_K_S", "Q3_K_M", "Q3_K_L", "Q3_K",
    "Q4_0", "Q4_1", "Q4_K_S", "Q4_K_M", "Q4_K_L", "Q4_K",
    # 5～8 bit
    "Q5_0", "Q5_1", "Q5_K_S", "Q5_K_M", "Q5_K_L", "Q5_K",
    "Q6_K", "Q6_K_L", "Q8_0", "Q8_1", "Q8_K",
    # 浮点
    "F16", "BF16", "FP16", "F8_E4M3", "FP8", "F32", "FP32",
]
_QUANT_RANK = {q: i for i, q in enumerate(_QUANT_ORDER)}
UNKNOWN_QUANT = "UNKNOWN"

#: 能力类型缺失时的兜底值。catalog 未提供 kind 的旧数据一律归到这里，
#: 与 catalog 自己的 `other` 区分开——`other` 是「判定过但归不进」，这是「没这个字段」。
CAP_UNKNOWN = "other"
#: 开源透明度缺失时的兜底值
OPEN_UNKNOWN = "unknown"


def quant_sort_key(label: str) -> tuple[int, str]:
    """已知量化按固定顺序，未知排在最后并按字母。"""
    return (_QUANT_RANK.get(label, len(_QUANT_ORDER)), label)


@dataclass(slots=True, frozen=True)
class CatalogFile:
    """catalog 里的一个文件条目。字段名与 JSON 一一对应。"""

    path: str
    file_name: str
    size: int
    kind: str
    quant_label: str
    quant_raw: str
    sha256: str
    #: 文件角色（catalog 2026-12 新增）：main / shard / denoiser / vae /
    #: text_encoder / mmproj / codec / lora / ... 空串 = 旧 catalog 没这个字段
    role: str = ""

    @property
    def is_gguf(self) -> bool:
        return self.kind == KIND_GGUF

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "CatalogFile":
        return cls(
            path=str(raw.get("path") or ""),
            file_name=str(raw.get("file_name") or ""),
            size=int(raw.get("size") or 0),
            kind=str(raw.get("kind") or KIND_GGUF),
            quant_label=str(raw.get("quant_label") or UNKNOWN_QUANT),
            quant_raw=str(raw.get("quant_raw") or ""),
            sha256=str(raw.get("sha256") or ""),
            role=str(raw.get("role") or ""),
        )


@dataclass(slots=True, frozen=True)
class CatalogModel:
    repo_id: str
    downloads: int
    likes: int
    last_modified: str
    sha: str
    files: tuple[CatalogFile, ...]
    # ---- 三重分类（catalog schema v2 新增）----
    #: 能力类型 chat / vision-chat / image-gen / ... ；字段名沿用 catalog 的 "kind"
    #: 注意与 CatalogFile.kind（gguf/raw）语义不同，故此处用 capability 命名
    capability: str = CAP_UNKNOWN
    #: 推理架构，可多值，如 ("moe",) 或 ("transformer", "moe")
    arch: tuple[str, ...] = ()
    #: 开源透明度 fully-open / open-weights / unknown
    openness: str = OPEN_UNKNOWN
    #: HF 官方能力标签，可能为空
    pipeline_tag: str = ""
    #: 家族元信息，仅命中白名单时存在
    series: dict[str, Any] = field(default_factory=dict)
    #: 模型依赖（catalog 2026-12 新增）。空 dict = 旧 catalog 没这个字段。
    #: 结构：required/provided/missing/complete/standalone/component_only/
    #:       optional/optional_missing/base_model{repo_id,relation,hard}
    deps: dict[str, Any] = field(default_factory=dict)

    # ---- 依赖便捷属性（兼容旧 catalog：deps 为空时给保守默认）----
    @property
    def deps_known(self) -> bool:
        """catalog 是否提供了 deps 字段。"""
        return bool(self.deps)

    @property
    def standalone(self) -> bool:
        """能否独立运行。不知道时为 True（不吓过头）。"""
        if not self.deps:
            return True
        return bool(self.deps.get("standalone", True))

    @property
    def component_only(self) -> bool:
        if not self.deps:
            return False
        return bool(self.deps.get("component_only", False))

    def missing_slots(self) -> tuple[str, ...]:
        return tuple(str(x) for x in (self.deps.get("missing") or ()))

    def required_slots(self) -> tuple[str, ...]:
        return tuple(str(x) for x in (self.deps.get("required") or ()))

    def base_model(self) -> dict[str, Any]:
        bm = self.deps.get("base_model")
        return dict(bm) if isinstance(bm, dict) else {}

    def files_of_role(self, role: str) -> tuple[CatalogFile, ...]:
        return tuple(f for f in self.files if f.role == role)

    @property
    def repo_name(self) -> str:
        return self.repo_id.split("/")[-1]

    @property
    def owner(self) -> str:
        return self.repo_id.split("/")[0] if "/" in self.repo_id else ""

    def gguf_files(self) -> tuple[CatalogFile, ...]:
        return tuple(f for f in self.files if f.is_gguf)

    def total_size(self) -> int:
        return sum(f.size for f in self.files)

    def quant_labels(self) -> list[str]:
        """按固定顺序返回该模型出现的量化标签（去重）。"""
        seen = {f.quant_label for f in self.files}
        return sorted(seen, key=quant_sort_key)

    def files_of_quant(self, label: str) -> tuple[CatalogFile, ...]:
        return tuple(f for f in self.files if f.quant_label == label)

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "CatalogModel":
        files = tuple(CatalogFile.from_json(x) for x in (raw.get("files") or []))
        return cls(
            repo_id=str(raw.get("repo_id") or ""),
            downloads=int(raw.get("downloads") or 0),
            likes=int(raw.get("likes") or 0),
            last_modified=str(raw.get("last_modified") or ""),
            sha=str(raw.get("sha") or ""),
            files=files,
            capability=str(raw.get("kind") or CAP_UNKNOWN),
            arch=tuple(str(a) for a in (raw.get("arch") or ()) if a),
            openness=str(raw.get("openness") or OPEN_UNKNOWN),
            pipeline_tag=str(raw.get("pipeline_tag") or ""),
            series=dict(raw.get("series") or {}),
            deps=dict(raw.get("deps") or {}),
        )


@dataclass(slots=True, frozen=True)
class CatalogFamily:
    name: str
    downloads: int
    models: tuple[CatalogModel, ...]

    @property
    def file_count(self) -> int:
        return sum(len(m.files) for m in self.models)

    @property
    def gguf_count(self) -> int:
        return sum(len(m.gguf_files()) for m in self.models)

    @property
    def total_size(self) -> int:
        return sum(m.total_size() for m in self.models)

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "CatalogFamily":
        models = tuple(CatalogModel.from_json(x) for x in (raw.get("models") or []))
        return cls(
            name=str(raw.get("name") or "未命名"),
            downloads=int(raw.get("downloads") or 0),
            models=models,
        )


@dataclass(slots=True)
class Catalog:
    """解析后的完整清单。

    origin 记录这份数据从哪来的：remote / cache / seed
    """

    families: tuple[CatalogFamily, ...] = ()
    generated_at: str = ""
    source: str = ""
    stats: dict[str, Any] = field(default_factory=dict)
    origin: str = "cache"
    #: 上游镜像基址。拼下载链接必须用 {endpoint}/{repo_id}/resolve/main/{path}
    endpoint: str = ""
    #: 三重分类索引，作者已算好，客户端直接读、不必自己遍历。
    #: 结构：{"kinds": {...}, "architectures": {...}, "openness": {...}}
    #: 旧版 catalog 没有这个字段，此时为空 dict，查询层会回落到遍历。
    taxonomy_index: dict[str, Any] = field(default_factory=dict)
    #: 依赖索引（catalog 2026-12 新增）：{"roles": {...}, "kinds": {...}}
    #: 旧版 catalog 没有这个字段，此时为空 dict。
    dependency_index: dict[str, Any] = field(default_factory=dict)

    # ---------- 查询 ----------
    def iter_models(self) -> Iterator[tuple[CatalogFamily, CatalogModel]]:
        for fam in self.families:
            for model in fam.models:
                yield fam, model

    def family_names(self) -> list[str]:
        return [f.name for f in self.families]

    def family(self, name: str) -> CatalogFamily | None:
        for f in self.families:
            if f.name == name:
                return f
        return None

    def find_model(self, repo_id: str) -> tuple[CatalogFamily, CatalogModel] | None:
        for fam, model in self.iter_models():
            if model.repo_id == repo_id:
                return fam, model
        return None

    def find_file(self, repo_id: str, file_path: str) -> CatalogFile | None:
        hit = self.find_model(repo_id)
        if not hit:
            return None
        _, model = hit
        for f in model.files:
            if f.path == file_path or f.file_name == file_path:
                return f
        return None

    # ---------- 统计 ----------
    @property
    def model_count(self) -> int:
        return sum(len(f.models) for f in self.families)

    @property
    def file_count(self) -> int:
        return sum(f.file_count for f in self.families)

    @property
    def gguf_count(self) -> int:
        return sum(f.gguf_count for f in self.families)

    def all_quant_labels(self) -> list[str]:
        seen: set[str] = set()
        for _, model in self.iter_models():
            for f in model.files:
                seen.add(f.quant_label)
        return sorted(seen, key=quant_sort_key)

    @classmethod
    def from_json(cls, raw: dict[str, Any], *, origin: str = "cache") -> "Catalog":
        if not isinstance(raw, dict):
            raise ValueError("catalog 顶层不是 JSON 对象")

        schema = raw.get("schema")
        # 向后兼容：上游 schema 只会增加字段，不会改已有字段语义。
        # 因此等于或低于已知版本都按同一套逻辑解析，只有更高版本才拒绝——
        # 免得作者升个版本号就让所有老客户端集体罢工。
        if schema is not None and int(schema) > SCHEMA_VERSION:
            raise ValueError(
                f"catalog schema 版本过新：{schema}（本程序支持到 {SCHEMA_VERSION}）"
            )

        raw_families = raw.get("families")
        if not isinstance(raw_families, list):
            raise ValueError("catalog 缺少 families 数组")

        return cls(
            families=tuple(CatalogFamily.from_json(x) for x in raw_families),
            generated_at=str(raw.get("generated_at") or ""),
            source=str(raw.get("source") or ""),
            stats=dict(raw.get("stats") or {}),
            origin=origin,
            endpoint=str(raw.get("endpoint") or ""),
            taxonomy_index=dict(raw.get("taxonomy_index") or {}),
            dependency_index=dict(raw.get("dependency_index") or {}),
        )