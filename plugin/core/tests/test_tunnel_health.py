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
