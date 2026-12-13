#!/data/data/com.termux/files/usr/bin/bash
# 部署 lmarun 到 ~/bin，并清理残留的 llama 进程。
#
# 用法（在仓库根目录）：
#   bash scripts/deploy-lmarun.sh
#
# 做四件事：
#   1. 杀掉所有 llama 进程（上次没关干净会占满 CPU，把整机拖死）
#   2. 把 tools/lmarun 装到 ~/bin/lmarun
#   3. 自检能不能列模型
#   4. 收敛旧配置里越界的参数（线程/上下文/输出上限），并留备份

set -u

# 脚本在 scripts/ 下，仓库根是上一级
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/tools/lmarun"
DEST_DIR="$HOME/bin"
DEST_BIN="$DEST_DIR/lmarun"
CONF="$HOME/.config/lmarun/models.json"

THREADS_MAX=4
CTX_MAX=8192
PREDICT_MAX=1024

echo "=== 1) 杀掉所有 llama 进程 ==="
killed=0
for p in $(pgrep -f 'llama-cli' 2>/dev/null) $(pgrep -f 'llama-server' 2>/dev/null); do
    kill -9 "$p" 2>/dev/null && killed=$((killed + 1))
done
sleep 1
left=$(pgrep -f 'llama-cli|llama-server' 2>/dev/null | wc -l)
echo "  已杀 $killed 个，剩余 $left 个"
[ "$left" -eq 0 ] && echo "  ✓ 干净"

echo
echo "=== 2) 部署 lmarun ==="
if [ ! -f "$SRC" ]; then
    echo "  找不到 $SRC" >&2
    exit 1
fi
mkdir -p "$DEST_DIR"
cp "$SRC" "$DEST_BIN"
chmod +x "$DEST_BIN"
echo "  ✓ $DEST_BIN"

echo
echo "=== 3) 自检 ==="
"$DEST_BIN" -l 2>&1 | head -14

echo
echo "=== 4) 收敛旧配置里的越界值 ==="
if [ -f "$CONF" ]; then
    cp "$CONF" "$CONF.bak"
    python3 - "$CONF" "$THREADS_MAX" "$CTX_MAX" "$PREDICT_MAX" <<'PY'
import json, sys

path, tmax, cmax, pmax = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
with open(path, encoding="utf-8") as fh:
    data = json.load(fh)

changed = []
for name, conf in data.items():
    if not isinstance(conf, dict):
        continue
    th = conf.get("threads", 0)
    if th == 0 or th > tmax:
        conf["threads"] = tmax
        changed.append("%s: threads=%d->%d" % (name, th, tmax))
    ctx = conf.get("ctx", 0)
    if ctx > cmax:
        conf["ctx"] = 2048
        changed.append("%s: ctx=%d->2048" % (name, ctx))
    pr = conf.get("predict", 0)
    if pr < 0 or pr > pmax:
        conf["predict"] = 256
        changed.append("%s: predict=%d->256" % (name, pr))

with open(path, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)

print("  " + ("已收敛：\n    " + "\n    ".join(changed) if changed else "无需改动"))
PY
    echo "  备份：$CONF.bak"
else
    echo "  没有旧配置，跳过"
fi

echo
echo "完成。直接输入 lmarun 进 TUI。"