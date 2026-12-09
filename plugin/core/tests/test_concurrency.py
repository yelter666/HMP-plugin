"""并发基础场景：单次配对码、设备表一致性、计数器与策略表上限。

为什么必须真并发：桥是 `ThreadingHTTPServer`，每个请求一个线程。
`PairingPool` 与 `DeviceRegistry` 都没有锁 —— 「检查再写入」在多线程下
不是原子的。实测（本文件第一条用例）一次配对码在 16 线程同时兑换时，
约 12% 的轮次会有两个线程同时通过 `redeemed` 检查，各拿到一个设备令牌：
单次码变成了多次码，暴力破解的尝试计数也被同一路径绕过。
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_companion.bridge import BridgeServer, BridgeState  # noqa: E402
from hermes_companion.devices import DeviceRegistry  # noqa: E402
from hermes_companion.hosts.base import HostAdapter  # noqa: E402
from hermes_companion.pairing import PairingError, PairingPool  # noqa: E402
from hermes_companion.proxy import MAX_PENDING_SERVER_REQUESTS, RpcPolicy, Stats  # noqa: E402
from hermes_companion.tickets import TicketBroker  # noqa: E402


class _FakeHost(HostAdapter):
    kind = "test"

    def install_id(self) -> str:
        return "test-install-id"

    def host_name(self) -> str:
        return "test-host"

    def ensure_gateway(self) -> None:
        return None

    def gateway_state(self) -> str:
        return "ready"


class PairingConcurrency(unittest.TestCase):
    def setUp(self) -> None:
        # 默认 5ms 切换间隔会掩盖竞态窗口；调到微秒级才稳定复现。
        self._previous = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)

    def tearDown(self) -> None:
        sys.setswitchinterval(self._previous)

    def test_single_code_yields_exactly_one_winner(self):
        rounds, threads = 60, 16
        double_wins = []
        for round_index in range(rounds):
            pool = PairingPool()
            offer = pool.issue(mode="lan", addr="http://127.0.0.1:3181", install_id="inst")
            code = offer.code
            wins = []
            barrier = threading.Barrier(threads)

            def redeem() -> None:
                barrier.wait()
                try:
                    pool.consume(code)
                    wins.append(threading.get_ident())
                except PairingError:
                    pass

            with ThreadPoolExecutor(max_workers=threads) as pool_threads:
                list(pool_threads.map(lambda _: redeem(), range(threads)))
            if len(wins) != 1:
                double_wins.append((round_index, len(wins)))

        self.assertEqual(double_wins, [],
                         f"单次配对码被并发重复核销：{double_wins[:5]}（共 {len(double_wins)}/{rounds} 轮）")

    def test_issue_while_consuming_keeps_one_usable_code(self):
        pool = PairingPool()
        codes: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def churn() -> None:
            barrier.wait()
            for _ in range(30):
                offer = pool.issue(mode="lan", addr="http://127.0.0.1:3181", install_id="inst")
                with lock:
                    codes.append(offer.code)

        with ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(lambda _: churn(), range(8)))

        current = pool.current_for("lan")
        self.assertIsNotNone(current, "反复出码后仍应有一张可用码")
        self.assertTrue(current.usable)
        self.assertEqual(pool.consume(current.code).code, current.code)


class RegistryConcurrency(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "devices.json"
        self.registry = DeviceRegistry(self.path, limit=10_000)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_concurrent_register_does_not_lose_devices(self):
        total = 120
        with ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(lambda i: self.registry.register(name=f"d{i}"), range(total)))
        self.assertEqual(self.registry.count(), total)
        on_disk = json.loads(self.path.read_text())["devices"]
        self.assertEqual(len(on_disk), total, "落盘条数与内存不一致：save() 与变更发生了交错")

    def test_same_client_id_registers_once_under_concurrency(self):
        def register(_):
            return self.registry.register(name="iPhone", client_id="client-1")[0].device_id

        with ThreadPoolExecutor(max_workers=8) as workers:
            ids = list(workers.map(register, range(16)))
        self.assertEqual(self.registry.count(), 1, f"同一台手机被登记了 {self.registry.count()} 次")
        self.assertEqual(len(set(ids)), 1, "同一 client_id 应复用同一个 device_id")

    def test_verify_survives_concurrent_revoke(self):
        token = self.registry.register(name="iPhone", client_id="c1")[1]
        stop = threading.Event()
        errors: list[str] = []

        def hammer() -> None:
            while not stop.is_set():
                try:
                    self.registry.verify(token)
                    self.registry.list()
                except Exception as exc:  # noqa: BLE001 - 这里就是要抓任何异常
                    errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=hammer) for _ in range(4)]
        for thread in threads:
            thread.start()
        for _ in range(40):
            device_id = self.registry.list()[0].device_id
            self.registry.revoke(device_id)
            self.registry.register(name="again", client_id="c1")
        stop.set()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(errors, [])

    def test_eviction_under_concurrency_keeps_limit(self):
        registry = DeviceRegistry(Path(self.tmp.name) / "small.json", limit=4)
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(lambda i: registry.register(name=f"d{i}"), range(40)))
        self.assertLessEqual(registry.count(), 4, "并发注册突破设备上限")


class BridgePairConcurrency(unittest.TestCase):
    """真 HTTP：同一个配对码被 8 个连接同时兑换，只能发出一个令牌。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = DeviceRegistry(Path(self.tmp.name) / "devices.json", limit=8)
        state = BridgeState(_FakeHost(Path(self.tmp.name)), self.registry, TicketBroker())
        state.public_addr = "http://127.0.0.1:3181"
        self.state = state
        self.server = BridgeServer(state, bind="127.0.0.1", port=0)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def _pair(self, code: str):
        body = json.dumps({"code": code, "device_name": "iPhone"}).encode()
        request = urllib.request.Request(self.base + "/v1/pair", data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_code_redeemed_concurrently_over_http(self):
        self.state.issue_pairing()
        code = self.state.pool.current.code
        barrier = threading.Barrier(8)

        def attempt(_):
            barrier.wait()
            return self._pair(code)[0]

        with ThreadPoolExecutor(max_workers=8) as workers:
            statuses = list(workers.map(attempt, range(8)))

        self.assertEqual(statuses.count(200), 1, f"状态分布 {statuses}")
        self.assertEqual(self.registry.count(), 1, "一个码只能登记一台设备")


class CounterAndPolicyConcurrency(unittest.TestCase):
    def test_stats_are_exact_under_contention(self):
        stats = Stats()
        per_thread, threads = 2_000, 8

        def bump(_):
            for _ in range(per_thread):
                stats.inc("frames_in")

        with ThreadPoolExecutor(max_workers=threads) as workers:
            list(workers.map(bump, range(threads)))
        self.assertEqual(stats.snapshot()["frames_in"], per_thread * threads)

    def test_pending_table_stays_bounded(self):
        policy = RpcPolicy()

        def push(_):
            for index in range(200):
                policy.inspect_server(json.dumps({"jsonrpc": "2.0", "id": f"{threading.get_ident()}-{index}",
                                                  "method": "approval.ask"}))

        with ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(push, range(8)))
        self.assertLessEqual(policy.pending_count(), MAX_PENDING_SERVER_REQUESTS)

    def test_concurrent_inspect_keeps_counters_consistent(self):
        stats = Stats()
        policy = RpcPolicy(stats)
        allowed = json.dumps({"jsonrpc": "2.0", "id": "1", "method": "session.list", "params": {}})
        denied = json.dumps({"jsonrpc": "2.0", "id": "2", "method": "config.write", "params": {}})

        def hammer(_):
            for _ in range(500):
                policy.inspect_client(allowed)
                policy.inspect_client(denied)

        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(hammer, range(6)))

        snapshot = stats.snapshot()
        self.assertEqual(snapshot["frames_in"], 500 * 6)
        self.assertEqual(snapshot["denied"], 500 * 6)
        self.assertEqual(snapshot["dropped"], 0)


if __name__ == "__main__":
    unittest.main()
