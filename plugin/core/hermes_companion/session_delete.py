"""删除会话：桥代发上游 REST DELETE。

为什么需要这一段（实测 Hermes 0.23.5）：
- 手机连的是 canonical 子协议（`hermes-gateway-v1`，session-authority-v1），
  上游 authority 路由**没有** `session.delete`：它只在 legacy 路由注册，且被
  `ws_legacy_fallback._SESSION_NAMESPACES` 有意屏蔽（legacy delete 会删掉 authority
  仍持有的活会话行）。手机发这个 RPC 永远拿到 `-32601 unknown_method`。
- 桌面 UI 删除会话走的是 REST `DELETE /api/sessions/{id}`
  （`web_routers/sessions.py::delete_session_endpoint`），期望 revision/generation 都可省。
- 所以桥拦下手机的 `session.delete`，用一次性 `native-http` 票据代发同一条 REST，
  再把结果翻回 JSON-RPC `result`。票据 header 见
  `dashboard_auth/native_http.py::HEADER = x-hermes-gateway-ticket`。

安全边界：
- session_id 由手机给出，但只能是它自己配对时桌面里存在的 id。
- profile 可选：多智能体（profile）各自的会话库独立，非默认智能体的会话必须带
  `?profile=` 才找得到。profile 名由桥先做形状校验（proxy._profile_param），
  目标 profile 是否被网关服务由上游兜底；票据也按同一 profile 作用域现取
  （`mint_ticket(profile)`），拿不到该 profile 的票就删不了别的库。
- 票据一次性、30s 过期，这里每次删除现换一张，用完即弃。
- http 调用注入，便于在没有网关的单测里断言 URL/header/param。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import __version__

HEADER = "x-hermes-gateway-ticket"
# 跟着包版本走：宿主网关日志里能直接看出是哪个插件版本在代发请求。
USER_AGENT = f"Hermes-Mobile-Partner/{__version__}"


class SessionDeleteError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def error_frame(msg_id: Any, code: str, message: str, method: str = "session.delete") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32601,
            "message": message,
            "data": {"code": code, "method": method, "source": "hermes-mobile-partner-bridge"},
        },
    }


HttpCall = Callable[[str, str, dict[str, str], bytes | None], tuple[int, Any]]
# mint_ticket(profile)：按目标 profile 取票；profile=None 用默认 profile 的票。
MintTicket = Callable[[str | None], str]


def delete_url(api_origin: str, session_id: str,
               request_id: str | None = None,
               expected_revision: int | None = None,
               expected_generation: int | None = None,
               profile: str | None = None) -> str:
    base = (api_origin or "").rstrip("/")
    url = f"{base}/api/sessions/{urllib.parse.quote(session_id, safe='')}"
    # 上游 delete_session_endpoint 的 request_id/expected_revision/expected_generation
    # 都是 **query 参数**（桌面 API 封装也是放 query）。写成 body 会被判
    # pre-fence 客户端 → 409。
    #
    # expected_generation 对 delete 是**必填**：上游 mutate 的写前校验
    # 「expected_generation (required for delete, rewind, reset, branch, model and
    # compress), all invalid_params」。缺了它，真实会话一律 400 invalid_params
    # （不存在的 id 反而走 404 幂等短路，所以单测/冒烟都测不出来——2026-12-10 真机复现）。
    query: dict[str, str] = {}
    if request_id is not None:
        query["request_id"] = request_id
    if expected_revision is not None:
        query["expected_revision"] = str(expected_revision)
    if expected_generation is not None:
        query["expected_generation"] = str(expected_generation)
    if profile:
        # 非默认智能体的会话库：详情与删除都要带 ?profile=<name>，否则 404。
        query["profile"] = profile
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return url


def urllib_call(method: str, url: str, headers: dict[str, str],
                body: bytes | None) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, (json.loads(raw) if raw else {})
        except ValueError:
            return exc.code, {"detail": raw[:300]}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SessionDeleteError("GATEWAY_UNREACHABLE", f"删除会话时连不上主机：{exc}") from exc


def _detail(api_origin: str, ticket: str, session_id: str,
            http: HttpCall, profile: str | None = None) -> dict[str, Any]:
    status, payload = http(
        "GET", delete_url(api_origin, session_id, profile=profile), {HEADER: ticket}, None)
    body = payload if isinstance(payload, dict) else {}
    return body if status == 200 else {}


def delete_session(api_origin: str, mint_ticket: MintTicket, session_id: str,
                   *, http: HttpCall = urllib_call,
                   request_id: str | None = None,
                   profile: str | None = None) -> dict[str, Any]:
    """删一个会话，返回给手机的 result（含 `deleted` 供客户端确认）。

    上游 `_mutate_session_request` 要求 `request_id + expected_revision` 齐全，否则
    `409 client_upgrade_required`（把没有围栏写的旧客户端挡在外面）。revision 就是
    `GET /api/sessions/{id}` 返回的 `runtime_revision`（DB 的 runtime_revision 列）。
    所以这里先 GET 详情拿 revision，再带 identity 发 DELETE。

    **`expected_generation` 同样必填**：上游 `SessionRuntimeRepository.mutate` 的写前
    校验把「expected_generation (required for delete, ...)」缺失判成 `invalid_params`
    （400）。generation 取同一份详情的 `runtime_generation`；详情拿不到时回退 0，
    与 revision 的兜底一致——不存在的 id 反正会走 404 幂等短路。

    上游 404/not_found 且确实已不存在视为幂等成功（与桌面端一致），避免误报「删不掉」。
    """
    if not api_origin:
        raise SessionDeleteError("GATEWAY_UNAVAILABLE", "网关未就绪，无法删除会话")
    if not session_id:
        raise SessionDeleteError("BAD_SESSION_ID", "缺少 session_id")

    # 票据一次性：GET 与 DELETE 各取一张，不能复用。两张都按 profile 作用域取，
    # 与 URL 上的 ?profile= 保持一致（否则上游 403 profile_scope_mismatch）。
    detail = _detail(api_origin, mint_ticket(profile), session_id, http, profile)
    revision = detail.get("runtime_revision")
    if isinstance(revision, bool) or not isinstance(revision, int):
        # 详情拿不到 revision：可能是已经不存在的会话，交给 DELETE 去判幂等。
        revision = 0
    generation = detail.get("runtime_generation")
    if isinstance(generation, bool) or not isinstance(generation, int):
        generation = 0
    rid = request_id or f"mobile-del-{int(time.time() * 1000)}-{session_id[:12]}"

    status, payload = http(
        "DELETE",
        delete_url(api_origin, session_id, request_id=rid,
                   expected_revision=revision, expected_generation=generation,
                   profile=profile),
        {HEADER: mint_ticket(profile)},
        None,
    )
    body = payload if isinstance(payload, dict) else {}
    if status in (200, 204):
        # 上游 return 里带 deleted_ids / archived 等；统一给客户端一个 deleted 键确认。
        result = dict(body)
        deleted_ids = body.get("deleted_ids")
        result.setdefault("deleted", session_id)
        if deleted_ids is not None:
            result["deleted_ids"] = deleted_ids
        return result
    if status == 404:
        return {"deleted": session_id, "already_absent": True}
    detail_text = body.get("detail") or body.get("message") or f"HTTP {status}"
    if isinstance(detail_text, dict):
        detail_text = detail_text.get("message") or str(detail_text)
    raise SessionDeleteError("DELETE_REFUSED", f"主机拒绝了删除：{detail_text}")
