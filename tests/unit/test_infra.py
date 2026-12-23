import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from prometheus_client.metrics import MetricWrapperBase

from common import metrics

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "infra/k8s/base"
DASHBOARD = BASE / "grafana/dashboards/pipeline-health.json"
ALERTS = BASE / "prometheus/alerts.yml"
PROMETHEUS_CONFIG = BASE / "prometheus/prometheus.yml"
WORKFLOW = ROOT / ".github/workflows/deploy.yml"
TOPICS_SCRIPT = ROOT / "infra/redpanda/configure_topics.sh"
PREFLIGHT_SCRIPT = ROOT / "infra/deploy/preflight.sh"

SERVICES = ["ingest", "classifier", "adjudicator"]
TARGET_LABELS = {"job", "pod", "namespace", "instance"}
KEYWORDS = {"and", "or", "unless", "by", "without", "on", "ignoring", "group_left"}


def _known_metrics() -> dict[str, set[str]]:
    """Every sample name the services expose, mapped to its label names."""
    suffixes = {
        "counter": ["_total"],
        "gauge": [""],
        "histogram": ["_bucket", "_sum", "_count"],
    }
    known: dict[str, set[str]] = {
        "up": set(),
        "ALERTS": {"alertname", "alertstate"},
    }
    for obj in vars(metrics).values():
        if not isinstance(obj, MetricWrapperBase):
            continue
        for family in obj.describe():
            for suffix in suffixes[family.type]:
                labels = set(obj._labelnames)
                if suffix == "_bucket":
                    labels.add("le")
                known[family.name + suffix] = labels
    return known


def _metric_names(expr: str) -> set[str]:
    stripped = re.sub(r"\{[^}]*\}|\[[^\]]*\]|\"[^\"]*\"", "", expr)
    stripped = re.sub(r"\b(by|without)\s*\([^)]*\)", "", stripped)
    names = re.findall(r"(?<![\w$])[a-zA-Z_]\w*(?![\w(])(?!\s*\()", stripped)
    return set(names) - KEYWORDS


def _used_labels(expr: str) -> set[str]:
    labels: set[str] = set()
    for selector in re.findall(r"\{([^}]*)\}", expr):
        labels.update(re.findall(r"(\w+)\s*(?:=~|!~|!=|=)", selector))
    for clause in re.findall(r"\b(?:by|without)\s*\(([^)]*)\)", expr):
        labels.update(part.strip() for part in clause.split(",") if part.strip())
    return labels


def _panels() -> list[dict[str, Any]]:
    panels: list[dict[str, Any]] = json.loads(DASHBOARD.read_text())["panels"]
    return panels


def _alert_rules() -> dict[str, dict[str, Any]]:
    groups = yaml.safe_load(ALERTS.read_text())["groups"]
    return {rule["alert"]: rule for group in groups for rule in group["rules"]}


def _expressions() -> list[str]:
    panel_exprs = [target["expr"] for panel in _panels() for target in panel["targets"]]
    return panel_exprs + [rule["expr"] for rule in _alert_rules().values()]


def test_queries_use_only_metrics_and_labels_that_exist() -> None:
    known = _known_metrics()
    for expr in _expressions():
        names = _metric_names(expr)
        assert names, expr
        unknown = {n for n in names if n not in known and not n.startswith("redpanda_")}
        assert not unknown, f"{expr}: unknown metrics {unknown}"
        allowed = TARGET_LABELS.union(*(known.get(n, set()) for n in names))
        assert _used_labels(expr) <= allowed, f"{expr}: unknown labels"


def test_legends_name_only_labels_the_query_keeps() -> None:
    known = _known_metrics()
    for panel in _panels():
        for target in panel["targets"]:
            legend = set(re.findall(r"\{\{(\w+)\}\}", target.get("legendFormat", "")))
            expr = target["expr"]
            grouped = re.search(r"\bby\s*\(([^)]*)\)", expr)
            if grouped:
                available = {part.strip() for part in grouped.group(1).split(",")}
            else:
                available = TARGET_LABELS.union(*(known.get(n, set()) for n in _metric_names(expr)))
            assert legend <= available, f"{panel['title']}: {legend - available}"


