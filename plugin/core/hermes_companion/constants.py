"""常量与默认值 —— 所有可调项集中在此，避免散落在各处。"""
from __future__ import annotations

from pathlib import Path

# ---- 桥端口 ----
BRIDGE_PORT_BASE = 3181
BRIDGE_PORT_SPAN = 5          # 3181..3185，全占用则放弃并报错
BRIDGE_BIND_HOST = "0.0.0.0"  # 桥自己绑 LAN；Hermes 自身永远只绑回环

# ---- 配对 ----
PAIRING_CODE_DIGITS = 6
PAIRING_TTL_SECONDS = 180     # 出码后 3 分钟内可兑（2026-12-08 由 5 分钟收紧）
PAIRING_MAX_ATTEMPTS = 5      # 同一码允许的失败次数，超出即作废

# ---- 设备 ----
DEVICE_LIMIT = 5              # 最多同时配对 5 台移动设备；第 6 台挤掉最久未活跃的
DEVICE_TOKEN_PREFIX = "dt_"
DEVICE_TOKEN_BYTES = 32
DEVICE_NAME_MAX = 64

# ---- 票据 ----
TICKET_PURPOSE_HTTP = "native-http"
TICKET_PURPOSE_WS = "interactive"   # 官方语义：interactive = WebSocket 的票
TICKET_REFRESH_MARGIN = 5     # 提前 5s 视为过期，避免边界重连

# ---- WebSocket ----
# 手机 ⇄ 桥 的子协议（桥自己定义）；票据类子协议沿用上游约定
WS_PROTOCOL = "hermes-companion-v1"
WS_TOKEN_PROTOCOL_PREFIX = "hermes-companion-token."
# 桥 ⇄ Hermes 网关：两个子协议必须同时声明，票据只能有一个（P0 实测）
GATEWAY_WS_PROTOCOL = "hermes-gateway-v1"
GATEWAY_WS_TICKET_PREFIX = "hermes-gateway-ticket."
WS_UPSTREAM_CONNECT_TIMEOUT = 8.0
WS_KEEPALIVE_SECONDS = 30.0   # 闲置多久给手机发一次 ping
WS_PING_TIMEOUT_SECONDS = 90.0  # 连续多久没有入站就当连接已死

# WS 关闭码：4xxx 是桥自有的，与 Hermes 原生码不复用
# （P0 教训：Hermes 的 4009 是 session busy，不是「设备被撤销」）
WS_CLOSE_DEVICE_REVOKED = 4401     # 设备被移除/被挤占 → 回扫码页
WS_CLOSE_POLICY = 4403             # 协议违规（不允许自动重试）
WS_CLOSE_UPSTREAM_CLOSED = 4500    # 网关断开 → 可重连
WS_CLOSE_UPSTREAM_UNAVAILABLE = 4503  # 网关不可用 → 可重试
WS_CLOSE_CLIENT_TIMEOUT = 4501     # 手机心跳超时 → 可重连

# ---- 断线补帧 ----
# 手机断开时若还有在途提交，上游不能立刻断开：网关会把「客户端消失」当成
# 中止信号，用户看到的就是「发送失败，得手动重发」。留一段宽限期，让这一轮
# 跑完，帧全部落进补帧缓冲；手机几秒内回来就能用 stream.replay 取回。
# 60s 覆盖的是「切网/隧道抖动后重连」的常见场景，不是长任务——长任务就算
# 上游继续跑，手机回来还有 events.since 可用。
PROMPT_GRACE_SECONDS = 60.0
# 宽限期内多久检查一次「这一轮是不是已经跑完」。
PROMPT_GRACE_POLL_SECONDS = 0.2

# ---- 隧道 ----
TUNNEL_PROVIDER = "cloudflared"
TUNNEL_START_TIMEOUT = 25
# 进程被外部杀掉后的自愈：退避上限 30s（与 PRD 一致）。
TUNNEL_WATCHDOG_INTERVAL = 5.0
TUNNEL_RESTART_BACKOFF_BASE = 2.0
TUNNEL_RESTART_BACKOFF_MAX = 30.0
# Cloudflare Access 可选前置认证：设置 REQUIRE 后，远程请求必须带边缘注入的
# CF-Access-Authenticated-User-Email（或显式配置的服务令牌），本机 LAN 不受影响。
TUNNEL_ACCESS_REQUIRED_ENV = "HERMES_TUNNEL_REQUIRE_ACCESS"
TUNNEL_ACCESS_EMAIL_ENV = "HERMES_TUNNEL_ACCESS_EMAIL"
TUNNEL_ACCESS_CLIENT_ID_ENV = "HERMES_TUNNEL_ACCESS_CLIENT_ID"
TUNNEL_ACCESS_CLIENT_SECRET_ENV = "HERMES_TUNNEL_ACCESS_CLIENT_SECRET"

# ---- 自动接回 ----
# 网关重启会带走跑在它进程里的桥，桌面插件在加载时按需把它接回来。
# 设成任意非空值即可关掉（排查启动问题时用，不想让进程悄悄绑端口）。
AUTO_RESUME_ENV = "HERMES_COMPANION_NO_AUTOSTART"
AUTO_RESUME_DELAY = 2.5       # 导入发生在网关启动过程中，等它就绪再出票
AUTO_RESUME_ATTEMPTS = 4

# ---- 路径 ----
STATE_DIRNAME = "companion"


def state_dir(hermes_home: Path) -> Path:
    """桥的私有状态目录：<HERMES_HOME>/companion/。"""
    return Path(hermes_home) / STATE_DIRNAME


def devices_path(hermes_home: Path) -> Path:
    return state_dir(hermes_home) / "devices.json"
