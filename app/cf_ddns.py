#!/usr/bin/env python3
"""cf-ddns - Cloudflare dynamic DNS updater for containers / Kubernetes.

Keeps A (and optionally AAAA) records in one or more Cloudflare zones pointed at
the current public IP. Everything is configured through environment variables
(see README.md). Uses only the Python standard library.

An HTTP server always exposes /healthz, /readyz and /metrics. The web UI is
only served when WEBUI_ENABLED=true. It supports local users and OpenID Connect
sign-in with role-based access (viewer / operator / admin), and admins can add,
edit and remove records that are not defined in the environment; those are
persisted by a storage backend (file, Kubernetes ConfigMap or memory).
"""

from __future__ import annotations

import collections
import ipaddress
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import auth
import store as storage
import webui

VERSION = "2.1.0"
CF_API = "https://api.cloudflare.com/client/v4"

DEFAULT_IPV4_URLS = [
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://1.1.1.1/cdn-cgi/trace",
]
DEFAULT_IPV6_URLS = [
    "https://api6.ipify.org",
    "https://ipv6.icanhazip.com",
    "https://[2606:4700:4700::1111]/cdn-cgi/trace",
]

log = logging.getLogger("cf-ddns")

# Counters that are not tied to the updater state (exported on /metrics).
COUNTERS: collections.Counter = collections.Counter()


def ev(event: str, **fields) -> dict:
    """`extra=` payload for structured logs: an event name plus key/value fields."""
    return {"event": event, "fields": {k: v for k, v in fields.items() if v is not None}}


class JsonFormatter(logging.Formatter):
    """One JSON object per line - easy to query with Loki's `| json` (Grafana)."""

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        event = getattr(record, "event", None)
        if event:
            out["event"] = event
        for k, v in (getattr(record, "fields", None) or {}).items():
            out.setdefault(k, v)
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


class ConfigError(Exception):
    pass


def env_bool(env: dict, name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "y", "on"):
        return True
    if val in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


def env_int(env: dict, name: str, default: int, minimum: int | None = None) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if minimum is not None and val < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {val}")
    return val


def split_list(raw: str | None, seps: str = ",") -> list[str]:
    """Split on any of `seps` plus newlines; trim; drop empties and comments."""
    if not raw:
        return []
    pattern = "[" + re.escape(seps) + r"\n]"
    out = []
    for part in re.split(pattern, raw):
        part = part.strip()
        if part and not part.startswith("#"):
            out.append(part)
    return out


@dataclass(frozen=True)
class RecordSpec:
    """A DNS name we manage. `zone` may be None (auto-detected at runtime)."""

    name: str
    zone: str | None = None
    proxied: bool | None = None  # None -> use global default
    ttl: int | None = None  # None -> use global default
    source: str = "env"  # env | ui
    enabled: bool = True


