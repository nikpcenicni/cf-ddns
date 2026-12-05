---
title: Troubleshooting
nav_order: 9
---

# Troubleshooting

Start with the logs (`docker logs cf-ddns`, `kubectl -n cf-ddns logs deploy/cf-ddns`). Set `LOG_LEVEL=DEBUG` to see every IP lookup and request.

### `configuration error: …` and the container exits

The message names the variable at fault. Common causes:

- `CF_API_TOKEN` is missing.
- `no records configured`: set `RECORDS`, `DOMAINS` or `DOMAIN_<N>`, or turn the web UI on.
- `'www' is not a fully-qualified name`: in `RECORDS`, use full names, or set `ZONE`.
- `OIDC needs PUBLIC_URL`: set `PUBLIC_URL` to the address users open in their browser.

### `no Cloudflare zone accessible with this token contains …`

Either the token can't see the zone, or the name is wrong. Check that the token has **Zone → Zone → Read** and **Zone → DNS → Edit**, and that *Zone Resources* includes that zone. Zones the token can't reach are retried on every sync, so the record recovers on its own once you fix the token.

### `could not determine public IPv6`

The host or cluster has no IPv6 route to the internet. Use `IP_VERSIONS=4`, or enable IPv6 egress. On Kubernetes, pods often have no IPv6 egress even when the node does.

### The IP shown is wrong (for example a VPN or proxy address)

cf-ddns reports the address its HTTPS requests leave from. If the container's traffic goes out through a VPN or proxy, point `IPV4_URLS` at a service that is reached directly, or route the container differently. `HTTPS_PROXY` is honoured when it is set.

### Records keep showing `updated` every sync

Something else is changing the same record: another DDNS client, or a second cf-ddns replica. Keep `replicas: 1` and the `Recreate` strategy. Also check that no other tool manages that name.

### Web UI: "Access denied" / "No access"

- **Local user:** the role in `WEBUI_USERS` is too low for that action.
- **OIDC user:** no `RBAC_BINDINGS` entry matched. The log line `signed in via OIDC but has no role (groups: …)` shows the groups cf-ddns received. If that list is empty, your provider isn't sending a groups claim: add the `groups` scope or mapper, or set `OIDC_GROUPS_CLAIM`.

### OIDC: "login state does not match this browser"

The callback reached cf-ddns without the short-lived `cfddns_oidc_state` cookie. Usual causes:

- `PUBLIC_URL` uses a different hostname than the one in the browser.
- The sign-in took longer than 10 minutes.
- Over plain HTTP, `COOKIE_SECURE=true` was forced.

### UI records disappear after a restart

The log says `storage backend … unavailable` at startup. With `STORAGE_BACKEND=kubernetes`, make sure the `Role`/`RoleBinding` exist and the pod mounts its service account token. With `file`, make sure `/data` is a writable volume.

### Checking what cf-ddns would do

Run with `DRY_RUN=true`. Every intended create, update or delete is logged, and nothing is changed in Cloudflare.
