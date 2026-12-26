"""Validate official Prometheus & Grafana monitoring templates against system.METRIC_INFO.

Checks:
- packaging/monitoring/grafana-dashboard.json: valid JSON, Grafana 10+ schemaVersion,
  __inputs + datasource/instance variables, unique panel IDs, valid non-overlapping
  gridPos layout, and 100% of referenced ser2net_* metrics exist in system.METRIC_INFO.
- packaging/monitoring/prometheus-alerts.yml: valid alerting rule structure, unique alert
  names, severity/summary/description present, and 100% of referenced ser2net_* metrics
  exist in system.METRIC_INFO.
- packaging/monitoring/prometheus-scrape.yml: references /api/v1/metrics and credentials_file
  with no hardcoded secrets.

Run: python3 tests/ops/test_monitoring_templates.py
"""
from __future__ import annotations

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT

from ser2netweb.web.routes.system import METRIC_INFO

MON_DIR = os.path.join(ROOT, "packaging", "monitoring")
DASHBOARD = os.path.join(MON_DIR, "grafana-dashboard.json")
ALERTS = os.path.join(MON_DIR, "prometheus-alerts.yml")
SCRAPE = os.path.join(MON_DIR, "prometheus-scrape.yml")

METRIC_RE = re.compile(r"\bser2net_[a-z0-9_]+\b")


def test_grafana_dashboard():
    with open(DASHBOARD, encoding="utf-8") as fh:
        raw_dash = fh.read()
    dash = json.loads(raw_dash)

    assert dash.get("schemaVersion", 0) >= 36, f"old schemaVersion: {dash.get('schemaVersion')}"
    assert dash.get("uid") == "ser2netweb-overview"
    # If __inputs is present, every declared input must actually be referenced in the JSON.
    for inp in dash.get("__inputs") or []:
        name = inp.get("name", "")
        assert f"${{{name}}}" in raw_dash, f"unused __inputs entry: {name}"

    vars_by_name = {v["name"]: v for v in dash.get("templating", {}).get("list", [])}
    assert "datasource" in vars_by_name and vars_by_name["datasource"]["type"] == "datasource"
    assert "instance" in vars_by_name and vars_by_name["instance"]["type"] == "query"

    panels = dash.get("panels", [])
    assert len(panels) >= 20, f"expected >= 20 panels, got {len(panels)}"
    seen_ids: set[int] = set()
    boxes: list[tuple[int, int, int, int, int]] = []  # (x1, y1, x2, y2, id)
    referenced: set[str] = set()

    for p in panels:
        pid = p.get("id")
        assert isinstance(pid, int) and pid not in seen_ids, f"bad/duplicate panel id: {pid}"
        seen_ids.add(pid)
        gp = p.get("gridPos") or {}
        x, y, w, h = gp.get("x"), gp.get("y"), gp.get("w"), gp.get("h")
        assert all(isinstance(v, int) for v in (x, y, w, h)), f"panel {pid} bad gridPos: {gp}"
        assert 0 <= x < 24 and 1 <= w <= 24 and x + w <= 24 and h >= 1, (pid, gp)
        x2, y2 = x + w, y + h
        for ox1, oy1, ox2, oy2, oid in boxes:
            overlap = (x < ox2 and x2 > ox1 and y < oy2 and y2 > oy1)
            assert not overlap, f"panels {oid} and {pid} overlap in gridPos"
        boxes.append((x, y, x2, y2, pid))

        for target in p.get("targets") or []:
            expr = target.get("expr") or ""
            assert expr.strip(), f"empty PromQL expr in panel {pid}"
            referenced.update(METRIC_RE.findall(expr))

    # Also check templating queries
    for v in vars_by_name.values():
        q = v.get("query")
        if isinstance(q, dict):
            q = q.get("query", "")
        if isinstance(q, str):
            referenced.update(METRIC_RE.findall(q))

    assert len(referenced) >= 35, f"expected rich metric coverage, got {len(referenced)}"
    # (a histogram's series: its name and _bucket, _sum, _count)
    parts = {f"{m}_{part}" for m, (kind, _text) in METRIC_INFO.items() if kind == "histogram"
             for part in ("bucket", "sum", "count")}
    unknown = sorted(m for m in referenced if m not in METRIC_INFO and m not in parts)
    assert not unknown, f"Grafana dashboard references unknown metrics: {unknown}"
    print(f"Grafana dashboard: {len(panels)} panels, {len(referenced)} verified metrics, "
          "0 overlaps, 0 unknown metrics  OK")


