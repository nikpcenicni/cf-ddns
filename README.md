# cf-ddns

Keeps Cloudflare DNS records pointed at your current public IP. Runs on Docker or Kubernetes.

- **Many zones and subdomains**, configured with environment variables. Supports A/AAAA, wildcards, and per-record proxy and TTL settings.
- **Optional web UI.** Shows status and logs, has a *Sync now* button, and lets admins add, edit and remove records that aren't defined in the environment. Those records are stored in a ConfigMap or a file.
- **Sign-in with local users or OpenID Connect**, with **role-based access** (`viewer` / `operator` / `admin`) mapped from groups, user names or emails.
- **Monitoring:** Prometheus metrics, JSON logs for Loki, a Grafana dashboard, and alert rules for Prometheus, Loki and Grafana.

📖 **Documentation: https://nikpcenicni.github.io/cf-ddns/**

![Web UI](docs/assets/images/dashboard.png)

## Quick start

```sh
docker run -d --name cf-ddns -p 8080:8080 -v cf-ddns-data:/data \
  -e CF_API_TOKEN=your-token \
  -e DOMAINS="example.com=@,www,*;example.org=home,vpn" \
  -e WEBUI_ENABLED=true -e WEBUI_USERS="admin:change-me:admin" \
  ghcr.io/nikpcenicni/cf-ddns:latest
```

Kubernetes:

```sh
kubectl create namespace cf-ddns
kubectl -n cf-ddns create secret generic cf-ddns-secret --from-literal=CF_API_TOKEN=your-token
kubectl apply -k deploy/kubernetes/base        # edit base/configmap.yaml or use an overlay first
```

| Guide | |
|---|---|
| [Docker](https://nikpcenicni.github.io/cf-ddns/docker) | `docker run`, Compose, reverse proxies, hashed passwords |
| [Kubernetes](https://nikpcenicni.github.io/cf-ddns/kubernetes) | Kustomize base and components, Ingress, GitOps |
| [Configuration](https://nikpcenicni.github.io/cf-ddns/configuration) | every environment variable |
| [Web UI](https://nikpcenicni.github.io/cf-ddns/web-ui) | managing records, storage backends |
| [Authentication & RBAC](https://nikpcenicni.github.io/cf-ddns/authentication) | local users, OIDC (Authentik, Keycloak, Authelia, Entra ID, …), role bindings |
| [Monitoring & alerts](https://nikpcenicni.github.io/cf-ddns/monitoring) | metrics, log events, Grafana dashboard, alert rules |
| [HTTP API](https://nikpcenicni.github.io/cf-ddns/api) | automate everything the UI does |

## Repository layout

```
app/                      the updater (Python standard library only) and its tests
deploy/docker/            docker-compose.yml
deploy/kubernetes/        Kustomize base, components (webui, webui-ingress, monitoring), example overlay
deploy/monitoring/        Grafana dashboard, Grafana/Prometheus/Loki alert rules, generator script
docs/                     GitHub Pages site
cf-ddns.sh, systemd/      original single-zone shell version (see docs/systemd)
```

## Development

```sh
cd app && python -m unittest -v                 # tests, no dependencies
python3 deploy/monitoring/generate.py           # regenerate dashboard/alerts after edits (needs PyYAML)
cd docs && bundle install && bundle exec jekyll serve   # preview the docs
```
