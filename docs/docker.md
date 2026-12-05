---
title: Docker
nav_order: 2
---

# Running with Docker
{: .no_toc }

1. TOC
{:toc}

The image is `ghcr.io/nikpcenicni/cf-ddns`. It is built for `linux/amd64`, `linux/arm64` and `linux/arm/v7`, so it also runs on a Raspberry Pi.

| Tag | Meaning |
|---|---|
| `latest` | latest build of `main` |
| `vX.Y.Z`, `vX.Y` | releases (recommended for production) |
| `sha-…` | a specific commit |

## docker run

The smallest setup: no web UI, updates every 5 minutes.

```sh
docker run -d --name cf-ddns --restart unless-stopped \
  -e CF_API_TOKEN=your-token \
  -e RECORDS="home.example.com,vpn.example.org" \
  ghcr.io/nikpcenicni/cf-ddns:latest

docker logs -f cf-ddns
```

With the web UI, a login, and records you can manage from the browser:

```sh
docker run -d --name cf-ddns --restart unless-stopped \
  -p 8080:8080 \
  -v cf-ddns-data:/data \
  -e CF_API_TOKEN=your-token \
  -e DOMAINS="example.com=@,www,*" \
  -e WEBUI_ENABLED=true \
  -e WEBUI_USERS="admin:change-me:admin" \
  ghcr.io/nikpcenicni/cf-ddns:latest
```

Records added in the UI are saved to `/data/records.json`. Mount a volume there, or they are lost when the container is recreated.

## Docker Compose

The repository ships [`deploy/docker/docker-compose.yml`](https://github.com/nikpcenicni/cf-ddns/blob/main/deploy/docker/docker-compose.yml):

```yaml
services:
  cf-ddns:
    image: ghcr.io/nikpcenicni/cf-ddns:latest
    container_name: cf-ddns
    restart: unless-stopped
    env_file: .env
    environment:
      WEBUI_ENABLED: "true"
      STORAGE_BACKEND: file
      LOG_FORMAT: json
    ports:
      - "8080:8080"
    volumes:
      - cf-ddns-data:/data
    read_only: true
    tmpfs: [/tmp]
    security_opt: [no-new-privileges:true]
    cap_drop: [ALL]

volumes:
  cf-ddns-data:
```

Put your settings in `.env` next to it:

```sh
CF_API_TOKEN=your-token
DOMAIN_1=example.com
DOMAIN_1_SUBDOMAINS=@,www,*
DOMAIN_2=example.org
DOMAIN_2_SUBDOMAINS=home,vpn
WEBUI_USERS=admin:change-me:admin
```

{: .note }
Docker's `--env-file` does not support values that span several lines, and a `;` would end the line for shell tools. In `.env` files, use the `DOMAIN_<N>` format or `RECORDS` instead of a multi-zone `DOMAINS` value. Quotes around values are fine; cf-ddns removes one pair.

## Secrets as files

Any secret can be read from a file instead. Set `CF_API_TOKEN_FILE`, `WEBUI_USERS_FILE`, `WEBUI_PASSWORD_FILE` or `OIDC_CLIENT_SECRET_FILE`, which works with Docker secrets:

```yaml
services:
  cf-ddns:
    environment:
      CF_API_TOKEN_FILE: /run/secrets/cf_token
    secrets: [cf_token]
secrets:
  cf_token:
    file: ./cf_token.txt
```

## Hashed passwords

Rather than keeping plain-text passwords in `WEBUI_USERS`, store PBKDF2 hashes:

```sh
echo -n 'my password' | docker run --rm -i ghcr.io/nikpcenicni/cf-ddns hash-password
# pbkdf2_sha256$600000$...$...
```

Then set `WEBUI_USERS='admin:pbkdf2_sha256$600000$…:admin'`. Use single quotes in shell-style files, because the hash contains `$`. In Compose YAML, write each `$` as `$$`.

## Behind a reverse proxy

The UI works behind Traefik, Caddy, nginx and similar proxies. For HTTPS, set `PUBLIC_URL=https://ddns.example.com`. This marks session cookies `Secure`, and OpenID Connect needs it to build its redirect URL. Example Traefik labels:

```yaml
    labels:
      - traefik.enable=true
      - traefik.http.routers.cf-ddns.rule=Host(`ddns.example.com`)
      - traefik.http.routers.cf-ddns.tls.certresolver=letsencrypt
      - traefik.http.services.cf-ddns.loadbalancer.server.port=8080
```

Paths: the UI must be served at the root of a hostname, not under a sub-path.

## Running once (cron)

`RUN_ONCE=true` runs a single sync and exits. The exit code is `0` if everything succeeded and `1` on any error, which is handy for cron or systemd timers:

```sh
docker run --rm --env-file .env -e RUN_ONCE=true ghcr.io/nikpcenicni/cf-ddns
```

## Building the image yourself

```sh
git clone https://github.com/nikpcenicni/cf-ddns && cd cf-ddns
docker build -t cf-ddns .
```
