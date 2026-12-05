"""Tests for auth (local, OIDC, RBAC), UI-managed records and storage backends."""

import base64
import hashlib
import json
import os
import random
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import auth
import cf_ddns as m
import store
from test_cf_ddns import FakeCF

H = {"X-Requested-With": "cf-ddns"}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _is_probable_prime(n, rounds=20):
    if n < 4:
        return n in (2, 3)
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        x = pow(random.randrange(2, n - 2), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits):
    while True:
        c = random.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _is_probable_prime(c):
            return c


_KEY = None


def rsa_key():
    """A throwaway 2048-bit RSA key (n, e, d), generated once per test run."""
    global _KEY
    if _KEY is None:
        e = 65537
        while True:
            p, q = _prime(1024), _prime(1024)
            phi = (p - 1) * (q - 1)
            if p != q and phi % e:
                break
        _KEY = (p * q, e, pow(e, -1, phi))
    return _KEY


def sign_rs256(header, claims):
    n, _, d = rsa_key()
    enc = lambda o: auth.b64url_encode(json.dumps(o).encode())  # noqa: E731
    signing_input = f"{enc(header)}.{enc(claims)}".encode()
    k = (n.bit_length() + 7) // 8
    t = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signing_input).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return signing_input.decode() + "." + auth.b64url_encode(sig)


class MockIdP:
    """Minimal OpenID provider: discovery, JWKS, token (PKCE checked), userinfo."""

    def __init__(self):
        idp = self
        self.codes = {}  # code -> dict(nonce, challenge, claims)
        self.token_requests = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urllib.parse.urlsplit(self.path).path
                if path == "/.well-known/openid-configuration":
                    return self._json(
                        200,
                        {
                            "issuer": idp.issuer,
                            "authorization_endpoint": idp.issuer + "/authorize",
                            "token_endpoint": idp.issuer + "/token",
                            "userinfo_endpoint": idp.issuer + "/userinfo",
                            "jwks_uri": idp.issuer + "/jwks",
                            "end_session_endpoint": idp.issuer + "/logout",
                        },
                    )
                if path == "/jwks":
                    n, e, _ = rsa_key()
                    b = lambda i: auth.b64url_encode(i.to_bytes((i.bit_length() + 7) // 8, "big"))  # noqa: E731
                    return self._json(200, {"keys": [{"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256", "n": b(n), "e": b(e)}]})
                if path == "/userinfo":
                    return self._json(200, idp.userinfo)
                self._json(404, {})

            def do_POST(self):
                form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                idp.token_requests.append((form, self.headers.get("Authorization")))
                entry = idp.codes.pop(form.get("code"), None)
                if not entry:
                    return self._json(400, {"error": "invalid_grant"})
                challenge = auth.b64url_encode(hashlib.sha256(form["code_verifier"].encode()).digest())
                if challenge != entry["challenge"]:
                    return self._json(400, {"error": "invalid_grant", "error_description": "PKCE"})
                now = int(time.time())
                claims = {"iss": idp.issuer, "aud": "cf-ddns", "sub": "u1", "exp": now + 300, "iat": now, "nonce": entry["nonce"], **entry["claims"]}
                self._json(200, {"id_token": sign_rs256({"alg": "RS256", "kid": "k1"}, claims), "access_token": "at", "token_type": "Bearer"})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.issuer = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.userinfo = {"sub": "u1"}
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def authorize(self, auth_url, claims):
        """Simulate the user approving at the IdP: returns the callback query."""
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(auth_url).query))
        assert q["code_challenge_method"] == "S256"
        code = os.urandom(8).hex()
        self.codes[code] = {"nonce": q["nonce"], "challenge": q["code_challenge"], "claims": claims}
        return {"code": code, "state": q["state"]}, q["redirect_uri"]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Client:
    """Tiny HTTP client with a cookie jar that does not follow redirects."""

    def __init__(self, base):
        self.base = base
        self.cookies = {}
        self.opener = urllib.request.build_opener(NoRedirect())

    def req(self, method, path, body=None, headers=None, form=None):
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        url = path if path.startswith("http") else self.base + path
        r = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            resp = self.opener.open(r)
        except urllib.error.HTTPError as e:
            resp = e
        for c in resp.headers.get_all("Set-Cookie") or []:
            name, _, rest = c.partition("=")
            value = rest.split(";", 1)[0]
            if "Max-Age=0" in c:
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = value
        text = resp.read().decode()
        resp.close()
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
        return resp.status if hasattr(resp, "status") else resp.code, payload, resp.headers


