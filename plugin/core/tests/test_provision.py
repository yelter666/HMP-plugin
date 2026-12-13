"""固定地址开通：子域派生、越界校验、幂等、状态文件与边界判据。

全部用注入的假 HTTP，不发真实网络请求。
"""
from __future__ import annotations

import json
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import mock

from hermes_companion.provision import (
    CloudflareProvisioner,
    HostedProvisioner,
    ProvisionError,
    TunnelRecord,
    ensure_within,
    install_id,
    is_edge_request,
    load_record,
    load_secrets,
    redact,
    save_record,
    subdomain_for,
)
from hermes_companion import tunnel as tunnel_mod
from hermes_companion.tunnel import CloudflaredTunnel, TunnelManager

BASE = "aimobile.top"


class FakeHttp:
    """按 (method, url-substring) 返回预设响应，并记录调用序列。"""

    def __init__(self, routes: list[tuple[str, str, int, Any]]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, Any]] = []
        self.headers: list[dict[str, str]] = []

    def __call__(self, method: str, url: str, headers: dict[str, str],
                 body: dict[str, Any] | None) -> tuple[int, Any]:
        self.calls.append((method, url, body))
        self.headers.append(dict(headers))
        for m, needle, status, payload in self.routes:
            if m == method and needle in url:
                return status, payload
        raise AssertionError(f"未预设的请求：{method} {url}")

    def methods(self) -> list[str]:
        return [c[0] for c in self.calls]

    def urls(self) -> list[str]:
        return [c[1] for c in self.calls]


def _cf(result: Any) -> dict[str, Any]:
    """Cloudflare 成功包（FakeHttp 的 payload 直接就是这个 dict）。"""
    return {"success": True, "result": result}


class SubdomainTest(unittest.TestCase):
    def test_derives_from_install_id(self):
        self.assertEqual(subdomain_for("host_8f3a91c2d4"), "hermes-8f3a91c2d4")

    def test_unexpected_chars_are_stripped(self):
        label = subdomain_for("host_8F3A-91C2D4")
        self.assertRegex(label, r"^hermes-[a-z0-9-]+$")

    def test_rejects_foreign_domain(self):
        with self.assertRaises(ProvisionError) as ctx:
            ensure_within("hermes-abc.evil.top", BASE)
        self.assertEqual(ctx.exception.code, "HOSTNAME_OUT_OF_DOMAIN")

    def test_rejects_nested_subdomain(self):
        with self.assertRaises(ProvisionError) as ctx:
            ensure_within("a.b.aimobile.top", BASE)
        self.assertEqual(ctx.exception.code, "INVALID_HOSTNAME")

    def test_accepts_one_level(self):
        self.assertEqual(ensure_within("Hermes-ABC.aimobile.top.", BASE),
                         "hermes-abc.aimobile.top")


class HostedTest(unittest.TestCase):
    def test_happy_path(self):
        http = FakeHttp([("POST", "/v1/tunnel", 200, {
            "hostname": "hermes-8f3a91c2d4.aimobile.top",
            "tunnelId": "tid-1", "token": "eyJabcdefghijklmnop",
        })])
        prov = HostedProvisioner("https://hermes-enroll.aimobile.top", "enroll-1", http=http)
        rec = prov.provision(3199, subdomain="hermes-8f3a91c2d4", host_id="host_8f3a91c2d4")
        self.assertEqual(rec.hostname, "hermes-8f3a91c2d4.aimobile.top")
        self.assertEqual(rec.provider, "hosted")
        self.assertEqual(rec.url, "https://hermes-8f3a91c2d4.aimobile.top")

    def test_rejection_is_surfaced_without_secret(self):
        http = FakeHttp([("POST", "/v1/tunnel", 401, {"message": "enroll 凭证无效"})])
        prov = HostedProvisioner("https://hermes-enroll.aimobile.top", "bad", http=http)
        with self.assertRaises(ProvisionError) as ctx:
            prov.provision(3199, subdomain=None, host_id="host_1")
        self.assertIn("enroll 凭证无效", ctx.exception.message)
        self.assertNotIn("bad", ctx.exception.message)

    def test_rejects_hostname_outside_domain(self):
        http = FakeHttp([("POST", "/v1/tunnel", 200, {
            "hostname": "hermes-x.attacker.example", "tunnelId": "t", "token": "eyJtokentokentoken",
        })])
        prov = HostedProvisioner("https://hermes-enroll.aimobile.top", "e", http=http)
        with self.assertRaises(ProvisionError) as ctx:
            prov.provision(3199, subdomain=None, host_id="host_1")
        self.assertEqual(ctx.exception.code, "HOSTNAME_OUT_OF_DOMAIN")


