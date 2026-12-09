"""Unit tests for the pure logic in simulation.py. These run without a cluster."""
import pytest

import simulation as sim


SAMPLE_PROFILE = """\
# sample profile
workloads:
  - name: api
    replicas: 3
    cpu: 500m
    memory: 512Mi
  - name: worker
    replicas: 10
    cpu: "1"
    memory: 2Gi
"""


class TestParseProfile:
    def test_parses_the_sample_format(self):
        workloads = sim.parse_profile(SAMPLE_PROFILE)
        assert len(workloads) == 2
        assert workloads[0] == {"name": "api", "replicas": 3, "cpu": "500m", "memory": "512Mi"}
        # quoted "1" stays a string so kubernetes sees cpu: "1", not 1
        assert workloads[1]["cpu"] == "1"
        assert workloads[1]["replicas"] == 10

    def test_numbers_are_converted(self):
        workloads = sim.parse_profile(
            'workloads:\n  - name: x\n    replicas: 2\n    cpu: 1.5\n    memory: 1Gi\n'
        )
        assert workloads[0]["replicas"] == 2
        assert workloads[0]["cpu"] == 1.5

    def test_blank_lines_and_comments_are_ignored(self):
        text = "\n# comment\nworkloads:\n\n  # another\n  - name: x\n    replicas: 1\n    cpu: 1\n    memory: 1Gi\n"
        assert len(sim.parse_profile(text)) == 1

    def test_missing_key_is_rejected(self):
        with pytest.raises(sim.ProfileError, match="missing: memory"):
            sim.parse_profile("workloads:\n  - name: x\n    replicas: 1\n    cpu: 1\n")

    def test_item_outside_list_is_rejected(self):
        with pytest.raises(sim.ProfileError, match="line 1"):
            sim.parse_profile("name: x\n")

    def test_line_without_colon_is_rejected(self):
        with pytest.raises(sim.ProfileError, match="line 2"):
            sim.parse_profile("workloads:\n  - name x\n    replicas: 1\n    cpu: 1\n    memory: 1Gi\n")

    @pytest.mark.parametrize("name", ["Api", "api_v2", "-api", "a" * 64])
    def test_invalid_name_is_rejected(self, name):
        with pytest.raises(sim.ProfileError, match="DNS label"):
            sim.parse_profile(f"workloads:\n  - name: {name}\n    replicas: 1\n    cpu: 1\n    memory: 1Gi\n")

    def test_duplicate_name_is_rejected(self):
        item = "  - name: x\n    replicas: 1\n    cpu: 1\n    memory: 1Gi\n"
        with pytest.raises(sim.ProfileError, match="duplicate name"):
            sim.parse_profile("workloads:\n" + item + item)

    @pytest.mark.parametrize("replicas", ["two", "1.5", "-1"])
    def test_invalid_replicas_is_rejected(self, replicas):
        with pytest.raises(sim.ProfileError, match="replicas must be"):
            sim.parse_profile(f"workloads:\n  - name: x\n    replicas: {replicas}\n    cpu: 1\n    memory: 1Gi\n")


