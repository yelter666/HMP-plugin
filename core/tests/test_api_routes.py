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

PREFIX = "/api/plugins/hermes-companion"


def _route(suffix: str):
    app = FastAPI()
    app.include_router(build_router(object()), prefix=PREFIX)
    return next(r for r in app.routes if getattr(r, "path", "") == f"{PREFIX}{suffix}")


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