class CloudflareTest(unittest.TestCase):
    def _routes(self, *, tunnel_exists: bool, dns_correct: bool, name="hermes-8f3a91c2d4"):
        tid = "0f0e0d0c-0000-0000-0000-000000000001"
        existed = [{"id": tid, "name": name, "remote_config": True}]
        dns = [{"id": "rec-1", "content": f"{tid}.cfargotunnel.com" if dns_correct
                else "old.example"}]
        return [
            ("GET", "cfd_tunnel?name=", 200, _cf(existed if tunnel_exists else [])),
            ("POST", "/cfd_tunnel", 201, _cf({"id": tid})),
            ("GET", f"/cfd_tunnel/{tid}/token", 200, _cf("eyJtokentokentokentoken")),
            ("PUT", f"/cfd_tunnel/{tid}/configurations", 200, _cf({})),
            ("GET", "dns_records?type=CNAME", 200, _cf(dns)),
            ("PUT", "dns_records/rec-1", 200, _cf({})),
            ("POST", "dns_records", 200, _cf({"id": "rec-2"})),
        ]

    def test_existing_tunnel_and_dns_skip_writes(self):
        http = FakeHttp(self._routes(tunnel_exists=True, dns_correct=True))
        prov = CloudflareProvisioner("acct", "tok", zone_id="z1", base_domain=BASE, http=http)
        rec = prov.provision(3181, subdomain="hermes-8f3a91c2d4", host_id="host_8f3a91c2d4")
        self.assertEqual(rec.tunnel_id, "0f0e0d0c-0000-0000-0000-000000000001")
        self.assertNotIn("POST", http.methods())
        self.assertNotIn("PUT", [m for m, u, _ in http.calls if "dns_records" in u])
        # ingress 必须每次都重写：端口顺延要跟随
        self.assertIn("PUT", [m for m, u, _ in http.calls if "configurations" in u])

    def test_creates_tunnel_and_dns_when_missing(self):
        http = FakeHttp(self._routes(tunnel_exists=False, dns_correct=False))
        prov = CloudflareProvisioner("acct", "tok", zone_id="z1", base_domain=BASE, http=http)
        prov.provision(3182, subdomain="hermes-8f3a91c2d4", host_id="host_8f3a91c2d4")
        self.assertIn("POST", [m for m, u, _ in http.calls if u.endswith("/cfd_tunnel")])
        self.assertIn("PUT", [m for m, u, _ in http.calls if "dns_records" in u])
        ingress = next(b for m, u, b in http.calls if "configurations" in u)
        self.assertEqual(ingress["config"]["ingress"][0]["service"], "http://127.0.0.1:3182")
        self.assertEqual(ingress["config"]["ingress"][0]["originRequest"]["httpHostHeader"],
                         "hermes-8f3a91c2d4.aimobile.top")
        self.assertEqual(ingress["config"]["ingress"][-1]["service"], "http_status:404")

    def test_rejects_local_managed_tunnel(self):
        routes = [("GET", "cfd_tunnel?name=", 200, _cf([
            {"id": "old", "name": "hermes-abc", "remote_config": False},
        ]))]
        prov = CloudflareProvisioner("acct", "tok", zone_id="z1", base_domain=BASE,
                                     http=FakeHttp(routes))
        with self.assertRaises(ProvisionError) as ctx:
            prov.provision(3181, subdomain="hermes-abc", host_id="host_abc")
        self.assertEqual(ctx.exception.code, "TUNNEL_LOCAL_MANAGED")


class RecordTest(unittest.TestCase):
    def test_public_view_has_no_token(self):
        rec = TunnelRecord(hostname="hermes-x.aimobile.top", tunnel_id="t",
                           token="eyJsecret", provider="hosted", host_id="host_x",
                           port=3181, base_domain=BASE)
        self.assertNotIn("token", rec.public())
        self.assertEqual(rec.public()["url"], "https://hermes-x.aimobile.top")

    def test_roundtrip_and_permissions(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "tunnel-named.json"
            rec = TunnelRecord(hostname="hermes-x.aimobile.top", tunnel_id="t",
                               token="eyJsecret", provider="hosted", host_id="host_x",
                               port=3181, base_domain=BASE)
            save_record(path, rec)
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600, f"状态文件权限应是 0600，实际 {oct(mode)}")
            again = load_record(path)
            self.assertIsNotNone(again)
            self.assertEqual(again.token, "eyJsecret")
            data = json.loads(path.read_text())
            self.assertEqual(data["hostname"], "hermes-x.aimobile.top")

    def test_install_id_is_stable(self):
        with TemporaryDirectory() as tmp:
            first = install_id(Path(tmp))
            second = install_id(Path(tmp))
            self.assertEqual(first, second)
            self.assertRegex(first, r"^host_[0-9a-f]{10}$")

    def test_secrets_file_is_read_and_env_wins(self):
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "cloudflare.env").write_text(
                "HERMES_ENROLL_TOKEN=from-file\nHERMES_TUNNEL_BASE_DOMAIN=aimobile.top\n")
            got = load_secrets(Path(tmp))
            self.assertEqual(got["HERMES_ENROLL_TOKEN"], "from-file")
            os.environ["HERMES_ENROLL_TOKEN"] = "from-env"
            try:
                self.assertEqual(load_secrets(Path(tmp))["HERMES_ENROLL_TOKEN"], "from-env")
            finally:
                os.environ.pop("HERMES_ENROLL_TOKEN", None)


