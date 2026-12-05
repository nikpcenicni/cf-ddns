---
title: Monitoring & alerts
nav_order: 7
---

# Monitoring with Prometheus, Loki and Grafana
{: .no_toc }

1. TOC
{:toc}

cf-ddns provides three things for monitoring:

- **Metrics** at `/metrics` (Prometheus format, no auth required)
- **JSON logs** on stdout when `LOG_FORMAT=json`, ready for Loki
- **Ready-made assets** in [`deploy/monitoring`](https://github.com/nikpcenicni/cf-ddns/tree/main/deploy/monitoring): a Grafana dashboard, plus Prometheus, Loki and Grafana alert rules

## Grafana dashboard

The dashboard (`grafana-dashboard.json`, uid `cf-ddns`) has:

- **Overview**: health (an error-free sync within two intervals), public IPv4/IPv6, time since the last clean sync, and records OK/failing
- **Records**: a table and a state timeline of `cfddns_record_ok` for each record
- **Changes & failures**: record changes, IP changes, failed syncs and failed sign-ins over time
- **Logs** (Loki): event counts, warnings and errors, DNS changes, the web UI audit trail and the full log
- **Annotations** marking IP changes and UI edits on every graph

### Importing

*Dashboards → New → Import*, upload `deploy/monitoring/grafana-dashboard.json`, then choose your Prometheus and Loki data sources in the drop-downs at the top.

On Kubernetes with kube-prometheus-stack, the [monitoring component](kubernetes#5-optional-monitoring) installs it as a ConfigMap that the Grafana sidecar picks up.

The **Log stream** box at the top holds the LogQL selector for the cf-ddns container. The default is `{namespace="cf-ddns", container="cf-ddns"}`, which suits Kubernetes with Promtail or Grafana Alloy. On Docker, use whatever labels your collector sets, for example `{container="cf-ddns"}`.

## Metrics

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `cfddns_info` | gauge | `version` | always 1 |
| `cfddns_syncs_total` | counter | | sync passes |
| `cfddns_sync_failures_total` | counter | | passes with at least one error |
| `cfddns_record_changes_total` | counter | | records created or updated |
| `cfddns_ip_changes_total` | counter | | public IP changes seen |
| `cfddns_last_sync_timestamp_seconds` | gauge | | Unix time of the last pass |
| `cfddns_last_success_timestamp_seconds` | gauge | | Unix time of the last pass with no errors |
| `cfddns_last_sync_duration_seconds` | gauge | | duration of the last pass |
| `cfddns_sync_interval_seconds` | gauge | | configured `INTERVAL` |
| `cfddns_public_ip_info` | gauge | `version`, `ip` | current public IP (value 1) |
| `cfddns_public_ip_lookup_ok` | gauge | `version` | 1 if the last lookup worked |
| `cfddns_records` | gauge | `source`, `status` | record count by source (`env`/`ui`) and status |
| `cfddns_record_ok` | gauge | `name`, `type`, `zone`, `source` | 1 if the record synced fine on the last pass |
| `cfddns_logins_total` | counter | `method`, `result` | web UI sign-ins (`local`/`oidc`, `ok`/`failed`) |

### Scraping

- **Prometheus Operator:** use the [monitoring component](kubernetes#5-optional-monitoring) (`ServiceMonitor`).
- **Annotation-based scraping:** the pod already has `prometheus.io/scrape: "true"`, `prometheus.io/port: "8080"` and `prometheus.io/path: /metrics`.
- **Plain Prometheus / Docker:**

  ```yaml
  scrape_configs:
    - job_name: cf-ddns
      scrape_interval: 60s
      static_configs:
        - targets: ["cf-ddns:8080"]
  ```

- **Grafana Alloy:** use a `prometheus.scrape` component with the same target.

## Logs

Set `LOG_FORMAT=json` (the Kubernetes base does). Each line is one JSON object:

```json
{"ts":"2026-12-05T18:59:26.512Z","level":"info","logger":"cf-ddns","msg":"updated A example.com: content 198.51.100.4 -> 203.0.113.7","event":"record_updated","record":"example.com","type":"A","zone":"example.com","ip":"203.0.113.7","previous_ip":"198.51.100.4","proxied":false,"changes":"content 198.51.100.4 -> 203.0.113.7"}
```

Common fields: `ts`, `level` (`debug`/`info`/`warning`/`error`), `msg`, plus `event` and event-specific fields:

| `event` | Level | Fields |
|---|---|---|
| `sync_complete` | info / warning | `ok`, `records`, `changed`, `errors`, `duration_seconds` |
| `ip_changed` | info | `ip_version`, `ip`, `previous_ip` |
| `ip_lookup_failed` | error | `ip_version`, `error` |
| `record_created` | info | `record`, `type`, `zone`, `ip`, `proxied` |
| `record_updated` | info | `record`, `type`, `zone`, `ip`, `previous_ip`, `proxied`, `changes` |
| `record_error` | error | `record`, `type`, `zone`, `error` |
| `audit` | info | `action` (`login`, `sync`, `record_add`, `record_update`, `record_delete`), `user`, plus `record`, `zone`, `method`, `role`, `changes`, `purged` |
| `login_failed` / `login_throttled` / `login_denied` | warning | `user`, `method`, `error`, `groups` |
| `config_error` / `storage_error` | error | `error` |
| `sync_crashed` | error | `exception` |

Any collector that ships container stdout to Loki works: Grafana Alloy, Promtail, the Docker Loki driver (see the commented example in `docker-compose.yml`), or Fluent Bit. Some handy queries:

{% raw %}
```logql
# everything that went wrong
{namespace="cf-ddns", container="cf-ddns"} | json | level="error"

# DNS changes in a readable form
{namespace="cf-ddns", container="cf-ddns"} | json | event=~"record_created|record_updated"
  | line_format "{{.type}} {{.record}}: {{.previous_ip}} -> {{.ip}}"

# who changed what in the UI
{namespace="cf-ddns", container="cf-ddns"} | json | event="audit" | action=~"record_.*"

# sync duration over time
avg_over_time({namespace="cf-ddns", container="cf-ddns"} | json | event="sync_complete" | unwrap duration_seconds [5m])
```
{% endraw %}

## Alerts

Pick whichever of these matches your setup. All three cover the same failure modes.

### Prometheus / Alertmanager

[`deploy/monitoring/prometheus-rules.yml`](https://github.com/nikpcenicni/cf-ddns/blob/main/deploy/monitoring/prometheus-rules.yml). On the Prometheus Operator, the monitoring component installs the same rules as a `PrometheusRule`.

| Alert | Fires when | Severity |
|---|---|---|
| `CfDdnsMetricsMissing` | no metrics for 10 min (down or not scraped) | critical |
| `CfDdnsSyncStale` | no error-free sync for more than 3 intervals, for 10 min | critical |
| `CfDdnsRecordFailing` | a record has failed for 15 min | warning |
| `CfDdnsPublicIPLookupFailing` | every IP lookup service failed for 15 min | warning |
| `CfDdnsSyncErrors` | 3 or more failed syncs in 30 min | warning |
| `CfDdnsLoginFailures` | more than 10 failed sign-ins in 15 min | warning |
| `CfDdnsPublicIPChanged` | the public IP changed (informational) | info |

Alertmanager then routes them to Slack, email, PagerDuty, ntfy and so on as usual. For example:

```yaml
route:
  routes:
    - matchers: [alertname=~"CfDdns.*", severity=~"critical|warning"]
      receiver: homelab-slack
```

### Grafana-managed alerts

If you prefer Grafana Alerting, [`deploy/monitoring/grafana-alerting.yml`](https://github.com/nikpcenicni/cf-ddns/blob/main/deploy/monitoring/grafana-alerting.yml) is a provisioning file with equivalent rules, plus a Loki rule for error logs.

1. Copy it into `/etc/grafana/provisioning/alerting/`. With the Grafana Helm chart, use `alerting:` values or a sidecar-labelled ConfigMap.
2. Set two environment variables on Grafana to the UIDs of your data sources. A data source's UID is the last part of its URL under *Connections → Data sources*.

   ```sh
   PROMETHEUS_DATASOURCE_UID=prometheus
   LOKI_DATASOURCE_UID=loki
   ```

3. Restart Grafana. The rules appear in the **cf-ddns** folder with the label `service=cf-ddns`.
4. Under *Alerting → Notification policies*, route `service=cf-ddns` to a contact point (email, Slack, Discord, Telegram, ntfy, …).

You can also build the rules by hand: every dashboard panel can be turned into an alert rule with *More → New alert rule*.

### Loki ruler

[`deploy/monitoring/loki-rules.yml`](https://github.com/nikpcenicni/cf-ddns/blob/main/deploy/monitoring/loki-rules.yml) alerts straight from the logs. Use it if you run Loki without Prometheus:

| Alert | Fires when |
|---|---|
| `CfDdnsErrorLogs` | error lines for 10 min (grouped by `event`) |
| `CfDdnsConfigError` | cf-ddns refused to start because of bad configuration |
| `CfDdnsRecordChangedByUI` | someone changed a record in the UI (informational) |

Adjust the `{namespace=…, container=…}` selector to match your log labels.

## Regenerating the assets

The dashboard, the Grafana alert file and the `PrometheusRule` are generated by [`deploy/monitoring/generate.py`](https://github.com/nikpcenicni/cf-ddns/blob/main/deploy/monitoring/generate.py) so they stay in sync. Edit the script or `prometheus-rules.yml`, then run `python3 deploy/monitoring/generate.py` (needs PyYAML).