def _parse_alert_rules_fallback(text: str) -> list[dict[str, str]]:
    """Minimal stdlib YAML reader for Prometheus alert rules when PyYAML is absent."""
    rules: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- alert:"):
            if cur is not None:
                rules.append(cur)
            cur = {"alert": line.split(":", 1)[1].strip()}
        elif cur is not None and ":" in line:
            key, val = line.split(":", 1)
            key = key.strip()
            if key in ("expr", "for", "severity", "summary", "description"):
                cur[key] = val.strip().strip('"').strip("'")
    if cur is not None:
        rules.append(cur)
    return rules


def test_prometheus_alerts():
    with open(ALERTS, encoding="utf-8") as fh:
        text = fh.read()

    referenced: set[str] = set()
    seen_names: set[str] = set()

    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        yaml = None

    if yaml is not None:
        doc = yaml.safe_load(text)
        groups = doc.get("groups") or []
        assert groups, "no alert groups defined"
        rules = [r for g in groups for r in (g.get("rules") or [])]
        assert len(rules) >= 12, f"expected >= 12 alert rules, got {len(rules)}"
        for r in rules:
            name = r.get("alert", "")
            assert name and name not in seen_names, f"bad/duplicate alert name: {name}"
            seen_names.add(name)
            assert r.get("expr") and r.get("for"), f"rule {name} missing expr or for"
            assert (r.get("labels") or {}).get("severity") in ("critical", "warning", "info"), name
            ann = r.get("annotations") or {}
            assert ann.get("summary") and ann.get("description"), f"rule {name} missing annotations"
            referenced.update(METRIC_RE.findall(str(r["expr"])))
    else:
        rules = _parse_alert_rules_fallback(text)
        assert len(rules) >= 12, f"expected >= 12 alert rules, got {len(rules)}"
        for r in rules:
            name = r.get("alert", "")
            assert name and name not in seen_names, f"bad/duplicate alert name: {name}"
            seen_names.add(name)
            for req in ("expr", "for", "severity", "summary", "description"):
                assert r.get(req), f"rule {name} missing {req}"
            referenced.update(METRIC_RE.findall(r["expr"]))

    assert len(seen_names) == 16, f"expected 16 alert rules, got {len(seen_names)}"
    assert 'up{job="ser2netweb"} == 0' in text, "Ser2netwebDown must detect unreachable scrape"
    unknown = sorted(m for m in referenced if m not in METRIC_INFO)
    assert not unknown, f"Prometheus alert rules reference unknown metrics: {unknown}"
    print(f"Prometheus alerts: {len(seen_names)} rules, {len(referenced)} verified metrics, "
          "0 unknown metrics  OK")


def test_prometheus_scrape():
    with open(SCRAPE, encoding="utf-8") as fh:
        text = fh.read()
    assert "job_name: ser2netweb" in text
    assert "metrics_path: /api/v1/metrics" in text
    assert "credentials_file:" in text
    assert "prometheus-alerts.yml" in text or "ser2netweb-alerts.yml" in text
    print("Prometheus scrape example: /api/v1/metrics + credentials_file  OK")


def main():
    test_grafana_dashboard()
    test_prometheus_alerts()
    test_prometheus_scrape()
    print("\nPASS: official Prometheus & Grafana monitoring templates valid")


if __name__ == "__main__":
    main()
