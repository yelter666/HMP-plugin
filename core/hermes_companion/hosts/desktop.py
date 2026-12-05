"""桌面宿主：跑在 Hermes Desktop 插件进程内。

与 CLI 模式的关键差别：
- 网关由 Desktop 自己持有（本机实测 supervisor=launchd，本机一次性服务），
  插件只负责读状态，不负责拉起；
- 生命周期跟随插件：面板关掉 → 桥停；插件 disable → 桥停；
- 二维码/配对码通过面板展示，announce() 不打印到 stdout（会污染宿主日志）。
"""
from __future__ import annotations

from .base import HostAdapter


class DesktopHost(HostAdapter):
    kind = "desktop"

    def __init__(self, hermes_home=None, *, gateway_state: str = "") -> None:
        super().__init__(hermes_home)
        self._gateway_state = gateway_state

    def gateway_state(self) -> str:
        """由插件后端传入（读 /api/status 的 gateway_state），不在这里重复探测。"""
        return self._gateway_state or "unknown"

    def announce(self, payload: str, *, addr: str) -> None:
        # 面板负责渲染二维码；这里只留调试钩子，避免刷宿主日志
        return None

    def lifecycle(self) -> str:
        return "in-process (desktop plugin)"