def serve(env, cf=None, st=None):
    c = m.Config.from_env({"CF_API_TOKEN": "t", "WEBUI_ENABLED": "true", **env})
    u = m.Updater(c, cf or FakeCF(), st or store.MemoryStore())
    srv = ThreadingHTTPServer(("127.0.0.1", 0), m.make_handler(u, m.RingBufferHandler()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, u, f"http://127.0.0.1:{srv.server_address[1]}"


class ServerCase(unittest.TestCase):
    def start(self, env, **kw):
        srv, u, base = serve(env, **kw)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return u, Client(base)


# --------------------------------------------------------------------------- #
# unit tests
# --------------------------------------------------------------------------- #


class AuthUnitTests(unittest.TestCase):
    def test_bindings(self):
        b = auth.RoleBindings("group:admins=admin; user:op=operator, email:Viewer@x.com=viewer", "none")
        self.assertEqual(b.resolve(username="z", groups=["admins", "x"]), "admin")
        self.assertEqual(b.resolve(username="op"), "operator")
        self.assertEqual(b.resolve(email="viewer@X.com"), "viewer")
        self.assertEqual(b.resolve(username="nobody"), "none")
        self.assertEqual(auth.RoleBindings("*=viewer, group:a=admin").resolve(groups=["a"]), "admin")
        for bad in ("admins=admin", "group:x=root", "foo:bar=admin"):
            with self.subTest(bad=bad), self.assertRaises(auth.AuthConfigError):
                auth.RoleBindings(bad)

    def test_local_users_and_hash(self):
        h = auth.hash_password("s3cret", 1000)
        users = auth.LocalUsers()
        users.parse(f"alice:{h}:operator, bob:pa:ss:viewer\ncarol:pw")
        self.assertEqual(users.authenticate("alice", "s3cret"), "operator")
        self.assertIsNone(users.authenticate("alice", "nope"))
        self.assertEqual(users.authenticate("bob", "pa:ss"), "viewer")
        self.assertEqual(users.authenticate("carol", "pw"), "admin")
        self.assertIsNone(users.authenticate("dave", "pw"))

    def test_rsa_verify(self):
        n, e, _ = rsa_key()
        tok = sign_rs256({"alg": "RS256"}, {"a": 1})
        h, p, s = tok.split(".")
        self.assertTrue(auth.rsa_pkcs1v15_verify(n, e, f"{h}.{p}".encode(), auth.b64url_decode(s), "RS256"))
        self.assertFalse(auth.rsa_pkcs1v15_verify(n, e, f"{h}.{p}x".encode(), auth.b64url_decode(s), "RS256"))

    def test_safe_next(self):
        for bad in ("//evil.com", "https://evil.com", "/\\evil.com", "", None, "/auth/logout"):
            self.assertEqual(m.safe_next(bad), "/")
        self.assertEqual(m.safe_next("/?x=1"), "/?x=1")

    def test_config_validation(self):
        base = {"CF_API_TOKEN": "t", "RECORDS": "a.example.com"}
        with self.assertRaises(m.ConfigError):
            m.Config.from_env({**base, "OIDC_ISSUER": "https://idp", "OIDC_CLIENT_ID": "x"})  # no PUBLIC_URL
        with self.assertRaises(m.ConfigError):
            m.Config.from_env({**base, "OIDC_ISSUER": "http://idp", "OIDC_CLIENT_ID": "x", "PUBLIC_URL": "https://d"})
        with self.assertRaises(m.ConfigError):
            m.Config.from_env({**base, "RBAC_BINDINGS": "bogus"})
        c = m.Config.from_env({**base, "WEBUI_USERS": "a:b"})
        self.assertEqual(c.auth.anonymous_role, "none")
        self.assertEqual(m.Config.from_env(base).auth.anonymous_role, "operator")
        # With the UI enabled, records may come only from the UI
        self.assertEqual(m.Config.from_env({"CF_API_TOKEN": "t", "WEBUI_ENABLED": "true"}).records, [])
        with self.assertRaises(m.ConfigError):
            m.Config.from_env({"CF_API_TOKEN": "t"})


class ObservabilityTests(unittest.TestCase):
    def test_json_formatter(self):
        import logging

        rec = logging.LogRecord("cf-ddns", logging.INFO, __file__, 1, "updated %s", ("a",), None)
        rec.event, rec.fields = "record_updated", {"record": "a.example.com", "ip": "203.0.113.7"}
        out = json.loads(m.JsonFormatter().format(rec))
        self.assertEqual((out["level"], out["msg"], out["event"], out["record"]), ("info", "updated a", "record_updated", "a.example.com"))

    def test_metrics(self):
        from unittest import mock

        c = m.Config.from_env({"CF_API_TOKEN": "t", "RECORDS": "a.example.com,b.missing.net"})
        u = m.Updater(c, FakeCF())
        with mock.patch.object(m, "fetch_public_ip", return_value="203.0.113.7"):
            u.sync()
        text = m.render_metrics(u.snapshot())
        self.assertIn('cfddns_public_ip_info{version="4",ip="203.0.113.7"} 1', text)
        self.assertIn('cfddns_record_ok{name="b.missing.net",type="A",zone="",source="env"} 0', text)
        self.assertIn('cfddns_records{source="env",status="created"} 1', text)
        self.assertIn("cfddns_last_success_timestamp_seconds 0", text)  # had an error
        self.assertRegex(text, r"cfddns_last_sync_timestamp_seconds \d{10}")


class RecordManagementTests(unittest.TestCase):
    def make(self, st=None, **env):
        c = m.Config.from_env({"CF_API_TOKEN": "t", "WEBUI_ENABLED": "true", "RECORDS": "env.example.com", **env})
        return m.Updater(c, FakeCF(), st or store.MemoryStore())

    def test_crud(self):
        u = self.make()
        rec = u.add_record({"name": "www", "zone": "example.org", "proxied": True}, "alice")
        self.assertEqual((rec["name"], rec["zone"], rec["created_by"]), ("www.example.org", "example.org", "alice"))
        rec = u.add_record({"name": "nas.example.com"}, "alice")
        self.assertEqual(rec["zone"], "example.com")  # auto-detected
        with self.assertRaises(m.RecordError) as cm:
            u.add_record({"name": "env.example.com"}, "alice")
        self.assertEqual(cm.exception.status, 409)
        with self.assertRaises(m.RecordError):
            u.add_record({"name": "x.unknown.net"}, "alice")
        with self.assertRaises(m.RecordError):
            u.add_record({"name": "y.example.com", "ttl": 5}, "alice")
        u.update_record("www.example.org", {"enabled": False, "ttl": 120}, "bob")
        names = {s.name: s for s in u.all_specs()}
        self.assertFalse(names["www.example.org"].enabled)
        self.assertNotIn("www.example.org", [s.name for s in u.active_specs()])
        self.assertEqual(u.snapshot()["records"][-1]["status"] if False else names["www.example.org"].ttl, 120)
        with self.assertRaises(m.RecordError):
            u.update_record("env.example.com", {"enabled": False}, "bob")
        u.delete_record("nas.example.com", "bob")
        self.assertEqual(sorted(s.name for s in u.all_specs()), ["env.example.com", "www.example.org"])

    def test_sync_includes_ui_records_and_purge(self):
        from unittest import mock

        u = self.make()
        u.add_record({"name": "nas.example.com"}, "alice")
        with mock.patch.object(m, "fetch_public_ip", return_value="203.0.113.7"):
            self.assertTrue(u.sync())
        self.assertIn(("create", "nas.example.com", "203.0.113.7"), u.cf.calls)
        res = u.delete_record("nas.example.com", "alice", purge=True)
        self.assertEqual(res["purged"], 1)
        self.assertIn(("delete", "new"), u.cf.calls)

    def test_file_store_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            u = self.make(store.FileStore(d))
            u.add_record({"name": "a", "zone": "example.com"}, "alice")
            u2 = self.make(store.FileStore(d))
            self.assertIn("a.example.com", [s.name for s in u2.all_specs()])
            with open(os.path.join(d, "records.json")) as fh:
                self.assertEqual(json.load(fh)["records"][0]["created_by"], "alice")

    def test_kubernetes_store(self):
        cms = {}

        class K8s(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                assert self.headers["Authorization"] == "Bearer tok"
                name = self.path.rsplit("/", 1)[1]
                self._reply(200, cms[name]) if name in cms else self._reply(404, {"message": "not found"})

            def do_PATCH(self):
                name = self.path.rsplit("/", 1)[1]
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if name not in cms:
                    return self._reply(404, {})
                cms[name]["data"].update(body["data"])
                self._reply(200, cms[name])

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert self.path.endswith("/namespaces/ns/configmaps")
                cms[body["metadata"]["name"]] = body
                self._reply(201, body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), K8s)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            tf.write("tok")
        self.addCleanup(os.unlink, tf.name)
        mk = lambda: store.KubernetesStore("cf-ddns-state", "ns", api_url=f"http://127.0.0.1:{srv.server_address[1]}", token_path=tf.name)  # noqa: E731
        u = self.make(mk())
        u.add_record({"name": "a", "zone": "example.com"}, "alice")  # creates the ConfigMap
        u.add_record({"name": "b", "zone": "example.com"}, "alice")  # patches it
        self.assertEqual(len(json.loads(cms["cf-ddns-state"]["data"]["records.json"])["records"]), 2)
        self.assertEqual(len(self.make(mk()).ui_records), 2)


# --------------------------------------------------------------------------- #
# HTTP: local login, RBAC, OIDC
# --------------------------------------------------------------------------- #


class LocalAuthHTTPTests(ServerCase):
    def setUp(self):
        self.u, self.c = self.start({"WEBUI_USERS": "admin:apw:admin,op:opw:operator,view:vpw:viewer", "RECORDS": "env.example.com"})

    def login(self, user, pw):
        code, _, h = self.c.req("POST", "/auth/login", form={"username": user, "password": pw, "next": "/"})
        return code, h.get("Location")

    def test_redirects_and_login(self):
        code, _, h = self.c.req("GET", "/")
        self.assertEqual((code, h["Location"]), (303, "/auth/login?next=/"))
        code, body, _ = self.c.req("GET", "/auth/login")
        self.assertIn('name="password"', body)
        self.assertEqual(self.login("admin", "wrong")[1].split("&error=")[0], "/auth/login?next=/")
        self.assertEqual(self.login("admin", "apw"), (303, "/"))
        self.assertIn("cfddns_session", self.c.cookies)
        code, me, _ = self.c.req("GET", "/api/me")
        self.assertEqual((me["username"], me["role"], me["permissions"]), ("admin", "admin", ["view", "sync", "manage"]))
        self.c.req("GET", "/auth/logout")
        self.assertEqual(self.c.req("GET", "/api/me")[0], 401)

    def test_rbac(self):
        self.login("view", "vpw")
        self.assertEqual(self.c.req("GET", "/api/status")[0], 200)
        self.assertEqual(self.c.req("POST", "/api/sync", headers=H)[0], 403)
        self.assertEqual(self.c.req("POST", "/api/records", {"name": "a.example.com"}, H)[0], 403)
        self.c.cookies.clear()
        self.login("op", "opw")
        self.assertEqual(self.c.req("POST", "/api/sync", headers=H)[0], 202)
        self.assertEqual(self.c.req("GET", "/api/zones")[0], 403)
        self.assertEqual(self.c.req("POST", "/api/records", {"name": "a.example.com"}, H)[0], 403)
        self.c.cookies.clear()
        self.login("admin", "apw")
        self.assertEqual(self.c.req("GET", "/api/zones")[1]["zones"], ["example.com", "example.org"])
        self.assertEqual(self.c.req("POST", "/api/records", {"name": "a.example.com"})[0], 403)  # CSRF header missing
        code, rec, _ = self.c.req("POST", "/api/records", {"name": "a", "zone": "example.com", "proxied": True}, H)
        self.assertEqual((code, rec["name"], rec["created_by"]), (201, "a.example.com", "admin"))
        self.assertEqual(self.c.req("PUT", "/api/records/a.example.com", {"ttl": 300, "proxied": None}, H)[1]["ttl"], 300)
        self.assertEqual(self.c.req("PUT", "/api/records/env.example.com", {"ttl": 300}, H)[0], 409)
        self.assertEqual(self.c.req("DELETE", "/api/records/nope.example.com", headers=H)[0], 404)
        self.assertEqual(self.c.req("DELETE", "/api/records/a.example.com", headers=H)[0], 200)
        self.assertEqual(self.c.req("POST", "/api/records", "notjson", H)[0], 400)

    def test_basic_auth_api(self):
        hdr = {"Authorization": "Basic " + base64.b64encode(b"op:opw").decode(), **H}
        self.assertEqual(self.c.req("POST", "/api/sync", headers=hdr)[0], 202)
        bad = {"Authorization": "Basic " + base64.b64encode(b"op:x").decode()}
        self.assertEqual(self.c.req("GET", "/api/status", headers=bad)[0], 401)

    def test_throttle(self):
        for _ in range(10):
            self.login("view", "bad")
        _, loc = self.login("view", "vpw")
        self.assertIn("Too%20many", loc)


class AnonymousTests(ServerCase):
    def test_default_operator_without_auth(self):
        _, c = self.start({"RECORDS": "env.example.com"})
        code, me, _ = c.req("GET", "/api/me")
        self.assertEqual((me["role"], me["can_logout"]), ("operator", False))
        self.assertIn("read-only", me["notice"])
        self.assertEqual(c.req("POST", "/api/sync", headers=H)[0], 202)
        self.assertEqual(c.req("POST", "/api/records", {"name": "a.example.com"}, H)[0], 403)
        self.assertEqual(c.req("GET", "/auth/login")[2]["Location"], "/")

    def test_webui_disabled_hides_everything(self):
        srv, _, base = serve({"WEBUI_ENABLED": "false", "RECORDS": "a.example.com"})
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        c = Client(base)
        for path in ("/", "/auth/login", "/api/me", "/api/status"):
            self.assertEqual(c.req("GET", path)[0], 404, path)
        self.assertEqual(c.req("GET", "/healthz")[0], 200)


class OIDCTests(ServerCase):
    def setUp(self):
        self.idp = MockIdP()
        self.addCleanup(self.idp.close)
        self.u, self.c = self.start(
            {
                "RECORDS": "env.example.com",
                "PUBLIC_URL": "http://ddns.test",
                "OIDC_ISSUER": self.idp.issuer,
                "OIDC_CLIENT_ID": "cf-ddns",
                "OIDC_CLIENT_SECRET": "sec",
                "OIDC_ALLOW_HTTP": "true",
                "OIDC_PROVIDER_NAME": "Authentik",
                "RBAC_BINDINGS": "group:ddns-admins=admin, email:ops@example.com=operator",
            }
        )

    def flow(self, claims, tamper_state=False):
        code, _, h = self.c.req("GET", "/auth/login?next=/%3Fx%3D1")  # only OIDC -> auto redirect
        self.assertEqual(h["Location"], "/auth/oidc?next=/%3Fx%3D1")
        code, _, h = self.c.req("GET", h["Location"])
        self.assertEqual(code, 303)
        params, redirect_uri = self.idp.authorize(h["Location"], claims)
        self.assertEqual(redirect_uri, "http://ddns.test/auth/callback")
        if tamper_state:
            self.c.cookies["cfddns_oidc_state"] = "other"
        return self.c.req("GET", "/auth/callback?" + urllib.parse.urlencode(params))

    def test_admin_via_group(self):
        code, _, h = self.flow({"preferred_username": "alice", "email": "a@example.com", "groups": ["ddns-admins"], "name": "Alice"})
        self.assertEqual((code, h["Location"]), (303, "/?x=1"))
        code, me, _ = self.c.req("GET", "/api/me")
        self.assertEqual((me["username"], me["role"], me["method"], me["display_name"]), ("alice", "admin", "oidc", "Alice"))
        form, authz = self.idp.token_requests[-1]
        self.assertTrue(authz.startswith("Basic "))  # client_secret_basic
        self.assertEqual(self.c.req("POST", "/api/records", {"name": "a", "zone": "example.com"}, H)[0], 201)
        code, _, h = self.c.req("GET", "/auth/logout")
        self.assertTrue(h["Location"].startswith(self.idp.issuer + "/logout?"))
        self.assertIn("id_token_hint", h["Location"])

    def test_groups_from_userinfo(self):
        self.idp.userinfo = {"sub": "u1", "groups": ["ddns-admins"]}
        self.flow({"preferred_username": "bob"})
        self.assertEqual(self.c.req("GET", "/api/me")[1]["role"], "admin")

    def test_operator_via_email(self):
        self.flow({"preferred_username": "ops", "email": "ops@example.com"})
        me = self.c.req("GET", "/api/me")[1]
        self.assertEqual(me["role"], "operator")

    def test_no_role_denied(self):
        code, body, _ = self.flow({"preferred_username": "eve"})
        self.assertEqual(code, 403)
        self.assertIn("no role", body)
        self.assertEqual(self.c.req("GET", "/api/me")[0], 401)

    def test_state_mismatch(self):
        code, _, h = self.flow({"preferred_username": "alice", "groups": ["ddns-admins"]}, tamper_state=True)
        self.assertIn("error=Sign-in%20failed", h["Location"])
        self.assertEqual(self.c.req("GET", "/api/me")[0], 401)

    def test_bad_signature_and_nonce(self):
        client = self.u.config.auth.oidc
        url, state = client.authorization_url("/")
        nonce = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["nonce"]
        now = int(time.time())
        good = {"iss": self.idp.issuer, "aud": "cf-ddns", "sub": "u1", "exp": now + 60, "iat": now, "nonce": nonce}
        self.assertEqual(client.validate_id_token(sign_rs256({"alg": "RS256", "kid": "k1"}, good), nonce)["sub"], "u1")
        tok = sign_rs256({"alg": "RS256", "kid": "k1"}, good)
        h, p, s = tok.split(".")
        forged = h + "." + auth.b64url_encode(json.dumps({**good, "sub": "admin"}).encode()) + "." + s
        for bad_tok, n in (
            (forged, nonce),
            (tok, "other-nonce"),
            (sign_rs256({"alg": "RS256", "kid": "k1"}, {**good, "aud": "someone-else"}), nonce),
            (sign_rs256({"alg": "RS256", "kid": "k1"}, {**good, "exp": now - 3600}), nonce),
            (sign_rs256({"alg": "RS256", "kid": "k1"}, {**good, "iss": "https://evil"}), nonce),
            (auth.b64url_encode(b'{"alg":"none"}') + "." + p + ".", nonce),
        ):
            with self.assertRaises(auth.OIDCError):
                client.validate_id_token(bad_tok, n)


if __name__ == "__main__":
    unittest.main()
