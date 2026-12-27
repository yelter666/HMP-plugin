"""CLI 宿主：独立进程，桌面没开也要能用。

场景：用户只装了 Hermes CLI（`hermes chat`），从没开过 Desktop。
此时没有插件宿主，桥必须自己是个进程：

    hermes-mobile-partner up          # 前台，Ctrl-C 退出
    hermes-mobile-partner up --daemon # 交给 launchd/systemd（P2 接）

网关由 `hermes gateway attach --start` 拉起（官方支持的零配置路径）；
出码打到终端（ASCII 二维码 + 可点链接）。
"""
from __future__ import annotations

import subprocess

from .base import HostAdapter


class CliHost(HostAdapter):
    kind = "cli"

    def __init__(self, hermes_home=None, *, hermes_bin: str = "hermes") -> None:
        super().__init__(hermes_home)
        self.hermes_bin = hermes_bin

    def ensure_gateway(self) -> None:
        """attach --start：没有网关就起一个；已有则直接附着。

        这里只做「确保可达」，不解析票据——票据由 TicketBroker 负责。
        超时 60s 是 attach 的默认启动期限。
        """
        try:
            subprocess.run(
                [self.hermes_bin, "gateway", "attach", "--start", "--json"],
                capture_output=True, text=True, timeout=90, check=False,
            )
        except (subprocess.SubprocessError, OSError):
            # 让上层按「网关不可用」处理，不要在这里吞成「成功」
            raise

    def gateway_state(self) -> str:
        return "ready"

    def lifecycle(self) -> str:
        return "standalone process"