def test_gauges_other_services_export_as_zero_are_read_from_the_classifier() -> None:
    for expr in _expressions():
        for name in ("postgres_database_bytes", "adjudicator_daily_budget_used_ratio"):
            if name in expr:
                assert f'{name}{{job="classifier"}}' in expr


def test_panel_ids_are_unique_and_panels_do_not_overlap() -> None:
    panels = _panels()
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids))
    cells: set[tuple[int, int]] = set()
    for panel in panels:
        pos = panel["gridPos"]
        assert pos["x"] + pos["w"] <= 24, panel["title"]
        covered = {
            (x, y)
            for x in range(pos["x"], pos["x"] + pos["w"])
            for y in range(pos["y"], pos["y"] + pos["h"])
        }
        assert not cells & covered, panel["title"]
        cells |= covered


def test_dashboard_shows_the_pipeline_metrics() -> None:
    shown = set().union(*(_metric_names(t["expr"]) for p in _panels() for t in p["targets"]))
    assert {
        "moderation_verdicts_total",
        "moderation_verdict_latency_seconds_bucket",
        "ingest_lang_skipped_total",
        "classifier_persist_failures_total",
        "postgres_database_bytes",
        "adjudicator_daily_budget_used_ratio",
        "adjudicator_requests_total",
        "moderation_dead_lettered_total",
        "ALERTS",
    } <= shown
    assert set(range(1, 9)) <= {panel["id"] for panel in _panels()}


def test_latency_quantiles_group_by_bucket() -> None:
    quantiles = [expr for expr in _expressions() if "histogram_quantile" in expr]
    assert quantiles
    for expr in quantiles:
        grouped = re.search(r"\bby\s*\(([^)]*)\)", expr)
        assert grouped, expr
        assert "le" in [part.strip() for part in grouped.group(1).split(",")], expr


def test_dlq_panel_counts_every_counted_dlq_write_once() -> None:
    (panel,) = [p for p in _panels() if p["id"] == 17]
    exprs = [target["expr"] for target in panel["targets"]]
    assert any("moderation_dead_lettered_total" in e for e in exprs)
    assert any("classifier_persist_failures_total" in e for e in exprs)
    assert any('adjudicator_dlq_total{reason!="processing_failed"}' in e for e in exprs)
    legends = [target["legendFormat"] for target in panel["targets"]]
    assert len(set(legends)) == len(legends) == 3
    assert "ingest" in panel["description"].lower()


@pytest.mark.parametrize("name", ["ingest", "classifier", "adjudicator", "cloudflared"])
def test_deployments_do_not_surge(name: str) -> None:
    manifest = yaml.safe_load((BASE / name / "deployment.yaml").read_text())
    assert manifest["spec"]["strategy"] == {"type": "Recreate"}


def test_alert_rules() -> None:
    rules = _alert_rules()
    assert {name: rule["for"] for name, rule in rules.items()} == {
        "ClassifierLagGrowing": "10m",
        "VerdictWritesFailing": "5m",
        "DatabaseNearlyFull": "10m",
        "ServiceDown": "5m",
    }
    assert rules["ClassifierLagGrowing"]["expr"] == "classifier_consumer_lag > 1000"
    assert rules["VerdictWritesFailing"]["expr"] == (
        "sum(rate(classifier_persist_failures_total[5m])) > 0"
    )
    assert rules["DatabaseNearlyFull"]["expr"] == (
        'postgres_database_bytes{job="classifier"} > 4e8'
    )
    down = rules["ServiceDown"]["expr"]
    assert 'up{job=~"ingest|classifier|adjudicator"} == 0' in down
    for service in SERVICES:
        assert f'or absent(up{{job="{service}"}})' in down


def test_prometheus_loads_the_alert_rules() -> None:
    config = yaml.safe_load(PROMETHEUS_CONFIG.read_text())
    assert config["rule_files"] == ["alerts.yml"]


