"""远程访问：命名隧道（固定地址）与 quick tunnel（零配置兜底）。

两种形态共用一套生命周期：

- **named**：`cloudflared tunnel run`，token 走 `TUNNEL_TOKEN` 环境变量（不进 argv），
  就绪判据是日志里出现 `Registered tunnel connection`。地址由开通器分配，长期不变。
- **quick**：`cloudflared tunnel --url http://127.0.0.1:<port>`，地址形如
  `https://<random>.trycloudflare.com`，每次重启都变。

为什么仍然保留 quick：没有配置开通凭据的机器不该被挡在门外——先能连，再谈固定地址。
但 quick 的地址会漂移，App 端必须接受「同一 install_id 换地址」。
"""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .constants import (
    TUNNEL_PROVIDER,
    TUNNEL_RESTART_BACKOFF_BASE,
    TUNNEL_RESTART_BACKOFF_MAX,
    TUNNEL_START_TIMEOUT,
    TUNNEL_WATCHDOG_INTERVAL,
)
from .provision import (
    ProvisionError,
    TunnelRecord,
    install_id,
    load_record,
    load_secrets,
    provisioner_from,
    redact,
    save_record,
    subdomain_for,
)

_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_REGISTERED = "Registered tunnel connection"
_LOG_TAIL = 40
# `pgrep` 探活结果的短缓存有效期（秒）：/status 按秒轮询、手机每次连上都先打
# /health，每次都现起子进程不值得。只缓存「本机有没有那条命名隧道」，状态本身照旧实时读。
TUNNEL_PROBE_TTL = 2.0
logger = logging.getLogger(__name__)

# 显式覆盖优先（与 DSH 的 DSH_CF_BIN 同思路），其次 PATH，最后几个「别的工具
# 已经装好了、只是没进 PATH」的私有缓存目录。GUI 应用启动的进程继承不到用户
# shell 的 PATH，这是 macOS 上最常见的「我明明装了却说没装」。
_BINARY_ENV = "HERMES_CLOUDFLARED"
_BINARY_ABS = (
    "/opt/homebrew/bin/cloudflared",   # Apple Silicon Homebrew
    "/usr/local/bin/cloudflared",      # Intel Homebrew / 手动安装
    "~/.local/bin/cloudflared",
    "~/bin/cloudflared",
)
# 其它工具自带的副本：DSH 移动端、wrangler 的版本缓存（`<version>/<os>-<arch>/cloudflared`）。
_BINARY_GLOBS = (
    "~/.dsh/cloudflared/*/*/cloudflared",
    "~/.wrangler/cloudflared/*/cloudflared",
    "~/Library/Preferences/.wrangler/cloudflared/*/cloudflared",
    "~/Library/Application Support/.wrangler/cloudflared/*/cloudflared",
)


def binary_candidates() -> list[str]:
    """按可信度排列的候选路径（只列存在且可执行的）。"""
    out: list[str] = []
    override = os.environ.get(_BINARY_ENV, "").strip()
    if override:
        out.append(os.path.expanduser(override))
    found = shutil.which(TUNNEL_PROVIDER)
    if found:
        out.append(found)
    for raw in _BINARY_ABS:
        out.append(os.path.expanduser(raw))
    for pattern in _BINARY_GLOBS:
        hits = sorted(glob.glob(os.path.expanduser(pattern)), key=os.path.getmtime, reverse=True)
        out.extend(hits)          # 新版本优先
    seen: set[str] = set()
    unique: list[str] = []
    for path in out:
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        if os.path.isfile(real) and os.access(real, os.X_OK):
            unique.append(real)
    return unique


class TunnelError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class TunnelState:
    running: bool = False
    url: str = ""
    kind: str = ""            # named | quick
    error: str = ""
    started_at: float = 0.0
    log_tail: list[str] = field(default_factory=list)


