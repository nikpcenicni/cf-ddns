---
title: HTTP API
nav_order: 8
---

# HTTP API
{: .no_toc }

1. TOC
{:toc}

Everything the UI does is available as JSON over HTTP on `HTTP_PORT` (default 8080).

## Endpoints

| Method & path | Role | Description |
|---|---|---|
| `GET /healthz` | none | `200 ok`, or `503` if the sync loop has stalled |
| `GET /readyz` | none | `200` once the first sync has finished |
| `GET /metrics` | none | Prometheus metrics ([list](monitoring#metrics)) |
| `GET /api/me` | any | The current user, role and permissions |
| `GET /api/status` | viewer | IPs, last/next sync, counters, config summary, all records |
| `GET /api/records` | viewer | Just the records |
| `GET /api/logs` | viewer | Last 300 log lines |
| `POST /api/sync` | operator | Start a sync now (`202`) |
| `GET /api/zones` | admin | Zones the API token can see |
| `POST /api/records` | admin | Add a UI record |
| `PUT /api/records/{name}` | admin | Change `proxied`, `ttl` or `enabled` |
| `DELETE /api/records/{name}[?purge=1]` | admin | Remove a UI record; `purge=1` also deletes it from Cloudflare |

Everything except the first three needs `WEBUI_ENABLED=true`.

## Authentication

Send either the session cookie (browser) or HTTP basic auth as a [local user](authentication#local-users). Without credentials you get `401`, and without the required role `403`.

`POST`, `PUT` and `DELETE` must include the header `X-Requested-With: cf-ddns` (CSRF protection).

## Examples

```sh
# status
curl -s -u viewer:pass https://ddns.example.com/api/status | jq '.ips, (.records[] | {name, type, status})'

# trigger a sync (e.g. from a router hook when the WAN IP changes)
curl -s -X POST -u ops:pass -H 'X-Requested-With: cf-ddns' https://ddns.example.com/api/sync

# add a proxied record, zone detected automatically
curl -s -X POST -u admin:pass -H 'X-Requested-With: cf-ddns' -H 'Content-Type: application/json' \
  -d '{"name": "media.example.net", "proxied": true}' https://ddns.example.com/api/records

# add with explicit zone and TTL
curl -s -X POST -u admin:pass -H 'X-Requested-With: cf-ddns' -H 'Content-Type: application/json' \
  -d '{"name": "nas", "zone": "example.org", "ttl": 300}' https://ddns.example.com/api/records

# pause it
curl -s -X PUT -u admin:pass -H 'X-Requested-With: cf-ddns' -H 'Content-Type: application/json' \
  -d '{"enabled": false}' https://ddns.example.com/api/records/nas.example.org

# delete it here and in Cloudflare
curl -s -X DELETE -u admin:pass -H 'X-Requested-With: cf-ddns' \
  'https://ddns.example.com/api/records/nas.example.org?purge=1'
```

## Record fields

| Field | Type | Notes |
|---|---|---|
| `name` | string | Required on create. A full name, or relative to `zone` (`@`, `*`, `www`). |
| `zone` | string or null | Optional; detected from the name when omitted |
| `proxied` | bool or null | `null` means "use `PROXIED`" |
| `ttl` | int or null | `1` (auto) or 30–86400; `null` means "use `TTL`" |
| `enabled` | bool | `false` pauses updates |

Errors come back as `{"error": "…"}` with status `400` (invalid input), `404` (unknown record), `409` (duplicate, or the record is defined in the environment), `502` (Cloudflare error while purging) or `500` (storage error).