def _workflow() -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text())
    return loaded


def test_workflow_builds_the_image_each_manifest_runs() -> None:
    build = _workflow()["jobs"]["build"]
    assert build["strategy"]["matrix"]["service"] == SERVICES
    text = WORKFLOW.read_text()
    assert "${{ matrix.service }}-service:0.1.0" in text
    for service in SERVICES:
        manifest = (BASE / service / "deployment.yaml").read_text()
        assert f"image: {service}-service:0.1.0" in manifest


def test_workflow_triggers_on_everything_it_deploys() -> None:
    # YAML 1.1 reads the bare key `on` as True.
    paths = _workflow()[True]["push"]["paths"]
    assert {
        "src/**",
        "docker/**",
        "prompts/**",
        "infra/k8s/base/**",
        "pyproject.toml",
        "models/lexicons/**",
        ".github/workflows/deploy.yml",
        "scripts/download_fasttext_model.sh",
    } <= set(paths)


def test_workflow_deploys_the_tested_commit_in_order() -> None:
    deploy = _workflow()["jobs"]["deploy"]
    assert deploy["environment"] == "production"
    script = "\n".join(step.get("run", "") for step in deploy["steps"])
    assert "git pull" not in script
    assert 'git checkout --detach "$1"' in script
    assert "for service in classifier adjudicator ingest; do" in script
    assert script.index("ctr images import") < script.index("kubectl apply -k")
    assert not re.search(r"apply.*(redpanda|redis|cloudflared)", script)


def _deploy_runs() -> list[str]:
    return [step.get("run", "") for step in _workflow()["jobs"]["deploy"]["steps"]]


def test_workflow_checks_for_stopped_services_before_touching_the_node() -> None:
    runs = _deploy_runs()
    remote = [run for run in runs if re.search(r"\b(ssh|scp) -i\b", run)]
    assert "< infra/deploy/preflight.sh" in remote[0]
    first_apply = next(i for i, run in enumerate(runs) if "kubectl apply" in run)
    assert runs.index(remote[0]) < first_apply
    assert not any("spec.replicas" in run for run in runs)


def test_workflow_passes_start_stopped_without_interpolating_it() -> None:
    start_stopped = _workflow()[True]["workflow_dispatch"]["inputs"]["start_stopped"]
    assert start_stopped["type"] == "boolean"
    assert start_stopped["default"] is False
    assert start_stopped["description"] == (
        "Start services that are at 0 replicas or not created yet"
    )
    for job in _workflow()["jobs"].values():
        for step in job["steps"]:
            assert "${{ inputs" not in step.get("run", "")
            assert "${{ secrets" not in step.get("run", "")
    (preflight,) = [
        step
        for step in _workflow()["jobs"]["deploy"]["steps"]
        if "preflight.sh" in step.get("run", "")
    ]
    assert preflight["env"]["START_STOPPED"] == "${{ inputs.start_stopped }}"
    assert '"${START_STOPPED:-false}"' in preflight["run"]


def test_every_remote_script_stops_on_errors() -> None:
    scripts = [PREFLIGHT_SCRIPT.read_text()]
    for run in _deploy_runs():
        heredocs = re.findall(r"<<'EOF'\n(.*?)\n\s*EOF\b", run, re.DOTALL)
        calls = re.findall(r"\bssh -i\b", run)
        assert len(calls) == len(heredocs) + run.count("< infra/deploy/preflight.sh"), run
        scripts += heredocs
    assert len(scripts) > 1
    for script in scripts:
        lines = [line for line in script.splitlines() if line and not line.startswith("#")]
        assert lines[0] == "set -euo pipefail", script


