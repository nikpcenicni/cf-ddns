---
title: Configuration
nav_order: 4
---

# Configuration
{: .no_toc }

All settings come from environment variables. A setting that ends in `_FILE` can be read from a file instead (useful for Docker or Kubernetes secrets). Values wrapped in one pair of matching quotes are unquoted, so the same `.env` file works with shell tools and `docker --env-file`.

1. TOC
{:toc}

## Records

You can configure records in three formats. They can be mixed: all entries are merged and duplicates removed. When the same name appears more than once, the most specific options win.

### `DOMAINS`: zones and their subdomains

```sh
DOMAINS="example.com=@,www,*;example.org=home,vpn"
```

- Separate zones with `;` or a new line. Separate subdomains with `,` or spaces.
- `@` is the zone apex and `*` is the wildcard. A zone with no `=…` part means just its apex.
- Subdomains are relative to the zone: `home` in `example.org` becomes `home.example.org`.

In a Kubernetes ConfigMap, the multi-line form is easiest to read:

```yaml
DOMAINS: |
  example.com=@,www,*:proxied
  example.org=home,vpn:dns-only
  example.net
```

### `RECORDS`: full names

```sh
RECORDS="home.example.com,nas.example.org,*.lab.example.net"
```

The zone is found automatically. cf-ddns tries each parent domain until one is a Cloudflare zone the token can reach, so `*.lab.example.net` resolves to `lab.example.net` or `example.net`.

If you also set `ZONE=example.com`, `RECORDS` entries may be relative to it (`www`, `@`). This keeps older single-zone `.env` files working unchanged.

### `DOMAIN_<N>`: one variable per zone

```sh
DOMAIN_1=example.com
DOMAIN_1_SUBDOMAINS=@,www,*
DOMAIN_1_PROXIED=true      # optional: default proxy setting for this zone
DOMAIN_1_TTL=300           # optional: default TTL for this zone
DOMAIN_2=example.org
DOMAIN_2_SUBDOMAINS=home,vpn
```

This format suits Helm values, Argo CD parameter overrides, `kubectl set env` and `.env` files, because it avoids multi-line values and `;`. Numbers don't have to be consecutive.

### Per-record options

Any entry in any format can take options, separated by `:`:

| Option | Effect |
|---|---|
| `:proxied` | proxy through Cloudflare (orange cloud) |
| `:dns-only` | DNS only (grey cloud) |
| `:ttl=<seconds>` | `1` (auto) or 30–86400. Ignored for proxied records, which Cloudflare always sets to auto. |

```sh
DOMAINS="example.com=@:proxied,www:proxied,vpn:dns-only:ttl=120"
RECORDS="git.example.org:proxied"
```

### Records from the web UI

When the [web UI](web-ui) is on, admins can add records there as well. Those are stored separately (see `STORAGE_BACKEND`) and appear with a **UI** badge. Records defined in the environment are always read-only in the UI. With the web UI enabled, you can even start with no environment records at all.

## Reference

### Cloudflare and updates

| Variable | Default | Description |
|---|---|---|
| `CF_API_TOKEN` | **required** | Cloudflare API token with *Zone:Read* and *DNS:Edit* (`CF_API_TOKEN_FILE` also works) |
| `IP_VERSIONS` | `4` | `4`, `6` or `4,6`: manage A records, AAAA records, or both |
| `PROXIED` | `false` | Default proxy setting |
| `TTL` | `1` | Default TTL; `1` means automatic |
| `INTERVAL` | `300` | Seconds between syncs (minimum 30) |
| `DRY_RUN` | `false` | Log what would change without touching DNS |
| `RUN_ONCE` | `false` | Sync once and exit (`0` on success, `1` on any error) |
| `IPV4_URLS` | ipify, icanhazip, Cloudflare trace | IPv4 lookup services, tried in order. `IP_URL` is also accepted. |
| `IPV6_URLS` | ipify, icanhazip, Cloudflare trace | IPv6 lookup services, tried in order |
| `REQUEST_TIMEOUT` | `10` | HTTP timeout in seconds |

A lookup service may return a bare IP or Cloudflare's `/cdn-cgi/trace` format. Private and non-global addresses are rejected.

### Logging

