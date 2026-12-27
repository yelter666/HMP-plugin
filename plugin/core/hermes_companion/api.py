"""FastAPI 路由工厂：插件后端（/api/plugins/hermes-mobile-partner/*）直接挂载。

core 其余模块不依赖 fastapi —— 这里延迟 import，保证纯 stdlib 环境
（测试、CLI 无 web 依赖时）仍可 import 整个包。
"""
from __future__ import annotations

from typing import Any

from .runtime import CompanionService
from .provision import is_edge_request
from .tickets import TicketError


def build_router(service: CompanionService):
    from fastapi import APIRouter, Body, HTTPException, Request

    # 本模块启用了 `from __future__ import annotations`：注解在运行期是字符串，
    # FastAPI 用端点函数的 __globals__（即本模块 globals）解析。`Request` 只在
    # 这里局部 import，模块 globals 里没有它 —— 解析失败后 FastAPI 会把
    # `request: Request` 降级成同名 **必填 query 参数**，于是每个 POST 都回
    # 422 `{"loc": ["query", "request"], "msg": "Field required"}`。
    # 把这两个名字注册进模块 globals，只为让注解解析得到；不影响「core 不依赖
    # fastapi」的承诺（这个分支本来就已经 import fastapi 了）。
    globals()["Request"] = Request
    globals()["HTTPException"] = HTTPException

    router = APIRouter()

    def _wrap(exc: TicketError) -> HTTPException:
        status = 409 if exc.code in ("BRIDGE_STOPPED", "ADDR_UNKNOWN") else 502
        return HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})

    def _ensure_local(request: Request) -> None:
        """管理面只认本机：隧道把公网请求伪装成 127.0.0.1，靠 CF 头区分。

        隧道进来时 `socket.remoteAddress` 也是回环，只按它判断等于把
        「出码 / 撤销设备 / 开通固定地址」搬到公网。出现任何 Cloudflare
        边缘头即视为非本机（与 DSH 的两道门同一判据）。
        """
        if is_edge_request(request.headers):
            raise HTTPException(status_code=403,
                                detail={"code": "NOT_LOCAL",
                                        "message": "管理接口只允许本机访问"})
    @router.get("/status")
    def status(request: Request) -> dict[str, Any]:
        _ensure_local(request)
        return service.status()

    # 请求体一律用 dict，不用 Pydantic 模型：
    # 本模块启用了 `from __future__ import annotations`（注解在运行期是字符串），
    # 而模型类只能定义在 build_router 内部、不在模块 globals 里。FastAPI 用
    # 端点函数的 __globals__ 解析注解，解析不到就判定「不是 BaseModel」，
    # 把 `body: StartBody` 降级成同名 query 参数 —— 桌面端每次 POST 都收到
    # 422 `{"loc": ["query", "body"], "msg": "Field required"}`。
    # 内置 dict 的注解在 globals 里能解析，配合 Body(default=None) 钉在请求体上。
    @router.post("/start")
    def start(request: Request,
              body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        _ensure_local(request)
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
    def stop(request: Request) -> dict[str, Any]:
        _ensure_local(request)
        service.stop()
        return {"ok": True, "running": False}

    # ---- 固定地址（远程连接）----
    @router.get("/tunnel")
    def tunnel() -> dict[str, Any]:
        return {"ok": True, **service.tunnel_status()}

    @router.post("/tunnel/provision")
    def tunnel_provision(request: Request,
                         body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        _ensure_local(request)
        raw_port = (body or {}).get("port")
        port: int | None = None
        if raw_port is not None:
            try:
                port = int(raw_port)
            except (TypeError, ValueError):
                port = None
        try:
            return {"ok": True, **service.provision_tunnel(port)}
        except TicketError as exc:
            raise _wrap(exc) from exc

    @router.post("/tunnel/start")
    def tunnel_start(request: Request) -> dict[str, Any]:
        _ensure_local(request)
        try:
            return {"ok": True, **service._open_tunnel()}
        except TicketError as exc:
            raise _wrap(exc) from exc

    @router.post("/tunnel/stop")
    def tunnel_stop(request: Request) -> dict[str, Any]:
        _ensure_local(request)
        service.stop_tunnel()
        return {"ok": True, "running": False}

    @router.post("/pairing")
    def pairing(request: Request,
                body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        _ensure_local(request)
        raw_mode = (body or {}).get("mode")
        mode = str(raw_mode) if raw_mode else None
        if mode is not None and mode not in ("lan", "tunnel"):
            raise HTTPException(status_code=400, detail={
                "code": "MODE_UNKNOWN", "message": "mode 只能是 lan 或 tunnel"})
        try:
            return {"ok": True, **service.issue_pairing(mode=mode)}
        except TicketError as exc:
            raise _wrap(exc) from exc

    @router.delete("/pairing")
    def cancel_pairing(request: Request, mode: str | None = None) -> dict[str, Any]:
        """不传 mode = 全清；传 mode 只清那一条通道。"""
        _ensure_local(request)
        if mode is not None and mode not in ("lan", "tunnel"):
            raise HTTPException(status_code=400, detail={
                "code": "MODE_UNKNOWN", "message": "mode 只能是 lan 或 tunnel"})
        service.cancel_pairing(mode)
        return {"ok": True, "pairing": None}

    @router.get("/devices")
    def devices(request: Request) -> dict[str, Any]:
        # 读接口同样要挡：设备名、平台、最近活跃时间与 install_id 都是可识别信息，
        # 从隧道进来等于把这些直接给公网。
        _ensure_local(request)
        return {"ok": True, "devices": service.devices(), "limit": service.registry.limit}

    @router.get("/sessions")
    def sessions(request: Request) -> dict[str, Any]:
        """当前在线的手机连接。面板据此显示「1 台在线」而不是只显示设备条数。"""
        _ensure_local(request)
        return {"ok": True, "sessions": service.sessions(), "count": len(service.sessions())}

    @router.delete("/devices/{device_id}")
    def revoke(request: Request, device_id: str) -> dict[str, Any]:
        _ensure_local(request)
        if not service.revoke(device_id):
            raise HTTPException(status_code=404, detail={"code": "DEVICE_NOT_FOUND"})
        return {"ok": True, "revoked": device_id}

    @router.delete("/devices")
    def revoke_all(request: Request) -> dict[str, Any]:
        _ensure_local(request)
        return {"ok": True, "revoked": service.revoke_all()}

    @router.get("/diagnostic")
    def diagnostic(request: Request) -> dict[str, Any]:
        # 诊断包含地址、版本、计数与脱敏日志尾部：只给本机。
        _ensure_local(request)
        return service.diagnostic()

    @router.get("/update")
    def update(request: Request) -> dict[str, Any]:
        """GitHub 仓库版本检查（只读、缓存、离线降级）：供面板左下角更新提示用。"""
        _ensure_local(request)
        from . import __version__
        from .updates import check_update

        return check_update(__version__)

    return router
