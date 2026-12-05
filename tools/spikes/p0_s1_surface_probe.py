#!/usr/bin/env python3
"""P0 spike S1: 判定目标 surface，抓 gateway.ready 与握手字段。

只读探测：连 /api/ws，发 client.capabilities，读 gateway.ready，再试
session.list / resume 的能力面。不写任何会话、不改任何配置。

用法：
    ~/.pyenv/versions/3.12.8/bin/python tools/spikes/p0_s1_surface_probe.py [--port 19119]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.request

import websockets

SUB_PROTOCOL = "hermes-gateway-v1"


def http_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode())


async def rpc(ws, rid: int, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
    frame = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        frame["params"] = params
    await ws.send(json.dumps(frame))
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        msg = json.loads(raw)
        if msg.get("id") == rid and ("result" in msg or "error" in msg):
            return msg


async def main(port: int, attach: bool) -> int:
    if attach:
        import subprocess

        raw = subprocess.run(
            ["hermes", "gateway", "attach", "--json"],
            capture_output=True, text=True, timeout=60,
        )
        lines = [ln for ln in raw.stdout.splitlines() if ln.startswith("{")]
        if not lines:
            print(f"attach 失败: rc={raw.returncode} stdout={raw.stdout!r} stderr={raw.stderr[-400:]!r}")
            return 3
        info = json.loads(lines[-1])
        endpoint = info.get("endpoint") or {}
        print("== hermes gateway attach --json ==")
        print(f"  state = {info.get('state')!r}")
        print(f"  protocol = {info.get('protocol')!r}")
        print(f"  capabilities = {endpoint.get('capabilities')!r}")
        print(f"  supervisor = {endpoint.get('supervisor')!r}  epoch = {endpoint.get('authority_epoch')!r}")
        print(f"  instance_id = {endpoint.get('instance_id')!r}")
        print(f"  url = {info.get('url')!r}")
        print(f"  子协议数 = {len(info.get('protocols') or [])}（含一次性票据，不打印）")
        url = info["url"]
        protocols = info.get("protocols") or [SUB_PROTOCOL]
        status = {"version": endpoint.get("code_sha", "")[:8], "install_id": "", "auth_required": None,
                  "auth_providers": [], "gateway_state": info.get("state"), "profiles": []}
    else:
        base = f"http://127.0.0.1:{port}"
        status = http_json(f"{base}/api/status")
        print("== /api/status (public) ==")
        for key in ("version", "install_id", "auth_required", "auth_providers", "gateway_state", "profiles"):
            print(f"  {key} = {status.get(key)!r}")
        url = f"ws://127.0.0.1:{port}/api/ws"
        protocols = [SUB_PROTOCOL]

    print(f"\n== dial {url} ==")
    async with websockets.connect(url, subprotocols=protocols, open_timeout=8) as ws:
        print(f"  negotiated subprotocol = {ws.subprotocol!r}")

        ready = None
        for idx in range(10):
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            msg = json.loads(raw)
            method = msg.get("method", "")
            params = msg.get("params") or {}
            etype = params.get("type") if isinstance(params, dict) else None
            if idx < 3:
                print(f"  raw[{idx}] keys={sorted(msg)} method={method!r} params_keys="
                      f"{sorted(params) if isinstance(params, dict) else type(params).__name__}")
            if method == "gateway.ready" or etype == "gateway.ready":
                ready = params.get("payload") if etype == "gateway.ready" else params
                break
            print(f"  <- {method or 'response'} type={etype!r}")

        if ready is None:
            print("  !! 未在 6 帧内收到 gateway.ready")
            return 2

        print("\n== gateway.ready keys ==")
        for key in sorted(ready):
            value = ready[key]
            if isinstance(value, (dict, list)):
                print(f"  {key}: {type(value).__name__}(len={len(value)})")
            else:
                print(f"  {key}: {value!r}")

        caps = ready.get("capabilities") or []
        authority = ready.get("session_authority") or ready.get("authority")
        print("\n== surface 判定 ==")
        print(f"  session_authority 字段存在: {'session_authority' in ready}")
        print(f"  authority 取值: {authority!r}")
        print(f"  capabilities 数量: {len(caps)}")
        print(f"  -> 判定: {'canonical' if authority or 'session-authority' in caps else 'legacy/待定'}")

        probe = await rpc(ws, 1, "client.capabilities", {"server_requests": True})
        print("\n== client.capabilities {server_requests:true} ==")
        if "error" in probe:
            print(f"  error: {probe['error']}")
        else:
            result = probe.get("result") or {}
            print(f"  keys: {sorted(result)}")
            print(f"  server_requests: {(result.get('server_requests'))!r}")
            print(f"  request methods: {(result.get('methods'))!r}")

        listing = await rpc(ws, 2, "session.list", {"picker": True, "limit": 5})
        print("\n== session.list {picker:true, limit:5} ==")
        if "error" in listing:
            print(f"  error: {listing['error']}")
        else:
            result = listing.get("result") or {}
            rows = result.get("sessions") or result.get("rows") or []
            print(f"  result keys: {sorted(result)}")
            print(f"  rows: {len(rows)}")
            if rows:
                print(f"  row keys: {sorted(rows[0])}")
            print(f"  next_cursor: {result.get('next_cursor')!r}")

        unknown = await rpc(ws, 3, "config.write", {"any": 1})
        print("\n== 越权探测 config.write ==")
        err = unknown.get("error") or {}
        print(f"  code={err.get('code')} message={err.get('message')!r} data={err.get('data')!r}")

        if rows:
            target = rows[0]
            sid = target.get("session_id") or target.get("id")
            print(f"\n== session.resume {str(sid)[:12]}… ==")
            resumed = await rpc(ws, 4, "session.resume", {"session_id": sid})
            if "error" in resumed:
                print(f"  error: {resumed['error']}")
            else:
                res = resumed.get("result") or {}
                print(f"  result keys: {sorted(res)}")
                for key in ("last_sequence", "latest_seq", "revision", "authority_epoch", "subscription_id",
                            "replay_epoch", "execution_generation", "open_requests", "stored_session_id",
                            "session_id", "gap", "running"):
                    if key in res:
                        value = res[key]
                        if isinstance(value, list):
                            print(f"  {key}: list(len={len(value)})")
                        elif isinstance(value, dict):
                            print(f"  {key}: dict(keys={sorted(value)})")
                        else:
                            print(f"  {key}: {value!r}")
                baseline = res.get("last_sequence")
                epoch = res.get("replay_epoch")
                print(f"\n== session.events.since {{last_sequence:{baseline}, replay_epoch:snapshot}} ==")
                since = await rpc(ws, 5, "session.events.since",
                                  {"session_id": sid, "last_sequence": baseline, "replay_epoch": epoch})
                if "error" in since:
                    print(f"  events.since error: {since['error']}")
                else:
                    sres = since.get("result") or {}
                    print(f"\n== session.events.since {{last_sequence:0}} ==")
                    print(f"  result keys: {sorted(sres)}")
                    for key in ("count", "latest_seq", "last_sequence", "epoch", "replay_epoch",
                                "truncated", "snapshot_required"):
                        if key in sres:
                            print(f"  {key}: {sres[key]!r}")
                    events = sres.get("events") or []
                    print(f"  events: len={len(events)}")
                    if events:
                        print(f"  event keys: {sorted(events[0])}")
                        print(f"  first type: {events[0].get('type')!r} seq={events[0].get('seq')!r}")
                await rpc(ws, 6, "session.detach", {"session_id": sid})

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=19119)
    parser.add_argument("--attach", action="store_true", help="用 hermes gateway attach 拿票据，连真实网关")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.port, args.attach)))
