"""插件 HTTP 路由的参数归属（回归：请求体被误判成 query 参数）。

真故障现场：`api.py` 启用了 `from __future__ import annotations`，Pydantic 模型
又只能定义在 `build_router` 内部（不在模块 globals 里）。FastAPI 解析不到注解，
就把 `body: StartBody` 当成同名 **query** 参数，桌面端每次点「局域网」都收到
`422 {"loc": ["query", "body"], "msg": "Field required"}`。

这里不改 HTTP 层，只检查路由的参数归类 —— 够快，也不碰真实 service。
"""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="路由单测需要 fastapi")

from fastapi import FastAPI  # noqa: E402

from hermes_companion.api import build_router  # noqa: E402

PREFIX = "/api/plugins/hermes-mobile-partner"


def _flatten(app: FastAPI) -> list[tuple[str, object]]:
    """把 app 上的路由摊平成 `[(完整路径, route)]`。

    为什么需要这一层：FastAPI 0.165 / Starlette 1.x 起，`include_router` 不再把
    子路由拍平进 `app.routes`，而是塞一个 `_IncludedRouter` 包装（prefix 藏在
    `include_context` 里，真正的 APIRoute 在 `original_router.routes`）。旧版则
    直接是 APIRoute 列表。两种形状都要认——这条测试的用意是**参数归类**，
    不该被框架内部结构变更带红（CI 就是这么红的：`StopIteration`）。
    """
    flat: list[tuple[str, object]] = []

    def walk(routes, prefix: str) -> None:
        for route in routes:
            path = getattr(route, "path", None)
            if isinstance(path, str):
                flat.append((prefix + path, route))
                continue
            inner = getattr(route, "original_router", None)
            if inner is None:
                continue
            context = getattr(route, "include_context", None)
            walk(getattr(inner, "routes", []), prefix + (getattr(context, "prefix", "") or ""))

    walk(app.routes, "")
    return flat


def _route(suffix: str):
    app = FastAPI()
    app.include_router(build_router(object()), prefix=PREFIX)
    wanted = f"{PREFIX}{suffix}"
    for path, route in _flatten(app):
        if path == wanted:
            return route
    raise AssertionError(f"路由没注册上：{wanted}；实际有 {[p for p, _ in _flatten(app)]}")


def _is_required(field) -> bool:
    """ModelField.required 在 pydantic v2 的 FastAPI 里搬进了 field_info。"""
    flag = getattr(field, "required", None)
    if isinstance(flag, bool):
        return flag
    checker = getattr(getattr(field, "field_info", None), "is_required", None)
    return bool(checker()) if callable(checker) else True


@pytest.mark.parametrize("suffix", ["/start", "/pairing"])
def test_body_is_a_body_not_a_query_param(suffix: str) -> None:
    dependant = _route(suffix).dependant
    assert "body" not in [p.name for p in dependant.query_params], (
        "请求体被降级成了 query 参数：检查 build_router 里的 body 注解是否可解析"
    )
    assert [p.name for p in dependant.body_params] == ["body"]


@pytest.mark.parametrize("suffix", ["/start", "/pairing"])
def test_body_is_optional(suffix: str) -> None:
    """空 body 也要能进（模式缺省交给 service 决定），否则旧客户端会再吃一次 422。"""
    (field,) = _route(suffix).dependant.body_params
    assert not _is_required(field)


def test_no_route_wants_request_as_a_query_param() -> None:
    """`request: Request` 必须由 FastAPI 注入，不能降级成 query 参数。

    真故障现场：本模块 `from __future__ import annotations` 让注解在运行期是字符串，
    FastAPI 用端点函数的 __globals__ 解析；`Request` 只在 build_router 里局部 import，
    解析不到就把 `request: Request` 当成**必填** query 参数 —— 每个带管理面的 POST
    （/start、/stop、/pairing、/tunnel/*）都回 422 `{"loc": ["query", "request"]}`，
    面板看起来「点不动」。这条断言覆盖全部路由，防的是同一类注解解析失效。
    """
    app = FastAPI()
    app.include_router(build_router(object()), prefix=PREFIX)
    offenders = [
        path
        for path, route in _flatten(app)
        if "request" in [p.name for p in getattr(route, "dependant", type("_", (), {"query_params": []})).query_params]
    ]
    assert not offenders, f"这些路由把 Request 当成了 query 参数：{offenders}"

