"""远程访问：cloudflared quick tunnel。

为什么不上自建反代：用户机器上不该多一个要维护的 TLS 入口；
quick tunnel 给的是零配置的 https 域名，正好解决 iOS ATS 不允许明文的问题。

已知代价（写进风险表）：
- quick tunnel 的域名每次重启都会变 → App 端必须允许「同一 install_id 换地址」；
- 免费额度无 SLA，不能承诺可用性；
- 流量过 Cloudflare 边缘，属于已在方案中声明的信任边界。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass

from .constants import TUNNEL_PROVIDER, TUNNEL_START_TIMEOUT

_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class TunnelError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class TunnelState:
    running: bool = False
    url: str = ""
    error: str = ""
    started_at: float = 0.0


class CloudflaredTunnel:
    def __init__(self, port: int) -> None:
        self.port = port
        self.state = TunnelState()
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    @staticmethod
    def binary() -> str | None:
        return shutil.which(TUNNEL_PROVIDER)

    @classmethod
    def available(cls) -> bool:
        return cls.binary() is not None

    def start(self) -> str:
        with self._lock:
            if self.state.running and self.state.url:
                return self.state.url
            binary = self.binary()
            if not binary:
                raise TunnelError("TUNNEL_UNAVAILABLE",
                                  "未检测到 cloudflared，请先安装（brew install cloudflared）")

            proc = subprocess.Popen(
                [binary, "tunnel", "--url", f"http://127.0.0.1:{self.port}", "--no-autoupdate"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            )
            self._proc = proc
            deadline = time.time() + TUNNEL_START_TIMEOUT
            url = ""
            while time.time() < deadline:
                line = proc.stdout.readline() if proc.stdout else ""
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                match = _URL_RE.search(line)
                if match:
                    url = match.group(0)
                    break

            if not url:
                self.stop()
                raise TunnelError("TUNNEL_START_FAILED",
                                  "cloudflared 未在超时内给出地址，请检查网络或改用局域网")

            self.state = TunnelState(running=True, url=url, started_at=time.time())
            return url

    def stop(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
            self.state = TunnelState()

    @property
    def url(self) -> str:
        return self.state.url
