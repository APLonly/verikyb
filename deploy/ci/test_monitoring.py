"""Keep the optional local monitoring overlay isolated and synthetic."""

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1] / "observability"


def read(path):
    return yaml.safe_load((ROOT / path).read_text())


def test_monitoring_images_and_private_ports():
    compose = read("compose.yaml")
    for name, service in compose["services"].items():
        assert re.fullmatch(r"[^@]+@sha256:[a-f0-9]{64}", service["image"])
        assert service["read_only"]
        assert "ALL" in service["cap_drop"]
        assert service.get("ports", []) == (["127.0.0.1:3000:3000"] if name == "grafana" else [])
        assert "storage" not in service["networks"]
    assert compose["networks"]["monitor"]["internal"] is True
    assert compose["services"]["grafana"]["networks"] == ["monitor", "dashboard"]
    assert not compose["networks"]["dashboard"]
    assert compose["services"]["grafana"]["environment"]["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Viewer"


def test_only_synthetic_otlp_metrics_and_private_endpoints():
    config = read("otel.yaml")
    assert set(config["service"]["pipelines"]) == {"metrics"}
    assert set(config["exporters"]) == {"prometheus"}
    assert config["processors"]["filter/synthetic"]["metrics"]["metric"] == ['name != "verikyb.synthetic.requests"']
    assert "keep_keys(attributes, [])" in str(config["processors"]["transform/sanitize"])
    scrape = read("prometheus.yaml")
    targets = {t for j in scrape["scrape_configs"] for s in j["static_configs"] for t in s["targets"]}
    assert targets == {"http://api:8000/health", "http://ui:5000/login", "collector:9464"}
    dashboard = json.loads((ROOT / "grafana/dashboards/private-runtime.json").read_text())
    assert dashboard["uid"] == "verikyb-private-runtime"
    assert len(dashboard["panels"]) == 4
