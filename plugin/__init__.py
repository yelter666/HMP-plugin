"""Hermes 移动伴侣 —— agent 侧入口（新版 Hermes 目录插件的加载契约）。

为什么需要这个文件（真实事故，2026-12-13）：

Hermes 升级后，`hermes_cli/plugins_loader.py` 的 `_load_directory_module()`
要求 `plugin.yaml` 同级必须有 `__init__.py`，否则直接

    FileNotFoundError: No __init__.py in ~/.hermes/plugins/hermes-mobile-partner

于是整个插件被判加载失败（启动日志 `60 found, 57 enabled`），连带
`/api/plugins/hermes-mobile-partner/*` 不再挂载——面板还在渲染，但每次请求都拿不到
后端，用户看到的就是「点生成配对码没有任何反应」。

旧版宿主只扫描 `dashboard/manifest.json` 就能挂面板后端，所以这个文件此前一直是
空的。现在它是**必须存在的契约**，不是可选装饰：删掉它，插件就整体失效。

本插件的能力全在两个地方，都不在 agent 侧：
* `dashboard/plugin_api.py` —— 面板后端（出码 / 设备 / 隧道）；
* `core/hermes_companion` —— 桥本体（WS 代理、配对票据、补帧）。

agent 侧不需要注册工具、钩子、模型或 provider，所以 `register()` 是空实现——
但必须存在，因为加载器只认「有没有一个可调用的 register」。

刻意不在模块顶层 import fastapi / core：这个文件会在网关启动的导入路径上被执行，
任何顶层重依赖都会把插件加载拖进超时（默认 10s 上限），我们不需要那份风险。
"""
from __future__ import annotations

from typing import Any


def register(ctx: Any) -> None:
    """加载器要求的入口。无工具、无钩子、无 provider —— 本插件只在面板与桥里工作。

    *ctx* 是宿主给的 `PluginContext`（可注册工具/钩子/事件）。这里刻意不用它：
    移动伴侣的所有能力都走 HTTP 面板接口和 `0.0.0.0:3181` 的桥，与 agent 的工具
    表无关；往工具表里塞东西只会扩大手机端可触达的面。
    """
    return None
