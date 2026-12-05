#!/usr/bin/env python3
"""P1 冒烟：真起桥、真发请求、真验令牌。

不做 mock。跑完会清理端口，不动用户的 Hermes 网关（DesktopHost 不 spawn 任何
hermes 子进程）。

用法：
    python3 tools/smoke/p1_bridge_smoke.py
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugin" / "core"))

from hermes_companion.hosts.desktop import DesktopHost  # noqa: E402
from hermes_companion.runtime import CompanionService  # noqa: E402


def call(base: str, method: str, path: str, body: dict | None = None, token: str = ""):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def main() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        service = CompanionService(DesktopHost(home), hermes_home=home)
        checks: list[tuple[str, bool, str]] = []

        try:
            status = service.start(mode="lan", port=0)
            base = f"http://127.0.0.1:{status['bridge_port']}"
            checks.append(("桥启动", bool(status["running"]), f"port={status['bridge_port']}"))

            code, health = call(base, "GET", "/health")
            checks.append(("公开健康检查", code == 200 and health["ok"], f"http={code}"))

            pairing = service.issue_pairing()
            checks.append(("出码", len(pairing["code"]) == 6, pairing["code"]))

            code, paired = call(base, "POST", "/v1/pair",
                                {"code": pairing["code"], "device_name": "smoke-iPhone"})
            token = paired.get("token", "")
            checks.append(("配对换令牌", code == 200 and token.startswith("dt_"),
                           f"http={code} token={'set' if token else 'missing'}"))

            code, devices = call(base, "GET", "/v1/devices", token=token)
            checks.append(("带令牌读设备", code == 200 and len(devices["devices"]) == 1, f"http={code}"))

            code, _ = call(base, "GET", "/v1/devices")
            checks.append(("无令牌拒绝", code == 401, f"http={code}"))

            code, reused = call(base, "POST", "/v1/pair", {"code": pairing["code"]})
            checks.append(("配对码一次性", code == 409, f"http={code} {reused.get('error', {}).get('code')}"))

            # M2 起 /ws 是真透传端点：普通 GET 应提示升级（426），不是 200/501
            code, body = call(base, "GET", "/ws")
            checks.append(("WS 要求升级", code == 426,
                           f"http={code} {body.get('error', {}).get('code')}"))

            diag = service.diagnostic()
            leaked = any(k in json.dumps(diag) for k in ("dt_", token or "___"))
            checks.append(("诊断不含令牌", not leaked, "no credential in diagnostic"))
        finally:
            service.stop()

        checks.append(("端口已释放", not service.running, "stopped"))

        width = max(len(name) for name, _, _ in checks)
        ok = True
        for name, passed, detail in checks:
            print(f"{'PASS' if passed else 'FAIL'}  {name.ljust(width)}  {detail}")
            ok = ok and passed
        print(f"\n{sum(1 for _, p, _ in checks if p)}/{len(checks)} 通过")
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
