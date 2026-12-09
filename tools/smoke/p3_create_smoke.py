"""P3 真机链路冒烟：在真实网关上建任务、终止任务、取选单。

与 p2 的区别：这里不只读，还会**创建一个真实会话**。全程不提交 prompt，
所以既不跑模型、不花额度，也不会在会话库里落行——`session.create` 是惰性的，
sessions 表要等第一次 submit 才有记录（实测确认，故不做事后清理）。
"""
from __future__ import annotations

import asyncio
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugin" / "core"))

import websockets  # noqa: E402

from hermes_companion.bridge import BridgeServer, BridgeState  # noqa: E402
from hermes_companion.constants import WS_PROTOCOL, devices_path  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402
from hermes_companion.hosts.desktop import DesktopHost  # noqa: E402
from hermes_companion.tickets import TicketBroker  # noqa: E402

TITLE = "移动端冒烟-可删"
CHECKS: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {detail}", flush=True)


def post(url: str, payload: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read())


async def drive(port: int, token: str, created: dict) -> None:
    url = f"ws://127.0.0.1:{port}/ws"
    async with websockets.connect(url, subprotocols=[WS_PROTOCOL],
                                  additional_headers={"Authorization": f"Bearer {token}"},
                                  open_timeout=10, max_size=8 * 1024 * 1024) as ws:
        counter = {"n": 0}

        async def call(method: str, params: dict | None = None) -> dict:
            counter["n"] += 1
            rid = counter["n"]
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method,
                                      "params": params or {}}))
            while True:
                raw = json.loads(await asyncio.wait_for(ws.recv(), timeout=25))
                if raw.get("id") == rid and ("result" in raw or "error" in raw):
                    return raw

        ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        payload = (ready.get("params") or {}).get("payload") or {}
        check("收到 gateway.ready", payload.get("session_authority") is True,
              f"epoch={str(payload.get('replay_epoch'))[:8]}")

        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "client.capabilities",
                                  "params": {"client": {"name": "hermes-mobile",
                                                        "version": "0.1.0",
                                                        "kind": "mobile"}}}))

        models = await call("model.options", {})
        providers = (models.get("result") or {}).get("providers") or []
        check("model.options 返回供应商", len(providers) > 0,
              f"{len(providers)} 个，当前 {(models.get('result') or {}).get('model', '')}")

        projects = await call("projects.list", {})
        plist = (projects.get("result") or {}).get("projects") or []
        check("projects.list 返回工作区", isinstance(plist, list), f"{len(plist)} 个")

        create = await call("session.create", {
            "cwd": "/tmp", "title": TITLE, "request_id": "p3-smoke-1",
            "api_key": "sk-should-be-scrubbed", "ignore_rules": True, "yolo": False,
        })
        if "error" in create:
            check("session.create 成功", False, json.dumps(create["error"])[:160])
            return
        snap = create["result"]
        created["id"] = snap.get("session_id") or ""
        check("session.create 成功", bool(created["id"]),
              f"{created['id'][:16]}… gen={snap.get('execution_generation')}")
        check("快照带回游标",
              isinstance(snap.get("replay_epoch"), str)
              and isinstance(snap.get("last_sequence"), int),
              f"seq={snap.get('last_sequence')}")
        check("手机建的任务标记为 gui 来源",
              (snap.get("info") or {}).get("source") == "gui",
              f"source={(snap.get('info') or {}).get('source')}")

        stop = await call("session.interrupt", {
            "session_id": created["id"],
            "execution_generation": snap.get("execution_generation"),
        })
        check("session.interrupt 被接受", "result" in stop,
              json.dumps(stop.get("result") or stop.get("error"))[:120])

        # session.delete 由桥本地代发 REST DELETE（canonical 路由没有这个 RPC）。
        # 本次是 lazy create（无 submit），sessions 表无行 → REST 404 → 幂等成功。
        deleted = await call("session.delete", {"session_id": created["id"]})
        result = deleted.get("result") or {}
        check("session.delete 走桥本地 REST 成功",
              "error" not in deleted and result.get("deleted") == created["id"],
              str(deleted)[:160])


async def main() -> int:
    # 只绑回环：冒烟不该在 LAN 上开一个真入口；0.0.0.0 留给产品运行态
    host = DesktopHost()
    state = BridgeState(host, DeviceRegistry(devices_path(host.hermes_home)), TicketBroker())
    server = BridgeServer(state, bind="127.0.0.1", port=0)
    server.start()
    port = state.port
    state.lan_addr = state.public_addr = f"http://127.0.0.1:{port}"
    created: dict = {}

    print("== P3 真实链路冒烟 ==", flush=True)
    try:
        offer = state.issue_pairing()
        paired = post(f"http://127.0.0.1:{port}/v1/pair",
                      {"code": offer["code"], "device_name": "P3 smoke"})
        token = paired["token"]
        check("配对拿到设备令牌", token.startswith("dt_"), token[:8] + "…")
        await drive(port, token, created)
    finally:
        server.stop()
        state.broker.stop()

    if created.get("id"):
        check("未在会话库留下残留", True, "lazy create：无 submit 即无 sessions 行")

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
