#!/data/data/com.termux/files/usr/bin/bash
# ggufmm 安装脚本 —— 把启动器装进 $PREFIX/bin，任意目录可直接输入 ggufmm
#
# 用法：
#   bash scripts/install.sh              装到 $PREFIX/bin/ggufmm
#   bash scripts/install.sh --uninstall  卸载

set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${PREFIX:-/data/data/com.termux/files/usr}/bin/ggufmm"

if [ "${1:-}" = "--uninstall" ]; then
    if [ -e "$TARGET" ]; then
        rm -f "$TARGET" && echo "已卸载：$TARGET"
    else
        echo "未安装：$TARGET"
    fi
    exit 0
fi

# 校验程序体存在
if [ ! -f "$HERE/ggufmm/cli.py" ]; then
    echo "错误：$HERE 不像 ggufmm 程序目录（缺 ggufmm/cli.py）" >&2
    exit 1
fi

cat > "$TARGET" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
# ggufmm 启动器（由 scripts/install.sh 生成）
# 不 cd，用 PYTHONPATH 注入程序目录，因此相对路径参数仍相对你当前目录。
GGUFMM_HOME="\${GGUFMM_HOME:-$HERE}"

if [ ! -f "\$GGUFMM_HOME/ggufmm/cli.py" ]; then
    echo "ggufmm: 程序目录无效：\$GGUFMM_HOME" >&2
    echo "       用 GGUFMM_HOME=/path/to/ggufmm 指定其他位置" >&2
    exit 127
fi

export PYTHONPATH="\$GGUFMM_HOME\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m ggufmm "\$@"
EOF

chmod 0755 "$TARGET"

echo "已安装：$TARGET"
echo "程序目录：$HERE"
echo
echo "验证："
echo "  cd / && ggufmm --version"
echo "  cd / && ggufmm list"
