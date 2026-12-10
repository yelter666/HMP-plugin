"""隧道健康判断：`state.running` 是记忆，`running` 才是事实。

回归背景（2026-12-07 真机）：cloudflared 子进程被外部杀掉后，桥里的记忆态仍是
`running=True`，于是面板照旧显示「远程已就绪」、点「远程」也因短路直接返回旧地址，
用户扫码拿到 Cloudflare 530 / error 1033，反复重试无效。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion import tunnel as tunnel_module  # noqa: E402
from hermes_companion.tunnel import (  # noqa: E402
    CloudflaredTunnel, TunnelError, TunnelManager, TunnelState,
)


class _FakeProc:
    """够用的 Popen 替身：只看 poll() 的返回值。"""

    def __init__(self, alive: bool) -> None:
        self.alive = alive

    def poll(self):
        return None if self.alive else 1

    def terminate(self):
        self.alive = False

    def wait(self, timeout=None):
        return 0


def _tunnel(alive: bool, tmp_path=None) -> TunnelManager:
    instance = TunnelManager(port=3181, state_dir=Path(tmp_path or "/tmp"))
    instance.state = TunnelState(running=True, url="https://hermes-x.aimobile.top", kind="named")
    instance._proc = _FakeProc(alive)
    return instance


def test_running_follows_the_process_not_the_flag():
    assert _tunnel(alive=True).running is True
    assert _tunnel(alive=False).running is False, "进程已退出就不能再报可用"


def test_snapshot_reports_the_disconnect_instead_of_a_stale_address(tmp_path):
    dead = _tunnel(alive=False, tmp_path=tmp_path).snapshot()
    assert dead["running"] is False
    assert "断开" in dead["error"], "面板要靠这句话告诉用户隧道断了"

    alive = _tunnel(alive=True, tmp_path=tmp_path).snapshot()
    assert alive["running"] is True
    assert alive["error"] == ""


def test_start_restarts_after_the_process_died(monkeypatch):
    """关键回归：进程死了以后 start() 必须重新拉起，而不是短路返回旧地址。"""
    instance = _tunnel(alive=False)
    spawned: list[str] = []

    def fake_require_binary(self):
        spawned.append("spawn")
        raise TunnelError("TUNNEL_UNAVAILABLE", "测试桩：不真的起进程")

    monkeypatch.setattr(CloudflaredTunnel, "_require_binary", fake_require_binary)
    with pytest.raises(TunnelError):
        instance.start()
    assert spawned == ["spawn"], "死了就必须走到「起进程」这一步"


def test_start_short_circuits_while_the_process_is_alive(monkeypatch):
    instance = _tunnel(alive=True)

    def fake_require_binary(self):
        raise AssertionError("进程还活着时不该重启 cloudflared")

    monkeypatch.setattr(CloudflaredTunnel, "_require_binary", fake_require_binary)
    assert instance.start() == "https://hermes-x.aimobile.top"


def test_watchdog_once_restarts_a_dead_process(monkeypatch, tmp_path):
    """cloudflared 被外部杀掉后，watchdog 要按退避重拉，而不是只会报错。"""
    instance = _tunnel(alive=False, tmp_path=tmp_path)
    instance._restart_backoff = 0
    instance._last_restart = 0
    spawned: list[str] = []

    def fake_launch():
        spawned.append("spawn")
        instance._proc = _FakeProc(True)
        instance.state = TunnelState(running=True, url="https://hermes-x.aimobile.top",
                                     kind="named")

    # 测试桩两条路径都挡住，绝不真的拉起 cloudflared。
    monkeypatch.setattr(instance, "_launch_named", fake_launch)
    monkeypatch.setattr(instance, "_launch_quick", fake_launch)
    assert instance._watchdog_once() is True
    assert spawned == ["spawn"]
    assert instance.running is True
    assert instance._restart_backoff == 2.0


def test_stop_disables_watchdog(tmp_path):
    instance = _tunnel(alive=True, tmp_path=tmp_path)
    instance._watch_active = True
    instance.stop()
    assert instance._watch_active is False
    assert instance.running is False


def test_mark_dead_clears_the_stale_state():
    instance = _tunnel(alive=False)
    instance._mark_dead()
    assert instance.state.running is False
    assert instance.state.url == ""
    # 记忆态已经清掉，再判一次也应该还是不可用（幂等）
    assert instance.running is False
    assert tunnel_module.TunnelState().running is False


# ---- 日志管道排空（2026-12-10）----

def test_drain_keeps_reading_stdout_after_startup(tmp_path):
    """启动就绪后必须继续排空 stdout。

    回归背景：_launch_* 只读到「就绪/URL」行为止，之后没人再读管道；
    cloudflared 持续打日志，64KB 缓冲写满后进程阻塞在日志写入上——
    隧道看着活着，实际已卡死，移动端表现为「时常断线重连」。
    """
    import subprocess
    import time

    instance = TunnelManager(port=3181, state_dir=Path(tmp_path))
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", "for i in range(5): print(f'edge conn {i}')"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    instance._proc = proc
    try:
        instance._start_drain()
        deadline = time.time() + 5
        while time.time() < deadline and len(instance.state.log_tail) < 5:
            time.sleep(0.05)
        assert len(instance.state.log_tail) == 5, "5 行日志必须全部被排空"
        assert instance.state.log_tail[-1] == "edge conn 4"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_drain_stops_after_the_process_is_replaced(tmp_path):
    """旧进程被顶掉后，旧 drain 线程必须收手，不得污染新状态。"""
    import subprocess
    import time

    instance = TunnelManager(port=3181, state_dir=Path(tmp_path))
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c",
         "import time\nfor i in range(20): print(f'line {i}'); time.sleep(0.1)"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    instance._proc = proc
    try:
        instance._start_drain()
        deadline = time.time() + 5
        while time.time() < deadline and not instance.state.log_tail:
            time.sleep(0.05)
        assert instance.state.log_tail, "至少应读到第一行"
        instance._proc = _FakeProc(alive=True)      # 模拟 watchdog 重拉换人
        frozen = list(instance.state.log_tail)
        time.sleep(0.6)                             # 旧进程至少还能再打 3 行
        assert instance.state.log_tail == frozen, "换人后旧线程不得再写 log_tail"
    finally:
        proc.terminate()
        proc.wait(timeout=5)