def _run_preflight(
    tmp_path: Path, args: list[str], **replicas: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Runs the preflight against a stub kubectl; all services are at 1 unless given."""
    calls = tmp_path / "calls"
    stub = tmp_path / "kubectl"
    stub.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'eval state="\\$STATE_${2#deployment/}"\n'
        'case "$state" in\n'
        "  missing)\n"
        '    case "$*" in *--ignore-not-found*) exit 0 ;; esac\n'
        '    echo "Error from server (NotFound)" >&2; exit 1 ;;\n'
        '  error) echo "connection to the server was refused" >&2; exit 1 ;;\n'
        '  *) printf %s "$state" ;;\n'
        "esac\n"
    )
    stub.chmod(0o755)
    env = {f"STATE_{service}": replicas.get(service, "1") for service in SERVICES}
    env["PATH"] = f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin"
    result = subprocess.run(
        ["/bin/bash", "-s", "--", *args],
        input=PREFLIGHT_SCRIPT.read_text(),
        env=env,
        capture_output=True,
        text=True,
    )
    made = calls.read_text().splitlines() if calls.exists() else []
    assert all(call.startswith("get deployment/") for call in made), made
    return result, made


@pytest.mark.parametrize("args", [["false"], [], ["true"]])
def test_preflight_passes_when_every_service_is_running(
    tmp_path: Path, args: list[str]
) -> None:
    result, calls = _run_preflight(tmp_path, args)
    assert result.returncode == 0, result.stderr
    assert len(calls) == len(SERVICES)


@pytest.mark.parametrize("state", ["0", "missing"])
@pytest.mark.parametrize("args", [["false"], []])
def test_preflight_refuses_to_start_a_stopped_service(
    tmp_path: Path, state: str, args: list[str]
) -> None:
    result, _ = _run_preflight(tmp_path, args, classifier=state, ingest=state)
    assert result.returncode != 0
    assert "classifier ingest" in result.stderr
    assert "adjudicator" not in result.stderr
    assert "start_stopped" in result.stderr


@pytest.mark.parametrize("state", ["0", "missing"])
def test_preflight_allows_a_stopped_service_when_asked(tmp_path: Path, state: str) -> None:
    result, _ = _run_preflight(tmp_path, ["true"], adjudicator=state)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("args", [["false"], ["true"]])
def test_preflight_reports_other_kubectl_errors_as_they_are(
    tmp_path: Path, args: list[str]
) -> None:
    result, _ = _run_preflight(tmp_path, args, classifier="error")
    assert result.returncode != 0
    assert "connection to the server was refused" in result.stderr
    assert "start_stopped" not in result.stderr


def _run_topics_script(
    tmp_path: Path, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    calls = tmp_path / "calls"
    stub = tmp_path / "kubectl"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n')
    stub.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", str(TOPICS_SCRIPT)],
        env={"PATH": f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin", **env},
        capture_output=True,
        text=True,
    )
    return result, calls.read_text().splitlines() if calls.exists() else []


SIZES = {
    "ESCALATE_RETENTION_BYTES": "11",
    "VERDICTS_RETENTION_BYTES": "22",
    "DLQ_RETENTION_BYTES": "33",
}


@pytest.mark.parametrize("missing", list(SIZES))
def test_topics_script_changes_nothing_when_a_size_is_missing(
    tmp_path: Path, missing: str
) -> None:
    env = {name: value for name, value in SIZES.items() if name != missing}
    result, calls = _run_topics_script(tmp_path, env)
    assert result.returncode != 0
    assert missing in result.stderr
    assert calls == []


def test_topics_script_sets_retention_and_prints_it(tmp_path: Path) -> None:
    result, calls = _run_topics_script(tmp_path, SIZES)
    assert result.returncode == 0, result.stderr
    prefix = "exec redpanda-0 -- rpk topic "
    assert calls == [
        f"{prefix}alter-config {topic} --set retention.ms=86400000 --set retention.bytes={size}"
        for topic, size in [
            ("posts.raw", "536870912"),
            ("moderation.escalate", "11"),
            ("moderation.verdicts", "22"),
            ("moderation.dlq", "33"),
        ]
    ] + [
        f"{prefix}describe posts.raw moderation.escalate moderation.verdicts moderation.dlq -c"
    ]
