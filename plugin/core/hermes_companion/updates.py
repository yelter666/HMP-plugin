"""GitHub 仓库插件版本检查 —— 给面板左下角的版本更新提示用。

设计约束：
* 只读取仓库里公开的 ``plugin/dashboard/manifest.json``（与本地版本同源），
  不执行任何安装/升级命令——更新动作交还用户，由他把提示词贴给 Hermes 决定。
* 纯 stdlib、3s 超时、1h 内存缓存；断网/限流一律降级为「无更新提示」，
  绝不让面板因为外网不可用而卡住或报错。
* ``http`` / ``cache`` 可注入，便于离线单测。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from typing import Any, Callable

REPO_URL = "https://github.com/yelter666/HMP-plugin"
INSTALL_URL = f"{REPO_URL}#plugin"
RAW_MANIFEST_URL = (
    "https://raw.githubusercontent.com/yelter666/HMP-plugin/main/plugin/dashboard/manifest.json"
)
UPDATE_COMMAND = "hermes plugins update hermes-mobile-partner"
USER_AGENT = "Hermes-Mobile-Partner/update-check"

CACHE_TTL = 3600.0          # 1 小时：足够灵敏，又不会每次开面板都打 GitHub
HTTP_TIMEOUT = 3.0
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_cache_lock = threading.Lock()


def version_key(value: str) -> tuple[int, int, int]:
    """把三段版本号转成可比较元组；非法值返回 (0, 0, 0)。"""
    text = str(value or "").strip().lstrip("v")
    if not SEMVER.match(text):
        return (0, 0, 0)
    return tuple(int(part) for part in text.split("."))  # type: ignore[return-value]


def _default_http(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return resp.read()


def check_update(
    current: str,
    *,
    http: Callable[[str, float], bytes] | None = None,
    cache: dict[str, tuple[float, dict[str, Any]]] | None = None,
    ttl: float = CACHE_TTL,
    timeout: float = HTTP_TIMEOUT,
    now: float | None = None,
) -> dict[str, Any]:
    """查仓库最新版并与本地版本比对；任何异常都安全降级。"""
    clock = time.time() if now is None else now
    store = _cache if cache is None else cache
    fetch = http or _default_http

    result: dict[str, Any] = {
        "current": current,
        "latest": None,
        "has_update": False,
        "repo": REPO_URL,
        "install_url": INSTALL_URL,
        "update_command": UPDATE_COMMAND,
        "checked_at": int(clock),
        "error": None,
    }

    with _cache_lock:
        hit = store.get("latest")
    if hit is not None and ttl > 0 and clock - hit[0] < ttl:
        cached = hit[1]
        result.update({
            "latest": cached.get("latest"),
            "has_update": bool(cached.get("latest")
                               and version_key(cached["latest"]) > version_key(current)),
            "error": cached.get("error"),
        })
        return result

    try:
        raw = fetch(RAW_MANIFEST_URL, timeout)
        payload = json.loads(raw.decode("utf-8"))
        latest = str(payload.get("version") or "").strip()
        if not SEMVER.match(latest):
            raise ValueError(f"仓库 manifest.json 版本格式非法: {latest!r}")
        result["latest"] = latest
        result["has_update"] = version_key(latest) > version_key(current)
        with _cache_lock:
            store["latest"] = (clock, {"latest": latest, "error": None})
    except Exception as exc:  # noqa: BLE001 - 离线/限流/解析失败都不该影响面板
        message = str(exc).strip() or exc.__class__.__name__
        result["error"] = message[:200]
        with _cache_lock:
            store["latest"] = (clock, {"latest": None, "error": result["error"]})

    return result
