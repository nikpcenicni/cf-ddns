#!/usr/bin/env python3
"""Regenerate the Grafana dashboard, Grafana alert provisioning file and the
PrometheusRule manifest from one place.

    python3 deploy/monitoring/generate.py     (needs PyYAML)

Outputs:
  deploy/monitoring/grafana-dashboard.json
  deploy/monitoring/grafana-alerting.yml
  deploy/kubernetes/components/monitoring/grafana-dashboard.json
  deploy/kubernetes/components/monitoring/prometheusrule.yaml
"""

import json
import os

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
K8S = os.path.join(ROOT, "deploy", "kubernetes", "components", "monitoring")

PROM = {"type": "prometheus", "uid": "${datasource}"}
LOKI = {"type": "loki", "uid": "${loki}"}
LOGS = '$selector | json | level=~"$level"'

# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #

_id = 0


def panel(kind, title, x, y, w, h, targets, ds=PROM, **extra):
    global _id
    _id += 1
    p = {"id": _id, "type": kind, "title": title, "datasource": ds, "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": []}
    for i, t in enumerate(targets):
        t = dict(t)
        t.setdefault("refId", chr(65 + i))
        t.setdefault("datasource", ds)
        p["targets"].append(t)
    p.update(extra)
    return p


def stat(title, x, y, w, expr, unit="none", thresholds=None, mappings=None, legend=None, text_mode="value", color_mode="background", desc=""):
    return panel(
        "stat",
        title,
        x,
        y,
        w,
        4,
        [{"expr": expr, "instant": True, "legendFormat": legend or "__auto"}],
        description=desc,
        fieldConfig={
            "defaults": {
                "unit": unit,
                "thresholds": {"mode": "absolute", "steps": thresholds or [{"color": "green", "value": None}]},
                "mappings": mappings or [],
                "color": {"mode": "thresholds"},
            },
            "overrides": [],
        },
        options={
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": color_mode,
            "graphMode": "none",
            "textMode": text_mode,
            "justifyMode": "center",
        },
    )


