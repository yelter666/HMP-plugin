#!/usr/bin/env bash
# 找回「已开通、但本机记录丢了」的固定地址。
#
# 症状：Cloudflare 上命名隧道与 DNS 都还在，插件面板却一直显示
# `https://<随机名>.trycloudflare.com`（临时地址），每次重连都换域名。
#
# 原因：固定地址三件套里的两件（隧道、DNS）在 Cloudflare 侧，第三件
# `$HERMES_HOME/companion/tunnel-named.json` 在本机。重装或重置 Hermes、
# 手动清 `~/.hermes`，都会把它带走；插件读不到记录就退回 quick 隧道。
# 这份记录不用重新开通——本机 `~/.cloudflared/cert.pem` 还有授权时，
# 直接取回令牌写回即可，云上不会新建任何东西。
#
# 用法：
#   bash scripts/restore-fixed-address.sh                 # 自动挑 hermes-* 隧道
#   bash scripts/restore-fixed-address.sh hermes-2ec2f3c918
#   HERMES_TUNNEL_BASE_DOMAIN=aimobile.top bash scripts/restore-fixed-address.sh
set -euo pipefail

HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
STATE_DIR="$HERMES_HOME_DIR/companion"
CORE="$HERMES_HOME_DIR/plugins/hermes-mobile-partner/core"
BASE_DOMAIN="${HERMES_TUNNEL_BASE_DOMAIN:-aimobile.top}"
WANT_NAME="${1:-}"

say() { printf '%s\n' "$*"; }
die() { printf '✗ %s\n' "$*" >&2; exit 1; }

# 1) 找 cloudflared：PATH → Homebrew 两个位置 → 别的工具自带的副本（与 core 一致）
find_cloudflared() {
  if [ -n "${HERMES_CLOUDFLARED:-}" ] && [ -x "$HERMES_CLOUDFLARED" ]; then
    printf '%s' "$HERMES_CLOUDFLARED"; return 0
  fi
  local cand
  for cand in "$(command -v cloudflared 2>/dev/null || true)" \
              /opt/homebrew/bin/cloudflared /usr/local/bin/cloudflared \
              "$HOME/.local/bin/cloudflared" "$HOME/bin/cloudflared"; do
    [ -n "$cand" ] && [ -x "$cand" ] && { printf '%s' "$cand"; return 0; }
  done
  cand="$(ls -t "$HOME"/.dsh/cloudflared/*/*/cloudflared \
              "$HOME"/.wrangler/cloudflared/*/cloudflared 2>/dev/null | head -1 || true)"
  [ -n "$cand" ] && { printf '%s' "$cand"; return 0; }
  return 1
}

CF_BIN="$(find_cloudflared)" || die "未找到 cloudflared：装一个（brew install cloudflared）或用 HERMES_CLOUDFLARED 指路径"
[ -f "$HOME/.cloudflared/cert.pem" ] || die "缺 $HOME/.cloudflared/cert.pem：本机没有 zone 授权，只能用 enroll 凭据重新开通"
[ -d "$CORE/hermes_companion" ] || die "插件未安装到 $CORE（先跑 scripts/install-plugin.sh）"
say "✓ cloudflared: $CF_BIN"

# 2) 选隧道：指定优先；否则在 hermes-* 里挑第一个 DNS 已生效的
if [ -z "$WANT_NAME" ]; then
  while read -r name; do
    [ -n "$name" ] || continue
    if [ -n "$(dig +short "$name.$BASE_DOMAIN" 2>/dev/null | head -1)" ]; then
      WANT_NAME="$name"; break
    fi
  done < <("$CF_BIN" tunnel list 2>/dev/null | awk '{print $2}' | grep -E '^hermes-' || true)
fi
[ -n "$WANT_NAME" ] || die "没找到可用的 hermes-* 隧道：这台机器从未开通固定地址，请用 enroll 凭据开通"
HOSTNAME="$WANT_NAME.$BASE_DOMAIN"
say "✓ 目标隧道: $WANT_NAME ($HOSTNAME)"

# 3) 端口取桥当前实际端口，避免记录写着旧端口导致 502
PORT="3181"
if [ -f "$STATE_DIR/bridge.json" ]; then
  PORT="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("port") or 3181)' "$STATE_DIR/bridge.json")"
fi
say "✓ 桥端口: $PORT"

# 4) 取令牌并写记录（令牌只在进程内传递，不进 argv、不回显）
PYTHONPATH="$CORE" CF_BIN="$CF_BIN" WANT_NAME="$WANT_NAME" HOSTNAME="$HOSTNAME" \
BASE_DOMAIN="$BASE_DOMAIN" PORT="$PORT" STATE_DIR="$STATE_DIR" python3 - <<'PY'
import json, os, subprocess
from pathlib import Path
from hermes_companion.provision import TunnelRecord, install_id, load_record, save_record

env = os.environ
bin_path, name = env["CF_BIN"], env["WANT_NAME"]
state = Path(env["STATE_DIR"])
state.mkdir(parents=True, exist_ok=True)

raw = subprocess.run([bin_path, "tunnel", "list"], capture_output=True, text=True).stdout
tunnel_id = ""
for line in raw.splitlines():
    parts = line.split()
    if len(parts) >= 2 and parts[1] == name:
        tunnel_id = parts[0]
        break
if not tunnel_id:
    raise SystemExit(f"✗ tunnel list 里没有 {name}")

tok = subprocess.run([bin_path, "tunnel", "token", name],
                     capture_output=True, text=True).stdout.strip()
if not tok.startswith("eyJ"):
    raise SystemExit("✗ 取不到隧道令牌（cert.pem 可能已失效）")

rec = TunnelRecord(
    hostname=env["HOSTNAME"],
    tunnel_id=tunnel_id,
    token=tok,
    provider="hosted",
    host_id=install_id(state),
    port=int(env["PORT"]),
    base_domain=env["BASE_DOMAIN"],
)
path = state / "tunnel-named.json"
save_record(path, rec)
back = load_record(path)
print("✓ 已写回:", path, oct(path.stat().st_mode & 0o777))
print("  " + json.dumps(back.public(), ensure_ascii=False))
PY

# 5) 重启网关让插件重新读记录，再验一次公网入口
if command -v launchctl >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$(id -u)/ai.hermes.gateway" >/dev/null 2>&1 || true
  sleep 10
fi
code="$(curl -s -o /dev/null -w '%{http_code}' -m 15 "https://$HOSTNAME/health" || true)"
if [ "$code" = "200" ]; then
  say "✓ 固定地址已生效: https://$HOSTNAME"
else
  say "! 固定地址返回 $code：隧道可能还指着旧端口，看 $STATE_DIR 与网关日志"
fi
