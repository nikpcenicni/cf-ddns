---
title: Kubernetes
nav_order: 3
---

# Deploying to Kubernetes
{: .no_toc }

1. TOC
{:toc}

The manifests are in [`deploy/kubernetes`](https://github.com/nikpcenicni/cf-ddns/tree/main/deploy/kubernetes). They use [Kustomize](https://kustomize.io), which is built into `kubectl` (`kubectl apply -k`).

```
deploy/kubernetes/
├── base/                        Namespace, ServiceAccount, Role, ConfigMap, Deployment
├── components/
│   ├── webui/                   turns on the web UI and adds a ClusterIP Service
│   ├── webui-ingress/           Ingress for the web UI
│   └── monitoring/              ServiceMonitor, PrometheusRule, Grafana dashboard
└── overlays/example/            everything together, with OIDC sign-in
```

## What gets deployed

| Resource | Purpose |
|---|---|
| `Namespace cf-ddns` | everything lives here |
| `Deployment cf-ddns` | 1 replica with the `Recreate` strategy, so two pods never update the same records at once. Runs as a non-root user with a read-only root filesystem, no capabilities and the `RuntimeDefault` seccomp profile. |
| `ConfigMap cf-ddns-config` | every key becomes an environment variable ([reference](configuration)) |
| `Secret cf-ddns-secret` | **you create this**: `CF_API_TOKEN`, plus optional `WEBUI_USERS` and `OIDC_CLIENT_SECRET` |
| `ServiceAccount` + `Role` | lets the pod read and write *only* the `cf-ddns-state` ConfigMap, where records added in the UI are stored |

Probes: the startup and liveness probes use `/healthz`, and the readiness probe uses `/readyz` (ready once the first sync has run). The pod carries `prometheus.io/scrape` annotations for annotation-based scraping.

## 1. Create the API token Secret

```sh
kubectl create namespace cf-ddns
kubectl -n cf-ddns create secret generic cf-ddns-secret \
  --from-literal=CF_API_TOKEN=your-token
```

The token needs **Zone → Zone → Read** and **Zone → DNS → Edit** on each zone. To keep secrets in Git, use [Sealed Secrets](https://github.com/bitnami-labs/sealed-secrets), [External Secrets](https://external-secrets.io) or SOPS to produce a Secret named `cf-ddns-secret`.

## 2. Choose your domains

Create an overlay rather than editing the base, so you can still pull upstream updates:

```yaml
# my-cf-ddns/kustomization.yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: cf-ddns
resources:
  - https://github.com/nikpcenicni/cf-ddns//deploy/kubernetes/base?ref=main

patches:
  - target: {kind: ConfigMap, name: cf-ddns-config}
    patch: |-
      - op: replace
        path: /data/DOMAINS
        value: |
          example.com=@,www,*:proxied
          example.org=home,vpn:dns-only
      - op: replace
        path: /data/IP_VERSIONS
        value: "4,6"

images:
  - name: ghcr.io/nikpcenicni/cf-ddns
    newTag: v2.1.0
```

```sh
kubectl apply -k my-cf-ddns
kubectl -n cf-ddns logs -f deploy/cf-ddns
```

## 3. Optional: web UI

Add the components:

```yaml
components:
  - https://github.com/nikpcenicni/cf-ddns//deploy/kubernetes/components/webui?ref=main
  - https://github.com/nikpcenicni/cf-ddns//deploy/kubernetes/components/webui-ingress?ref=main
```

Then patch the Ingress host, `ingressClassName` and TLS to match your cluster:

```yaml
  - target: {kind: Ingress, name: cf-ddns}
    patch: |-
      - op: replace
        path: /spec/rules/0/host
        value: ddns.example.com
      - op: add
        path: /spec/ingressClassName
        value: nginx
      - op: add
        path: /spec/tls
        value: [{hosts: [ddns.example.com], secretName: cf-ddns-tls}]
      - op: add
        path: /metadata/annotations/cert-manager.io~1cluster-issuer
        value: letsencrypt
```

Without an Ingress, you can still reach the UI with a port-forward:

```sh
kubectl -n cf-ddns port-forward svc/cf-ddns 8080:80
```

{: .warning }
Before exposing the UI, set up [sign-in](authentication). With no users and no OIDC provider configured, every visitor gets the `operator` role. They can see your records and trigger syncs, but can't change records.

## 4. Optional: OIDC sign-in

Add to the Secret:

```sh
kubectl -n cf-ddns create secret generic cf-ddns-secret \
  --from-literal=CF_API_TOKEN=your-token \
  --from-literal=OIDC_CLIENT_SECRET=client-secret \
  --dry-run=client -o yaml | kubectl apply -f -
```

and to the ConfigMap:

```yaml
PUBLIC_URL: "https://ddns.example.com"
OIDC_ISSUER: "https://auth.example.com/application/o/cf-ddns/"
OIDC_CLIENT_ID: "cf-ddns"
OIDC_SCOPES: "openid profile email groups"
RBAC_BINDINGS: "group:ddns-admins=admin, group:ddns-operators=operator, *=viewer"
```

See [Authentication](authentication) for setup steps for specific providers.

## 5. Optional: monitoring

If you run the Prometheus Operator (for example kube-prometheus-stack), add:

```yaml
components:
  - https://github.com/nikpcenicni/cf-ddns//deploy/kubernetes/components/monitoring?ref=main
```

This adds a `ServiceMonitor`, the alerting `PrometheusRule`, and the Grafana dashboard as a ConfigMap labelled `grafana_dashboard: "1"`, which the Grafana sidecar loads automatically. The `ServiceMonitor` and `PrometheusRule` carry `release: kube-prometheus-stack`. Change that label if your Prometheus selects on something else. See [Monitoring](monitoring) for the rest, including logs.

## Storage for UI-managed records

The base sets `STORAGE_BACKEND=kubernetes`. Records added in the UI are written to the `cf-ddns-state` ConfigMap through the Kubernetes API. This needs no volume, survives pod restarts, and can be backed up like any other object:

```sh
kubectl -n cf-ddns get configmap cf-ddns-state -o jsonpath='{.data.records\.json}'
```

The ConfigMap is created by the app, not by Kustomize, so `kubectl apply` and Argo CD / Flux pruning leave it alone.

To use a volume instead, set `STORAGE_BACKEND=file`, mount a PVC at `/data`, and remove the `Role`/`RoleBinding` (set `automountServiceAccountToken: false`).

## GitOps (Argo CD / Flux)

Point an Argo CD `Application` or a Flux `Kustomization` at your overlay directory. Things to know:

- The `cf-ddns-state` ConfigMap is not in Git, by design, so nothing will try to prune it.
- A change to `cf-ddns-config` doesn't restart the pod on its own. Either use a `configMapGenerator` in your overlay (the hash suffix triggers a rollout), or use [Reloader](https://github.com/stakater/Reloader).

## Uninstall

```sh
kubectl delete -k my-cf-ddns
kubectl delete namespace cf-ddns   # also removes the Secret and cf-ddns-state
```

DNS records in Cloudflare are left as they are.