class ManagerTest(unittest.TestCase):
    def test_provision_is_idempotent_once_recorded(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "cloudflare.env").write_text(
                "HERMES_ENROLL_TOKEN=e\nHERMES_TUNNEL_BASE_DOMAIN=aimobile.top\n")
            http = FakeHttp([("POST", "/v1/tunnel", 200, {
                "hostname": "hermes-8f3a91c2d4.aimobile.top",
                "tunnelId": "tid", "token": "eyJtokentokentoken",
            })])
            mgr = TunnelManager(3181, state)
            first = mgr.provision(3181, http=http)
            self.assertEqual(first["hostname"], "hermes-8f3a91c2d4.aimobile.top")
            calls = len(http.calls)
            second = mgr.provision(3181, http=FakeHttp([]))  # 再调不应发请求
            self.assertEqual(second["hostname"], first["hostname"])
            self.assertEqual(len(http.calls), calls)
            self.assertTrue((state / "tunnel-named.json").exists())

    def test_snapshot_never_exposes_token(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            save_record(state / "tunnel-named.json", TunnelRecord(
                hostname="hermes-x.aimobile.top", tunnel_id="t", token="eyJsecret",
                provider="hosted", host_id="host_x", port=3181, base_domain=BASE))
            snap = TunnelManager(3181, state).snapshot()
            self.assertNotIn("eyJsecret", json.dumps(snap))
            self.assertEqual(snap["url"], "https://hermes-x.aimobile.top")
            self.assertEqual(snap["kind"], "named")


class BinaryDiscoveryTest(unittest.TestCase):
    """「我明明装了 cloudflared，插件却说没装」——GUI 进程继承不到用户的 PATH。

    真故障现场：本机 cloudflared 在 `~/.dsh/cloudflared/<ver>/darwin-arm64/` 下，
    PATH 里没有；`shutil.which` 找不到就报 TUNNEL_UNAVAILABLE。
    """

    def test_env_override_wins(self):
        with TemporaryDirectory() as tmp:
            fake = Path(tmp) / "cloudflared"
            fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake.chmod(0o755)
            os.environ["HERMES_CLOUDFLARED"] = str(fake)
            try:
                self.assertEqual(CloudflaredTunnel.binary(), os.path.realpath(fake))
            finally:
                os.environ.pop("HERMES_CLOUDFLARED", None)

    def test_private_cache_copy_found_without_path(self):
        with TemporaryDirectory() as tmp:
            binp = Path(tmp) / "2026.11.0" / "darwin-arm64" / "cloudflared"
            binp.parent.mkdir(parents=True)
            binp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            binp.chmod(0o755)
            os.environ.pop("HERMES_CLOUDFLARED", None)
            with mock.patch.object(tunnel_mod, "_BINARY_ABS", ()), \
                    mock.patch.object(tunnel_mod, "_BINARY_GLOBS",
                                      (str(Path(tmp) / "*" / "*" / "cloudflared"),)), \
                    mock.patch.object(tunnel_mod.shutil, "which", return_value=None):
                self.assertEqual(CloudflaredTunnel.binary(), os.path.realpath(binp))

    def test_non_executable_is_ignored(self):
        with TemporaryDirectory() as tmp:
            plain = Path(tmp) / "cloudflared"
            plain.write_text("not a binary", encoding="utf-8")
            plain.chmod(0o644)
            os.environ.pop("HERMES_CLOUDFLARED", None)
            with mock.patch.object(tunnel_mod, "_BINARY_ABS", (str(plain),)), \
                    mock.patch.object(tunnel_mod, "_BINARY_GLOBS", ()), \
                    mock.patch.object(tunnel_mod.shutil, "which", return_value=None):
                self.assertIsNone(CloudflaredTunnel.binary())

    def test_snapshot_reports_binary_path(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            with mock.patch.object(CloudflaredTunnel, "binary",
                                   staticmethod(lambda: "/opt/homebrew/bin/cloudflared")):
                snap = TunnelManager(3181, state).snapshot()
            self.assertEqual(snap["binary"], "/opt/homebrew/bin/cloudflared")


class GuardTest(unittest.TestCase):
    def test_urllib_call_sends_a_branded_user_agent(self):
        """Cloudflare 默认拦 `Python-urllib/*`（403 / error code 1010）。

        真故障现场：curl 拿同一枚 enroll 凭证 200，插件 403；差别只在 UA。
        """
        from hermes_companion import provision as prov_mod

        seen: dict[str, Any] = {}

        class _Resp:
            status = 200

            def read(self) -> bytes:
                return b'{"ok":true}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _fake_urlopen(req, timeout=None):
            seen.update(req.headers)
            return _Resp()

        with mock.patch.object(prov_mod.urllib.request, "urlopen", _fake_urlopen):
            prov_mod.urllib_call("POST", "https://example.invalid/v1/tunnel",
                                 {"Authorization": "Bearer x"}, {"port": 3181})
        # urllib 会把头名规范化成首字母大写
        ua = seen.get("User-agent") or seen.get("User-Agent") or ""
        self.assertTrue(ua.startswith("Hermes-Companion/"), ua)
        self.assertNotIn("Python-urllib", ua)

    def test_cloudflare_headers_mean_not_local(self):
        self.assertTrue(is_edge_request({"CF-Connecting-IP": "1.2.3.4"}))
        self.assertTrue(is_edge_request({"cf-ray": "8f"}))
        self.assertFalse(is_edge_request({}))

    def test_redact_hides_tunnel_token(self):
        line = "INF Your quick Tunnel: eyJhbGciOiJIUzI1NiJ9.abc.def registered"
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", redact(line))
        self.assertIn("<redacted>", redact(line))


if __name__ == "__main__":
    unittest.main()


class ProvisionHintTest(unittest.TestCase):
    """「远程为什么只有临时地址」不该让用户去猜。

    真故障现场：面板远程卡片只显示「临时地址 · https://xxx.trycloudflare.com」，
    没有任何「开通固定地址」入口——因为前端拿 `can_provision` 当显示条件，
    而这一台机器根本没配开通凭据。用户既不知道该做什么，也不知道差在哪。
    """

    def _snapshot(self, state: Path) -> dict[str, Any]:
        return TunnelManager(3181, state).snapshot()

    def _clear_env(self) -> Any:
        keys = ("HERMES_ENROLL_TOKEN", "HERMES_CF_API_TOKEN", "HERMES_CF_ACCOUNT_ID")
        return mock.patch.dict(os.environ, {k: "" for k in keys})

    def test_missing_credentials_explains_what_to_write(self):
        with TemporaryDirectory() as tmp, self._clear_env():
            state = Path(tmp)
            snap = self._snapshot(state)
            self.assertFalse(snap["can_provision"])
            hint = snap["provision_blocked"]
            self.assertIn("cloudflare.env", hint, "要指出该改哪个文件")
            self.assertIn("enroll", hint, "要指出走哪条开通方式")
            self.assertIn("临时地址", hint, "要说明没凭据时远程只能是临时地址")

    def test_enroll_token_clears_the_hint(self):
        with TemporaryDirectory() as tmp, self._clear_env():
            state = Path(tmp)
            (state / "cloudflare.env").write_text("HERMES_ENROLL_TOKEN=secret-enroll\n",
                                                  encoding="utf-8")
            snap = self._snapshot(state)
            self.assertTrue(snap["can_provision"])
            self.assertEqual(snap["provision_blocked"], "")
            self.assertNotIn("secret-enroll", json.dumps(snap), "快照不能带出凭据本身")

    def test_api_token_alone_is_not_enough(self):
        """只有 CF API Token、没有 Account ID 时那条路走不通，不能谎报可开通。"""
        with TemporaryDirectory() as tmp, self._clear_env():
            state = Path(tmp)
            (state / "cloudflare.env").write_text("HERMES_CF_API_TOKEN=tok\n",
                                                  encoding="utf-8")
            snap = self._snapshot(state)
            self.assertFalse(snap["can_provision"])
            self.assertIn("Account ID", snap["provision_blocked"],
                          "要说明另一半缺的是什么")

    def test_cloudflare_pair_is_enough(self):
        with TemporaryDirectory() as tmp, self._clear_env():
            state = Path(tmp)
            (state / "cloudflare.env").write_text(
                "HERMES_CF_API_TOKEN=tok\nHERMES_CF_ACCOUNT_ID=acct\n", encoding="utf-8")
            snap = self._snapshot(state)
            self.assertTrue(snap["can_provision"])
            self.assertEqual(snap["provision_blocked"], "")