def row(title, y):
    global _id
    _id += 1
    return {"id": _id, "type": "row", "title": title, "collapsed": False, "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


def dashboard():
    panels = [
        row("Overview", 0),
        stat(
            "Status",
            0, 1, 4,
            "(time() - max(cfddns_last_success_timestamp_seconds)) < bool (2 * max(cfddns_sync_interval_seconds) + 60)",
            mappings=[{"type": "value", "options": {"0": {"text": "FAILING", "color": "red"}, "1": {"text": "HEALTHY", "color": "green"}}}],
            thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 1}],
            desc="Healthy when the last error-free sync is within two intervals.",
        ),
        stat("Public IPv4", 4, 1, 5, 'max by (ip) (cfddns_public_ip_info{version="4"})', legend="{{ip}}", text_mode="name", color_mode="none"),
        stat("Public IPv6", 9, 1, 5, 'max by (ip) (cfddns_public_ip_info{version="6"})', legend="{{ip}}", text_mode="name", color_mode="none"),
        stat("Last clean sync", 14, 1, 3, "time() - max(cfddns_last_success_timestamp_seconds)", unit="s",
             thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 900}, {"color": "red", "value": 1800}]),
        stat("Records OK", 17, 1, 3, "sum(cfddns_record_ok)", color_mode="none"),
        stat("Records failing", 20, 1, 4, "count(cfddns_record_ok == 0) or vector(0)",
             thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]),
        panel(
            "table",
            "Records",
            0, 5, 14, 10,
            [{"expr": "cfddns_record_ok", "instant": True, "format": "table"}],
            transformations=[
                {"id": "organize", "options": {
                    "excludeByName": {"Time": True, "__name__": True, "instance": True, "job": True, "endpoint": True, "namespace": True,
                                      "pod": True, "service": True, "container": True},
                    "renameByName": {"Value": "OK", "name": "Name", "type": "Type", "zone": "Zone", "source": "Source"},
                    "indexByName": {"name": 0, "type": 1, "zone": 2, "source": 3, "Value": 4},
                }},
            ],
            fieldConfig={
                "defaults": {},
                "overrides": [{
                    "matcher": {"id": "byName", "options": "OK"},
                    "properties": [
                        {"id": "mappings", "value": [{"type": "value", "options": {"0": {"text": "failing", "color": "red"}, "1": {"text": "ok", "color": "green"}}}]},
                        {"id": "custom.cellOptions", "value": {"type": "color-background"}},
                    ],
                }],
            },
            options={"showHeader": True, "sortBy": [{"displayName": "OK", "desc": False}]},
        ),
        panel(
            "timeseries",
            "Changes & failures",
            14, 5, 10, 10,
            [
                {"expr": "sum(increase(cfddns_record_changes_total[$__rate_interval]))", "legendFormat": "record changes"},
                {"expr": "sum(increase(cfddns_ip_changes_total[$__rate_interval]))", "legendFormat": "IP changes"},
                {"expr": "sum(increase(cfddns_sync_failures_total[$__rate_interval]))", "legendFormat": "failed syncs"},
                {"expr": 'sum(increase(cfddns_logins_total{result="failed"}[$__rate_interval]))', "legendFormat": "failed sign-ins"},
            ],
            fieldConfig={"defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 60, "stacking": {"mode": "normal"}}, "unit": "short", "decimals": 0},
                         "overrides": [{"matcher": {"id": "byName", "options": "failed syncs"}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}}]}]},
        ),
        panel(
            "timeseries",
            "Sync duration",
            0, 15, 12, 7,
            [{"expr": "max(cfddns_last_sync_duration_seconds)", "legendFormat": "duration"}],
            fieldConfig={"defaults": {"unit": "s", "custom": {"fillOpacity": 10}}, "overrides": []},
        ),
        panel(
            "state-timeline",
            "Record health",
            12, 15, 12, 7,
            [{"expr": "cfddns_record_ok", "legendFormat": "{{type}} {{name}}"}],
            fieldConfig={"defaults": {"mappings": [{"type": "value", "options": {"0": {"text": "failing", "color": "red"}, "1": {"text": "ok", "color": "green"}}}],
                                      "color": {"mode": "thresholds"}, "thresholds": {"mode": "absolute", "steps": [{"color": "red", "value": None}, {"color": "green", "value": 1}]}},
                         "overrides": []},
            options={"showValue": "never", "mergeValues": True, "rowHeight": 0.8},
        ),
        row("Logs (Loki, LOG_FORMAT=json)", 22),
        panel(
            "timeseries",
            "Log events",
            0, 23, 12, 7,
            [{"expr": f'sum by (event) (count_over_time({LOGS} | event != "" [$__auto]))', "legendFormat": "{{event}}"}],
            ds=LOKI,
            fieldConfig={"defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 70, "stacking": {"mode": "normal"}}, "unit": "short"}, "overrides": []},
        ),
        panel(
            "timeseries",
            "Warnings & errors",
            12, 23, 12, 7,
            [{"expr": 'sum by (level) (count_over_time($selector | json | level=~"warning|error" [$__auto]))', "legendFormat": "{{level}}"}],
            ds=LOKI,
            fieldConfig={"defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 70, "stacking": {"mode": "normal"}}, "unit": "short"},
                         "overrides": [{"matcher": {"id": "byName", "options": "error"}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}}]},
                                       {"matcher": {"id": "byName", "options": "warning"}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "orange"}}]}]},
        ),
        panel(
            "logs",
            "DNS changes",
            0, 30, 12, 9,
            [{"expr": '$selector | json | event=~"record_created|record_updated|ip_changed" | line_format "{{.event}} {{.type}} {{.record}} {{.previous_ip}} -> {{.ip}}"'}],
            ds=LOKI,
            options={"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending", "enableLogDetails": True},
        ),
        panel(
            "logs",
            "Audit (web UI)",
            12, 30, 12, 9,
            [{"expr": '$selector | json | event="audit" | line_format "{{.user}} {{.action}} {{.record}} {{.method}} {{.changes}}"'}],
            ds=LOKI,
            options={"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending", "enableLogDetails": True},
        ),
        panel(
            "logs",
            "All logs",
            0, 39, 24, 12,
            [{"expr": LOGS}],
            ds=LOKI,
            options={"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending", "enableLogDetails": True, "prettifyLogMessage": False},
        ),
    ]
    return {
        "uid": "cf-ddns",
        "title": "cf-ddns",
        "description": "Cloudflare dynamic DNS updater: health, records, IP changes and logs.",
        "tags": ["cf-ddns", "dns", "cloudflare"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "graphTooltip": 1,
        "refresh": "1m",
        "time": {"from": "now-24h", "to": "now"},
        "links": [{"title": "Docs", "type": "link", "url": "https://nikpcenicni.github.io/cf-ddns/monitoring/", "targetBlank": True}],
        "templating": {
            "list": [
                {"name": "datasource", "label": "Prometheus", "type": "datasource", "query": "prometheus", "current": {}, "hide": 0},
                {"name": "loki", "label": "Loki", "type": "datasource", "query": "loki", "current": {}, "hide": 0},
                {
                    "name": "selector",
                    "label": "Log stream",
                    "type": "textbox",
                    "query": '{namespace="cf-ddns", container="cf-ddns"}',
                    "current": {"text": '{namespace="cf-ddns", container="cf-ddns"}', "value": '{namespace="cf-ddns", container="cf-ddns"}'},
                    "description": 'LogQL stream selector for the cf-ddns container, e.g. {container="cf-ddns"} on Docker.',
                    "hide": 0,
                },
                {
                    "name": "level",
                    "label": "Level",
                    "type": "custom",
                    "query": "debug,info,warning,error",
                    "multi": True,
                    "includeAll": True,
                    "allValue": ".+",
                    "current": {"text": ["All"], "value": ["$__all"]},
                    "options": [],
                    "hide": 0,
                },
            ]
        },
        "annotations": {
            "list": [
                {
                    "name": "IP changes",
                    "datasource": LOKI,
                    "enable": True,
                    "iconColor": "orange",
                    "expr": '$selector | json | event="ip_changed"',
                    "titleFormat": "Public IP changed",
                    "textFormat": "IPv{{ip_version}}: {{previous_ip}} -> {{ip}}",
                },
                {
                    "name": "UI changes",
                    "datasource": LOKI,
                    "enable": True,
                    "iconColor": "blue",
                    "expr": '$selector | json | event="audit" | action=~"record_.*"',
                    "titleFormat": "{{action}}",
                    "textFormat": "{{user}}: {{record}}",
                },
            ]
        },
        "panels": panels,
    }


# --------------------------------------------------------------------------- #
# Grafana-managed alerts (unified alerting provisioning)
# --------------------------------------------------------------------------- #

GRAFANA_RULES = [
    # uid, title, datasource, expr, operator, threshold, for, severity, summary
    ("cfddns-metrics-missing", "cf-ddns metrics missing", "prom", "count(cfddns_info) or vector(0)", "lt", 1, "10m", "critical",
     "No cf-ddns metrics: the container is down or not being scraped."),
    ("cfddns-sync-stale", "cf-ddns sync stale", "prom",
     "max(time() - cfddns_last_success_timestamp_seconds - 3 * cfddns_sync_interval_seconds)", "gt", 0, "10m", "critical",
     "cf-ddns has not finished an error-free sync for more than three intervals. DNS may be stale."),
    ("cfddns-record-failing", "cf-ddns record failing", "prom", "cfddns_record_ok", "lt", 1, "15m", "warning",
     "DNS record {{ $$labels.type }} {{ $$labels.name }} has failed to update for 15 minutes."),
    ("cfddns-ip-lookup-failing", "cf-ddns public IP lookup failing", "prom", "cfddns_public_ip_lookup_ok", "lt", 1, "15m", "warning",
     "cf-ddns cannot determine the public IPv{{ $$labels.version }} address."),
    ("cfddns-login-failures", "cf-ddns failed sign-ins", "prom", 'sum(increase(cfddns_logins_total{result="failed"}[15m]))', "gt", 10, "0s", "warning",
     "More than 10 failed sign-ins to the cf-ddns web UI in 15 minutes."),
    ("cfddns-error-logs", "cf-ddns error logs", "loki",
     'sum(count_over_time({namespace="cf-ddns", container="cf-ddns"} | json | level="error" [10m]))', "gt", 0, "10m", "warning",
     "cf-ddns has been logging errors for 10 minutes. Open the cf-ddns dashboard for details."),
]


def grafana_alerting():
    rules = []
    for uid, title, ds, expr, op, threshold, for_, severity, summary in GRAFANA_RULES:
        ds_uid = "$PROMETHEUS_DATASOURCE_UID" if ds == "prom" else "$LOKI_DATASOURCE_UID"
        query = {"refId": "A", "expr": expr, "instant": True, "intervalMs": 1000, "maxDataPoints": 43200}
        if ds == "loki":
            query["queryType"] = "instant"
        rules.append({
            "uid": uid,
            "title": title,
            "condition": "C",
            "data": [
                {"refId": "A", "relativeTimeRange": {"from": 900, "to": 0}, "datasourceUid": ds_uid, "model": query},
                {"refId": "B", "datasourceUid": "__expr__", "model": {"refId": "B", "type": "reduce", "expression": "A", "reducer": "last",
                                                                       "settings": {"mode": "dropNN"}}},
                {"refId": "C", "datasourceUid": "__expr__", "model": {"refId": "C", "type": "threshold", "expression": "B",
                                                                       "conditions": [{"evaluator": {"type": op, "params": [threshold]}}]}},
            ],
            "noDataState": "OK" if uid != "cfddns-metrics-missing" else "Alerting",
            "execErrState": "Error",
            "for": for_,
            "labels": {"severity": severity, "service": "cf-ddns"},
            "annotations": {"summary": summary, "dashboardUid": "cf-ddns"},
        })
    return {
        "apiVersion": 1,
        "groups": [{"orgId": 1, "name": "cf-ddns", "folder": "cf-ddns", "interval": "1m", "rules": rules}],
    }


# --------------------------------------------------------------------------- #


def main():
    dash = json.dumps(dashboard(), indent=2) + "\n"
    for path in (os.path.join(HERE, "grafana-dashboard.json"), os.path.join(K8S, "grafana-dashboard.json")):
        with open(path, "w") as fh:
            fh.write(dash)

    header = (
        "# Grafana unified alerting provisioning for cf-ddns (generated by generate.py).\n"
        "# Copy to /etc/grafana/provisioning/alerting/ and set the env vars PROMETHEUS_DATASOURCE_UID and\n"
        "# LOKI_DATASOURCE_UID on Grafana (Connections > Data sources > the UID is in the URL).\n"
        "# Route the alerts with a notification policy matching service=cf-ddns (Slack, email, ntfy, ...).\n"
        "# '$$' is how Grafana provisioning files escape a literal '$'.\n"
    )
    with open(os.path.join(HERE, "grafana-alerting.yml"), "w") as fh:
        fh.write(header + yaml.safe_dump(grafana_alerting(), sort_keys=False, width=200))

    with open(os.path.join(HERE, "prometheus-rules.yml")) as fh:
        rules = yaml.safe_load(fh)
    crd = {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PrometheusRule",
        "metadata": {"name": "cf-ddns", "namespace": "cf-ddns", "labels": {"release": "kube-prometheus-stack"}},
        "spec": rules,
    }
    with open(os.path.join(K8S, "prometheusrule.yaml"), "w") as fh:
        fh.write(
            "# Generated from deploy/monitoring/prometheus-rules.yml by deploy/monitoring/generate.py.\n"
            "# The `release` label must match your Prometheus ruleSelector (kube-prometheus-stack default shown).\n"
            + yaml.safe_dump(crd, sort_keys=False, width=200)
        )


if __name__ == "__main__":
    main()
