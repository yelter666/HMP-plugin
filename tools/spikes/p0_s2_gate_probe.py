#!/usr/bin/env python3
"""P0 spike S2/K2: 证明插件路由在鉴权门内，公开路径只有极少几条。

用法：
    # 1) 无鉴权实例（默认 home 起一个独立端口）
    hermes serve --port 19119 --skip-build &
    ~/.pyenv/versions/3.12.8/bin/python tools/spikes/p0_s2_gate_probe.py --port 19119

    # 2) 带部署令牌的实例（鉴权门生效）
    HERMES_DASHBOARD_SESSION_TOKEN=tok hermes serve --port 19121 --skip-build &
    ~/.pyenv/versions/3.12.8/bin/python tools/spikes/p0_s2_gate_probe.py --port 19121 --token tok
"""
from __future__ import annotations

import argparse
import urllib.error
import urllib.request

PATHS = ["/api/health", "/api/status", "/api/config", "/api/sessions",
         "/api/plugins/any-plugin/probe", "/api/dashboard/plugins"]


def probe(url: str, token: str | None) -> tuple[int, str]:
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(120).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(120).decode("utf-8", "replace")
    except Exception as exc:  # 连接失败等
        return 0, f"{type(exc).__name__}: {exc}"


def main(port: int, token: str | None) -> int:
    base = f"http://127.0.0.1:{port}"
    print(f"{'path':42} {'无凭据':>8} {'带凭据':>8}")
    print("-" * 62)
    for path in PATHS:
        anon_code, _ = probe(base + path, None)
        auth_code, _ = probe(base + path, token)
        print(f"{path:42} {anon_code:>8} {auth_code:>8}")

    print("\n判据：")
    print("  /api/health、/api/status 无凭据 200 → 在公开白名单内")
    print("  /api/config、/api/sessions 无凭据 401 → 在门内")
    print("  /api/plugins/* 无凭据 401（且带凭据仍 401/404）→ 插件路由被插件级 grant 保护")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=19119)
    parser.add_argument("--token", default=None)
    args = parser.parse_args()
    raise SystemExit(main(args.port, args.token))
