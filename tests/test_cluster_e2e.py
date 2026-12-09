"""End-to-end tests that mutate a live Kubernetes cluster.

Skipped by default. Run with:

    KWOK_SIM_CLUSTER_TESTS=1 pytest -m cluster

Requirements: kubectl pointed at a cluster with the kwok provider, the
Karpenter controller, and the azure-instance-types ConfigMap already
deployed (see the README). The test applies a tiny workload profile, then
checks structural outcomes: a simulated node appeared, no pods were left
Pending, and the cost total is positive. It does not pin exact SKUs or
prices, because retail prices drift.
"""
import os

import pytest

import simulation as sim

pytestmark = pytest.mark.cluster


@pytest.fixture(autouse=True)
def require_opt_in():
    if os.environ.get("KWOK_SIM_CLUSTER_TESTS") != "1":
        pytest.skip("set KWOK_SIM_CLUSTER_TESTS=1 to run live-cluster tests")


@pytest.fixture
def clean_cluster(require_opt_in):
    sim.delete_sim_deployments()
    sim.wait_for_nodes_to_drain()
    yield
    sim.delete_sim_deployments()
    sim.wait_for_nodes_to_drain()


def test_simulation_places_workload(clean_cluster):
    workloads = sim.parse_profile(
        "workloads:\n  - name: e2e\n    replicas: 2\n    cpu: 100m\n    memory: 128Mi\n"
    )

    sim.apply_deployments(sim.render_deployments(workloads))
    assert sim.wait_for_settling(), "workloads did not settle; check karpenter logs"

    nodes = sim.kwok_nodes()
    assert nodes, "no simulated node was provisioned"

    pods = sim.sim_pods()
    assert len(pods) == 2
    assert not sim.pending_sim_pods(), "pods were left Pending"
    assert all(p["spec"].get("nodeName") for p in pods)

    catalog = sim.fetch_catalog()
    facts_list = [sim.node_facts(n) for n in nodes]
    prices = []
    for facts in facts_list:
        price = sim.price_of(catalog, facts["sku"], facts["capacity"])
        assert price is not None, f"{facts['sku']} missing from catalog"
        prices.append(price)
        facts["price"] = price

    report = sim.format_report(facts_list, sim.placement_from_pods(pods), pending=0)
    assert "== Cost ==" in report
    assert sim.monthly_cost(sum(prices)) > 0