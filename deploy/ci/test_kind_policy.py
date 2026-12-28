"""Static guard tests. Native chart rendering is performed separately with Helm."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1] / "kubernetes"


def read(path):
    return yaml.safe_load((ROOT / path).read_text())


def test_kind_chart_default_is_local_and_hpa_off():
    kind = read("kind.yaml")
    values = read("chart/values.yaml")
    assert kind["networking"]["apiServerAddress"] == "127.0.0.1"
    assert re.fullmatch(r"kindest/node:[^@]+@sha256:[a-f0-9]{64}", kind["nodes"][0]["image"])
    assert values["localKind"]
    assert values["image"]["pullPolicy"] == "Never"
    assert values["autoscaling"]["enabled"] is False
    assert re.fullmatch(r"pgvector/pgvector:[^@]+@sha256:[a-f0-9]{64}", values["database"]["image"])


def test_argocd_source_and_scope_require_manual_sync():
    project = read("argocd/project.yaml")
    app = read("argocd/application.example.yaml")
    assert project["spec"]["sourceRepos"] == ["https://github.com/APLonly/verikyb.git"]
    assert project["spec"]["destinations"] == [{"server": "https://kubernetes.default.svc", "namespace": "verikyb-kind"}]
    assert project["spec"]["clusterResourceWhitelist"] == []
    assert "automated" not in app["spec"]["syncPolicy"]
    assert app["spec"]["source"]["targetRevision"] == "REPLACE_WITH_APPROVED_COMMIT"