class TestRenderDeployments:
    def test_renders_expected_structure(self):
        workloads = sim.parse_profile(SAMPLE_PROFILE)
        (deployment,) = sim.render_deployments(workloads[:1])
        assert deployment["apiVersion"] == "apps/v1"
        assert deployment["kind"] == "Deployment"
        assert deployment["metadata"]["name"] == "api"
        assert deployment["metadata"]["labels"][sim.SIM_LABEL_KEY] == sim.SIM_LABEL_VALUE
        assert deployment["spec"]["replicas"] == 3
        assert deployment["spec"]["selector"]["matchLabels"] == {"app": "api"}
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        assert container["image"] == sim.PAUSE_IMAGE
        assert container["resources"]["requests"] == {"cpu": "500m", "memory": "512Mi"}

    def test_cpu_and_memory_are_strings(self):
        workloads = sim.parse_profile(
            'workloads:\n  - name: x\n    replicas: 1\n    cpu: 2\n    memory: 4Gi\n'
        )
        (deployment,) = sim.render_deployments(workloads)
        requests = deployment["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]
        assert requests == {"cpu": "2", "memory": "4Gi"}


CATALOG = [
    {
        "name": "Standard_D2s_v5",
        "offerings": [
            {"price": 0.096, "available": True, "compatible": True,
             "requirements": [{"key": "karpenter.sh/capacity-type", "operator": "In", "values": ["on-demand"]},
                              {"key": "topology.kubernetes.io/zone", "operator": "In", "values": ["azure-eastus-1"]}]},
            {"price": 0.0192, "available": True, "compatible": True,
             "requirements": [{"key": "karpenter.sh/capacity-type", "operator": "In", "values": ["spot"]},
                              {"key": "topology.kubernetes.io/zone", "operator": "In", "values": ["azure-eastus-2"]}]},
        ],
        "architecture": "amd64",
        "operatingSystems": ["linux"],
        "resources": {"cpu": "2", "memory": "8192Mi"},
    }
]


class TestPricing:
    def test_finds_spot_and_on_demand(self):
        assert sim.price_of(CATALOG, "Standard_D2s_v5", "spot") == 0.0192
        assert sim.price_of(CATALOG, "Standard_D2s_v5", "on-demand") == 0.096

    def test_unknown_sku_or_capacity_returns_none(self):
        assert sim.price_of(CATALOG, "Standard_E2s_v5", "spot") is None
        assert sim.price_of(CATALOG, "Standard_D2s_v5", "reserved") is None

    def test_capacity_type_found_regardless_of_requirement_order(self):
        item = CATALOG[0]
        reordered = [dict(item, offerings=[
            dict(o, requirements=list(reversed(o["requirements"]))) for o in item["offerings"]
        ])]
        assert sim.price_of(reordered, "Standard_D2s_v5", "spot") == 0.0192

    def test_monthly_cost(self):
        assert sim.monthly_cost(0.1302) == pytest.approx(95.046)
        assert sim.monthly_cost(1.0, hours=100) == 100.0


class TestPlacement:
    def test_groups_pods_by_node_and_app(self):
        pods = [
            {"spec": {"nodeName": "node-b"}, "metadata": {"labels": {"app": "worker"}}},
            {"spec": {"nodeName": "node-a"}, "metadata": {"labels": {"app": "api"}}},
            {"spec": {"nodeName": "node-b"}, "metadata": {"labels": {"app": "worker"}}},
            {"metadata": {"labels": {"app": "stuck"}}},  # unscheduled
        ]
        placements = sim.placement_from_pods(pods)
        assert placements == [
            {"node": "UNSCHEDULED", "pods": 1, "apps": [("stuck", 1)]},
            {"node": "node-a", "pods": 1, "apps": [("api", 1)]},
            {"node": "node-b", "pods": 2, "apps": [("worker", 2)]},
        ]


class TestFormatReport:
    NODES = [
        {"name": "kwok-default-x", "sku": "Standard_D16ps_v5", "capacity": "spot",
         "cpu": "15600m", "price": 0.130222},
    ]
    PLACEMENTS = [{"node": "kwok-default-x", "pods": 15, "apps": [("api", 3), ("worker", 10)]}]

    def test_renders_totals_and_placement(self):
        report = sim.format_report(self.NODES, self.PLACEMENTS, pending=0)
        assert "== Nodes provisioned ==" in report
        assert "Standard_D16ps_v5" in report
        assert "kwok-default-x: 15 pod(s) [apix3, workerx10]" in report
        assert "hourly:  $0.1302" in report
        assert "monthly: $95.06 (730 hours)" in report

    def test_missing_price_shows_na_and_is_excluded(self):
        nodes = [dict(self.NODES[0], price=None)]
        report = sim.format_report(nodes, self.PLACEMENTS, pending=0)
        assert "n/a" in report
        assert "hourly:  $0.0000" in report