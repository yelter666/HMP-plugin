#!/usr/bin/env python3
"""M2 真实链路冒烟：桥 → 本机真 Hermes 网关，手机用第三方库模拟。

为什么必须跑这一份：
单测里的上游是「照文档写的假网关」。只有连真的 Hermes，才能证明：
1. 票据子协议（hermes-gateway-v1 + hermes-gateway-ticket.*）真的能用；
2. gateway.ready 能穿过桥原样到达手机；
3. replay_epoch 回带/不回带的差异在桥之后依然成立——这正是手机端
   最容易写错、又最难查的一处。
手机侧用 `websockets` 库（iOS 用 URLSessionWebSocketTask，同属第三方实现），
顺带验证桥的握手符合标准，而不是只被自家实现接受。

用法（必须在带 websockets 的解释器下跑）：
    ~/.pyenv/versions/3.12.8/bin/python tools/smoke/p2_ws_real_smoke.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "plugin" / "core"))

import websockets  # noqa: E402

from hermes_companion.bridge import BridgeServer, BridgeState  # noqa: E402
from hermes_companion.constants import WS_PROTOCOL  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.tickets import TicketBroker  # noqa: E402


class _SmokeHost(HostAdapter):
    kind = "smoke"

    def host_name(self) -> str:
        return "smoke-host"


async def rpc(ws, rid, method, params=None, timeout=20.0):
    frame = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        frame["params"] = params
    await ws.send(json.dumps(frame))
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        if msg.get("id") == rid and ("result" in msg or "error" in msg):
            return msg
        if msg.get("method") == "event" and msg.get("params", {}).get("type") == "gateway.ready":
            continue


async def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    home = Path(tmp.name)
    broker = TicketBroker()
    endpoint = broker.ensure()
    print("== 上游网关 ==")
    print(f"  api_origin = {endpoint.api_origin}")
    print(f"  capabilities 含 session-authority-v1 = {endpoint.is_canonical}")
    if not endpoint.api_origin:
        print("!! 网关未就绪，先跑 hermes gateway attach --start")
        return 2

    registry = DeviceRegistry(home / "devices.json")
    state = BridgeState(_SmokeHost(home), registry, broker)
    state.public_addr = "http://127.0.0.1:3181"
    server = BridgeServer(state, bind="127.0.0.1", port=0)
    server.start()
    url = f"ws://127.0.0.1:{server.port}/ws"
    device, token, _ = registry.register(name="smoke-iphone")
    print(f"\n== 桥 ==")
    print(f"  listen = {url}")
    print(f"  device = {device.device_id}")

    failures: list[str] = []
    try:
        # 1) 无凭据必须 401
        try:
            async with websockets.connect(url, subprotocols=[WS_PROTOCOL], open_timeout=8):
                failures.append("无令牌竟然连上了")
        except Exception as exc:  # noqa: BLE001
            print(f"\n== 无令牌连接 ==\n  拒绝（预期）：{type(exc).__name__}")

        async with websockets.connect(
            url, subprotocols=[WS_PROTOCOL], open_timeout=8,
            additional_headers={"Authorization": f"Bearer {token}"},
        ) as ws:
            print(f"\n== 握手 ==\n  协商子协议 = {ws.subprotocol}")

            ready = None
            for _ in range(8):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if msg.get("params", {}).get("type") == "gateway.ready":
                    ready = msg["params"]["payload"]
                    break
            if ready is None:
                failures.append("没收到 gateway.ready")
                return 1
            print(f"  收到 gateway.ready：{sorted(ready)}")
            print(f"  session_authority = {ready.get('session_authority')!r}")

            caps = await rpc(ws, 1, "client.capabilities", {"server_requests": True})
            print(f"\n== client.capabilities ==\n  ok={('result' in caps)}")

            listing = await rpc(ws, 2, "session.list", {"picker": True, "limit": 5})
            rows = (listing.get("result") or {}).get("sessions") or []
            print(f"\n== session.list（经桥）==\n  会话数 = {len(rows)}")
            for row in rows[:3]:
                title = str(row.get("title") or row.get("summary") or "")[:36]
                print(f"    - {row.get('session_id') or row.get('id')}  {title}")
            if not rows:
                print("    （空表：本机可能还没有会话，不算失败）")

            denied = await rpc(ws, 3, "config.write", {"any": 1})
            err = denied.get("error") or {}
            print(f"\n== config.write（应被桥拦下）==\n  code={err.get('code')} "
                  f"bridge_code={(err.get('data') or {}).get('code')}")
            if err.get("code") != -32601:
                failures.append("config.write 未被拦截")

            if rows:
                sid = rows[0].get("session_id") or rows[0].get("id")
                resumed = await rpc(ws, 4, "session.resume", {"session_id": sid})
                snapshot = resumed.get("result") or {}
                baseline = snapshot.get("last_sequence") or 0
                epoch = snapshot.get("replay_epoch")
                print(f"\n== session.resume ==\n  last_sequence={baseline!r} "
                      f"replay_epoch={epoch!r}")
                if not epoch:
                    failures.append("resume 未返回 replay_epoch")

                without = await rpc(ws, 5, "session.events.since",
                                    {"session_id": sid, "last_sequence": baseline})
                with_epoch = await rpc(ws, 6, "session.events.since",
                                       {"session_id": sid, "last_sequence": baseline,
                                        "replay_epoch": epoch})
                a = without.get("result") or {}
                b = with_epoch.get("result") or {}
                print("\n== 缺口判据（P0 结论在桥之后仍成立）==")
                for label, res in (("不回带 replay_epoch", a), ("回带 replay_epoch", b)):
                    print(f"  {label}: snapshot_required={res.get('snapshot_required')!r} "
                          f"truncated={res.get('truncated')!r} events={len(res.get('events') or [])}")
                if not (a.get("snapshot_required") and not b.get("snapshot_required")):
                    failures.append("replay_epoch 语义与 P0 结论不一致，需复查")
                await rpc(ws, 7, "session.detach", {"session_id": sid})

        # 2) 撤销后立刻断开
        print("\n== 撤销设备 ==")
        registry_task = asyncio.create_task(_wait_revoke(state, device.device_id))
        try:
            async with websockets.connect(
                url, subprotocols=[WS_PROTOCOL], open_timeout=8,
                additional_headers={"Authorization": f"Bearer {token}"},
            ) as ws2:
                await asyncio.wait_for(ws2.recv(), timeout=10)
                await registry_task
                try:
                    await asyncio.wait_for(ws2.recv(), timeout=6)
                    failures.append("撤销后连接未关闭")
                except websockets.ConnectionClosed as exc:
                    print(f"  连接被关闭：code={exc.code}（预期 4401）")
                    if exc.code != 4401:
                        failures.append(f"关闭码不是 4401，而是 {exc.code}")
        except websockets.ConnectionClosed:
            pass
    finally:
        server.stop()
        broker.stop()
        tmp.cleanup()

    print("\n== 结果 ==")
    if failures:
        for item in failures:
            print(f"  ✗ {item}")
        return 1
    print("  ✓ 全部通过（真实网关 / 第三方 WS 客户端 / 白名单 / 撤销 / 缺口语义）")
    return 0


async def _wait_revoke(state: BridgeState, device_id: str) -> None:
    await asyncio.sleep(0.5)
    print(f"  revoke_device({device_id}) -> {state.revoke_device(device_id)}")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
