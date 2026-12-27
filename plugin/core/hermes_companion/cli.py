"""`hermes-mobile-partner` 命令（CLI 模式的入口）。

桌面没开时，用户只有终端：这里负责起桥、出码、管设备。
P1 只做前台运行；`--daemon`（launchd/systemd）留 P2——常驻要处理日志轮转
与开机自启，草率接上反而制造僵尸进程。
"""
from __future__ import annotations

import argparse
import sys

from .constants import DEVICE_LIMIT
from .hosts.cli import CliHost
from .runtime import CompanionService
from .tickets import TicketError


def _print_qr(payload: str) -> None:
    """有 qrcode 就画终端二维码，没有就打印可点链接。

    不为了二维码强行加依赖：CLI 模式下用户本来就在能复制粘贴的终端里。
    """
    try:
        import qrcode  # type: ignore
    except ImportError:
        print("  （未安装 qrcode，跳过二维码；payload 见上方，可直接复制）")
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(payload)
    qr.make()
    qr.print_ascii(invert=True)


def _service(args) -> CompanionService:
    host = CliHost(hermes_bin=args.hermes_bin)
    return CompanionService(host, hermes_bin=args.hermes_bin)


def cmd_up(args) -> int:
    service = _service(args)
    try:
        status = service.start(mode=args.mode, public_addr=args.public_addr, port=args.port)
    except TicketError as exc:
        print(f"启动失败：{exc.code} — {exc.message}", file=sys.stderr)
        return 2

    print(f"桥已启动：{status['public_addr']}  (端口 {status['bridge_port']}, 宿主 {status['host_kind']})")
    pairing = service.issue_pairing()
    print(f"配对码：{pairing['code']}（{pairing['expires_in']}s 内有效）")
    print(f"载荷：{pairing['payload']}")
    if not args.no_qr:
        _print_qr(pairing["payload"])
    print("按 Ctrl-C 停止。")
    try:
        while True:
            input("")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        service.stop()
        print("\n已停止。")
    return 0


def cmd_status(args) -> int:
    # 无守护进程时用 attach 探一次网关，避免把「网关没起」误报成「桥正常」
    host = CliHost(hermes_bin=args.hermes_bin)
    try:
        info = service_broker(args).attach()
        endpoint = info.get("endpoint") or {}
        print(f"网关：{info.get('state')}  supervisor={endpoint.get('supervisor')}  "
              f"epoch={endpoint.get('authority_epoch')}")
        print(f"能力：{endpoint.get('capabilities')}")
    except TicketError as exc:
        print(f"网关不可用：{exc.code} — {exc.message}")
    print(f"宿主：{host.kind}  本地 install_id：{host.install_id()[:12]}…")
    print(f"设备上限：{DEVICE_LIMIT}（桥未运行时无法读取注册表）")
    return 0


def service_broker(args):
    from .tickets import TicketBroker
    return TicketBroker(args.hermes_bin)


def cmd_pair(args) -> int:
    service = _service(args)
    status = service.start(mode=args.mode, public_addr=args.public_addr, port=args.port)
    pairing = service.issue_pairing()
    print(f"桥：{status['public_addr']}")
    print(f"配对码：{pairing['code']}  载荷：{pairing['payload']}")
    return 0


def cmd_diagnostic(args) -> int:
    import json

    service = _service(args)
    service.start(mode="lan", port=args.port)
    print(json.dumps(service.diagnostic(), ensure_ascii=False, indent=2))
    service.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hermes-mobile-partner",
                                     description="Hermes移动伴侣桥（CLI 模式）")
    parser.add_argument("--hermes-bin", default="hermes", help="hermes 可执行文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    up = sub.add_parser("up", help="前台起桥并出码")
    up.add_argument("--mode", choices=["lan", "tunnel"], default="lan")
    up.add_argument("--public-addr", default=None, help="隧道地址（mode=tunnel 时必填）")
    up.add_argument("--port", type=int, default=None)
    up.add_argument("--no-qr", action="store_true")
    up.set_defaults(func=cmd_up)

    status = sub.add_parser("status", help="查看网关与宿主状态")
    status.set_defaults(func=cmd_status)

    pair = sub.add_parser("pair", help="起桥并立刻出一组码")
    pair.add_argument("--mode", choices=["lan", "tunnel"], default="lan")
    pair.add_argument("--public-addr", default=None)
    pair.add_argument("--port", type=int, default=None)
    pair.set_defaults(func=cmd_pair)

    diag = sub.add_parser("diagnostic", help="输出诊断摘要（不含任何凭证）")
    diag.add_argument("--port", type=int, default=None)
    diag.set_defaults(func=cmd_diagnostic)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
