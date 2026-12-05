---
title: Web UI
nav_order: 5
---

# Web UI
{: .no_toc }

1. TOC
{:toc}

Turn it on with `WEBUI_ENABLED=true`. It is served on `HTTP_PORT` (default 8080) next to the health and metrics endpoints. With the UI off, only `/healthz`, `/readyz` and `/metrics` respond.

![Dashboard](assets/images/dashboard.png)

## What you see

- **Cards**: the current public IPv4 and IPv6 address, when the last sync ran, when the next one is due, and how many records are failing.
- **Records**, grouped by zone. Each row shows the type, current content, proxy setting (`(default)` when it comes from `PROXIED`), status, details and where the record came from:
  - **ENV**: defined in environment variables, read-only here.
  - **UI**: added in the web UI. Hover over the badge to see who added or last changed it.
- **Recent log**: the last 300 log lines, including audit entries.

| Status | Meaning |
|---|---|
| `unchanged` | the record already matches |
| `created` / `updated` | changed in the last sync |
| `dry-run` | `DRY_RUN=true`; the Details column says what would change |
| `error` | the sync failed for this record; Details has the reason |
| `disabled` | paused in the UI; cf-ddns leaves it alone |
| `pending` | not synced yet |

The page refreshes every 5 seconds. **Sync now** starts a sync immediately (role `operator` or higher).

## Managing records

Admins see **Add record**, plus **Edit** and **Remove** on UI records.

![Add record dialog](assets/images/add-record.png)

- **Name**: a subdomain (`www`), `@` for the apex, `*` for a wildcard, or a full name.
- **Zone**: pick one of the zones your token can see, or leave it empty to have the zone detected from the name. The zone is checked against Cloudflare before saving, so typos and zones the token can't reach are rejected at once.
- **Cloudflare proxy** / **TTL**: leave them on *Default* to follow `PROXIED` and `TTL`.
- **Keep this record updated**: untick to pause a record without deleting it.

A sync runs right after every change. Remove has a checkbox to **also delete the record from Cloudflare**. Only entries that cf-ddns created (comment `managed by cf-ddns`) or that point at the current public IP are deleted. Anything else is left in place and reported in the log.

Every change is written to the log as an `audit` event, with the user name.

### Where UI records are stored

| `STORAGE_BACKEND` | Where | Use for |
|---|---|---|
| `kubernetes` | the `cf-ddns-state` ConfigMap, key `records.json` | Kubernetes (the base default); no volume needed |
| `file` | `$DATA_DIR/records.json` (default `/data`) | Docker with a volume |
| `memory` | nowhere | trying things out; lost on restart |

The file is plain JSON and can be edited by hand while cf-ddns is stopped:

```json
{
  "version": 1,
  "records": [
    {
      "name": "nas.example.org",
      "zone": "example.org",
      "proxied": null,
      "ttl": 300,
      "enabled": true,
      "created_by": "alice",
      "created_at": "2026-12-05T18:59:26+00:00",
      "updated_by": "alice",
      "updated_at": "2026-12-05T18:59:26+00:00"
    }
  ]
}
```

`proxied: null` and `ttl: null` mean "use the default".

To turn record editing off but keep the dashboard, set `UI_RECORDS_ENABLED=false`.

## Roles

| Action | viewer | operator | admin |
|---|:-:|:-:|:-:|
| See status, records and logs | ✓ | ✓ | ✓ |
| Sync now | | ✓ | ✓ |
| Add, edit, pause, remove UI records | | | ✓ |

How users get a role is described in [Authentication](authentication).

## Security notes

- Every response sets `Content-Security-Policy`, `X-Frame-Options: DENY`, `nosniff` and `no-referrer`. The page loads nothing from other origins.
- Requests that change state must send the header `X-Requested-With: cf-ddns`. Browsers can't add that header cross-site without a CORS preflight, which cf-ddns never approves, so this blocks cross-site request forgery.
- Session cookies are `HttpOnly` and `SameSite=Lax`, and also `Secure` when `PUBLIC_URL` is https.
- Sessions are kept in memory: restarting the pod signs everyone out.
