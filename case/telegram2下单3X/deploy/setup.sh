#!/usr/bin/env bash
# 兼容入口 —— 真正的实现在 setup_full.sh
#
# 2026-12-14：原来这里是一份独立的「精简版」安装脚本，和 setup_full.sh 各维护
# 一套，已经分叉：精简版不装 curl / git / unzip，而 auto_update.sh 依赖它们
# （health 检查用 curl、git 拉代码、unzip 解包）。照旧 README 走 setup.sh 的
# 人，装完 bot 能跑但自动更新会静默失效或每次回滚。
#
# 为免两份实现继续漂移，这里只做转发。README 里 deploy/setup.sh 的老命令
# 仍然可用，行为和手册里的 setup_full.sh 完全一致。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "==> deploy/setup.sh 已统一到 setup_full.sh（同一份实现），开始转发..."
exec bash "$HERE/setup_full.sh" "$@"
