"""服务装配层：把宿主编排成一条可启动的桥。

两个宿主（桌面插件 / CLI 独立进程）都只调这里，不各自拼装。
"""
from __future__ import annotations

import logging
import socket
import time
from pathlib import Path
from typing import Any

from . import __version__, degraded
from .bridge import BridgeServer, BridgeState
from .constants import AUTO_RESUME_ENV, BRIDGE_PORT_BASE, devices_path, state_dir
from .devices import DeviceRegistry
from .hosts.base import HostAdapter
from .pairing import PairingError
from .qr import QrError, data_uri as qr_data_uri
from .tickets import TicketBroker, TicketError
from .tunnel import TunnelError, TunnelManager

logger = logging.getLogger(__name__)


def detect_lan_ip() -> str:
    """拿本机在局域网里的出口 IP。

    用 UDP connect 触发路由选择（不发包），比遍历网卡可靠：
    多网卡（VPN / Docker bridge）时不会挑到 172.17.x。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("223.5.5.5", 53))
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


# 同进程内的 CompanionService 单例（按 HERMES_HOME 分桶）。
#
# 网关热重载 dashboard/plugin_api.py 时会用新的模块名重新执行一次模块体：
# 若每次都新建 CompanionService，就会同时存在两个 TunnelManager —— 一个握着
# cloudflared 子进程，另一个的 status 里 running=false，面板于是误报
# 「cloudflared 未在运行，扫码会失败」，而远程扫码其实能用。
# 构造器本身保持独立（单测需要同 home 建两个实例验证单机单桥），
# 只有网关插件的入口改走 shared_service。
_SERVICES: dict[str, "CompanionService"] = {}


def shared_service(host: HostAdapter, *, hermes_home: Path | None = None,
                   hermes_bin: str | None = None) -> "CompanionService":
    """同一进程、同一个 HERMES_HOME 只装配一份运行时。"""
    key = str(Path(hermes_home or host.hermes_home).resolve())
    existing = _SERVICES.get(key)
    if existing is not None and existing.host.kind == host.kind:
        return existing
    svc = CompanionService(host, hermes_home=hermes_home, hermes_bin=hermes_bin)
    _SERVICES[key] = svc
    return svc


class CompanionService:
    """一个 Hermes 主机的移动伴侣运行时。"""

    def __init__(self, host: HostAdapter, *, hermes_home: Path | None = None,
                 hermes_bin: str | None = None) -> None:
        self.host = host
        home = Path(hermes_home or host.hermes_home)
        self.registry = DeviceRegistry(devices_path(home))
        self.broker = TicketBroker(hermes_bin)
        self.state = BridgeState(host, self.registry, self.broker)
        self.server: BridgeServer | None = None
        self._home = home
        self._port_file = state_dir(home) / "bridge.json"
        self.tunnel = TunnelManager(0, state_dir(home))
        # 桥的 /health 要能回答「主机哪几项能力在缩水」：取值口在 service 这层，
        # 因为只有它同时看得见隧道与上游端点。
        self.state.degraded_provider = self.degraded_codes

    # ---- 单机单桥 ----
    def _alive_bridge(self) -> dict[str, Any] | None:
        """已有桥的登记信息；进程还在且端口连得上才算「活着」。

        为什么必须拦：桌面插件和 CLI 同时起桥会各自持有一份设备表，
        用户会遇到「手机上明明配对过、换一种启动方式就要重扫」。
        """
        import json
        import os

        try:
            info = json.loads(self._port_file.read_text())
        except (OSError, ValueError):
            return None
        pid = int(info.get("pid") or 0)
        if pid:
            try:
                os.kill(pid, 0)
            except OSError:
                return None  # 进程已死：这是残留登记，允许覆盖
        port = int(info.get("port") or 0)
        if port:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.4)
                if probe.connect_ex(("127.0.0.1", port)) != 0:
                    return None
        return info

    def _write_port_file(self, port: int) -> None:
        import json
        import os

        self._port_file.parent.mkdir(parents=True, exist_ok=True)
        self._port_file.write_text(json.dumps({
            "pid": os.getpid(), "port": port, "mode": self.state.mode,
            "host_kind": self.host.kind, "started_at": time.time(),
        }, ensure_ascii=False))
        try:
            os.chmod(self._port_file, 0o600)
        except OSError:
            pass

    def _clear_port_file(self) -> None:
        try:
            if self._port_file.exists():
                self._port_file.unlink()
        except OSError:
            pass

    def last_run(self) -> dict[str, Any] | None:
        """上一次桥的登记原样返回，**不判断存活**。

        作用是把「跑过」和「还活着」分开：`_alive_bridge()` 会因为进程死掉回
        None，而自动接回恰恰需要那条已经死掉的登记当证据。
        """
        import json

        try:
            return json.loads(self._port_file.read_text())
        except (OSError, ValueError):
            return None

    def auto_resume(self) -> dict[str, Any] | None:
        """桌面端/网关重启后，把上次的桥自己接回来。

        为什么需要：桥跑在网关进程里，网关一重启线程就没了，而面板只在用户点
        「局域网 / 远程」时才调 `start()` —— 于是重启桌面端之后，手机侧看到的
        永远是隧道 530，直到有人回到电脑前点一下。这正是「重启后扫码仍 530」
        反复出现的原因。

        判据只用一条：`bridge.json` 还在。`stop()`（用户点停止）会删掉这个文件，
        所以「文件还在但 pid 已死」只可能是被进程重启带走的，不是用户主动停的。
        再叠三条护栏：环境变量可关、已有活桥不动、没配对过设备不白起隧道。
        """
        import os

        if os.environ.get(AUTO_RESUME_ENV):
            return None
        if self.server and self.server.running:
            return None  # 同一进程内已经在跑
        info = self.last_run()
        if not info:
            return None  # 从没起过，或被用户显式停过
        if self._alive_bridge():
            return None  # 别的宿主还活着：交给它，别抢端口
        if self.registry.count() <= 0:
            return None  # 一台设备都没配过，起隧道纯属浪费
        mode = str(info.get("mode") or "lan")
        if mode not in ("lan", "tunnel"):
            mode = "lan"
        return self.start(mode=mode)

    # ---- 生命周期 ----
    def start(self, *, mode: str = "lan", public_addr: str | None = None,
              port: int | None = None, adopt: bool = False) -> dict[str, Any]:
        if mode not in ("lan", "tunnel"):
            mode = "lan"
        if self.server and self.server.running:
            # 桥已在跑：只补被点开的那条通道，不重启桥（重启会断掉在线设备）。
            # 这里必须用 `tunnel.running`（进程实况）而不是 `tunnel.state.running`：
            # cloudflared 被外部杀掉后记忆态仍是 True，用它判断会当作「隧道没问题」，
            # 于是用户点多少次「远程」都不会重新拉起隧道（域名还在、扫码 530）。
            if mode == "tunnel":
                # 隧道本来就在跑也要把主模式切回来，否则面板「当前通道」与码不一致。
                if self.tunnel.running and self.state.tunnel_addr:
                    self.state.mode = "tunnel"
                    self.state.public_addr = self.state.tunnel_addr
                if not self.tunnel.running and public_addr:
                    # 外部已就绪的隧道：直接采纳，不起 cloudflared。
                    url = public_addr.rstrip("/")
                    changed = self.state.tunnel_addr != url
                    self.state.tunnel_addr = url
                    self.state.public_addr = url
                    self.state.mode = "tunnel"
                    if changed:
                        self.state.pool.clear("tunnel")
                else:
                    self.tunnel.port = self.state.port or 0
                    self._open_tunnel()
            elif mode == "lan":
                self.state.mode = "lan"
                self.state.public_addr = self.state.lan_addr
            return self.status()

        existing = self._alive_bridge()
        if existing and not adopt:
            raise TicketError(
                "BRIDGE_ALREADY_RUNNING",
                f"本机已有桥在运行（端口 {existing.get('port')}，宿主 {existing.get('host_kind')}）。"
                f"请先停止它，或直接使用该端口。",
            )

        self.host.ensure_gateway()

        lan_ip = detect_lan_ip()
        self.state.mode = mode
        self.state.lan_addr = f"http://{lan_ip}:{{port}}"  # 端口绑定后回填
        self.state.public_addr = ""
        self.state.tunnel_addr = ""

        self.server = BridgeServer(self.state, port=port)
        bound = self.server.start()
        self._write_port_file(bound)

        self.state.lan_addr = f"http://{lan_ip}:{bound}"
        self.tunnel.port = bound
        if mode == "tunnel" and public_addr:
            # 外部已就绪的隧道（例如用户自建反代）：直接用，不再起 cloudflared。
            url = public_addr.rstrip("/")
            self.state.tunnel_addr = url
            self.state.public_addr = url
            self.state.mode = "tunnel"
        elif mode == "tunnel":
            self._open_tunnel()
        else:
            self.state.public_addr = self.state.lan_addr
            self.state.mode = "lan"
        # 配对码不再随启动自动签发：面板上点「生成配对码」才出码（2026-12-08
        # 用户拍板）。码常驻还意味着持续可被兑换的窗口；手动出码把暴露面
        # 收窄到「确实要配对」的那几分钟。
        return self.status()

    def _open_tunnel(self) -> dict[str, Any]:
        """固定地址优先（有开通记录走 named），否则退回 quick。

        远程地址一旦变化，只作废远程那张码；局域网码仍指向同一个桥端口，
        不能跟着失效，否则「先在家扫码、出门再扫远程」会被迫重来。
        """
        try:
            url = self.tunnel.start()
        except TunnelError as exc:
            raise TicketError(exc.code, exc.message) from exc
        changed = self.state.tunnel_addr != url
        self.state.mode = "tunnel"
        self.state.tunnel_addr = url
        self.state.public_addr = url
        if changed:
            self.state.pool.clear("tunnel")
        return self.tunnel.snapshot()

    def provision_tunnel(self, port: int | None = None) -> dict[str, Any]:
        """分配/复用固定地址。幂等：同一台机器、同一端口不会重建隧道。

        端口只是「写进 ingress 的目标」，**不要求桥已经在跑**：面板是先点连接方式
        再起桥的，若这里强求已绑定端口，用户点「远程」只会收到 409。桥没起时按
        基准端口（3181）先记一条；真正绑定时若落到别的端口（3181 被占），
        `start_named()` 的端口漂移分支会把 ingress 重写成实际端口，域名不变。
        """
        target = int(port or self.state.port or BRIDGE_PORT_BASE)
        self.tunnel.port = target
        try:
            return self.tunnel.provision(target)
        except TunnelError as exc:
            raise TicketError(exc.code, exc.message) from exc

    def tunnel_status(self) -> dict[str, Any]:
        return self.tunnel.snapshot()

    def stop_tunnel(self) -> None:
        self.tunnel.stop()
        self.state.tunnel_addr = ""
        if self.state.mode == "tunnel":
            self.state.mode = "lan"
            self.state.public_addr = self.state.lan_addr
        self.state.pool.clear("tunnel")

    def stop(self) -> None:
        self.tunnel.stop()
        if self.server:
            self.server.stop()
            self.server = None
        self.state.tunnel_addr = ""
        self.state.pool.clear()
        self._clear_port_file()

    @property
    def running(self) -> bool:
        return bool(self.server and self.server.running)

    # ---- 状态与操作 ----
    def _offer_view(self, offer: Any | None) -> dict[str, Any] | None:
        if offer is None:
            return None
        payload = offer.payload()
        return {
            "code": offer.code,
            "expires_in": offer.remaining,
            "payload": payload,
            "mode": offer.mode,
            "addr": offer.addr,
            # 供桌面面板直接 <img src>：手机扫一下就完成配对，不用手抄 6 位码。
            # 载荷超长（例如超长隧道域名）时降级为 None，面板仍显示码与链接。
            "qr": self._pairing_qr(payload),
        }

    def status(self) -> dict[str, Any]:
        base = self.state.health()
        base.update({
            "running": self.running,
            "bridge_port": self.state.port,
            "public_addr": self.state.public_addr,
            "lan_addr": self.state.lan_addr,
            "lifecycle": self.host.lifecycle(),
            "device_limit": self.registry.limit,
            "tunnel": self.tunnel.snapshot(),
            "degraded": self.degraded_codes(),
            # 补帧缓冲：留了几台设备、多少帧、还有几次提交没确认开始。
            # 只有计数——帧内容一个字都不进这里。
            "replay": self.state.buffers.snapshot(),
        })
        # 配对码由面板手动签发（点「生成配对码」），status 只如实上报现有状态：
        # 被扫掉、过期就让它显示已失效，绝不自动补码——补码等于变相常驻可兑换窗口。
        pairings = {
            target: self._offer_view(self.state.pool.current_for(target))
            for target in ("lan", "tunnel")
        }
        base["pairings"] = pairings
        # `pairing` 保留为旧客户端视角：当前主通道优先，其次任一条可用码。
        base["pairing"] = (pairings.get(self.state.mode)
                           or pairings["lan"] or pairings["tunnel"])
        return base

    @staticmethod
    def _pairing_qr(payload: str) -> str | None:
        try:
            return qr_data_uri(payload)
        except QrError as exc:
            logger.warning("pairing qr skipped: %s", exc)
            return None

    def issue_pairing(self, *, mode: str | None = None) -> dict[str, Any]:
        if not self.running:
            raise TicketError("BRIDGE_STOPPED", "桥尚未启动")
        target = mode or self.state.mode
        # 显式为另一条通道出码不该改写「当前主通道」；缺省调用仍沿用主通道。
        return self.state.issue_pairing(target)

    def cancel_pairing(self, mode: str | None = None) -> None:
        self.state.pool.clear(mode)

    def devices(self) -> list[dict[str, Any]]:
        return [d.to_public() for d in self.registry.list()]

    def sessions(self) -> list[dict[str, Any]]:
        return self.state.hub.snapshot()

    def revoke(self, device_id: str) -> bool:
        # 必须走 BridgeState：撤销要同时切断该设备已建立的 WS，而不是等下次请求
        return self.state.revoke_device(device_id)

    def revoke_all(self) -> int:
        return self.state.revoke_all()

    # ---- 诊断 ----
    def degraded_codes(self) -> list[str]:
        """当前「带着残缺运行」的能力，按短码给出。

        两类来源合并：运行期事件记进 `degraded` 账本（note/clear），以及
        每次读取时按现状推算的（隧道没起来、上游不是 canonical）。后者不
        记账——它是可恢复的瞬时状态，重启或隧道恢复后就该自动消失，不该
        留一条永远擦不掉的记录。
        """
        codes = set(degraded.current())
        try:
            endpoint = self.broker.endpoint
            # 端点空白 = 取票进程还没被拉起（broker 懒启动，重启后要等第一次
            # WS/配对才 spawn）。这时说「缺会话权威」是误报：我们根本还没问过
            # 上游。只有真拿到 api_origin 却不是 canonical，才算真的缺。
            if endpoint.api_origin and not endpoint.is_canonical:
                codes.add(degraded.AUTHORITY_MISSING)
        except Exception:  # noqa: BLE001 - 读端点失败不该让整份诊断崩掉
            pass
        if self.state.mode == "tunnel" and not self.tunnel.running:
            codes.add(degraded.TUNNEL_UNAVAILABLE)
        return sorted(codes)

    def diagnostic(self) -> dict[str, Any]:
        """给「复制诊断信息」按钮用。刻意不含：令牌、票据、本地路径、prompt 正文。"""
        return {
            "version": __version__,
            "host_kind": self.host.kind,
            "gateway_state": self.host.gateway_state(),
            "bridge_running": self.running,
            "bridge_port": self.state.port,
            "mode": self.state.mode,
            "tunnel": {k: v for k, v in self.tunnel.snapshot().items() if k != "log_tail"},
            "capabilities": self.broker.endpoint.capabilities,
            "authority_epoch": self.broker.endpoint.authority_epoch,
            "degraded": self.degraded_codes(),
            "devices": self.registry.count(),
            "sessions": self.state.hub.count(),
            "ws": self.state.stats.snapshot(),
            # 断线现场：最近结束的连接 + 按关闭码的分布。排查「老是断线」
            # 时这一块比任何计数器都直接——能看到断在哪个码、活了多少秒。
            "recent_links": self.state.hub.recent(limit=20),
            "close_stats": self.state.hub.close_stats(),
            "replay": self.state.buffers.snapshot(),
        }


__all__ = ["CompanionService", "detect_lan_ip", "PairingError"]