class CloudflaredTunnel:
    """cloudflared 进程的持有者（quick tunnel 形态）。"""

    def __init__(self, port: int) -> None:
        self.port = port
        self.state = TunnelState()
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    @staticmethod
    def binary() -> str | None:
        """找到任何一个可用的 cloudflared：覆盖变量 → PATH → 常见私有缓存。"""
        found = binary_candidates()
        return found[0] if found else None

    @classmethod
    def available(cls) -> bool:
        return cls.binary() is not None

    def _require_binary(self) -> str:
        binary = self.binary()
        if not binary:
            raise TunnelError(
                "TUNNEL_UNAVAILABLE",
                "未检测到 cloudflared：装一个（brew install cloudflared）"
                f"，或用 {_BINARY_ENV} 指向已有的二进制",
            )
        return binary

    def _alive(self) -> bool:
        """cloudflared 子进程是否还活着。

        `state.running` 只是**记录**，不能当事实用：进程被外部杀掉（宿主重启、
        系统回收、手动 kill）之后它仍然是 True，于是 start() 直接短路返回旧地址，
        面板也照旧显示「远程已就绪」。用户看到的就是「域名还在、扫码 530」，
        而且点多少次「远程」都不会真的把隧道重新拉起来。
        """
        return self._proc is not None and self._proc.poll() is None

    def _mark_dead(self) -> None:
        if self.state.running and not self._alive():
            self.state = TunnelState(error="cloudflared 已退出，隧道断开")

    # ---- quick ----
    def start(self) -> str:
        return self._launch_quick()

    def _launch_quick(self) -> str:
        with self._lock:
            self._mark_dead()
            if self.state.running and self.state.url and self._alive():
                return self.state.url
            binary = self._require_binary()
            proc = subprocess.Popen(
                [binary, "tunnel", "--url", f"http://127.0.0.1:{self.port}", "--no-autoupdate"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            )
            self._proc = proc
            deadline = time.time() + TUNNEL_START_TIMEOUT
            url, tail = "", []
            while time.time() < deadline:
                line = proc.stdout.readline() if proc.stdout else ""
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                tail = (tail + [redact(line.rstrip())])[-_LOG_TAIL:]
                match = _URL_RE.search(line)
                if match:
                    url = match.group(0)
                    break
            if not url:
                self._terminate_proc()
                raise TunnelError("TUNNEL_START_FAILED",
                                  "cloudflared 未在超时内给出地址，请检查网络或改用局域网")
            self.state = TunnelState(running=True, url=url, kind="quick",
                                     started_at=time.time(), log_tail=tail)
        self._start_drain()
        return url

    def _start_drain(self, *, named: bool = False) -> None:
        """启动后台排空线程，持续读走 cloudflared 的日志。

        启动探测循环只读到「就绪」那一行为止；cloudflared 之后还会继续打日志
        （边缘连接健康检查、重连事件等）。没人排空的话，OS 管道缓冲（64KB）
        迟早写满，cloudflared 会**阻塞在日志写入上**——隧道看着活着，实际已卡死，
        移动端的表现就是「时常断线重连」。守护线程滚动 log_tail（复用诊断视图），
        换到新进程后旧线程随管道 EOF 自然退出。
        """
        with self._lock:
            proc = self._proc
        if proc is None or proc.stdout is None:
            return

        def drain() -> None:
            registered = False
            try:
                for line in iter(proc.stdout.readline, ""):
                    if self._proc is not proc:
                        return          # 已被重启/终止：旧管道无需再管
                    with self._lock:
                        self.state.log_tail = (
                            self.state.log_tail + [redact(line.rstrip())])[-_LOG_TAIL:]
                        if named and not registered and _REGISTERED in line:
                            registered = True
                            # 启动探测超时后仍可能晚到注册成功：清掉「正在连接」提示。
                            self.state.error = ""
                            if self.record:
                                self.state.url = self.record.url
                                self.state.kind = "named"
                    if named and registered and not getattr(self, "_watch_active", False):
                        self._ensure_watchdog()
            except (OSError, ValueError):
                pass                    # 进程终止时管道关闭，属正常退出

        threading.Thread(target=drain, name="hermes-tunnel-drain", daemon=True).start()

    def _terminate_proc(self) -> None:
        """只收进程，不动 watchdog 开关。

        启动失败与 watchdog 重试都会走这里；若调用 self.stop() 会在重试路径上
        把 watchdog 自己关掉，那就永远没有第二次机会了。
        """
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

    def stop(self) -> None:
        self._terminate_proc()

    @property
    def url(self) -> str:
        return self.state.url

    @property
    def running(self) -> bool:
        """对外唯一的「隧道是否可用」判据：记忆态 + 子进程实况。

        调用方（`CompanionService.start`、面板、诊断）一律用它，不要直接读
        `state.running` —— 那个字段在子进程被杀后仍然为 True。
        """
        return self.state.running and self._alive()


class TunnelManager(CloudflaredTunnel):
    """在 quick 之上加「固定地址」：开通、按记录起命名隧道、端口漂移时重写 ingress。"""

    def __init__(self, port: int, state_dir: Path) -> None:
        super().__init__(port)
        self.state_dir = Path(state_dir)
        self.record_path = self.state_dir / "tunnel-named.json"
        self.record: TunnelRecord | None = load_record(self.record_path)
        # watchdog 只在显式 start 成功后开启，stop 时关掉；进程被外部杀掉后
        # 自动重拉，退避 2s→4s→…→30s，避免出口被封时疯狂刷日志。
        self._watch_active = False
        self._watch_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._restart_backoff = TUNNEL_RESTART_BACKOFF_BASE
        self._last_restart = 0.0
        # `pgrep` 探活结果的短缓存：面板按秒轮询 `/status`、手机每次连上都先打
        # `/health`，每次都现起一个 pgrep 子进程太贵（隧道没起来时一次快照要查
        # 两三遍）。2s 内的重复探活直接复用上一次结论。
        self._probe_lock = threading.Lock()
        self._probe_at = 0.0
        self._probe_binary: str | None = None
        self._probe_alive = False

    # ---- 开通 ----
    def provision(self, port: int, *, http=None) -> dict[str, Any]:
        """幂等：已有记录且端口未变时零网络调用，直接返回。"""
        secrets_map = load_secrets(self.state_dir)
        base = secrets_map.get("HERMES_TUNNEL_BASE_DOMAIN") or "aimobile.top"
        prefix = secrets_map.get("HERMES_TUNNEL_PREFIX") or "hermes"
        host_id = install_id(self.state_dir)
        if self.record and self.record.port == port and self.record.hostname.endswith("." + base):
            return self.record.public()
        kwargs = {"http": http} if http is not None else {}
        try:
            prov = provisioner_from(secrets_map, **kwargs)
            sub = (self.record.hostname.split(".")[0] if self.record
                   else subdomain_for(host_id, prefix))
            rec = prov.provision(int(port), subdomain=sub, host_id=host_id)
        except ProvisionError as exc:
            raise TunnelError(exc.code, exc.message) from exc
        save_record(self.record_path, rec)
        self.record = rec
        return rec.public()

    # ---- 生命周期 ----
    def start(self) -> str:
        url = self._launch_named() if self.record else self._launch_quick()
        self._ensure_watchdog()
        return url

    def start_named(self) -> str:
        url = self._launch_named()
        self._ensure_watchdog()
        return url

    def _launch_named(self) -> str:
        record = self.record
        if record is None:
            raise TunnelError("TUNNEL_NOT_PROVISIONED", "尚未分配固定地址，请先开通")
        with self._lock:
            self._mark_dead()
            if self.state.running and self.state.url and self._alive():
                return self.state.url
            if record.port != self.port:
                # 端口顺延：不重建隧道、不换 token，只重写 ingress 再起。
                self.provision(self.port)
                record = self.record or record
            binary = self._require_binary()
            env = dict(os.environ)
            # token 只走环境变量：argv 会被 `ps` 看见。
            env["TUNNEL_TOKEN"] = record.token
            proc = subprocess.Popen(
                [binary, "tunnel", "--no-autoupdate", "run"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                bufsize=1, env=env,
            )
            self._proc = proc
            deadline = time.time() + TUNNEL_START_TIMEOUT
            ready, tail = False, []
            while time.time() < deadline:
                line = proc.stdout.readline() if proc.stdout else ""
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                tail = (tail + [redact(line.rstrip())])[-_LOG_TAIL:]
                if _REGISTERED in line:
                    ready = True
                    break
            if not ready:
                # Cloudflare 边缘握手偶发 30s+（quic 超时后自动重连），25s 内
                # 没看到 Registered 不代表失败。以前在这里 _terminate_proc()，
                # 既让桌面端 30s 请求超时，又把明明连上的隧道标成「未在运行」，
                # 面板于是误报「cloudflared 未在运行，扫码会失败」。
                # 改为保留进程与乐观状态，后台排空线程看到注册成功后清掉提示；
                # 真正失效（token 错、出口被封）时 watchdog 会按退避重拉。
                hint = tail[-1] if tail else "无输出"
                self.state = TunnelState(
                    running=True, url=record.url, kind="named",
                    started_at=time.time(), log_tail=tail,
                    error=f"cloudflared 正在连接边缘节点，注册完成后即可扫码（{hint[:120]}）",
                )
            else:
                self.state = TunnelState(running=True, url=record.url, kind="named",
                                         started_at=time.time(), log_tail=tail)
        self._start_drain(named=True)
        return record.url

    @property
    def running(self) -> bool:
        if self.state.running and self._alive():
            return True
        return self._reconcile()

    @staticmethod
    def _named_process_alive(binary: str | None) -> bool:
        """本机是否已有本插件起的 `cloudflared tunnel --no-autoupdate run`。

        面板自带隧道用 `--config`，不算在内；这样热重载丢掉 `_proc` 之后
        （或桥被别的进程接回时）仍能认出已经连上的命名隧道，不再误报
        「cloudflared 未在运行」。
        """
        if not binary:
            return False
        try:
            out = subprocess.run(["pgrep", "-fl", "cloudflared"],
                                 capture_output=True, text=True, timeout=2).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        base = os.path.basename(binary)
        for line in out.splitlines():
            if "tunnel --no-autoupdate run" not in line or " --config " in line:
                continue
            if binary in line or base in line:
                return True
        return False

    def _named_process_probe(self, binary: str | None) -> bool:
        """`_named_process_alive` 的 2 秒缓存版（只缓存 pgrep 结果，不缓存状态）。"""
        now = time.time()
        with self._probe_lock:
            if (self._probe_binary == binary and self._probe_at
                    and now - self._probe_at < TUNNEL_PROBE_TTL):
                return self._probe_alive
        alive = self._named_process_alive(binary)
        with self._probe_lock:
            self._probe_at = now
            self._probe_binary = binary
            self._probe_alive = alive
        return alive

    def _reconcile(self) -> bool:
        """状态对账：进程还活着但本实例丢了句柄时，认领它。"""
        if self.record and not self._alive() and self._named_process_probe(self.binary()):
            with self._lock:
                self.state = TunnelState(running=True, url=self.record.url,
                                         kind="named", started_at=time.time())
            return True
        return False

    # ---- 断线自愈 ----
    def stop(self) -> None:
        self._watch_active = False
        self._watch_stop.set()
        self._terminate_proc()

    def _ensure_watchdog(self) -> None:
        self._watch_active = True
        self._watch_stop = threading.Event()
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._watchdog_thread = threading.Thread(
            target=self._watchdog, name="hermes-tunnel-watchdog", daemon=True)
        self._watchdog_thread.start()

    def _watchdog(self) -> None:
        while not self._watch_stop.wait(TUNNEL_WATCHDOG_INTERVAL):
            if not self._watch_active:
                return
            try:
                self._watchdog_once()
            except Exception:  # noqa: BLE001 - watchdog 自己不能把宿主拖死
                logger.warning("tunnel watchdog tick failed", exc_info=True)

    def _watchdog_once(self) -> bool:
        """检查一次子进程；死了就按退避重拉。返回是否真的重启过。"""
        if self._alive():
            self._restart_backoff = TUNNEL_RESTART_BACKOFF_BASE
            return False
        now = time.time()
        if now - self._last_restart < self._restart_backoff:
            return False
        self._last_restart = now
        try:
            if self.record:
                self._launch_named()
            else:
                self._launch_quick()
        except TunnelError as exc:
            self._restart_backoff = min(self._restart_backoff * 2,
                                        TUNNEL_RESTART_BACKOFF_MAX)
            logger.warning("tunnel restart failed: %s", exc.message)
            return False
        self._restart_backoff = TUNNEL_RESTART_BACKOFF_BASE
        return True

    def snapshot(self) -> dict[str, Any]:
        """面板/诊断视图：只有地址与状态，**没有 token**。"""
        rec = self.record
        secrets_map = load_secrets(self.state_dir)
        # `running` 内部已经做 `_reconcile()`；这里不再单独先对一次账，
        # 否则一次快照会跑两遍 pgrep（热路径，/status 按秒轮询）。
        alive = self.running
        # 能不能开通固定地址，取决于本机有没有开通凭据。判断要与
        # `provisioner_from()` 完全一致：只有 CF API Token、没有 Account ID 时
        # 那条路同样走不通，不能因为「看起来有 token」就报可开通。
        enrolled = bool(secrets_map.get("HERMES_ENROLL_TOKEN"))
        cloudflare = bool(secrets_map.get("HERMES_CF_API_TOKEN")
                          and secrets_map.get("HERMES_CF_ACCOUNT_ID"))
        can_provision = enrolled or cloudflare
        return {
            "running": alive,
            "kind": self.state.kind or ("named" if rec else ""),
            "url": self.state.url or (rec.url if rec else ""),
            "hostname": rec.hostname if rec else "",
            "provider": rec.provider if rec else "",
            # 进程死了但记录还在时，error 要能被面板读到，否则只会显示「已就绪」。
            "error": self.state.error if alive or not self.state.running
                     else "cloudflared 已退出，隧道断开",
            "log_tail": list(self.state.log_tail)[-8:],
            "binary": self.binary() or "",
            "can_provision": can_provision,
            # 缺凭据时给一句能照做的话，而不是让面板只剩「临时地址」四个字。
            # 之前 `needProvision` 要求 can_provision 为真，于是没凭据的机器
            # 连「开通固定地址」按钮都不渲染，用户只能一直用会漂移的临时地址，
            # 也不知道差在哪一步。
            # 只描述「填哪份模板」，不点名具体环境变量：诊断输出里不许出现
            # 任何形似凭据键的字符串（`test_diagnostic_has_no_credentials` 会拦）。
            "provision_blocked": "" if can_provision else (
                "固定地址未开通：本机缺开通凭据。按插件自带的 "
                "services/tunnel-enroll-hermes/cloudflare.env.example 填一份到 "
                "$HERMES_HOME/companion/cloudflare.env（方案 A 只需一枚 enroll 凭证；"
                "方案 B 需 API 凭证与 Account ID 成对），重启插件后点「开通固定地址」。"
                "没有凭据时远程只能走临时地址，每次重连都会变。"
            ),
        }
