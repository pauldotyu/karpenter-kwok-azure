"""Core logic for the kwok workload simulation.

The pure functions (profile parsing, manifest rendering, price lookup, report
formatting) live at the top and are covered by tests/test_simulation.py,
which runs without a cluster. The cluster-facing functions shell out to
kubectl and are exercised by the opt-in tests in tests/test_cluster_e2e.py.
"""
from __future__ import annotations

import json
import re
import subprocess
import time

SIM_LABEL_KEY = "app.kubernetes.io/managed-by"
SIM_LABEL_VALUE = "kwok-sim"
SIM_LABEL = f"{SIM_LABEL_KEY}={SIM_LABEL_VALUE}"
PAUSE_IMAGE = "registry.k8s.io/pause:3.9"
MONTHLY_HOURS = 730
CAPACITY_TYPE_KEY = "karpenter.sh/capacity-type"
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


class ProfileError(ValueError):
    """The workload profile is not in the format this tool understands."""


# --- profile parsing -------------------------------------------------------


def _parse_scalar(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            pass
    return value


def parse_profile(text):
    """Parse the constrained YAML subset used by workloads.yaml.

    The format is intentionally small: a top-level `workloads:` key followed
    by list items of `key: value` pairs. Scalars may be quoted; numbers are
    converted to int/float. Full-line comments are allowed. Anchors, deeper
    nesting, and multi-line scalars are rejected with a line number. If this
    format ever needs to grow, swap this function for PyYAML.
    """
    workloads = []
    current = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "workloads:":
            continue
        if stripped.startswith("- "):
            current = {}
            workloads.append(current)
            stripped = stripped[2:].strip()
            if not stripped:
                continue
        if current is None:
            raise ProfileError(
                f"line {lineno}: expected workload items under 'workloads:', got {stripped!r}"
            )
        key, sep, value = stripped.partition(":")
        if not sep:
            raise ProfileError(f"line {lineno}: expected 'key: value', got {stripped!r}")
        current[key.strip()] = _parse_scalar(value.strip())

    required = {"name", "replicas", "cpu", "memory"}
    seen = set()
    for index, workload in enumerate(workloads):
        missing = required - set(workload)
        if missing:
            raise ProfileError(
                f"workload {index} ({workload.get('name', '?')}) is missing: "
                f"{', '.join(sorted(missing))}"
            )
        name = str(workload["name"])
        if not _DNS_LABEL.match(name):
            raise ProfileError(
                f"workload {index}: name {name!r} must be a lowercase DNS label "
                "(a-z, 0-9, '-', at most 63 characters)"
            )
        if name in seen:
            raise ProfileError(f"workload {index}: duplicate name {name!r}")
        seen.add(name)
        replicas = workload["replicas"]
        if not isinstance(replicas, int) or replicas < 0:
            raise ProfileError(
                f"workload {index} ({name}): replicas must be a non-negative integer, "
                f"got {replicas!r}"
            )
    return workloads


# --- manifest rendering ----------------------------------------------------


def render_deployments(workloads):
    """Turn parsed workloads into Deployment manifests (plain dicts)."""
    deployments = []
    for workload in workloads:
        name = str(workload["name"])
        labels = {"app": name, SIM_LABEL_KEY: SIM_LABEL_VALUE}
        deployments.append({
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "labels": dict(labels)},
            "spec": {
                "replicas": int(workload["replicas"]),
                "selector": {"matchLabels": {"app": name}},
                "template": {
                    "metadata": {"labels": dict(labels)},
                    "spec": {
                        "containers": [{
                            "name": "main",
                            "image": PAUSE_IMAGE,
                            "resources": {"requests": {
                                "cpu": str(workload["cpu"]),
                                "memory": str(workload["memory"]),
                            }},
                        }],
                    },
                },
            },
        })
    return deployments


# --- pricing ---------------------------------------------------------------


def price_of(catalog, instance_type, capacity_type):
    """Return the hourly price for one offering, or None if not in the catalog."""
    for item in catalog:
        if item["name"] != instance_type:
            continue
        for offering in item["offerings"]:
            for requirement in offering["requirements"]:
                if (requirement["key"] == CAPACITY_TYPE_KEY
                        and capacity_type in requirement["values"]):
                    return offering["price"]
    return None


def monthly_cost(hourly, hours=MONTHLY_HOURS):
    return hourly * hours


