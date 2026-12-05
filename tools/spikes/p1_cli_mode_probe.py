#!/usr/bin/env python3
"""P1 spike: 验证「直连 CLI 模式」的两个前提。

1) session 同源：CLI 终端里产生的会话，能否从 gateway 的 session.list 看到
   （live scope = 有 runtime 的；stored scope = 历史落盘的）。
2) 宿主侧票据协议：`hermes gateway tickets --serve` 的 stdin/stdout 行协议
   是否可直接给桥用（native-http 票据 + interactive 票据）。

只读：不提交 prompt、不写配置、不 resume 任何会话。
用法：
    ~/.pyenv/versions/3.12.8/bin/python tools/spikes/p1_cli_mode_probe.py
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import websockets


def attach() -> dict:
    raw = subprocess.run(
        ["hermes", "gateway", "attach", "--json"],
        capture_output=True, text=True, timeout=60,
    )
    lines = [ln for ln in raw.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        raise SystemExit(f"attach 失败 rc={raw.returncode} err={raw.stderr[-300:]!r}")
    return json.loads(lines[-1])


async def rpc(ws, rid: int, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
    frame = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        frame["params"] = params
    await ws.send(json.dumps(frame))
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        if msg.get("id") == rid and ("result" in msg or "error" in msg):
            return msg


def rows_of(result: dict) -> list:
    return result.get("sessions") or result.get("rows") or result.get("items") or []


async def probe_sessions() -> None:
    info = attach()
    endpoint = info.get("endpoint") or {}
    print("== endpoint ==")
    print(f"  supervisor={endpoint.get('supervisor')!r} epoch={endpoint.get('authority_epoch')!r}")
    print(f"  capabilities={endpoint.get('capabilities')!r}")

    async with websockets.connect(info["url"], subprotocols=info["protocols"], open_timeout=10) as ws:
        ready = None
        for _ in range(10):
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            params = msg.get("params") or {}
            if msg.get("method") == "gateway.ready" or params.get("type") == "gateway.ready":
                ready = params.get("payload") if params.get("type") else params
                break
        print(f"\n== ready == keys={sorted(ready or {})}")

        for rid, scope in ((1, "live"), (2, "stored")):
            res = await rpc(ws, rid, "session.list", {"scope": scope, "limit": 8, "picker": True})
            if "error" in res:
                print(f"\n[{scope}] error={res['error']}")
                continue
            result = res.get("result") or {}
            rows = rows_of(result)
            print(f"\n[{scope}] rows={len(rows)} next_cursor={result.get('next_cursor')!r}")
            if rows:
                print(f"  row keys={sorted(rows[0])}")
                for row in rows[:4]:
                    title = (row.get("title") or "")[:28]
                    print(f"  - id={str(row.get('session_id') or row.get('id'))[:16]} "
                          f"workspace={str(row.get('workspace') or row.get('cwd'))[:34]!r} "
                          f"running={row.get('running')!r} title={title!r}")

        # 明示终止：不留下订阅
        await rpc(ws, 9, "client.goodbye", {})


def probe_tickets() -> None:
    """用行协议换一张 native-http 票据，验证桥可直接消费。"""
    print("\n== hermes gateway tickets --serve ==")
    proc = subprocess.Popen(
        ["hermes", "gateway", "tickets", "--serve"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        hello = proc.stdout.readline().strip()
        print(f"  hello: {hello[:200]}")
        req = {"id": "t1", "purpose": "native-http"}
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline().strip()
        parsed = json.loads(line) if line else {}
        # 票据本身是凭证：只报存在性与长度，不打印明文
        ticket = parsed.get("ticket") or ""
        print(f"  response keys={sorted(parsed)} ticket={'present(' + str(len(ticket)) + ' chars)' if ticket else 'absent'}")
        print(f"  protocol={parsed.get('protocol')!r} origin={parsed.get('api_origin')!r}")
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    asyncio.run(probe_sessions())
    probe_tickets()
    sys.exit(0)
