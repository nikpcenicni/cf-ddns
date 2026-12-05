"""Unit tests for cf_ddns (run: python -m unittest discover -s app)."""

import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import cf_ddns as m


def cfg(**env):
    base = {"CF_API_TOKEN": "t"}
    base.update(env)
    return m.Config.from_env(base)


class ParseTests(unittest.TestCase):
    def names(self, c):
        return sorted(r.name for r in c.records)

    def test_records_fqdn(self):
        c = cfg(RECORDS="a.example.com, *.example.com,b.example.org:proxied")
        self.assertEqual(self.names(c), ["*.example.com", "a.example.com", "b.example.org"])
        b = next(r for r in c.records if r.name == "b.example.org")
        self.assertTrue(b.proxied)
        self.assertIsNone(b.zone)

    def test_legacy_zone(self):
        c = cfg(ZONE="example.com", RECORDS="jellyfin.example.com,*.example.com,www,@")
        self.assertEqual(self.names(c), ["*.example.com", "example.com", "jellyfin.example.com", "www.example.com"])
        self.assertTrue(all(r.zone == "example.com" for r in c.records))

    def test_domains(self):
        c = cfg(DOMAINS="example.com=@,www,*:proxied; example.org=home:ttl=120,vpn\nexample.net")
        self.assertEqual(
            self.names(c),
            ["*.example.com", "example.com", "example.net", "home.example.org", "vpn.example.org", "www.example.com"],
        )
        home = next(r for r in c.records if r.name == "home.example.org")
        self.assertEqual((home.zone, home.ttl), ("example.org", 120))

    def test_indexed(self):
        c = cfg(
            DOMAIN_1="example.com",
            DOMAIN_1_SUBDOMAINS="@,www",
            DOMAIN_1_PROXIED="true",
            DOMAIN_2="example.org",
            DOMAIN_2_SUBDOMAINS="vpn:dns-only",
        )
        by = {r.name: r for r in c.records}
        self.assertEqual(sorted(by), ["example.com", "vpn.example.org", "www.example.com"])
        self.assertTrue(by["www.example.com"].proxied)
        self.assertFalse(by["vpn.example.org"].proxied)

    def test_merge_dedup(self):
        c = cfg(RECORDS="www.example.com", DOMAINS="example.com=www:proxied")
        self.assertEqual(len(c.records), 1)
        self.assertEqual(c.records[0].zone, "example.com")
        self.assertTrue(c.records[0].proxied)

    def test_errors(self):
        for env in (
            {},
            {"RECORDS": "www"},
            {"RECORDS": "bad_host!.com"},
            {"DOMAINS": "example.com=www:bogus"},
            {"RECORDS": "a.example.com", "IP_VERSIONS": "5"},
            {"RECORDS": "a.example.com", "WEBUI_USERNAME": "x"},
            {"RECORDS": "a.example.com", "INTERVAL": "5"},
        ):
            with self.subTest(env=env), self.assertRaises(m.ConfigError):
                cfg(**env)
        with self.assertRaises(m.ConfigError):
            m.Config.from_env({"RECORDS": "a.example.com"})

    def test_quoted_values(self):
        c = m.Config.from_env({"CF_API_TOKEN": '"tok"', "RECORDS": "'a.example.com'", "PROXIED": '"true"'})
        self.assertEqual((c.api_token, c.records[0].name, c.proxied), ("tok", "a.example.com", True))

    def test_ip_versions(self):
        self.assertEqual(cfg(RECORDS="a.example.com", IP_VERSIONS="ipv4, v6").ip_versions, [4, 6])


class FakeCF:
    def __init__(self, records=None):
        self.zones = {"example.com": "z1", "example.org": "z2"}
        self.records = records or {}  # (zone_id, name, type) -> dict
        self.calls = []

    def forget_zones(self):
        pass

    def zone_id(self, zone):
        return self.zones.get(zone)

    def find_zone(self, name):
        labels = name.lstrip("*.").split(".")
        for i in range(len(labels) - 1):
            z = ".".join(labels[i:])
            if z in self.zones:
                return z, self.zones[z]
        raise m.CloudflareError("no zone")

    def get_records(self, zid, name, rtype):
        r = self.records.get((zid, name, rtype))
        return [r] if r else []

    def create_record(self, zid, body):
        self.calls.append(("create", body["name"], body["content"]))
        self.records[(zid, body["name"], body["type"])] = {"id": "new", **body}

    def update_record(self, zid, rid, body):
        self.calls.append(("update", rid, body["content"]))

    def delete_record(self, zid, rid):
        self.calls.append(("delete", rid))
        for k, v in list(self.records.items()):
            if v.get("id") == rid:
                del self.records[k]

    def list_zones(self):
        return sorted(self.zones)