HOSTNAME_RE = re.compile(r"^(\*\.)?([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def parse_entry(entry: str, zone: str | None, source: str) -> RecordSpec:
    """Parse `name[:opt[:opt...]]`.

    `name` is a FQDN, or - when `zone` is given - a label relative to the zone
    ("@" means the zone apex). Options: proxied | dns-only | ttl=<seconds>.
    """
    parts = [p.strip() for p in entry.split(":")]
    name = parts[0].lower().rstrip(".")
    if not name:
        raise ConfigError(f"{source}: empty record name in {entry!r}")

    if zone is not None:
        if name == "@":
            name = zone
        elif name != zone and not name.endswith("." + zone):
            name = f"{name}.{zone}"
    if not HOSTNAME_RE.match(name):
        raise ConfigError(f"{source}: invalid hostname {name!r}")
    if zone is None and "." not in name.lstrip("*."):
        raise ConfigError(f"{source}: {name!r} is not a fully-qualified name (set ZONE or use DOMAINS)")

    proxied: bool | None = None
    ttl: int | None = None
    for opt in parts[1:]:
        o = opt.lower()
        if o in ("proxied", "proxy", "orange"):
            proxied = True
        elif o in ("dns-only", "dnsonly", "unproxied", "grey", "gray"):
            proxied = False
        elif o.startswith("ttl="):
            try:
                ttl = int(o[4:])
            except ValueError:
                raise ConfigError(f"{source}: bad ttl in {entry!r}") from None
            if ttl != 1 and not 30 <= ttl <= 86400:
                raise ConfigError(f"{source}: ttl must be 1 (auto) or 30-86400 in {entry!r}")
        elif o:
            raise ConfigError(f"{source}: unknown option {opt!r} in {entry!r}")
    return RecordSpec(name=name, zone=zone, proxied=proxied, ttl=ttl)


def normalise_zone(raw: str, source: str) -> str:
    z = raw.strip().lower().rstrip(".")
    if not z or not HOSTNAME_RE.match(z) or z.startswith("*"):
        raise ConfigError(f"{source}: invalid domain {raw!r}")
    return z


def parse_records(env: dict) -> list[RecordSpec]:
    """Collect record specs from every supported env var format.

    1. RECORDS="a.example.com,b.example.org:proxied"       (FQDNs, zone auto-detected)
    2. DOMAINS="example.com=@,www,*;example.org=home,vpn"   (zone = subdomains; ';' or newline between zones)
    3. DOMAIN_<N>=example.com  DOMAIN_<N>_SUBDOMAINS=@,www  (optional DOMAIN_<N>_PROXIED / DOMAIN_<N>_TTL)
    Legacy: ZONE=example.com is used as the zone for RECORDS entries that are not FQDNs in another zone.
    """
    specs: list[RecordSpec] = []
    legacy_zone = normalise_zone(env["ZONE"], "ZONE") if env.get("ZONE", "").strip() else None

    for entry in split_list(env.get("RECORDS"), ",; \t"):
        name = entry.split(":", 1)[0].strip().lower().rstrip(".")
        zone = None
        if legacy_zone and (name == "@" or name == legacy_zone or name.endswith("." + legacy_zone) or "." not in name):
            zone = legacy_zone
        specs.append(parse_entry(entry, zone, "RECORDS"))

    for block in split_list(env.get("DOMAINS"), ";"):
        if "=" in block:
            zraw, subs = block.split("=", 1)
        else:
            zraw, subs = block, "@"
        zone = normalise_zone(zraw, "DOMAINS")
        sub_entries = split_list(subs, ", \t") or ["@"]
        for sub in sub_entries:
            specs.append(parse_entry(sub, zone, f"DOMAINS[{zone}]"))

    indexed = sorted(
        (int(m.group(1)), k)
        for k in env
        if (m := re.fullmatch(r"DOMAIN_(\d+)", k)) and env[k].strip()
    )
    for idx, key in indexed:
        zone = normalise_zone(env[key], key)
        dom_proxied = None
        if env.get(f"{key}_PROXIED", "").strip():
            dom_proxied = env_bool(env, f"{key}_PROXIED")
        dom_ttl = None
        if env.get(f"{key}_TTL", "").strip():
            dom_ttl = env_int(env, f"{key}_TTL", 1)
        subs = split_list(env.get(f"{key}_SUBDOMAINS") or env.get(f"{key}_RECORDS"), ", \t") or ["@"]
        for sub in subs:
            spec = parse_entry(sub, zone, f"{key}_SUBDOMAINS")
            spec = RecordSpec(
                name=spec.name,
                zone=zone,
                proxied=spec.proxied if spec.proxied is not None else dom_proxied,
                ttl=spec.ttl if spec.ttl is not None else dom_ttl,
            )
            specs.append(spec)

    # De-duplicate by name; later (more specific) definitions win on options.
    merged: dict[str, RecordSpec] = {}
    for s in specs:
        prev = merged.get(s.name)
        if prev is None:
            merged[s.name] = s
        else:
            merged[s.name] = RecordSpec(
                name=s.name,
                zone=s.zone or prev.zone,
                proxied=s.proxied if s.proxied is not None else prev.proxied,
                ttl=s.ttl if s.ttl is not None else prev.ttl,
            )
    return list(merged.values())


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def read_secret(env: dict, name: str) -> str:
    """Value of NAME, or the contents of the file named by NAME_FILE."""
    value = env.get(name, "")
    path = env.get(f"{name}_FILE", "").strip()
    if not value and path:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError as exc:
            raise ConfigError(f"cannot read {name}_FILE {path}: {exc}") from None
    return value


@dataclass
class Config:
    api_token: str
    records: list[RecordSpec]
    ip_versions: list[int]
    ipv4_urls: list[str]
    ipv6_urls: list[str]
    proxied: bool = False
    ttl: int = 1
    interval: int = 300
    dry_run: bool = False
    run_once: bool = False
    http_enabled: bool = True
    http_host: str = "0.0.0.0"
    http_port: int = 8080
    webui_enabled: bool = False
    webui_title: str = "Cloudflare DDNS"
    ui_records_enabled: bool = True
    storage_backend: str = "file"
    data_dir: str = "/data"
    storage_configmap: str = "cf-ddns-state"
    storage_namespace: str | None = None
    public_url: str = ""
    auth: auth.AuthManager | None = None
    request_timeout: int = 10
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Config":
        # Strip one layer of matching quotes so `docker run --env-file` works with
        # the same shell-style .env file the systemd script sources.
        env = {k: _unquote(v) for k, v in (os.environ if env is None else env).items()}

        token = read_secret(env, "CF_API_TOKEN").strip()
        if not token:
            raise ConfigError("CF_API_TOKEN (or CF_API_TOKEN_FILE) is required")

        webui_enabled = env_bool(env, "WEBUI_ENABLED", False)
        ui_records = webui_enabled and env_bool(env, "UI_RECORDS_ENABLED", True)
        records = parse_records(env)
        if not records and not ui_records:
            raise ConfigError(
                "no records configured: set RECORDS, DOMAINS or DOMAIN_<N>/DOMAIN_<N>_SUBDOMAINS "
                "(or enable the web UI to manage records there)"
            )

        versions = []
        for v in split_list(env.get("IP_VERSIONS", "4"), ", \t"):
            v = v.lower().lstrip("ipv").lstrip("v")
            if v not in ("4", "6"):
                raise ConfigError(f"IP_VERSIONS entries must be 4 or 6, got {v!r}")
            if int(v) not in versions:
                versions.append(int(v))
        if not versions:
            raise ConfigError("IP_VERSIONS must contain 4 and/or 6")

        ipv4_urls = split_list(env.get("IPV4_URLS")) or split_list(env.get("IP_URL")) or DEFAULT_IPV4_URLS
        ipv6_urls = split_list(env.get("IPV6_URLS")) or DEFAULT_IPV6_URLS

        ttl = env_int(env, "TTL", 1)
        if ttl != 1 and not 30 <= ttl <= 86400:
            raise ConfigError("TTL must be 1 (auto) or between 30 and 86400")

        level = env.get("LOG_LEVEL", "INFO").strip().upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")

        backend = env.get("STORAGE_BACKEND", "file").strip().lower() or "file"
        if backend not in ("file", "kubernetes", "memory"):
            raise ConfigError("STORAGE_BACKEND must be file, kubernetes or memory")

        public_url = env.get("PUBLIC_URL", "").strip().rstrip("/")
        if public_url and not re.match(r"^https?://[^/]+(/.*)?$", public_url):
            raise ConfigError("PUBLIC_URL must look like https://ddns.example.com")
        timeout = env_int(env, "REQUEST_TIMEOUT", 10, minimum=1)

        try:
            auth_manager = build_auth(env, public_url, timeout)
        except auth.AuthConfigError as exc:
            raise ConfigError(str(exc)) from None

        return cls(
            api_token=token,
            records=records,
            ip_versions=versions,
            ipv4_urls=ipv4_urls,
            ipv6_urls=ipv6_urls,
            proxied=env_bool(env, "PROXIED", False),
            ttl=ttl,
            interval=env_int(env, "INTERVAL", 300, minimum=30),
            dry_run=env_bool(env, "DRY_RUN", False),
            run_once=env_bool(env, "RUN_ONCE", False),
            http_enabled=env_bool(env, "HTTP_ENABLED", True),
            http_host=env.get("HTTP_HOST", "0.0.0.0").strip() or "0.0.0.0",
            http_port=env_int(env, "HTTP_PORT", 8080, minimum=1),
            webui_enabled=webui_enabled,
            webui_title=env.get("WEBUI_TITLE", "Cloudflare DDNS").strip() or "Cloudflare DDNS",
            ui_records_enabled=ui_records,
            storage_backend=backend,
            data_dir=env.get("DATA_DIR", "/data").strip() or "/data",
            storage_configmap=env.get("STORAGE_CONFIGMAP", "cf-ddns-state").strip() or "cf-ddns-state",
            storage_namespace=env.get("STORAGE_NAMESPACE", "").strip() or None,
            public_url=public_url,
            auth=auth_manager,
            request_timeout=timeout,
            log_level=level,
        )


def build_auth(env: dict, public_url: str, timeout: int) -> auth.AuthManager:
    users = auth.LocalUsers()
    users.parse(read_secret(env, "WEBUI_USERS"))
    legacy_user = env.get("WEBUI_USERNAME", "").strip()
    legacy_pw = read_secret(env, "WEBUI_PASSWORD")
    if bool(legacy_user) != bool(legacy_pw):
        raise ConfigError("set both WEBUI_USERNAME and WEBUI_PASSWORD, or neither")
    if legacy_user:
        users.add(legacy_user, legacy_pw, auth.parse_role(env.get("WEBUI_ROLE", "admin"), "WEBUI_ROLE"))

    oidc = None
    issuer = env.get("OIDC_ISSUER", "").strip()
    if issuer:
        client_id = env.get("OIDC_CLIENT_ID", "").strip()
        if not client_id:
            raise ConfigError("OIDC_ISSUER is set but OIDC_CLIENT_ID is missing")
        redirect = env.get("OIDC_REDIRECT_URL", "").strip() or (public_url + "/auth/callback" if public_url else "")
        if not redirect:
            raise ConfigError("OIDC needs PUBLIC_URL (or OIDC_REDIRECT_URL) to build the redirect URL")
        oidc = auth.OIDCClient(
            issuer=issuer,
            client_id=client_id,
            client_secret=read_secret(env, "OIDC_CLIENT_SECRET").strip(),
            redirect_uri=redirect,
            scopes=env.get("OIDC_SCOPES", "openid profile email").strip() or "openid profile email",
            username_claim=env.get("OIDC_USERNAME_CLAIM", "preferred_username").strip() or "preferred_username",
            groups_claim=env.get("OIDC_GROUPS_CLAIM", "groups").strip() or "groups",
            provider_name=env.get("OIDC_PROVIDER_NAME", "SSO").strip() or "SSO",
            allow_http=env_bool(env, "OIDC_ALLOW_HTTP", False),
            timeout=timeout,
        )

    bindings = auth.RoleBindings(env.get("RBAC_BINDINGS", ""), env.get("RBAC_DEFAULT_ROLE", "none") or "none")
    configured = bool(users) or oidc is not None
    anon_default = "none" if configured else "operator"
    anonymous = auth.parse_role(env.get("ANONYMOUS_ROLE", "") or anon_default, "ANONYMOUS_ROLE")

    secure_default = public_url.startswith("https://")
    return auth.AuthManager(
        local_users=users,
        oidc=oidc,
        bindings=bindings,
        anonymous_role=anonymous,
        session_ttl=env_int(env, "SESSION_TTL", 43200, minimum=60),
        cookie_secure=env_bool(env, "COOKIE_SECURE", secure_default),
    )


def build_store(config: Config):
    if config.storage_backend == "memory" or not config.ui_records_enabled:
        return storage.MemoryStore()
    if config.storage_backend == "kubernetes":
        st = storage.KubernetesStore(config.storage_configmap, config.storage_namespace, timeout=config.request_timeout)
    else:
        st = storage.FileStore(config.data_dir)
    st.check_writable()
    return st


# --------------------------------------------------------------------------- #
# Cloudflare + public IP
# --------------------------------------------------------------------------- #


class CloudflareError(Exception):
    pass


class Cloudflare:
    def __init__(self, token: str, timeout: int = 10):
        self.token = token
        self.timeout = timeout
        self._zone_ids: dict[str, str] = {}
        self._missing_zones: set[str] = set()

    def _request(self, method: str, path: str, query: dict | None = None, body: dict | None = None) -> dict:
        url = CF_API + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", f"cf-ddns/{VERSION}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode())
            except Exception:
                raise CloudflareError(f"{method} {path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CloudflareError(f"{method} {path}: {exc}") from None
        if not payload.get("success", False):
            errs = "; ".join(f"{e.get('code')}: {e.get('message')}" for e in payload.get("errors", [])) or "unknown error"
            raise CloudflareError(f"{method} {path}: {errs}")
        return payload

    def zone_id(self, zone: str) -> str | None:
        if zone in self._zone_ids:
            return self._zone_ids[zone]
        if zone in self._missing_zones:
            return None
        res = self._request("GET", "/zones", {"name": zone}).get("result") or []
        if not res:
            self._missing_zones.add(zone)
            return None
        self._zone_ids[zone] = res[0]["id"]
        return self._zone_ids[zone]

    def find_zone(self, name: str) -> tuple[str, str]:
        """Return (zone_name, zone_id) for a FQDN by trying each parent suffix."""
        labels = name.lstrip("*.").split(".")
        for i in range(len(labels) - 1):
            candidate = ".".join(labels[i:])
            zid = self.zone_id(candidate)
            if zid:
                return candidate, zid
        raise CloudflareError(f"no Cloudflare zone accessible with this token contains {name}")

    def get_records(self, zone_id: str, name: str, rtype: str) -> list[dict]:
        return self._request("GET", f"/zones/{zone_id}/dns_records", {"name": name, "type": rtype}).get("result") or []

    def create_record(self, zone_id: str, body: dict) -> dict:
        return self._request("POST", f"/zones/{zone_id}/dns_records", body=body)["result"]

    def update_record(self, zone_id: str, record_id: str, body: dict) -> dict:
        return self._request("PATCH", f"/zones/{zone_id}/dns_records/{record_id}", body=body)["result"]

    def delete_record(self, zone_id: str, record_id: str) -> None:
        self._request("DELETE", f"/zones/{zone_id}/dns_records/{record_id}")

    def list_zones(self) -> list[str]:
        zones, page = [], 1
        while True:
            payload = self._request("GET", "/zones", {"per_page": 50, "page": page, "status": "active"})
            for z in payload.get("result") or []:
                zones.append(z["name"])
                self._zone_ids.setdefault(z["name"], z["id"])
            info = payload.get("result_info") or {}
            if page >= int(info.get("total_pages") or 1) or page >= 100:
                return sorted(zones)
            page += 1

    def forget_zones(self) -> None:
        self._missing_zones.clear()


def fetch_public_ip(urls: list[str], version: int, timeout: int) -> str:
    errors = []
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"cf-ddns/{VERSION}"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read(4096).decode(errors="replace")
            m = re.search(r"^ip=(.+)$", text, re.MULTILINE)  # Cloudflare /cdn-cgi/trace format
            candidate = (m.group(1) if m else text).strip()
            ip = ipaddress.ip_address(candidate)
            if ip.version != version:
                raise ValueError(f"got IPv{ip.version} address")
            if not ip.is_global:
                raise ValueError(f"{ip} is not a public address")
            return str(ip)
        except Exception as exc:  # try the next provider
            errors.append(f"{url}: {exc}")
            log.debug("IPv%d lookup via %s failed: %s", version, url, exc)
    raise RuntimeError(f"could not determine public IPv{version} ({'; '.join(errors)})")


# --------------------------------------------------------------------------- #
# State + updater
# --------------------------------------------------------------------------- #


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class RecordState:
    name: str
    type: str
    zone: str | None
    proxied: bool
    ttl: int
    source: str = "env"
    enabled: bool = True
    proxied_setting: bool | None = None  # as configured (None = global default)
    ttl_setting: int | None = None
    status: str = "pending"  # pending | unchanged | updated | created | error | dry-run | disabled
    content: str | None = None
    message: str = ""
    last_checked: str | None = None
    last_changed: str | None = None
    meta: dict = field(default_factory=dict)  # created_by / updated_by etc. for UI records


@dataclass
class State:
    started_at: str = field(default_factory=now_iso)
    last_sync: str | None = None
    last_sync_ts: float = 0.0
    last_sync_duration: float = 0.0
    next_sync_ts: float = 0.0
    last_heartbeat: float = field(default_factory=time.time)
    syncing: bool = False
    sync_count: int = 0
    error_count: int = 0
    change_count: int = 0
    ip_change_count: int = 0
    last_success_ts: float = 0.0
    ips: dict = field(default_factory=dict)
    ip_errors: dict = field(default_factory=dict)
    records: dict = field(default_factory=dict)  # key "name|type" -> RecordState


class RingBufferHandler(logging.Handler):
    def __init__(self, capacity: int = 300):
        super().__init__()
        self.buffer: collections.deque = collections.deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buffer.append(
                {
                    "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
                    "level": record.levelname,
                    "message": record.getMessage(),
                }
            )
        except Exception:
            self.handleError(record)


class RecordError(Exception):
    """A request to change UI-managed records was rejected. `status` is the HTTP code."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


MANAGED_COMMENT = "managed by cf-ddns"


class Updater:
    def __init__(self, config: Config, cf: Cloudflare | None = None, store=None):
        self.config = config
        self.cf = cf or Cloudflare(config.api_token, config.request_timeout)
        self.store = store or storage.MemoryStore()
        self.state = State()
        self.lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self.edit_lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self._zones_cache: tuple[float, list[str]] = (0.0, [])
        self.ui_records: list[dict] = []
        if config.ui_records_enabled:
            self.ui_records = [r for r in self.store.load().get("records", []) if isinstance(r, dict) and r.get("name")]
        self._rebuild_state()

    # -- record sets ---------------------------------------------------------

    def _ui_spec(self, rec: dict) -> RecordSpec:
        return RecordSpec(
            name=rec["name"],
            zone=rec.get("zone") or None,
            proxied=rec.get("proxied"),
            ttl=rec.get("ttl"),
            source="ui",
            enabled=rec.get("enabled", True),
        )

    def all_specs(self) -> list[RecordSpec]:
        """Environment records followed by UI records (including disabled ones)."""
        env_names = {r.name for r in self.config.records}
        with self.lock:
            ui = [self._ui_spec(r) for r in self.ui_records if r["name"] not in env_names]
        return list(self.config.records) + ui

    def active_specs(self) -> list[RecordSpec]:
        return [s for s in self.all_specs() if s.enabled]

    def _rebuild_state(self) -> None:
        with self.lock:
            meta = {r["name"]: {k: r.get(k) for k in ("created_by", "created_at", "updated_by", "updated_at")} for r in self.ui_records}
            new = {}
            for spec in self.all_specs():
                for v in self.config.ip_versions:
                    rtype = "A" if v == 4 else "AAAA"
                    key = f"{spec.name}|{rtype}"
                    old = self.state.records.get(key)
                    rs = RecordState(
                        name=spec.name,
                        type=rtype,
                        zone=spec.zone or (old.zone if old else None),
                        proxied=self._proxied(spec),
                        ttl=self._ttl(spec),
                        source=spec.source,
                        enabled=spec.enabled,
                        proxied_setting=spec.proxied,
                        ttl_setting=spec.ttl,
                        meta=meta.get(spec.name, {}) if spec.source == "ui" else {},
                    )
                    if old and old.source == spec.source:
                        for f in ("status", "content", "message", "last_checked", "last_changed"):
                            setattr(rs, f, getattr(old, f))
                    if not spec.enabled:
                        rs.status, rs.message = "disabled", "disabled in the web UI"
                    elif rs.status == "disabled":
                        rs.status, rs.message = "pending", "waiting for next sync"
                    new[key] = rs
            self.state.records = new

    # -- UI record management -------------------------------------------------

    def _validate(self, data: dict, existing: dict | None = None) -> dict:
        if not isinstance(data, dict):
            raise RecordError("expected a JSON object")
        if existing is None:
            raw_name = str(data.get("name", "")).strip()
            raw_zone = str(data.get("zone") or "").strip()
            if not raw_name:
                raise RecordError("name is required")
            if ":" in raw_name:
                raise RecordError("name must not contain ':'")
            try:
                zone = normalise_zone(raw_zone, "zone") if raw_zone else None
                spec = parse_entry(raw_name, zone, "name")
            except ConfigError as exc:
                raise RecordError(str(exc)) from None
            rec = {"name": spec.name, "zone": zone}
        else:
            rec = {"name": existing["name"], "zone": existing.get("zone")}

        proxied = data.get("proxied", existing.get("proxied") if existing else None)
        if proxied not in (None, True, False):
            raise RecordError("proxied must be true, false or null (use the default)")
        ttl = data.get("ttl", existing.get("ttl") if existing else None)
        if ttl in ("", None):
            ttl = None
        else:
            try:
                ttl = int(ttl)
            except (TypeError, ValueError):
                raise RecordError("ttl must be a number") from None
            if ttl != 1 and not 30 <= ttl <= 86400:
                raise RecordError("ttl must be 1 (auto) or between 30 and 86400")
        enabled = data.get("enabled", existing.get("enabled", True) if existing else True)
        if not isinstance(enabled, bool):
            raise RecordError("enabled must be true or false")
        rec.update(proxied=proxied, ttl=ttl, enabled=enabled)
        return rec

    def _check_zone(self, rec: dict) -> None:
        """Make sure the token can reach the record's zone before saving it."""
        try:
            if rec["zone"]:
                if not self.cf.zone_id(rec["zone"]):
                    raise RecordError(f"zone {rec['zone']} is not accessible with this API token")
            else:
                zone, _ = self.cf.find_zone(rec["name"])
                rec["zone"] = zone
        except CloudflareError as exc:
            raise RecordError(str(exc)) from None

    def _persist(self, records: list[dict]) -> None:
        try:
            self.store.save({"version": 1, "records": records})
        except storage.StoreError as exc:
            raise RecordError(f"could not save: {exc}", 500) from None

    def _require_ui_records(self) -> None:
        if not self.config.ui_records_enabled:
            raise RecordError("managing records from the web UI is disabled (UI_RECORDS_ENABLED=false)", 403)

    def add_record(self, data: dict, user: str) -> dict:
        self._require_ui_records()
        rec = self._validate(data)
        with self.edit_lock:
            if any(r.name == rec["name"] for r in self.config.records):
                raise RecordError(f"{rec['name']} is defined in the environment and cannot be managed from the UI", 409)
            if any(r["name"] == rec["name"] for r in self.ui_records):
                raise RecordError(f"{rec['name']} already exists", 409)
            self.cf.forget_zones()
            self._check_zone(rec)
            rec.update(created_by=user, created_at=now_iso(), updated_by=user, updated_at=now_iso())
            records = self.ui_records + [rec]
            self._persist(records)
            with self.lock:
                self.ui_records = records
                self._rebuild_state()
        log.info(
            "audit: %s added record %s (zone %s, proxied=%s, ttl=%s, enabled=%s)", user, rec["name"], rec["zone"], rec["proxied"], rec["ttl"], rec["enabled"],
            extra=ev("audit", action="record_add", user=user, record=rec["name"], zone=rec["zone"]),
        )
        self.trigger()
        return rec

    def update_record(self, name: str, data: dict, user: str) -> dict:
        self._require_ui_records()
        with self.edit_lock:
            existing = next((r for r in self.ui_records if r["name"] == name), None)
            if existing is None:
                if any(r.name == name for r in self.config.records):
                    raise RecordError(f"{name} is defined in the environment and is read-only here", 409)
                raise RecordError(f"{name} not found", 404)
            rec = {**existing, **self._validate(data, existing), "updated_by": user, "updated_at": now_iso()}
            records = [rec if r["name"] == name else r for r in self.ui_records]
            self._persist(records)
            with self.lock:
                self.ui_records = records
                self._rebuild_state()
        changes = ", ".join(f"{k}={rec.get(k)}" for k in ("proxied", "ttl", "enabled") if existing.get(k) != rec.get(k))
        log.info("audit: %s updated record %s (%s)", user, name, changes or "no changes",
                 extra=ev("audit", action="record_update", user=user, record=name, zone=rec.get("zone"), changes=changes))
        self.trigger()
        return rec

    def delete_record(self, name: str, user: str, purge: bool = False) -> dict:
        self._require_ui_records()
        with self.edit_lock:
            existing = next((r for r in self.ui_records if r["name"] == name), None)
            if existing is None:
                if any(r.name == name for r in self.config.records):
                    raise RecordError(f"{name} is defined in the environment and is read-only here", 409)
                raise RecordError(f"{name} not found", 404)
            purged = self._purge(existing) if purge else 0
            records = [r for r in self.ui_records if r["name"] != name]
            self._persist(records)
            with self.lock:
                self.ui_records = records
                self._rebuild_state()
        log.info("audit: %s deleted record %s%s", user, name, f" and removed {purged} DNS record(s) from Cloudflare" if purge else "",
                 extra=ev("audit", action="record_delete", user=user, record=name, zone=existing.get("zone"), purged=purged))
        return {"deleted": name, "purged": purged}

    def _purge(self, rec: dict) -> int:
        """Delete the record from Cloudflare, but only entries cf-ddns plausibly owns."""
        try:
            if rec.get("zone"):
                zone_id = self.cf.zone_id(rec["zone"])
                if not zone_id:
                    raise RecordError(f"zone {rec['zone']} is not accessible", 502)
            else:
                _, zone_id = self.cf.find_zone(rec["name"])
            with self.lock:
                our_ips = set(self.state.ips.values())
            count = 0
            for v in self.config.ip_versions:
                rtype = "A" if v == 4 else "AAAA"
                for r in self.cf.get_records(zone_id, rec["name"], rtype):
                    if MANAGED_COMMENT in (r.get("comment") or "") or r.get("content") in our_ips:
                        if self.config.dry_run:
                            log.info("[dry-run] would delete %s %s (%s)", rtype, rec["name"], r.get("content"))
                        else:
                            self.cf.delete_record(zone_id, r["id"])
                        count += 1
                    else:
                        log.warning("not deleting %s %s -> %s: not created by cf-ddns", rtype, rec["name"], r.get("content"))
            return count
        except CloudflareError as exc:
            raise RecordError(f"could not delete from Cloudflare: {exc}", 502) from None

    def zones(self) -> list[str]:
        ts, zones = self._zones_cache
        if time.time() - ts < 300 and zones:
            return zones
        zones = self.cf.list_zones()
        self._zones_cache = (time.time(), zones)
        return zones

    # -- reconciliation -------------------------------------------------------

    def _proxied(self, spec: RecordSpec) -> bool:
        return self.config.proxied if spec.proxied is None else spec.proxied

    def _ttl(self, spec: RecordSpec) -> int:
        ttl = self.config.ttl if spec.ttl is None else spec.ttl
        return 1 if self._proxied(spec) else ttl  # proxied records are always "auto"

    def sync(self) -> bool:
        """Run one reconciliation pass. Returns True if everything succeeded."""
        if not self.sync_lock.acquire(blocking=False):
            log.info("sync already in progress, skipping")
            return True
        start = time.time()
        ok = True
        errors = 0
        changes_before = self.state.change_count
        specs: list[RecordSpec] = []
        try:
            with self.lock:
                self.state.syncing = True
            self.cf.forget_zones()  # retry zones that were missing last time

            ips: dict[int, str] = {}
            for v in self.config.ip_versions:
                urls = self.config.ipv4_urls if v == 4 else self.config.ipv6_urls
                try:
                    ips[v] = fetch_public_ip(urls, v, self.config.request_timeout)
                    with self.lock:
                        prev = self.state.ips.get(f"v{v}")
                        self.state.ips[f"v{v}"] = ips[v]
                        self.state.ip_errors.pop(f"v{v}", None)
                    if prev != ips[v]:
                        if prev:
                            with self.lock:
                                self.state.ip_change_count += 1
                        log.info("public IPv%d is %s", v, ips[v], extra=ev("ip_changed", ip_version=v, ip=ips[v], previous_ip=prev))
                except Exception as exc:
                    ok = False
                    log.error("%s", exc, extra=ev("ip_lookup_failed", ip_version=v, error=str(exc)))
                    with self.lock:
                        self.state.ip_errors[f"v{v}"] = str(exc)

            specs = self.active_specs()
            for spec in specs:
                for v in self.config.ip_versions:
                    rtype = "A" if v == 4 else "AAAA"
                    key = f"{spec.name}|{rtype}"
                    if v not in ips:
                        errors += 1
                        self._set(key, status="error", message=f"public IPv{v} unknown")
                        continue
                    try:
                        self._reconcile(spec, rtype, ips[v], key)
                    except Exception as exc:
                        ok = False
                        errors += 1
                        log.error("%s %s: %s", rtype, spec.name, exc, extra=ev("record_error", record=spec.name, type=rtype, zone=spec.zone, error=str(exc)))
                        self._set(key, status="error", message=str(exc))
        finally:
            with self.lock:
                self.state.syncing = False
                self.state.sync_count += 1
                if not ok:
                    self.state.error_count += 1
                self.state.last_sync = now_iso()
                self.state.last_sync_ts = time.time()
                self.state.last_sync_duration = round(time.time() - start, 2)
                if ok:
                    self.state.last_success_ts = time.time()
                changed = self.state.change_count - changes_before
            self.sync_lock.release()
        log.log(
            logging.INFO if ok else logging.WARNING,
            "sync %s: %d record(s), %d changed, %d error(s) in %.2fs",
            "complete" if ok else "finished with errors", len(specs), changed, errors, self.state.last_sync_duration,
            extra=ev("sync_complete", ok=ok, records=len(specs), changed=changed, errors=errors, duration_seconds=self.state.last_sync_duration),
        )
        return ok

    def _set(self, key: str, **kwargs) -> None:
        with self.lock:
            rs = self.state.records.get(key)
            if rs is None:  # record was removed from the UI while syncing
                return
            for k, v in kwargs.items():
                setattr(rs, k, v)
            rs.last_checked = now_iso()

    def _reconcile(self, spec: RecordSpec, rtype: str, ip: str, key: str) -> None:
        if spec.zone:
            zone, zone_id = spec.zone, self.cf.zone_id(spec.zone)
            if not zone_id:
                raise CloudflareError(f"zone {spec.zone} not found or not accessible with this token")
        else:
            zone, zone_id = self.cf.find_zone(spec.name)
        with self.lock:
            if key in self.state.records:
                self.state.records[key].zone = zone

        proxied, ttl = self._proxied(spec), self._ttl(spec)
        desired = {"type": rtype, "name": spec.name, "content": ip, "proxied": proxied, "ttl": ttl}
        existing = self.cf.get_records(zone_id, spec.name, rtype)
        if len(existing) > 1:
            log.warning("%s %s has %d records; only the first is managed", rtype, spec.name, len(existing))

        if not existing:
            if self.config.dry_run:
                log.info("[dry-run] would create %s %s -> %s", rtype, spec.name, ip)
                self._set(key, status="dry-run", message=f"would create -> {ip}")
                return
            self.cf.create_record(zone_id, {**desired, "comment": MANAGED_COMMENT})
            log.info("created %s %s -> %s", rtype, spec.name, ip, extra=ev("record_created", record=spec.name, type=rtype, zone=zone, ip=ip, proxied=proxied))
            self._changed(key, ip, "created")
            return

        rec = existing[0]
        drift = []
        if rec.get("content") != ip:
            drift.append(f"content {rec.get('content')} -> {ip}")
        if bool(rec.get("proxied")) != proxied:
            drift.append(f"proxied {rec.get('proxied')} -> {proxied}")
        if not proxied and rec.get("ttl") != ttl:
            drift.append(f"ttl {rec.get('ttl')} -> {ttl}")

        if not drift:
            log.debug("%s %s unchanged (%s)", rtype, spec.name, ip)
            self._set(key, status="unchanged", content=ip, message="up to date")
            return
        if self.config.dry_run:
            log.info("[dry-run] would update %s %s: %s", rtype, spec.name, ", ".join(drift))
            self._set(key, status="dry-run", content=rec.get("content"), message="would update: " + ", ".join(drift))
            return
        self.cf.update_record(zone_id, rec["id"], {"content": ip, "proxied": proxied, "ttl": ttl})
        log.info("updated %s %s: %s", rtype, spec.name, ", ".join(drift),
                 extra=ev("record_updated", record=spec.name, type=rtype, zone=zone, ip=ip, previous_ip=rec.get("content"), proxied=proxied, changes=", ".join(drift)))
        self._changed(key, ip, "updated", ", ".join(drift))

    def _changed(self, key: str, ip: str, status: str, message: str = "") -> None:
        with self.lock:
            self.state.change_count += 1
        self._set(key, status=status, content=ip, message=message or status, last_changed=now_iso())

    def trigger(self) -> None:
        self.wake.set()

    def run_forever(self) -> None:
        while not self.stop.is_set():
            with self.lock:
                self.state.last_heartbeat = time.time()
            try:
                self.sync()
            except Exception:  # never let the loop die
                log.exception("unexpected error during sync", extra=ev("sync_crashed"))
            with self.lock:
                self.state.next_sync_ts = time.time() + self.config.interval
                self.state.last_heartbeat = time.time()
            self.wake.wait(self.config.interval)
            self.wake.clear()

    def snapshot(self) -> dict:
        with self.lock:
            s = self.state
            return {
                "version": VERSION,
                "started_at": s.started_at,
                "last_sync": s.last_sync,
                "last_sync_duration": s.last_sync_duration,
                "next_sync": (
                    datetime.fromtimestamp(s.next_sync_ts, timezone.utc).isoformat(timespec="seconds")
                    if s.next_sync_ts
                    else None
                ),
                "syncing": s.syncing,
                "sync_count": s.sync_count,
                "error_count": s.error_count,
                "change_count": s.change_count,
                "ip_change_count": s.ip_change_count,
                "last_sync_ts": s.last_sync_ts,
                "last_success_ts": s.last_success_ts,
                "ips": dict(s.ips),
                "ip_errors": dict(s.ip_errors),
                "config": {
                    "interval": self.config.interval,
                    "ip_versions": self.config.ip_versions,
                    "proxied_default": self.config.proxied,
                    "ttl_default": self.config.ttl,
                    "dry_run": self.config.dry_run,
                    "ui_records_enabled": self.config.ui_records_enabled,
                    "storage": self.store.describe(),
                    "storage_persistent": self.store.persistent,
                },
                "records": [
                    {**vars(r), "meta": dict(r.meta)}
                    for r in sorted(s.records.values(), key=lambda r: (r.zone or "", r.name.lstrip("*."), r.name, r.type))
                ],
            }

    def healthy(self) -> bool:
        with self.lock:
            # The loop thread updates the heartbeat at least every `interval`.
            return time.time() - self.state.last_heartbeat < self.config.interval * 2 + 120

    def ready(self) -> bool:
        with self.lock:
            return self.state.sync_count > 0


# --------------------------------------------------------------------------- #
# HTTP server (health, metrics, optional web UI)
# --------------------------------------------------------------------------- #


def prom_escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_metrics(snap: dict) -> str:
    def metric(name, mtype, help_text, samples):
        out = [f"# HELP {name} {help_text}", f"# TYPE {name} {mtype}"]
        for labels, value in samples:
            lbl = ",".join(f'{k}="{prom_escape(str(v))}"' for k, v in labels.items())
            out.append(f"{name}{{{lbl}}} {value}" if lbl else f"{name} {value}")
        return out

    records = snap["records"]
    by_status = collections.Counter((r["source"], r["status"]) for r in records)
    lines = []
    lines += metric("cfddns_info", "gauge", "Build information.", [({"version": VERSION}, 1)])
    lines += metric("cfddns_syncs_total", "counter", "Number of sync passes.", [({}, snap["sync_count"])])
    lines += metric("cfddns_sync_failures_total", "counter", "Number of sync passes with at least one error.", [({}, snap["error_count"])])
    lines += metric("cfddns_record_changes_total", "counter", "Number of DNS records created or updated.", [({}, snap["change_count"])])
    lines += metric("cfddns_ip_changes_total", "counter", "Number of times the public IP changed.", [({}, snap["ip_change_count"])])
    lines += metric("cfddns_last_sync_timestamp_seconds", "gauge", "Unix time of the last sync pass.", [({}, round(snap["last_sync_ts"], 3))])
    lines += metric(
        "cfddns_last_success_timestamp_seconds", "gauge", "Unix time of the last sync pass without errors.", [({}, round(snap["last_success_ts"], 3))]
    )
    lines += metric("cfddns_last_sync_duration_seconds", "gauge", "Duration of the last sync pass.", [({}, snap["last_sync_duration"])])
    lines += metric("cfddns_sync_interval_seconds", "gauge", "Configured sync interval.", [({}, snap["config"]["interval"])])
    lines += metric(
        "cfddns_public_ip_info", "gauge", "Currently detected public IP address.", [({"version": k[1:], "ip": v}, 1) for k, v in sorted(snap["ips"].items())]
    )
    lines += metric(
        "cfddns_public_ip_lookup_ok",
        "gauge",
        "1 if the last public IP lookup succeeded.",
        [({"version": str(v)}, 0 if f"v{v}" in snap["ip_errors"] else 1) for v in snap["config"]["ip_versions"]],
    )
    lines += metric(
        "cfddns_records",
        "gauge",
        "Number of managed records by source and status.",
        [({"source": src, "status": st}, n) for (src, st), n in sorted(by_status.items())],
    )
    lines += metric(
        "cfddns_record_ok",
        "gauge",
        "1 if the record was reconciled successfully on the last pass (disabled records are omitted).",
        [
            ({"name": r["name"], "type": r["type"], "zone": r["zone"] or "", "source": r["source"]}, 0 if r["status"] in ("error", "pending") else 1)
            for r in records
            if r["enabled"]
        ],
    )
    lines += metric(
        "cfddns_logins_total",
        "counter",
        "Web UI sign-in attempts.",
        [({"method": m, "result": res}, COUNTERS[f"login_{res}_{m}"]) for m in ("local", "oidc") for res in ("ok", "failed")],
    )
    return "\n".join(lines) + "\n"


def safe_next(target: str | None) -> str:
    """Only allow local, absolute paths as post-login redirect targets."""
    if not target or not target.startswith("/") or target.startswith("//") or target.startswith("/\\"):
        return "/"
    if target.startswith("/auth/"):
        return "/"
    return target


def make_handler(updater: Updater, logbuf: RingBufferHandler):
    cfg = updater.config
    am = cfg.auth or auth.AuthManager(auth.LocalUsers(), None, auth.RoleBindings(), "operator")
    max_body = 64 * 1024
    record_path = re.compile(r"^/api/records/([^/]+)$")

    class Handler(BaseHTTPRequestHandler):
        server_version = f"cf-ddns/{VERSION}"
        sys_version = ""

        def log_message(self, fmt, *args):  # route access logs through logging at DEBUG
            log.debug("http %s - %s", self.address_string(), fmt % args)

        # -- response helpers ------------------------------------------------

        def _send(self, code: int, body: bytes | str, ctype: str = "text/plain; charset=utf-8", extra=None):
            if isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype.startswith("text/html"):
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                    "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
                )
            for k, v in extra if isinstance(extra, list) else (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj, extra=None) -> None:
            self._send(code, json.dumps(obj, indent=2), "application/json", extra)

        def _html(self, code: int, html: str, extra=None) -> None:
            self._send(code, html, "text/html; charset=utf-8", extra)

        def _redirect(self, location: str, cookies: list[str] | None = None) -> None:
            headers = [("Location", location)] + [("Set-Cookie", c) for c in cookies or []]
            self._send(303, "", extra=headers)

        def _message(self, code: int, heading: str, message: str, link=("/", "Back")) -> None:
            self._html(code, webui.render_message(cfg.webui_title, heading, message, *link))

        # -- request helpers -------------------------------------------------

        @property
        def _path(self) -> str:
            return urllib.parse.urlsplit(self.path).path

        @property
        def _query(self) -> dict:
            return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}

        def _cookies(self) -> dict:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except Exception:
                return {}
            return {k: m.value for k, m in jar.items()}

        def _body(self) -> bytes | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > max_body:
                self._json(413, {"error": "request body too large"})
                return None
            return self.rfile.read(length) if length else b""

        def _json_body(self):
            raw = self._body()
            if raw is None:
                return None
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                self._json(400, {"error": "invalid JSON"})
                return None

        def _principal(self) -> auth.Principal | None:
            return am.principal(self._cookies(), self.headers.get("Authorization"))

        def _require(self, permission: str, html: bool = False) -> auth.Principal | None:
            p = self._principal()
            if p is None:
                if html:
                    self._redirect("/auth/login?next=" + urllib.parse.quote(safe_next(self.path)))
                else:
                    self._json(401, {"error": "authentication required", "login": "/auth/login"})
                return None
            if not p.can(permission):
                need = auth.PERMISSIONS[permission]
                msg = f"{p.username} has role '{p.role}'; this needs '{need}'"
                if html:
                    self._message(403, "Access denied", msg, ("/auth/logout", "Sign out"))
                else:
                    self._json(403, {"error": "forbidden", "detail": msg})
                return None
            return p

        def _csrf_ok(self) -> bool:
            # Browsers cannot send custom headers cross-site without a CORS preflight,
            # which we never approve, so this blocks cross-site form/fetch submissions.
            if self.headers.get("X-Requested-With") == "cf-ddns":
                return True
            self._json(403, {"error": "missing header X-Requested-With: cf-ddns"})
            return False

        # -- routing ---------------------------------------------------------

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = self._path
            if path in ("/healthz", "/livez"):
                ok = updater.healthy()
                return self._send(200 if ok else 503, "ok\n" if ok else "sync loop stalled\n")
            if path == "/readyz":
                ok = updater.ready()
                return self._send(200 if ok else 503, "ready\n" if ok else "waiting for first sync\n")
            if path == "/metrics":
                return self._send(200, render_metrics(updater.snapshot()), "text/plain; version=0.0.4; charset=utf-8")
            if not cfg.webui_enabled:
                return self._send(404, "not found (web UI disabled; set WEBUI_ENABLED=true)\n")

            if path == "/auth/login":
                return self._login_page()
            if path == "/auth/oidc":
                return self._oidc_start()
            if path == "/auth/callback":
                return self._oidc_callback()
            if path == "/auth/logout":
                return self._logout()
            if path in ("/", "/index.html"):
                if self._require("view", html=True):
                    self._html(200, webui.render_index(cfg.webui_title))
                return
            if path == "/api/me":
                p = self._principal()
                if p is None:
                    return self._json(401, {"error": "authentication required", "login": "/auth/login"})
                return self._json(200, self._me(p))
            if path == "/api/status":
                if self._require("view"):
                    self._json(200, updater.snapshot())
                return
            if path == "/api/logs":
                if self._require("view"):
                    self._json(200, list(logbuf.buffer))
                return
            if path == "/api/records":
                if self._require("view"):
                    self._json(200, updater.snapshot()["records"])
                return
            if path == "/api/zones":
                if self._require("manage"):
                    try:
                        self._json(200, {"zones": updater.zones()})
                    except CloudflareError as exc:
                        self._json(200, {"zones": [], "error": str(exc)})
                return
            return self._send(404, "not found\n")

        def do_POST(self):
            path = self._path
            if not cfg.webui_enabled:
                return self._send(404, "not found\n")
            if path == "/auth/login":
                return self._login_submit()
            if path == "/auth/logout":
                return self._logout()
            if not path.startswith("/api/"):
                return self._send(404, "not found\n")
            if path == "/api/sync":
                p = self._require("sync")
                if p and self._csrf_ok():
                    log.info("manual sync requested by %s", p.username, extra=ev("audit", action="sync", user=p.username))
                    updater.trigger()
                    self._json(202, {"accepted": True})
                return
            if path == "/api/records":
                p = self._require("manage")
                if not p or not self._csrf_ok():
                    return
                data = self._json_body()
                if data is None:
                    return
                try:
                    self._json(201, updater.add_record(data, p.username))
                except RecordError as exc:
                    self._json(exc.status, {"error": str(exc)})
                return
            return self._send(404, "not found\n")

        def do_PUT(self):
            m = record_path.match(self._path)
            if not cfg.webui_enabled or not m:
                return self._send(404, "not found\n")
            p = self._require("manage")
            if not p or not self._csrf_ok():
                return
            data = self._json_body()
            if data is None:
                return
            try:
                self._json(200, updater.update_record(urllib.parse.unquote(m.group(1)).lower(), data, p.username))
            except RecordError as exc:
                self._json(exc.status, {"error": str(exc)})

        def do_DELETE(self):
            m = record_path.match(self._path)
            if not cfg.webui_enabled or not m:
                return self._send(404, "not found\n")
            p = self._require("manage")
            if not p or not self._csrf_ok():
                return
            purge = self._query.get("purge", "").lower() in ("1", "true", "yes")
            try:
                self._json(200, updater.delete_record(urllib.parse.unquote(m.group(1)).lower(), p.username, purge))
            except RecordError as exc:
                self._json(exc.status, {"error": str(exc)})

        # -- auth endpoints --------------------------------------------------

        def _me(self, p: auth.Principal) -> dict:
            notice = ""
            if p.method == "anonymous" and not am.configured and not p.can("manage") and cfg.ui_records_enabled:
                notice = (
                    "Sign-in is not configured, so records are read-only. Configure WEBUI_USERS or OIDC "
                    "to manage records here (or set ANONYMOUS_ROLE=admin on a trusted network)."
                )
            return {
                **p.public(),
                "can_logout": p.method in ("local", "oidc"),
                "auth": {"configured": am.configured, "local": bool(am.local_users), "oidc": am.oidc is not None},
                "notice": notice,
            }

        def _login_page(self):
            q = self._query
            nxt = safe_next(q.get("next"))
            if not am.configured:
                return self._redirect(nxt)
            if am.sessions.get(self._cookies().get(am.SESSION_COOKIE)):
                return self._redirect(nxt)
            if am.oidc and not am.local_users and not q.get("error") and not q.get("logged_out"):
                return self._redirect("/auth/oidc?next=" + urllib.parse.quote(nxt))
            self._html(
                401 if q.get("error") else 200,
                webui.render_login(
                    cfg.webui_title,
                    error=q.get("error", ""),
                    next_url=nxt,
                    local=bool(am.local_users),
                    oidc_name=am.oidc.provider_name if am.oidc else "",
                    logged_out=bool(q.get("logged_out")),
                ),
            )

        def _login_submit(self):
            raw = self._body()
            if raw is None:
                return
            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode(errors="replace")).items()}
            nxt = safe_next(form.get("next"))
            username, password = form.get("username", "").strip(), form.get("password", "")
            back = "/auth/login?next=" + urllib.parse.quote(nxt) + "&error="
            if not am.local_users:
                return self._redirect(back + urllib.parse.quote("Password sign-in is not enabled"))
            key = "user:" + username.lower()
            if am.throttle.blocked(key):
                COUNTERS["login_failed_local"] += 1
                log.warning("login throttled for %r from %s", username, self.address_string(), extra=ev("login_throttled", user=username, method="local"))
                return self._redirect(back + urllib.parse.quote("Too many failed attempts; try again in a few minutes"))
            role = am.local_users.authenticate(username, password)
            if not role or role == "none":
                am.throttle.fail(key)
                COUNTERS["login_failed_local"] += 1
                log.warning("failed login for %r from %s", username, self.address_string(), extra=ev("login_failed", user=username, method="local"))
                return self._redirect(back + urllib.parse.quote("Invalid username or password"))
            am.throttle.reset(key)
            sid = am.sessions.create(auth.Principal(username=username, role=role, method="local"))
            COUNTERS["login_ok_local"] += 1
            log.info("audit: %s signed in (local, role %s)", username, role, extra=ev("audit", action="login", user=username, method="local", role=role))
            self._redirect(nxt, [am.cookie(am.SESSION_COOKIE, sid, am.sessions.ttl)])

        def _oidc_start(self):
            if not am.oidc:
                return self._send(404, "not found\n")
            try:
                url, state = am.oidc.authorization_url(safe_next(self._query.get("next")))
            except auth.OIDCError as exc:
                log.error("OIDC: %s", exc)
                return self._message(502, "Sign-in unavailable", f"Could not reach the identity provider: {exc}", ("/auth/login?logged_out=1", "Back"))
            self._redirect(url, [am.cookie(am.STATE_COOKIE, state, auth.OIDCClient.STATE_TTL, path="/auth")])

        def _oidc_callback(self):
            if not am.oidc:
                return self._send(404, "not found\n")
            clear_state = am.cookie(am.STATE_COOKIE, "", 0, path="/auth")
            try:
                claims, id_token, return_to = am.oidc.handle_callback(self._query, self._cookies().get(am.STATE_COOKIE))
                p = am.oidc.principal_from_claims(claims, am.bindings, id_token)
            except auth.OIDCError as exc:
                COUNTERS["login_failed_oidc"] += 1
                log.warning("OIDC sign-in failed: %s", exc, extra=ev("login_failed", method="oidc", error=str(exc)))
                return self._redirect("/auth/login?logged_out=1&error=" + urllib.parse.quote(f"Sign-in failed: {exc}"), [clear_state])
            if p.role == "none":
                COUNTERS["login_failed_oidc"] += 1
                log.warning("audit: %s signed in via OIDC but has no role (groups: %s)", p.username, ", ".join(p.groups) or "none",
                            extra=ev("login_denied", user=p.username, method="oidc", groups=list(p.groups)))
                return self._html(
                    403,
                    webui.render_message(
                        cfg.webui_title,
                        "No access",
                        f"You are signed in as {p.username}, but no role is assigned to you. "
                        "Ask an administrator to add you to RBAC_BINDINGS.",
                        "/auth/login?logged_out=1",
                        "Back to sign in",
                    ),
                    [("Set-Cookie", clear_state)],
                )
            sid = am.sessions.create(p)
            COUNTERS["login_ok_oidc"] += 1
            log.info("audit: %s signed in (oidc, role %s)", p.username, p.role, extra=ev("audit", action="login", user=p.username, method="oidc", role=p.role))
            self._redirect(safe_next(return_to), [clear_state, am.cookie(am.SESSION_COOKIE, sid, am.sessions.ttl)])

        def _logout(self):
            p = am.sessions.delete(self._cookies().get(am.SESSION_COOKIE))
            cookies = [am.cookie(am.SESSION_COOKIE, "", 0)]
            if p:
                log.info("audit: %s signed out", p.username)
            target = "/auth/login?logged_out=1" if am.configured else "/"
            if p and p.method == "oidc" and am.oidc and cfg.public_url:
                url = am.oidc.logout_url(p.id_token, cfg.public_url + "/auth/login?logged_out=1")
                if url:
                    target = url
            self._redirect(target, cookies)

    return Handler


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def hash_password_cli() -> int:
    import getpass

    pw = sys.stdin.readline().rstrip("\n") if not sys.stdin.isatty() else getpass.getpass("Password: ")
    if not pw:
        print("empty password", file=sys.stderr)
        return 1
    if sys.stdin.isatty() and getpass.getpass("Repeat: ") != pw:
        print("passwords do not match", file=sys.stderr)
        return 1
    print(auth.hash_password(pw))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hash-password"]:
        return hash_password_cli()
    if argv[:1] in (["-h"], ["--help"]):
        print("usage: cf_ddns.py [hash-password]\nConfiguration is read from environment variables; see README.md.")
        return 0

    logbuf = RingBufferHandler()
    stream = logging.StreamHandler(sys.stdout)
    log_format = os.environ.get("LOG_FORMAT", "text").strip().strip("\"'").lower()
    if log_format == "json":
        stream.setFormatter(JsonFormatter())
    else:
        stream.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%S%z"))
    root = logging.getLogger()
    root.addHandler(stream)
    root.addHandler(logbuf)
    root.setLevel(logging.INFO)

    try:
        config = Config.from_env()
    except ConfigError as exc:
        log.error("configuration error: %s", exc, extra=ev("config_error", error=str(exc)))
        return 2
    root.setLevel(config.log_level)

    try:
        st = build_store(config)
    except storage.StoreError as exc:
        log.error("storage backend %s unavailable (%s); UI-managed records will NOT be persisted", config.storage_backend, exc,
                  extra=ev("storage_error", backend=config.storage_backend, error=str(exc)))
        st = storage.MemoryStore()

    am = config.auth
    log.info(
        "cf-ddns %s starting: %d env record(s), IPv%s, interval %ss%s, web UI %s",
        VERSION,
        len(config.records),
        "+IPv".join(str(v) for v in config.ip_versions),
        config.interval,
        " (DRY RUN)" if config.dry_run else "",
        "enabled" if config.webui_enabled else "disabled",
    )
    for spec in config.records:
        log.info("  managing %s%s", spec.name, f" (zone {spec.zone})" if spec.zone else "")

    try:
        updater = Updater(config, store=st)
    except storage.StoreError as exc:
        log.error("cannot load UI-managed records from %s: %s", st.describe(), exc)
        return 2
    ui = [s for s in updater.all_specs() if s.source == "ui"]
    if ui:
        log.info("  + %d record(s) managed from the web UI (%s)", len(ui), st.describe())

    if config.webui_enabled:
        methods = [m for m, on in (("local users", bool(am.local_users)), ("OIDC", am.oidc is not None)) if on]
        log.info(
            "web UI sign-in: %s; anonymous role: %s; record editing: %s (storage: %s)",
            ", ".join(methods) or "none",
            am.anonymous_role,
            "on" if config.ui_records_enabled else "off",
            st.describe(),
        )
        if am.anonymous_role == "admin":
            log.warning("ANONYMOUS_ROLE=admin: anyone who can reach the web UI can change DNS records")
        if am.oidc and not am.bindings.bindings and am.bindings.default_role == "none":
            log.warning("OIDC is enabled but RBAC_BINDINGS is empty and RBAC_DEFAULT_ROLE=none: nobody can sign in via OIDC")

    if config.run_once:
        return 0 if updater.sync() else 1

    def shutdown(signum, _frame):
        log.info("received signal %d, shutting down", signum)
        updater.stop.set()
        updater.wake.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    server = None
    if config.http_enabled or config.webui_enabled:
        server = ThreadingHTTPServer((config.http_host, config.http_port), make_handler(updater, logbuf))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
        log.info("HTTP server listening on %s:%d", config.http_host, config.http_port)

    updater.run_forever()
    if server:
        server.shutdown()
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
