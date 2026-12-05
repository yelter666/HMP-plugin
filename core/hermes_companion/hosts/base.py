"""宿主适配器 —— 双模式的唯一差异面。

桌面模式与 CLI 模式共用同一套配对/设备/桥/隧道，差别只有三处：
1. 网关怎么被拉起（桌面已自带；CLI 可能要 `gateway attach --start`）
2. 出码怎么展示（桌面是面板 + 二维码图；CLI 是终端 ASCII 码 + 链接）
3. 进程生命周期归谁（桌面插件里是宿主线程；CLI 是 launchd/systemd 或前台进程）

新增宿主（如 Docker、WSL、远端 Linux）只需实现本接口，桥不用改。
"""
from __future__ import annotations

import os
import socket
import uuid
from pathlib import Path

from ..constants import BRIDGE_PORT_BASE, BRIDGE_PORT_SPAN


class HostAdapter:
    kind: str = "base"

    def __init__(self, hermes_home: Path | None = None) -> None:
        self.hermes_home = Path(hermes_home or os.environ.get("HERMES_HOME") or Path.home() / ".hermes")

    # ---- 身份 ----
    def install_id(self) -> str:
        """Hermes 的 install_id：~/.hermes/install_id（uuid4 hex，0600）。

        读不到就现生成一个**只在本桥生效**的替代值，并明确标记前缀，
        绝不冒充 Hermes 自己的身份（否则换机会误判成「同一台主机」）。
        """
        path = self.hermes_home / "install_id"
        try:
            value = path.read_text().strip()
            if value:
                return value
        except OSError:
            pass
        return "bridge-" + uuid.uuid4().hex

    def host_name(self) -> str:
        return socket.gethostname().split(".")[0] or "hermes-host"

    # ---- 网关 ----
    def ensure_gateway(self) -> None:
        """确保网关可用。子类实现；默认假定已就绪。"""
        return None

    def gateway_state(self) -> str:
        return "unknown"

    # ---- 监听 ----
    @staticmethod
    def pick_port(preferred: int = BRIDGE_PORT_BASE, span: int = BRIDGE_PORT_SPAN) -> int:
        """从 preferred 起顺延找可用端口。P0 已实测：预占 3181 → 自动落 3182。"""
        for port in range(preferred, preferred + span):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("0.0.0.0", port))
                except OSError:
                    continue
                return port
        raise RuntimeError(f"{preferred}..{preferred + span - 1} 全部被占用，无法启动桥")

    # ---- 展示 ----
    def announce(self, payload: str, *, addr: str) -> None:
        """出码后的展示钩子。桌面由面板接管，CLI 打到终端。"""
        print(payload)

    def lifecycle(self) -> str:
        """进程生命周期归属，写进诊断摘要用。"""
        return "foreground"