class UpdaterTests(unittest.TestCase):
    def run_sync(self, c, cf):
        with mock.patch.object(m, "fetch_public_ip", return_value="203.0.113.7"):
            u = m.Updater(c, cf)
            ok = u.sync()
        return u, ok

    def test_create_update_unchanged_error(self):
        cf = FakeCF(
            {
                ("z1", "a.example.com", "A"): {"id": "r1", "content": "198.51.100.1", "proxied": False, "ttl": 1},
                ("z1", "b.example.com", "A"): {"id": "r2", "content": "203.0.113.7", "proxied": False, "ttl": 1},
            }
        )
        c = cfg(RECORDS="a.example.com,b.example.com,c.example.org,d.missing.net")
        u, ok = self.run_sync(c, cf)
        self.assertFalse(ok)
        st = {r["name"]: r["status"] for r in u.snapshot()["records"]}
        self.assertEqual(
            st, {"a.example.com": "updated", "b.example.com": "unchanged", "c.example.org": "created", "d.missing.net": "error"}
        )
        self.assertIn(("update", "r1", "203.0.113.7"), cf.calls)

    def test_proxied_drift(self):
        cf = FakeCF({("z1", "a.example.com", "A"): {"id": "r1", "content": "203.0.113.7", "proxied": False, "ttl": 1}})
        u, ok = self.run_sync(cfg(DOMAINS="example.com=a:proxied"), cf)
        self.assertTrue(ok)
        self.assertEqual(cf.calls, [("update", "r1", "203.0.113.7")])

    def test_dry_run(self):
        cf = FakeCF()
        u, ok = self.run_sync(cfg(RECORDS="a.example.com", DRY_RUN="true"), cf)
        self.assertTrue(ok)
        self.assertEqual(cf.calls, [])
        self.assertEqual(u.snapshot()["records"][0]["status"], "dry-run")


class HTTPTests(unittest.TestCase):
    def serve(self, **env):
        c = cfg(RECORDS="a.example.com", **env)
        u = m.Updater(c, FakeCF())
        srv = ThreadingHTTPServer(("127.0.0.1", 0), m.make_handler(u, m.RingBufferHandler()))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}", u

    def get(self, url, headers=None, method="GET"):
        req = urllib.request.Request(url, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_webui_disabled(self):
        base, _ = self.serve()
        self.assertEqual(self.get(base + "/healthz")[0], 200)
        self.assertEqual(self.get(base + "/readyz")[0], 503)
        self.assertIn("cfddns_syncs_total 0", self.get(base + "/metrics")[1])
        self.assertEqual(self.get(base + "/")[0], 404)
        self.assertEqual(self.get(base + "/api/status")[0], 404)

    def test_webui_enabled_with_auth(self):
        base, u = self.serve(WEBUI_ENABLED="true", WEBUI_USERNAME="admin", WEBUI_PASSWORD="pw")
        self.assertEqual(self.get(base + "/api/status")[0], 401)
        import base64

        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
        code, body = self.get(base + "/", auth)
        self.assertEqual(code, 200)
        self.assertIn("Sync now", body)
        code, body = self.get(base + "/api/status", auth)
        self.assertEqual(json.loads(body)["records"][0]["name"], "a.example.com")
        self.assertEqual(self.get(base + "/api/sync", auth, "POST")[0], 403)
        self.assertEqual(self.get(base + "/api/sync", {**auth, "X-Requested-With": "cf-ddns"}, "POST")[0], 202)
        self.assertTrue(u.wake.is_set())
        self.assertEqual(self.get(base + "/healthz")[0], 200)  # probes never need auth


if __name__ == "__main__":
    unittest.main()
