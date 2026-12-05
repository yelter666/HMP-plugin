"""Hermes移动伴侣 —— 插件后端（`/api/plugins/hermes-companion/*`）。

这是「桌面宿主适配器」的薄壳：所有逻辑在 core/hermes_companion 里，
本文件只做三件事：
1. 把 core 目录加进 sys.path（统一包内自带，无需 pip install）
2. 用 DesktopHost 组装一个 CompanionService 单例
3. 交出 FastAPI router

刻意不做的事：不 import hermes_cli / tui_gateway 的内部模块——那些是
宿主私有实现，升级就会碎。网关交互一律走 `hermes gateway tickets` 子命令。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from fastapi import APIRouter

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# 两个候选：安装后核心包被复制进插件目录；仓库开发期它在仓库根的 core/。
# 只认这两个位置，不做全盘搜索——避免加载到别的 checkout 的旧版本。
_CORE_CANDIDATES = [_PLUGIN_ROOT / "core", _PLUGIN_ROOT.parent / "core"]
_CORE_DIR = next((p for p in _CORE_CANDIDATES if (p / "hermes_companion").is_dir()), None)

if _CORE_DIR is None:
    raise RuntimeError(
        "找不到核心包 hermes_companion。请把 core/ 一并复制进插件包"
        f"（期望位置：{_CORE_CANDIDATES[0]}），或 pip install -e <repo>/core"
    )

core_str = str(_CORE_DIR)
if core_str not in sys.path:
    sys.path.insert(0, core_str)

from hermes_companion.api import build_router  # noqa: E402
from hermes_companion.hosts.desktop import DesktopHost  # noqa: E402
from hermes_companion.runtime import CompanionService  # noqa: E402


def _hermes_home() -> Path:
    env = os.environ.get("HERMES_HOME")
    return Path(env) if env else Path.home() / ".hermes"


_service: CompanionService | None = None


def service() -> CompanionService:
    """单例。首次请求才创建——插件加载时不该读盘、更不该绑端口。"""
    global _service
    if _service is None:
        home = _hermes_home()
        _service = CompanionService(DesktopHost(home), hermes_home=home)
    return _service


router: APIRouter = build_router(service())


@router.get("/health")
def health() -> dict:
    """插件自身存活探针：宿主是否加载了本文件、core 是否可用。"""
    svc = service()
    return {"ok": True, "plugin": "hermes-companion", "host_kind": svc.host.kind,
            "core_dir": str(_CORE_DIR)}
