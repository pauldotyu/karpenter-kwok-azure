#!/usr/bin/env python3
"""Generate a kwok instance-types catalog from Azure VM SKUs and retail pricing.

Usage: gen_azure_instance_types.py [region] [output-file] [sku-regex]
  region      Azure region, default eastus
  output      output JSON file, default azure_instance_types.json
  sku-regex   filter on ARM SKU names, default ^Standard_D
              (^Standard_E for E-series, ^Standard_N[CD] for NC/ND GPUs,
              omit for every series)

Needs: python3 (stdlib only), the Azure CLI logged in (az login), and
network access to prices.azure.com. The pricing API itself needs no auth.
"""
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import defaultdict

PRICES_URL = "https://prices.azure.com/api/retail/prices"
HTTP_TIMEOUT = 60

# Azure size names: Standard_<Family><vCPUs>[-<constrained>]<features>[_<accelerator>]_<version>.
# A lowercase "p" in the features means an Arm-based processor.
# https://learn.microsoft.com/azure/virtual-machines/vm-naming-conventions
_SIZE_FEATURES = re.compile(r"^Standard_[A-Z]+\d+(?:-\d+)?([a-z]*)")


def architecture_of(sku):
    match = _SIZE_FEATURES.match(sku)
    return "arm64" if match and "p" in match.group(1) else "amd64"


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as response:
        return json.load(response)


def vm_sizes(region):
    # az suggests `az vm list-skus` as the replacement for list-sizes, but it is
    # much slower and reports memory in different units, so this stays on list-sizes.
    out = subprocess.run(
        ["az", "vm", "list-sizes", "--location", region, "-o", "json"],
        check=True, capture_output=True, text=True,
    ).stdout
    return {size["name"]: size for size in json.loads(out)}


def retail_prices(region):
    price_filter = (
        "serviceName eq 'Virtual Machines' "
        f"and armRegionName eq '{region}' and type eq 'Consumption'"
    )
    url = f"{PRICES_URL}?{urllib.parse.urlencode({'$filter': price_filter})}"
    prices = []
    while url:
        page = fetch_json(url)
        prices.extend(page["Items"])
        url = page.get("NextPageLink")
    return prices


def cheapest(candidates):
    return min(item["retailPrice"] for item in candidates) if candidates else None


def offer(capacity_type, zone, price):
    return {
        "price": price,
        "available": True,
        "compatible": True,
        "requirements": [
            {"key": "karpenter.sh/capacity-type", "operator": "In", "values": [capacity_type]},
            {"key": "topology.kubernetes.io/zone", "operator": "In", "values": [zone]},
        ],
    }


def build_catalog(region, sizes, prices, pattern):
    """For each SKU, the cheapest Linux on-demand meter and, when one exists,
    the cheapest Linux spot meter. Windows meters are skipped."""
    linux_meters = defaultdict(list)
    for item in prices:
        if pattern.match(item["armSkuName"]) and "Windows" not in item["productName"]:
            linux_meters[item["armSkuName"]].append(item)

    catalog = []
    for sku in sorted(linux_meters):
        spec = sizes.get(sku)
        if spec is None:
            continue
        meters = linux_meters[sku]
        on_demand = cheapest([
            m for m in meters
            if "Spot" not in m["meterName"] and "Low Priority" not in m["meterName"]
        ])
        if on_demand is None:
            continue
        spot = cheapest([m for m in meters if "Spot" in m["meterName"]])

        offerings = [offer("on-demand", f"azure-{region}-1", on_demand)]
        if spot is not None:
            offerings.append(offer("spot", f"azure-{region}-2", spot))

        catalog.append({
            "name": sku,
            "offerings": offerings,
            "architecture": architecture_of(sku),
            "operatingSystems": ["linux"],
            "resources": {
                "cpu": str(spec["numberOfCores"]),
                "memory": f"{spec['memoryInMB']}Mi",
            },
        })
    return catalog


def main(argv):
    region = argv[1] if len(argv) > 1 else "eastus"
    out_path = argv[2] if len(argv) > 2 else "azure_instance_types.json"
    sku_regex = argv[3] if len(argv) > 3 else r"^Standard_D"

    if not re.fullmatch(r"[a-z0-9]+", region):
        sys.exit(f"error: {region!r} is not an Azure region name (e.g. eastus, westeurope)")
    try:
        pattern = re.compile(sku_regex)
    except re.error as err:
        sys.exit(f"error: invalid sku-regex {sku_regex!r}: {err}")

    catalog = build_catalog(region, vm_sizes(region), retail_prices(region), pattern)
    if not catalog:
        sys.exit(f"error: no SKUs in {region} matched {sku_regex!r}; nothing written")

    with open(out_path, "w") as handle:
        json.dump(catalog, handle, indent=2)
        handle.write("\n")

    arm = sum(1 for item in catalog if item["architecture"] == "arm64")
    print(f"wrote {len(catalog)} instance types to {out_path} "
          f"({len(catalog) - arm} amd64, {arm} arm64)")


if __name__ == "__main__":
    main(sys.argv)
