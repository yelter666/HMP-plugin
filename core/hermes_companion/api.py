"""FastAPI 路由工厂：插件后端（/api/plugins/hermes-companion/*）直接挂载。

core 其余模块不依赖 fastapi —— 这里延迟 import，保证纯 stdlib 环境
（测试、CLI 无 web 依赖时）仍可 import 整个包。
"""
from __future__ import annotations

from typing import Any

from .runtime import CompanionService
from .tickets import TicketError


def build_router(service: CompanionService):
    from fastapi import APIRouter, Body, HTTPException

    router = APIRouter()

    def _wrap(exc: TicketError) -> HTTPException:
        status = 409 if exc.code in ("BRIDGE_STOPPED", "ADDR_UNKNOWN") else 502
        return HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})

    @router.get("/status")
    def status() -> dict[str, Any]:
        return service.status()

    # 请求体一律用 dict，不用 Pydantic 模型：
    # 本模块启用了 `from __future__ import annotations`（注解在运行期是字符串），
    # 而模型类只能定义在 build_router 内部、不在模块 globals 里。FastAPI 用
    # 端点函数的 __globals__ 解析注解，解析不到就判定「不是 BaseModel」，
    # 把 `body: StartBody` 降级成同名 query 参数 —— 桌面端每次 POST 都收到
    # 422 `{"loc": ["query", "body"], "msg": "Field required"}`。
    # 内置 dict 的注解在 globals 里能解析，配合 Body(default=None) 钉在请求体上。
    @router.post("/start")
    def start(body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        payload = body or {}
        port: int | None = None
        if payload.get("port") is not None:
            try:
                port = int(payload["port"])
            except (TypeError, ValueError):
                port = None
        public_addr = payload.get("public_addr")
        return service.start(
            mode=str(payload.get("mode") or "lan"),
            public_addr=str(public_addr) if public_addr else None,
            port=port,
        )

    @router.post("/stop")
    def stop() -> dict[str, Any]:
        service.stop()
        return {"ok": True, "running": False}

    @router.post("/pairing")
    def pairing(body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        raw_mode = (body or {}).get("mode")
        try:
            return {"ok": True, **service.issue_pairing(mode=str(raw_mode) if raw_mode else None)}
        except TicketError as exc:
            raise _wrap(exc) from exc

    @router.delete("/pairing")
    def cancel_pairing() -> dict[str, Any]:
        service.cancel_pairing()
        return {"ok": True, "pairing": None}

    @router.get("/devices")
    def devices() -> dict[str, Any]:
        return {"ok": True, "devices": service.devices(), "limit": service.registry.limit}

    @router.get("/sessions")
    def sessions() -> dict[str, Any]:
        """当前在线的手机连接。面板据此显示「1 台在线」而不是只显示设备条数。"""
        return {"ok": True, "sessions": service.sessions(), "count": len(service.sessions())}

    @router.delete("/devices/{device_id}")
    def revoke(device_id: str) -> dict[str, Any]:
        if not service.revoke(device_id):
            raise HTTPException(status_code=404, detail={"code": "DEVICE_NOT_FOUND"})
        return {"ok": True, "revoked": device_id}

    @router.delete("/devices")
    def revoke_all() -> dict[str, Any]:
        return {"ok": True, "revoked": service.revoke_all()}

    @router.get("/diagnostic")
    def diagnostic() -> dict[str, Any]:
        return service.diagnostic()

    return router
