#!/usr/bin/env python3
"""Simulate Karpenter bin packing for a workload profile against the kwok provider.

Usage: simulate_workloads.py [profile.yaml]

The profile lists workloads by name, replica count, and per-pod CPU/memory
requests (see workloads.yaml). The script resets the cluster, applies the
profile as pause pods carrying those requests, waits for Karpenter to finish
placing them, then reports the nodes it picked and what they would cost per
hour and per month. The logic lives in simulation.py at the repo root; this
file is a thin CLI over it.
"""
import os
import sys

# Allow running from anywhere: the module lives at the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simulation as sim  # noqa: E402


def main():
    profile_path = sys.argv[1] if len(sys.argv) > 1 else "workloads.yaml"
    try:
        with open(profile_path) as handle:
            workloads = sim.parse_profile(handle.read())
    except (OSError, sim.ProfileError) as err:
        sys.exit(f"error: {profile_path}: {err}")

    # 1. Reset: remove previous sim workloads and wait for simulated nodes to drain
    sim.delete_sim_deployments()
    print("waiting for previous simulated nodes to drain...")
    if not sim.wait_for_nodes_to_drain():
        print("warning: simulated nodes still present after 3 min; "
              "costs may be overstated", file=sys.stderr)

    # 2. Apply the profile as pause deployments with the given requests
    sim.apply_deployments(sim.render_deployments(workloads))

    # 3. Wait for provisioning to settle: no pending sim pods, node count stable
    print("waiting for Karpenter to place workloads...")
    if not sim.wait_for_settling():
        print("warning: provisioning did not settle within 3 min; "
              "the report may be incomplete", file=sys.stderr)

    # 4. Report
    catalog = sim.fetch_catalog()
    nodes = []
    for node in sim.kwok_nodes():
        facts = sim.node_facts(node)
        facts["price"] = sim.price_of(catalog, facts["sku"], facts["capacity"])
        if facts["price"] is None:
            print(f"warning: no catalog price for {facts['sku']} "
                  f"({facts['capacity']}); excluded from the total", file=sys.stderr)
        nodes.append(facts)

    pending = len(sim.pending_sim_pods())
    print(sim.format_report(nodes, sim.placement_from_pods(sim.sim_pods()), pending))
    if pending:
        print(f"warning: {pending} sim pod(s) still Pending - "
              "some workloads did not fit", file=sys.stderr)


if __name__ == "__main__":
    main()