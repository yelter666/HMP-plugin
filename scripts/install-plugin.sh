#!/usr/bin/env bash
# 把统一包装进当前 HERMES_HOME，并让桌面端真正看见它。
#
# 用法：bash scripts/install-plugin.sh
#      HERMES_HOME=/path/to/home bash scripts/install-plugin.sh
#
# 说明：不带 --delete。目标目录里已有的文件不会被删——装错了也不会丢东西。
set -euo pipefail

SRC_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
DEST_ROOT="$HERMES_HOME_DIR/plugins/hermes-mobile-partner"
DESKTOP_ROOT="$HERMES_HOME_DIR/desktop-plugins/hermes-mobile-partner"

if [ ! -f "$SRC_ROOT/plugin/plugin.yaml" ]; then
  echo "找不到 plugin/plugin.yaml，请从仓库根目录运行" >&2
  exit 2
fi

# 1) agent 半（插件后端 + 面板后端）
mkdir -p "$DEST_ROOT"
cp -R "$SRC_ROOT/plugin/." "$DEST_ROOT/"
# 核心包已随 plugin/ 一起发布（plugin/core），不再单独复制；
# 市场安装走同样的包，无需本脚本。
# Finder 会不断重建 .DS_Store；.tmp / __pycache__ 是本地跑测试留下的，
# 都别让它们跟着装进 HERMES_HOME（市场安装从干净 clone 走，本来就没有）。
find "$DEST_ROOT" -name '.DS_Store' -delete 2>/dev/null || true
find "$DEST_ROOT" -type d \( -name '.tmp' -o -name '__pycache__' -o -name '.pytest_cache' \) \
  -prune -exec rm -rf {} + 2>/dev/null || true
echo "✓ agent 半 → $DEST_ROOT"

# 2) desktop 半（渲染进程加载的 plugin.js）
#
# 桌面端只从 <hermes home>/desktop-plugins/<name>/plugin.js 读脚本，
# 而这一份平时由 Electron 的 reconcile 从 plugins/<name>/desktop/ 镜像过来；
# 镜像只在 Rescan 或重启时发生，所以这里直接写，省掉「装完看不见」的坑。
mkdir -p "$DESKTOP_ROOT"
cp "$SRC_ROOT/plugin/desktop/plugin.js" "$DESKTOP_ROOT/plugin.js"
echo "✓ desktop 半 → $DESKTOP_ROOT/plugin.js"

# 3) 版本指纹：桌面端据此判断副本是否过期
cat > "$DESKTOP_ROOT/.hermes-package.json" <<JSON
{
  "package": "hermes-mobile-partner",
  "source": "$DEST_ROOT/desktop",
  "sourceMtimeMs": $(python3 -c "import os,sys; print(os.path.getmtime(sys.argv[1])*1000)" "$SRC_ROOT/plugin/desktop/plugin.js")
}
JSON
echo "✓ 版本指纹已更新"

# 4) 自检：确认脚本语法能被解析（纯 ESM，不做真实 import）
if command -v node >/dev/null 2>&1; then
  node --input-type=module -e "
    import('file://$DESKTOP_ROOT/plugin.js')
      .then(() => console.log('✓ plugin.js 可加载'))
      .catch(e => {
        const msg = String(e && e.message ? e.message : e)
        // 裸模块说明符解析失败属预期：宿主会提供 @hermes/plugin-sdk
        if (msg.includes('@hermes/plugin-sdk') || msg.includes('react')) {
          console.log('✓ plugin.js 语法正确（裸模块由宿主提供）')
        } else {
          console.error('✗ plugin.js 有问题：' + msg)
          process.exit(1)
        }
      })
  "
fi

# 3.5) 启用插件：只拷文件是不够的。宿主对「已安装但未启用」的插件一律回
#      404 Plugin not found —— 面板能渲染（桌面半在），但所有 REST 全挂，
#      表现为「桥未启动 + Plugin not found」，极难自查。这里补上，幂等。
if command -v hermes >/dev/null 2>&1; then
  if hermes plugins enable hermes-mobile-partner >/dev/null 2>&1; then
    echo "✓ 插件已启用（hermes plugins enable hermes-mobile-partner）"
  else
    echo "⚠ 自动启用失败，请手动执行：hermes plugins enable hermes-mobile-partner"
  fi
else
  echo "⚠ 未找到 hermes 命令，装好后请执行：hermes plugins enable hermes-mobile-partner"
fi

cat <<'NEXT'

下一步（只需做一次）：
  1. 打开 Hermes Desktop
  2. ⌘K → 输入 "Reload desktop plugins" → 回车
  3. 点侧栏导航的「Hermes移动伴侣」（英文界面为 Hermes Mobile Partner），或 ⌘K 搜「打开移动伴侣面板」
  4. 面板里选局域网/远程 → 自动出码与二维码 → 手机打开 Hermes移动伴侣 扫码即连（也可复制链接粘贴）

面板打不开时：
  · 设置 → 能力/插件 → 找到「Hermes移动伴侣」，确认「桌面」开关已打开
  · 仍不行就退出并重启 Hermes Desktop（桌面半的加载只发生在启动与 Rescan）
  · 诊断：hermes doctor
NEXT