# --- placement and report --------------------------------------------------


def placement_from_pods(pods):
    """Group simulation pods by node, then by app label."""
    by_node = {}
    for pod in pods:
        node = pod.get("spec", {}).get("nodeName", "UNSCHEDULED")
        app = pod.get("metadata", {}).get("labels", {}).get("app", "?")
        counts = by_node.setdefault(node, {})
        counts[app] = counts.get(app, 0) + 1
    placements = []
    for node in sorted(by_node):
        apps = sorted(by_node[node].items())
        placements.append({
            "node": node,
            "pods": sum(count for _, count in apps),
            "apps": apps,
        })
    return placements


def format_report(nodes, placements, pending, hours=MONTHLY_HOURS):
    """Build the text report. nodes: list of dicts with name/sku/capacity/cpu/price."""
    lines = ["", "== Nodes provisioned =="]
    # kwok node names run ~55 chars (kwok-default-<id>-<word>-<n>-<hash>-<number>)
    lines.append(f"{'NODE':<60}{'SKU':<20}{'CAPACITY':<10}{'CPU':<8}{'PRICE/hr':>10}")
    total = 0.0
    for node in nodes:
        price = node["price"]
        price_text = f"{price:.6f}" if price is not None else "n/a"
        if price is not None:
            total += price
        lines.append(
            f"{node['name']:<60}{node['sku']:<20}{node['capacity']:<10}"
            f"{node['cpu']:<8}{price_text:>10}"
        )

    lines += ["", "== Workload placement =="]
    for placement in placements:
        apps = ", ".join(f"{app}x{count}" for app, count in placement["apps"])
        lines.append(f"{placement['node']}: {placement['pods']} pod(s) [{apps}]")

    lines += ["", "== Cost =="]
    lines.append(f"hourly:  ${total:.4f}")
    lines.append(f"monthly: ${monthly_cost(total, hours):.2f} ({hours} hours)")
    return "\n".join(lines)


# --- cluster operations ----------------------------------------------------


def kubectl(*args, stdin=None):
    proc = subprocess.run(
        ["kubectl", *args], input=stdin, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def kwok_nodes():
    out = kubectl("get", "nodes", "-o", "name")
    return [line for line in out.splitlines() if line.startswith("node/kwok")]


def pending_sim_pods():
    out = kubectl("get", "pods", "-l", SIM_LABEL,
                  "--field-selector=status.phase=Pending", "--no-headers")
    return [line for line in out.splitlines() if line.strip()]


def delete_sim_deployments():
    kubectl("delete", "deployments", "-l", SIM_LABEL, "--ignore-not-found", "--wait=true")


def apply_deployments(deployments):
    payload = json.dumps({"apiVersion": "v1", "kind": "List", "items": deployments})
    kubectl("apply", "-f", "-", stdin=payload)


def fetch_catalog(configmap="azure-instance-types", namespace="kube-system"):
    out = kubectl("get", "configmap", configmap, "-n", namespace,
                  "-o", "jsonpath={.data.instance_types\\.json}")
    return json.loads(out)


def node_facts(node):
    out = json.loads(kubectl("get", node, "-o", "json"))
    labels = out["metadata"]["labels"]
    return {
        "name": node.removeprefix("node/"),
        "sku": labels.get("node.kubernetes.io/instance-type", "?"),
        "capacity": labels.get("karpenter.sh/capacity-type", "?"),
        "cpu": out["status"]["capacity"]["cpu"],
    }


def sim_pods():
    return json.loads(kubectl("get", "pods", "-l", SIM_LABEL, "-o", "json"))["items"]


def wait_for_nodes_to_drain(timeout=180, interval=5):
    """Wait until no simulated nodes remain. Returns True if they drained."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not kwok_nodes():
            return True
        time.sleep(interval)
    return not kwok_nodes()


def wait_for_settling(timeout=180, interval=5, stable_checks=3):
    """Wait until no sim pods are Pending and the node count holds steady."""
    deadline = time.monotonic() + timeout
    previous_count = -1
    stable = 0
    while time.monotonic() < deadline:
        time.sleep(interval)
        count = len(kwok_nodes())
        pending = len(pending_sim_pods())
        if count == previous_count and pending == 0:
            stable += 1
            if stable >= stable_checks:
                return True
        else:
            stable = 0
        previous_count = count
    return False