"""Hermes移动伴侣 —— 插件后端（`/api/plugins/hermes-mobile-partner/*`）。

这是「桌面宿主适配器」的薄壳：所有逻辑在 core/hermes_companion 里，
本文件只做三件事：
1. 把 core 目录加进 sys.path（统一包内自带，无需 pip install）
2. 用 DesktopHost 组装一个 CompanionService 单例
3. 交出 FastAPI router

刻意不做的事：不 import hermes_cli / tui_gateway 的内部模块——那些是
宿主私有实现，升级就会碎。网关交互一律走 `hermes gateway tickets` 子命令。
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path

from fastapi import APIRouter

logger = logging.getLogger(__name__)

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# 核心包随插件包一起发布：plugin/core/hermes_companion。
# 只认这一个位置，不做全盘搜索——避免加载到别的 checkout 的旧版本。
_CORE_DIR = _PLUGIN_ROOT / "core"

if not (_CORE_DIR / "hermes_companion").is_dir():
    raise RuntimeError(
        "插件包不完整：缺少核心包 hermes_companion"
        f"（期望位置：{_CORE_DIR}）。请重新安装完整插件包，不要只复制 desktop/ 半边。"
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
        # 网关热重载本文件时会重新执行模块体；走 shared_service 复用同进程
        # 同一 HERMES_HOME 的那份运行时，避免两个 TunnelManager 互相看不到状态。
        from hermes_companion.runtime import shared_service
        _service = shared_service(DesktopHost(home), hermes_home=home)
    return _service


router: APIRouter = build_router(service())


def _auto_resume_enabled() -> bool:
    """只有真正在跑网关的进程才接回桥。

    `hermes plugins validate` 这类路由巡检也会 import 本文件，那种进程不该悄悄
    绑端口、更不该拉起 cloudflared。网关自己起的子命令都带 `gateway`
    （`hermes gateway run`），巡检命令不带。
    """
    from hermes_companion.constants import AUTO_RESUME_ENV

    if os.environ.get(AUTO_RESUME_ENV):
        return False
    return "gateway" in sys.argv


def _schedule_auto_resume() -> None:
    """网关/桌面端重启后把上次的桥接回来（后台线程，失败只记日志）。

    桥是跑在本进程里的线程，网关一重启它就没了；面板却只在用户点「局域网 /
    远程」时才调 `start()`。缺了这段，重启桌面端之后手机侧永远是隧道 530，
    直到有人回到电脑前手点一次 —— 这正是「重启后扫码仍 530」反复出现的根因。
    """
    if not _auto_resume_enabled():
        return

    def _run() -> None:
        import time

        from hermes_companion.constants import AUTO_RESUME_ATTEMPTS, AUTO_RESUME_DELAY

        # import 发生在网关启动过程中：端点票据可能还没写好，给它就绪的时间。
        time.sleep(AUTO_RESUME_DELAY)
        for attempt in range(1, AUTO_RESUME_ATTEMPTS + 1):
            try:
                status = service().auto_resume()
            except Exception:  # noqa: BLE001 - 启动期任何失败都不该拖垮网关
                if attempt >= AUTO_RESUME_ATTEMPTS:
                    logger.warning("bridge auto-resume gave up after %s attempts",
                                   attempt, exc_info=True)
                    return
                time.sleep(AUTO_RESUME_DELAY)
                continue
            if status is not None:
                logger.info("bridge auto-resumed on port %s (mode=%s, devices=%s)",
                            status.get("bridge_port"), status.get("tunnel", {}).get("mode"),
                            status.get("device_limit"))
            return

    threading.Thread(target=_run, name="companion-auto-resume", daemon=True).start()


_schedule_auto_resume()


@router.get("/health")
def health() -> dict:
    """插件自身存活探针：宿主是否加载了本文件、core 是否可用。"""
    svc = service()
    return {"ok": True, "plugin": "hermes-mobile-partner", "host_kind": svc.host.kind,
            "core_dir": str(_CORE_DIR)}