| Variable | Default | Description |
|---|---|---|
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `LOG_FORMAT` | `text` | `text`, or `json` for one JSON object per line (Loki, Elasticsearch…). The Kubernetes base sets `json`. See [Monitoring](monitoring#logs). |

### HTTP server and web UI

| Variable | Default | Description |
|---|---|---|
| `HTTP_ENABLED` | `true` | Serve `/healthz`, `/readyz`, `/metrics` |
| `HTTP_HOST` / `HTTP_PORT` | `0.0.0.0` / `8080` | Address the server listens on |
| `WEBUI_ENABLED` | `false` | Serve the web UI and JSON API |
| `WEBUI_TITLE` | `Cloudflare DDNS` | Page title |
| `UI_RECORDS_ENABLED` | `true` | Allow admins to add, edit and remove records in the UI |
| `STORAGE_BACKEND` | `file` | Where UI records are kept: `file`, `kubernetes` (a ConfigMap) or `memory` (not saved) |
| `DATA_DIR` | `/data` | Directory for `records.json` when `STORAGE_BACKEND=file` |
| `STORAGE_CONFIGMAP` | `cf-ddns-state` | ConfigMap name when `STORAGE_BACKEND=kubernetes` |
| `STORAGE_NAMESPACE` | the pod's namespace | Namespace of that ConfigMap |

If the storage backend can't be reached at startup, cf-ddns logs an error and keeps UI records in memory only. The UI shows a warning when that happens.

### Sign-in and roles

See [Authentication](authentication) for details and provider examples.

| Variable | Default | Description |
|---|---|---|
| `WEBUI_USERS` | – | Local users, `user:password[:role]`, comma or newline separated. Passwords may be PBKDF2 hashes. Also `WEBUI_USERS_FILE`. |
| `WEBUI_USERNAME` / `WEBUI_PASSWORD` | – | A single local user (older style); its role comes from `WEBUI_ROLE` (default `admin`) |
| `PUBLIC_URL` | – | External URL of the UI, e.g. `https://ddns.example.com`. Required for OIDC; makes cookies `Secure` when it starts with `https://`. |
| `OIDC_ISSUER` | – | Issuer URL. Setting it turns on OIDC. |
| `OIDC_CLIENT_ID` | – | Client ID |
| `OIDC_CLIENT_SECRET` | – | Client secret; leave it empty for public clients (PKCE is always used). Also `OIDC_CLIENT_SECRET_FILE`. |
| `OIDC_SCOPES` | `openid profile email` | Add `groups` (or your provider's equivalent) to get group claims |
| `OIDC_GROUPS_CLAIM` | `groups` | Claim that holds group names (for example `roles` for Entra ID app roles) |
| `OIDC_USERNAME_CLAIM` | `preferred_username` | Claim used as the user name. Falls back to `email`, then `sub`. |
| `OIDC_PROVIDER_NAME` | `SSO` | Label on the sign-in button |
| `OIDC_REDIRECT_URL` | `$PUBLIC_URL/auth/callback` | Override the redirect URL |
| `RBAC_BINDINGS` | – | Role bindings, e.g. `group:ddns-admins=admin, email:me@example.com=admin, *=viewer` |
| `RBAC_DEFAULT_ROLE` | `none` | Role for signed-in OIDC users who match no binding |
| `ANONYMOUS_ROLE` | `operator` without sign-in configured, else `none` | Role for visitors who are not signed in |
| `SESSION_TTL` | `43200` | Session lifetime in seconds (12 h) |
| `COOKIE_SECURE` | `true` if `PUBLIC_URL` is https | Mark the session cookie `Secure` |

## Examples

**Home lab, a few hosts, no UI:**

```sh
CF_API_TOKEN=…
RECORDS=home.example.com,vpn.example.com
```

**Several zones, dual-stack, proxied web, grey-cloud VPN:**

```sh
DOMAIN_1=example.com
DOMAIN_1_SUBDOMAINS=@,www,*
DOMAIN_1_PROXIED=true
DOMAIN_2=example.org
DOMAIN_2_SUBDOMAINS=vpn:dns-only,home
IP_VERSIONS=4,6
```

**Everything managed from the UI, with SSO:**

```sh
WEBUI_ENABLED=true
PUBLIC_URL=https://ddns.example.com
OIDC_ISSUER=https://auth.example.com/realms/home
OIDC_CLIENT_ID=cf-ddns
OIDC_CLIENT_SECRET=…
OIDC_SCOPES=openid profile email groups
RBAC_BINDINGS=group:ddns-admins=admin,*=viewer
```
