"""从完整 catalog 生成精简 seed_catalog.json。

策略：每个 family 最多保留 PER_FAMILY 个模型，每个模型最多保留 PER_MODEL 个文件。
保留原字段，不重新计算任何下游派生值。

用法：
    python3 scripts/make_seed.py <完整 catalog.json> <输出 seed_catalog.json>
"""

import json
import sys
from pathlib import Path

PER_FAMILY = 3
PER_MODEL = 4

if len(sys.argv) < 3:
    print(__doc__)
    raise SystemExit(2)

src = Path(sys.argv[1])
dst = Path(sys.argv[2])

raw = json.loads(src.read_text(encoding="utf-8"))

families = []
tot_m = tot_f = 0
for fam in raw.get("families") or []:
    models = []
    for m in (fam.get("models") or [])[:PER_FAMILY]:
        files = (m.get("files") or [])[:PER_MODEL]
        tot_m += 1
        tot_f += len(files)
        models.append({
            "repo_id": m.get("repo_id"),
            "downloads": m.get("downloads"),
            "likes": m.get("likes"),
            "last_modified": m.get("last_modified"),
            "sha": m.get("sha"),
            "files": files,
        })
    if models:
        families.append({
            "name": fam.get("name"),
            "downloads": fam.get("downloads"),
            "models": models,
        })

out = {
    "schema": raw.get("schema", 1),
    "generated_at": raw.get("generated_at"),
    "source": raw.get("source"),
    "endpoint": raw.get("endpoint"),
    "seed": True,
    "seed_note": ("内置精简种子，仅用于断网时展示结构。"
                  f"每家族最多 {PER_FAMILY} 模型、每模型最多 {PER_MODEL} 文件。"
                  "完整数据请联网拉取 catalog_url。"),
    "stats": {
        "families": len(families),
        "models": tot_m,
        "files": tot_f,
        "gguf_files": sum(1 for fam in families for m in fam["models"]
                          for f in m["files"] if f.get("kind") == "gguf"),
    },
    "families": families,
}

dst.parent.mkdir(parents=True, exist_ok=True)
dst.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

size = dst.stat().st_size
print(f"seed 已生成 {dst}")
print(f"  families={len(families)} models={tot_m} files={tot_f} bytes={size}")