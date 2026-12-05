"""Authentication and role-based access control for the cf-ddns web UI.

* Local users (WEBUI_USERS / WEBUI_USERNAME+WEBUI_PASSWORD): login form or HTTP basic auth.
* OpenID Connect: authorization code flow with PKCE, state and nonce. ID token
  signatures are verified for RS256/384/512 (JWKS) and HS256/384/512 (client
  secret). Tokens using other algorithms are accepted only because they come
  straight from the token endpoint over TLS (OIDC Core 3.1.3.7, rule 6).
* Roles: viewer < operator < admin. OIDC users get a role from RBAC_BINDINGS
  (group:, user:, email:, sub: or *), else RBAC_DEFAULT_ROLE.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

log = logging.getLogger("cf-ddns")

ROLES = ("none", "viewer", "operator", "admin")
ROLE_LEVEL = {r: i for i, r in enumerate(ROLES)}
# permission -> minimum role
PERMISSIONS = {"view": "viewer", "sync": "operator", "manage": "admin"}


class AuthConfigError(Exception):
    pass


class OIDCError(Exception):
    pass


def parse_role(raw: str, source: str) -> str:
    role = raw.strip().lower()
    if role not in ROLE_LEVEL:
        raise AuthConfigError(f"{source}: unknown role {raw!r} (use one of {', '.join(ROLES)})")
    return role


def max_role(*roles: str) -> str:
    return max(roles, key=lambda r: ROLE_LEVEL[r]) if roles else "none"


@dataclass
class Principal:
    username: str
    role: str
    method: str  # anonymous | local | basic | oidc
    display_name: str = ""
    email: str = ""
    groups: tuple = ()
    id_token: str = field(default="", repr=False)

    def can(self, permission: str) -> bool:
        return ROLE_LEVEL[self.role] >= ROLE_LEVEL[PERMISSIONS[permission]]

    def permissions(self) -> list[str]:
        return [p for p in PERMISSIONS if self.can(p)]

    def public(self) -> dict:
        return {
            "username": self.username,
            "display_name": self.display_name or self.username,
            "email": self.email,
            "role": self.role,
            "method": self.method,
            "groups": list(self.groups),
            "permissions": self.permissions(),
        }


# --------------------------------------------------------------------------- #
# RBAC bindings
# --------------------------------------------------------------------------- #


class RoleBindings:
    """`group:ddns-admins=admin, user:alice=operator, email:bob@x.com=viewer, *=viewer`."""

    KINDS = ("group", "user", "email", "sub", "*")

    def __init__(self, spec: str = "", default_role: str = "none"):
        self.default_role = parse_role(default_role, "RBAC_DEFAULT_ROLE")
        self.bindings: list[tuple[str, str, str]] = []
        for entry in re.split(r"[,;\n]", spec or ""):
            entry = entry.strip()
            if not entry or entry.startswith("#"):
                continue
            if "=" not in entry:
                raise AuthConfigError(f"RBAC_BINDINGS: expected subject=role, got {entry!r}")
            subject, role = entry.rsplit("=", 1)
            subject = subject.strip()
            role = parse_role(role, "RBAC_BINDINGS")
            if subject == "*":
                self.bindings.append(("*", "", role))
                continue
            kind, sep, value = subject.partition(":")
            kind = kind.strip().lower()
            if not sep or kind not in self.KINDS or not value.strip():
                raise AuthConfigError(f"RBAC_BINDINGS: subject must be group:<name>, user:<name>, email:<addr>, sub:<id> or *, got {subject!r}")
            self.bindings.append((kind, value.strip(), role))

    def resolve(self, username: str = "", email: str = "", sub: str = "", groups=()) -> str:
        roles = [self.default_role]
        gset = set(groups)
        for kind, value, role in self.bindings:
            if (
                kind == "*"
                or (kind == "group" and value in gset)
                or (kind == "user" and value == username)
                or (kind == "email" and email and value.lower() == email.lower())
                or (kind == "sub" and value == sub)
            ):
                roles.append(role)
        return max_role(*roles)


# --------------------------------------------------------------------------- #
# Local users
# --------------------------------------------------------------------------- #

PBKDF2_PREFIX = "pbkdf2_sha256"


def hash_password(password: str, iterations: int = 600_000) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    b64 = lambda b: base64.b64encode(b).decode().rstrip("=")  # noqa: E731
    return f"{PBKDF2_PREFIX}${iterations}${b64(salt)}${b64(dk)}"


def _b64d(s: str) -> bytes:
    return base64.b64decode(s + "=" * (-len(s) % 4))


def verify_password(stored: str, password: str) -> bool:
    if stored.startswith(PBKDF2_PREFIX + "$"):
        try:
            _, iterations, salt, expected = stored.split("$")
            dk = hashlib.pbkdf2_hmac("sha256", password.encode(), _b64d(salt), int(iterations))
            return hmac.compare_digest(dk, _b64d(expected))
        except (ValueError, TypeError):
            return False
    return hmac.compare_digest(stored.encode(), password.encode())


class LocalUsers:
    """Parses `user:password[:role]` entries (comma or newline separated)."""

    _DUMMY = hash_password("not-a-real-password", 1000)

    def __init__(self):
        self.users: dict[str, tuple[str, str]] = {}

    def add(self, username: str, password: str, role: str = "admin") -> None:
        if not username or not password:
            raise AuthConfigError("local users need a username and a password")
        self.users[username] = (password, parse_role(role, f"role of user {username}"))

    def parse(self, spec: str, source: str = "WEBUI_USERS") -> None:
        for entry in re.split(r"[,\n]", spec or ""):
            entry = entry.strip()
            if not entry or entry.startswith("#"):
                continue
            parts = entry.split(":")
            if len(parts) < 2:
                raise AuthConfigError(f"{source}: expected user:password[:role], got an entry without a password")
            role = "admin"
            if len(parts) >= 3 and parts[-1].strip().lower() in ROLE_LEVEL:
                role = parts.pop().strip().lower()
            username, password = parts[0].strip(), ":".join(parts[1:])
            self.add(username, password, role)

    def __bool__(self) -> bool:
        return bool(self.users)

    def authenticate(self, username: str, password: str) -> str | None:
        stored = self.users.get(username)
        if stored is None:
            verify_password(self._DUMMY, password)  # similar timing for unknown users
            return None
        return stored[1] if verify_password(stored[0], password) else None


class LoginThrottle:
    """At most `limit` failed logins per client address in `window` seconds."""

    def __init__(self, limit: int = 10, window: int = 300):
        self.limit, self.window = limit, window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            fails = [t for t in self._fails.get(key, []) if now - t < self.window]
            self._fails[key] = fails
            return len(fails) >= self.limit

    def fail(self, key: str) -> None:
        with self._lock:
            self._fails.setdefault(key, []).append(time.time())
            if len(self._fails) > 10_000:
                self._fails.clear()

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #


class SessionStore:
    """In-memory sessions (the deployment runs a single replica)."""

    MAX = 10_000

    def __init__(self, ttl: int = 43200):
        self.ttl = ttl
        self._sessions: dict[str, tuple[float, Principal]] = {}
        self._lock = threading.Lock()

    def create(self, principal: Principal) -> str:
        sid = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            if len(self._sessions) >= self.MAX:
                self._sessions = {k: v for k, v in self._sessions.items() if v[0] > now}
                if len(self._sessions) >= self.MAX:  # still full: drop the oldest
                    oldest = min(self._sessions, key=lambda k: self._sessions[k][0])
                    self._sessions.pop(oldest)
            self._sessions[sid] = (now + self.ttl, principal)
        return sid

    def get(self, sid: str | None) -> Principal | None:
        if not sid:
            return None
        with self._lock:
            item = self._sessions.get(sid)
            if item is None:
                return None
            if item[0] < time.time():
                self._sessions.pop(sid, None)
                return None
            return item[1]

    def delete(self, sid: str | None) -> Principal | None:
        if not sid:
            return None
        with self._lock:
            item = self._sessions.pop(sid, None)
        return item[1] if item else None


# --------------------------------------------------------------------------- #
# JWT helpers
# --------------------------------------------------------------------------- #


def b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def b64url_encode(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


_RSA_DIGESTINFO = {
    "RS256": (hashlib.sha256, bytes.fromhex("3031300d060960864801650304020105000420")),
    "RS384": (hashlib.sha384, bytes.fromhex("3041300d060960864801650304020205000430")),
    "RS512": (hashlib.sha512, bytes.fromhex("3051300d060960864801650304020305000440")),
}
_HMAC_ALGS = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}


def rsa_pkcs1v15_verify(n: int, e: int, message: bytes, signature: bytes, alg: str) -> bool:
    hash_fn, prefix = _RSA_DIGESTINFO[alg]
    k = (n.bit_length() + 7) // 8
    if len(signature) != k or n.bit_length() < 2048:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = prefix + hash_fn(message).digest()
    if k < len(t) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def decode_jwt(token: str) -> tuple[dict, dict, bytes, bytes]:
    try:
        h, p, s = token.split(".")
        header = json.loads(b64url_decode(h))
        payload = json.loads(b64url_decode(p))
        return header, payload, f"{h}.{p}".encode(), b64url_decode(s)
    except (ValueError, TypeError) as exc:
        raise OIDCError(f"malformed ID token: {exc}") from None


# --------------------------------------------------------------------------- #
# OpenID Connect client
# --------------------------------------------------------------------------- #


class OIDCClient:
    STATE_TTL = 600
    LEEWAY = 120

    def __init__(
        self,
        issuer: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        scopes: str = "openid profile email",
        username_claim: str = "preferred_username",
        groups_claim: str = "groups",
        provider_name: str = "SSO",
        allow_http: bool = False,
        timeout: int = 10,
    ):
        if not issuer.startswith("https://") and not allow_http:
            raise AuthConfigError("OIDC_ISSUER must be an https:// URL")
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        scope_list = scopes.replace(",", " ").split()
        if "openid" not in scope_list:
            scope_list.insert(0, "openid")
        self.scopes = " ".join(scope_list)
        self.username_claim = username_claim
        self.groups_claim = groups_claim
        self.provider_name = provider_name
        self.allow_http = allow_http
        self.timeout = timeout
        self._discovery: dict | None = None
        self._discovery_ts = 0.0
        self._jwks: dict = {}
        self._jwks_ts = 0.0
        self._pending: dict[str, dict] = {}
        self._lock = threading.Lock()

    # -- HTTP helpers --------------------------------------------------------

    def _http(self, url: str, data: dict | None = None, headers: dict | None = None) -> dict:
        if not url.startswith("https://") and not self.allow_http:
            raise OIDCError(f"refusing non-https URL {url}")
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers={"Accept": "application/json", **(headers or {})})
        if body is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err = json.loads(exc.read())
                detail = f"{err.get('error', '')} {err.get('error_description', '')}".strip()
            except Exception:
                pass
            raise OIDCError(f"{url}: HTTP {exc.code} {detail}".strip()) from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise OIDCError(f"{url}: {exc}") from None

    def discovery(self) -> dict:
        with self._lock:
            if self._discovery and time.time() - self._discovery_ts < 3600:
                return self._discovery
        doc = self._http(self.issuer + "/.well-known/openid-configuration")
        if doc.get("issuer", "").rstrip("/") != self.issuer:
            raise OIDCError(f"discovery issuer {doc.get('issuer')!r} does not match OIDC_ISSUER {self.issuer!r}")
        for key in ("authorization_endpoint", "token_endpoint"):
            if not doc.get(key):
                raise OIDCError(f"discovery document has no {key}")
        with self._lock:
            self._discovery, self._discovery_ts = doc, time.time()
        return doc

    def _jwk(self, kid: str | None, alg: str) -> dict | None:
        def pick(keys):
            cands = [k for k in keys if k.get("kty") == "RSA" and k.get("use", "sig") == "sig"]
            if kid:
                cands = [k for k in cands if k.get("kid") == kid]
            cands = [k for k in cands if k.get("alg") in (None, alg)]
            return cands[0] if cands else None

        with self._lock:
            key = pick(self._jwks.get("keys", []))
            fresh = time.time() - self._jwks_ts < 300
        if key or fresh:
            return key
        uri = self.discovery().get("jwks_uri")
        if not uri:
            return None
        jwks = self._http(uri)
        with self._lock:
            self._jwks, self._jwks_ts = jwks, time.time()
        return pick(jwks.get("keys", []))

    # -- Flow ----------------------------------------------------------------

    def authorization_url(self, return_to: str = "/") -> tuple[str, str]:
        """Returns (url, state). Store `state` in a browser cookie to bind the flow."""
        disc = self.discovery()
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = b64url_encode(hashlib.sha256(verifier.encode()).digest())
        now = time.time()
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if now - v["ts"] < self.STATE_TTL}
            if len(self._pending) > 1000:
                self._pending.clear()
            self._pending[state] = {"verifier": verifier, "nonce": nonce, "return_to": return_to, "ts": now}
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": self.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in disc["authorization_endpoint"] else "?"
        return disc["authorization_endpoint"] + sep + urllib.parse.urlencode(params), state

    def handle_callback(self, params: dict, cookie_state: str | None) -> tuple[dict, str, str]:
        """Validate the callback. Returns (claims, id_token, return_to)."""
        state = params.get("state", "")
        with self._lock:
            pending = self._pending.pop(state, None)
        if params.get("error"):
            raise OIDCError(f"identity provider returned {params['error']}: {params.get('error_description', '')}".strip())
        if not pending or time.time() - pending["ts"] > self.STATE_TTL:
            raise OIDCError("login request expired or unknown; please try again")
        if not cookie_state or not hmac.compare_digest(cookie_state, state):
            raise OIDCError("login state does not match this browser; please try again")
        code = params.get("code")
        if not code:
            raise OIDCError("no authorization code in callback")

        disc = self.discovery()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": pending["verifier"],
            "client_id": self.client_id,
        }
        headers = {}
        if self.client_secret:
            methods = disc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
            if "client_secret_basic" in methods:
                basic = f"{urllib.parse.quote(self.client_id, safe='')}:{urllib.parse.quote(self.client_secret, safe='')}"
                headers["Authorization"] = "Basic " + base64.b64encode(basic.encode()).decode()
            else:
                form["client_secret"] = self.client_secret
        tokens = self._http(disc["token_endpoint"], form, headers)
        id_token = tokens.get("id_token")
        if not id_token:
            raise OIDCError("token response has no id_token (is the 'openid' scope allowed?)")
        claims = self.validate_id_token(id_token, pending["nonce"])

        access_token = tokens.get("access_token")
        if access_token and disc.get("userinfo_endpoint") and self.groups_claim not in claims:
            try:
                info = self._http(disc["userinfo_endpoint"], headers={"Authorization": f"Bearer {access_token}"})
                if info.get("sub") == claims.get("sub"):
                    claims = {**info, **claims}
            except OIDCError as exc:
                log.warning("OIDC userinfo request failed: %s", exc)
        return claims, id_token, pending["return_to"]

    def validate_id_token(self, token: str, nonce: str) -> dict:
        header, claims, signing_input, signature = decode_jwt(token)
        alg = header.get("alg", "")
        if alg in _RSA_DIGESTINFO:
            jwk = self._jwk(header.get("kid"), alg)
            if not jwk:
                raise OIDCError(f"no RSA signing key found for kid {header.get('kid')!r}")
            n = int.from_bytes(b64url_decode(jwk["n"]), "big")
            e = int.from_bytes(b64url_decode(jwk["e"]), "big")
            if not rsa_pkcs1v15_verify(n, e, signing_input, signature, alg):
                raise OIDCError("ID token signature is invalid")
        elif alg in _HMAC_ALGS:
            if not self.client_secret:
                raise OIDCError(f"ID token uses {alg} but no client secret is configured")
            mac = hmac.new(self.client_secret.encode(), signing_input, _HMAC_ALGS[alg]).digest()
            if not hmac.compare_digest(mac, signature):
                raise OIDCError("ID token signature is invalid")
        elif not alg or alg.lower() == "none":
            raise OIDCError("unsigned ID tokens are not accepted")
        else:
            # e.g. ES256/PS256/EdDSA: trusted because it came directly from the token endpoint over TLS.
            log.debug("ID token alg %s not verified locally; relying on TLS to the token endpoint", alg)

        now = time.time()
        if claims.get("iss", "").rstrip("/") != self.issuer:
            raise OIDCError(f"ID token issuer {claims.get('iss')!r} is not {self.issuer!r}")
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if self.client_id not in auds:
            raise OIDCError("ID token audience does not include this client")
        if len(auds) > 1 and claims.get("azp") not in (None, self.client_id):
            raise OIDCError("ID token authorized party is not this client")
        if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now - self.LEEWAY:
            raise OIDCError("ID token has expired")
        if isinstance(claims.get("iat"), (int, float)) and claims["iat"] > now + self.LEEWAY:
            raise OIDCError("ID token was issued in the future (check the clock)")
        if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise OIDCError("ID token nonce mismatch")
        if not claims.get("sub"):
            raise OIDCError("ID token has no subject")
        return claims

    def principal_from_claims(self, claims: dict, bindings: RoleBindings, id_token: str = "") -> Principal:
        username = str(claims.get(self.username_claim) or claims.get("preferred_username") or claims.get("email") or claims["sub"])
        email = str(claims.get("email") or "")
        groups = claims.get(self.groups_claim) or []
        if isinstance(groups, str):
            groups = [g for g in re.split(r"[,\s]+", groups) if g]
        groups = tuple(str(g) for g in groups if isinstance(g, (str, int)))
        role = bindings.resolve(username=username, email=email, sub=str(claims["sub"]), groups=groups)
        return Principal(
            username=username,
            role=role,
            method="oidc",
            display_name=str(claims.get("name") or username),
            email=email,
            groups=groups,
            id_token=id_token,
        )

    def logout_url(self, id_token: str, post_logout_redirect: str) -> str | None:
        try:
            endpoint = self.discovery().get("end_session_endpoint")
        except OIDCError:
            return None
        if not endpoint:
            return None
        params = {"client_id": self.client_id, "post_logout_redirect_uri": post_logout_redirect}
        if id_token:
            params["id_token_hint"] = id_token
        sep = "&" if "?" in endpoint else "?"
        return endpoint + sep + urllib.parse.urlencode(params)


# --------------------------------------------------------------------------- #
# Facade used by the HTTP handler
# --------------------------------------------------------------------------- #


class AuthManager:
    SESSION_COOKIE = "cfddns_session"
    STATE_COOKIE = "cfddns_oidc_state"

    def __init__(
        self,
        local_users: LocalUsers,
        oidc: OIDCClient | None,
        bindings: RoleBindings,
        anonymous_role: str,
        session_ttl: int = 43200,
        cookie_secure: bool = False,
    ):
        self.local_users = local_users
        self.oidc = oidc
        self.bindings = bindings
        self.anonymous_role = anonymous_role
        self.sessions = SessionStore(session_ttl)
        self.cookie_secure = cookie_secure
        self.throttle = LoginThrottle()

    @property
    def configured(self) -> bool:
        return bool(self.local_users) or self.oidc is not None

    def principal(self, cookies: dict, authorization: str | None) -> Principal | None:
        p = self.sessions.get(cookies.get(self.SESSION_COOKIE))
        if p:
            return p
        if authorization and authorization.startswith("Basic ") and self.local_users:
            try:
                user, _, pw = base64.b64decode(authorization[6:]).decode().partition(":")
            except Exception:
                user, pw = "", ""
            key = "user:" + user.lower()
            if self.throttle.blocked(key):
                return None
            role = self.local_users.authenticate(user, pw)
            if role and role != "none":
                return Principal(username=user, role=role, method="basic")
            self.throttle.fail(key)
            return None
        if self.anonymous_role != "none":
            return Principal(username="anonymous", role=self.anonymous_role, method="anonymous")
        return None

    def cookie(self, name: str, value: str, max_age: int, path: str = "/") -> str:
        parts = [f"{name}={value}", f"Path={path}", f"Max-Age={max_age}", "HttpOnly", "SameSite=Lax"]
        if self.cookie_secure:
            parts.append("Secure")
        return "; ".join(parts)
