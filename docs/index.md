---
title: Home
layout: home
nav_order: 1
description: Cloudflare dynamic DNS for Docker and Kubernetes.
permalink: /
---

# cf-ddns
{: .fs-9 }

Keeps Cloudflare DNS records pointed at your home or office IP. Runs on Docker or Kubernetes. It handles any number of zones and subdomains, and has an optional web UI with OpenID Connect sign-in and role-based access.
{: .fs-6 .fw-300 }

[Run it with Docker](docker){: .btn .btn-primary .fs-5 .mb-4 .mb-md-0 .mr-2 }
[Deploy to Kubernetes](kubernetes){: .btn .fs-5 .mb-4 .mb-md-0 }

---

![The cf-ddns web UI](assets/images/dashboard.png)

## Features

- **Many domains, one container.** List zones and subdomains in environment variables, in any of [three formats](configuration#records). Wildcards, apex records, A and AAAA are supported, and each record can have its own proxy and TTL setting.
- **Optional web UI.** It shows your public IP, every record with its status, and a live log. A *Sync now* button runs an update right away. Admins can add, edit, pause and remove records that aren't in the environment. Those records are saved in a Kubernetes ConfigMap or a file. [More →](web-ui)
- **Sign-in and roles.** Use local users (PBKDF2-hashed passwords) or any OpenID Connect provider: Authentik, Keycloak, Authelia, Zitadel, Entra ID, Google, and others. Users are mapped to `viewer`, `operator` or `admin` by group, user name or email. [More →](authentication)
- **Built to be monitored.** Prometheus metrics, JSON logs for Loki, a ready-made Grafana dashboard, and alert rules for Prometheus, Loki and Grafana. [More →](monitoring)
- **Small and locked down.** A single Python process with no third-party dependencies. It runs as a non-root user on a read-only root filesystem, and the Kubernetes service account can only touch its own ConfigMap.

## How it works

Every `INTERVAL` seconds (default 300), cf-ddns:

1. Finds your public IPv4 and/or IPv6 address, trying several lookup services in turn.
2. Works out which Cloudflare zone each record belongs to, either from your configuration or automatically from the record name.
3. Creates any record that is missing. It updates a record when its IP, proxy setting or TTL differs from what you configured, and leaves it alone otherwise.

New records are tagged in Cloudflare with the comment `managed by cf-ddns`.

## Quick start

```sh
docker run -d --name cf-ddns -p 8080:8080 \
  -e CF_API_TOKEN=your-token \
  -e DOMAINS="example.com=@,www,*;example.org=home,vpn" \
  -e WEBUI_ENABLED=true -e WEBUI_USERS="admin:change-me:admin" \
  -v cf-ddns-data:/data \
  ghcr.io/nikpcenicni/cf-ddns:latest
```

Open <http://localhost:8080> and sign in as `admin`.

The token needs **Zone → Zone → Read** and **Zone → DNS → Edit** on every zone you manage. Create it in the Cloudflare dashboard under *My Profile → API Tokens → Create Token*.
