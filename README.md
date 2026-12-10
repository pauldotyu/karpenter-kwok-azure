# karpenter-kwok-azure

What will this cost on Azure? That's what this spike aims to answer.

This repo runs the Karpenter node autoscaler against simulated Azure VMs with real retail prices. You feed it a workload's resource requests, and it tells you which VM sizes Karpenter would pick and what the cluster would cost per month.

It's meant for migration planning. You have a pile of workloads with CPU and memory requests, and you want to know how they would pack onto Azure VM nodes and at what price. The simulation runs on a local Kubernetes cluster and takes about a minute per scenario.

> [!CAUTION]
> The numbers this produces are rough estimates for planning. They aren't quotes, and your Azure bill will differ. The catalog uses public pay-as-you-go retail prices in USD for one region, captured on the day you generate it. Prices change over time and vary by region, and spot prices move constantly. The estimate covers VM compute only. It leaves out discounts (reservations, savings plans, and negotiated or enterprise pricing), taxes, disks, networking and egress, load balancers, AKS pricing tier charges, and monitoring. The simulation also simplifies how workloads pack onto nodes, so node counts can be off as well. For a real number, check your workloads against the [Azure pricing calculator](https://azure.microsoft.com/pricing/calculator/) or your Azure account team. This is a personal spike, not an official Microsoft tool, and it comes with no warranty of any kind. See [LICENSE](LICENSE).

## How it works

### Karpenter with the KWOK provider

[Karpenter](https://karpenter.sh) is the node autoscaler from kubernetes-sigs: it watches for pending pods and launches the cheapest nodes that fit them. The [KWOK provider](https://github.com/kubernetes-sigs/karpenter/tree/main/kwok) swaps the cloud for [KWOK](https://kwok.sigs.k8s.io) (Kubernetes WithOut Kubelet), which creates fake nodes as ordinary API objects and simulates their lifecycle. Karpenter's scheduling decisions are real. The nodes behind them are pretend.

> [!NOTE]
> AKS offers a managed version of Karpenter through [node auto-provisioning](https://learn.microsoft.com/azure/aks/node-autoprovision).

### An instance catalog with real Azure prices

The KWOK provider ships a catalog of generic fake instance types, and you can give it your own instead. This repo includes a script that builds a catalog from Azure's public pricing data and VM size metadata. Karpenter picks nodes from this catalog by price and fit, the same way it would against a real cloud.

### A simulation harness

The harness takes a workload profile (names, replica counts, per-pod CPU and memory requests) and applies it as pods carrying those requests. It waits for Karpenter to place them, then prints the nodes Karpenter picked with their hourly and monthly cost.

> [!IMPORTANT]
> This measures Karpenter's provisioning choices for a set of resource requests. It does not reproduce a full AKS cluster. [Interpreting the results](#interpreting-the-results) covers what that leaves out.

## What you need

- A local Kubernetes cluster. Any will do: KIND on Docker or Podman Desktop, a Containers cluster on macOS, or anything else that gives you a working `kubectl` context.
- `kubectl` pointed at that cluster, plus `helm`, `go`, `jq`, and `python3` on your PATH.
- The Azure CLI, signed in with `az login`. The catalog script uses `az vm list-sizes` to look up vCPU and memory for each VM size.
- The GitHub CLI, signed in with `gh auth login`. The steps below use it to authenticate to GitHub Container Registry (GHCR).
- A container registry for the Karpenter controller image. The steps use GHCR; swap in your own registry if you prefer.

## Running in a devcontainer or Codespace

If you would rather not install the toolchain by hand, open this repo in a devcontainer (VS Code, Cursor, or any Dev Containers-compatible editor) or a GitHub Codespace. The `.devcontainer/` config installs the tools (kubectl, helm, go, Azure CLI, gh, python) and runs `.devcontainer/setup.sh` on first start. The script creates a kind cluster named `karpenter-kwok-azure`, the same one step 0 asks for, installs `ko`, and builds a `.venv` with pytest.

- Codespace: **Code → Codespaces → Create codespace on main**. `gh` is already authenticated there; run `az login` when step 5 needs it.
- VS Code: install the Dev Containers extension, then **Dev Containers: Reopen in Container**. Run `gh auth login` once before step 1.

From there, follow steps 1-7 as written. `kubectl` already points at the kind cluster, so the only thing you skip in step 0 is `kind create cluster`. Run the tests with `.venv/bin/pytest`; the venv is not activated in new shells. The setup script is idempotent, so re-run `.devcontainer/setup.sh` after a container rebuild.

Two notes: the container runs kind through Docker-in-Docker, which GitHub Codespaces and local Docker Desktop both support. The kind cluster plus the two controllers are light, so a default Codespace machine should handle them, but I have not benchmarked it.

## Step 0: Sign in, clone this repo, and create a cluster

```bash
az login
gh auth login

git clone https://github.com/pauldotyu/karpenter-kwok-azure
cd karpenter-kwok-azure

export SIM_DIR=$PWD                                 # this repo; later steps come back here
export GH_USER=$(gh api user --jq .login)           # your GHCR username
export IMAGE_REPO=ghcr.io/$GH_USER/karpenter-kwok   # where the controller image will live
```

Create a local Kubernetes cluster if you don't already have one. For example, with KIND:

```bash
kind create cluster --name karpenter-kwok-azure
```

## Step 1: Build and push the controller image

The KWOK provider is a development tool with no published image, so you build it from source. [ko](https://github.com/google/ko) compiles a Go program straight into a container image without a Dockerfile. You need the karpenter checkout for this step and for the Helm chart in step 3. The cluster itself only ever sees the image.

Clone karpenter next to this repo and install ko:

```bash
cd "$SIM_DIR/.."
git clone --depth 1 https://github.com/kubernetes-sigs/karpenter
cd karpenter
go install github.com/google/ko@latest   # installs ko into $(go env GOPATH)/bin
export PATH="$(go env GOPATH)/bin:$PATH"
```

Log ko in to GHCR. This adds a `ghcr.io` entry to `~/.docker/config.json` and leaves any other registries in that file alone.

```bash
gh auth token | ko login ghcr.io -u "$GH_USER" --password-stdin
```

Pushing to GHCR needs the `write:packages` scope. If the push below is denied, add the scope with `gh auth refresh -s write:packages` and log in again.

Build and push the image. `ko build` prints the image reference with its digest, and step 3 uses it.

```bash
export KO_DOCKER_REPO=$IMAGE_REPO
export IMAGE=$(ko build -B sigs.k8s.io/karpenter/kwok)
echo "$IMAGE"   # ghcr.io/<you>/karpenter-kwok/kwok@sha256:...
```

GHCR makes the package private on the first push. The `gh` token usually can't change package visibility because it lacks the `manage:packages` scope, so give the cluster a pull secret instead:

```bash
kubectl create secret docker-registry ghcr-pull -n kube-system \
  --docker-server=ghcr.io --docker-username="$GH_USER" \
  --docker-password="$(gh auth token)"
```

> [!WARNING]
> `gh auth token` returns your GitHub CLI token, which usually carries broad scopes such as `repo`. The pull secret stores it unencrypted in the cluster, and `ko login` stores it unencrypted in `~/.docker/config.json`. That's fine for a throwaway local cluster. For anything shared, use a classic personal access token with only the `read:packages` scope for the pull secret.

## Step 2: Install KWOK

From the karpenter checkout, `make install-kwok` deploys the KWOK controller from its pinned release along with the CRDs it needs. KWOK is the component that turns Karpenter's decisions into fake Node objects.

```bash
make install-kwok
```

## Step 3: Deploy Karpenter

Apply the CRDs that Karpenter and the KWOK provider need:

```bash
kubectl apply -f kwok/charts/crds
```

Install the Karpenter chart with the image you built and the pull secret from step 1. `${IMAGE#*@}` strips everything up to the `@`, leaving the `sha256:...` digest.

```bash
helm upgrade --install karpenter kwok/charts --namespace kube-system --skip-crds \
  --set logLevel=debug \
  --set controller.resources.requests.cpu=250m \
  --set controller.resources.requests.memory=256Mi \
  --set controller.resources.limits.cpu=1 \
  --set controller.resources.limits.memory=1Gi \
  --set settings.featureGates.nodeRepair=true \
  --set settings.featureGates.capacityBuffer=true \
  --set settings.featureGates.staticCapacity=true \
  --set controller.image.repository=$IMAGE_REPO/kwok \
  --set controller.image.digest=${IMAGE#*@} \
  --set 'imagePullSecrets[0].name=ghcr-pull'
```

Wait for the deployment to roll out:

```bash
kubectl rollout status deploy/karpenter -n kube-system
```

A few things to watch for:

- Make sure no other Karpenter installation exists in the cluster. The two will fight over the same resources, as the KWOK provider [docs](https://github.com/kubernetes-sigs/karpenter/tree/main/kwok#installing) also warn.
- Set all three feature gates together. The chart renders every gate into a single `FEATURE_GATES` environment variable, and an empty value crashes the controller on startup. If you add a gate later, set them all.
- Rebuilding with `ko build` produces a new digest. Once you've finished step 6, roll it out with `helm upgrade karpenter kwok/charts -n kube-system --skip-crds --reuse-values --set controller.image.digest=${IMAGE#*@}` so the catalog settings carry over.

## Step 4: Create the NodePool

A NodePool tells Karpenter what it may launch: architecture, OS, capacity type, resource limits, and how aggressively to consolidate idle nodes. The `KWOKNodeClass` is the KWOK provider's stand-in for a cloud-specific NodeClass, like the ones for AWS or Azure.

```bash
kubectl apply -f - <<EOF
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: default
spec:
  template:
    spec:
      requirements:
        - key: kubernetes.io/arch
          operator: In
          values: ["amd64"]
        - key: kubernetes.io/os
          operator: In
          values: ["linux"]
        - key: karpenter.sh/capacity-type
          operator: In
          values: ["on-demand"]
      nodeClassRef:
        name: default
        kind: KWOKNodeClass
        group: karpenter.kwok.sh
      expireAfter: 720h
  limits:
    cpu: 1000
  disruption:
    consolidationPolicy: WhenEmptyOrUnderutilized
    consolidateAfter: 10s
---
apiVersion: karpenter.kwok.sh/v1alpha1
kind: KWOKNodeClass
metadata:
  name: default
EOF
```

The `kubernetes.io/arch` requirement decides which half of the catalog Karpenter can use. The catalog has both amd64 and Arm64 sizes (Azure marks Arm sizes with a `p` in the name, like `Standard_D16ps_v6`). Arm sizes are often cheaper, but your container images have to be built for arm64. Keep `amd64` unless your workloads already ship multi-arch images, or run the profile both ways to see the difference. If the NodePool asks for an architecture the catalog doesn't have, Karpenter filters out every instance type and pods stay Pending with a `NoCompatibleInstanceTypes` event.

The `karpenter.sh/capacity-type` requirement is the one to think about per workload class. Spot is the cheapest capacity in the catalog, but not every workload can run on it: stateful services, anything that needs a capacity guarantee, or software whose licensing breaks on eviction. Your options:

- `["spot"]` for fault-tolerant workloads. Lowest cost estimate.
- `["on-demand"]` for everything else. This is what most production workloads actually run on.
- `["spot", "on-demand"]` together does not give you a mix. Karpenter picks the cheapest compatible offering, so it lands on spot whenever spot is available. Confirmed with a test run.

For a migration estimate, run each workload class against the setting that matches how it would really run, or run the same profile both ways to get a cost range.

Next, taint your real node. The simulated pods don't tolerate the taint, so every one of them has to land on a Karpenter node:

```bash
NODE_NAME=$(kubectl get nodes -o jsonpath='{.items[0].metadata.name}')
kubectl taint nodes "$NODE_NAME" CriticalAddonsOnly=true:NoSchedule
```

## Step 5: Build the Azure catalog

The repo ships `azure_instance_types.json`, a D-series catalog for eastus generated on 2026-12-09. It has 525 VM sizes: 425 amd64 and 100 Arm64. If you want a different region, a different VM family, or fresher prices, regenerate it with `scripts/gen_azure_instance_types.py`. Otherwise skip to step 6.

### Where the data comes from

The script joins two public Azure sources.

Prices come from the [Azure Retail Prices API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices), which needs no authentication or subscription. You query `https://prices.azure.com/api/retail/prices` with an OData `$filter` expression and follow `NextPageLink` until you have paged through everything. The API returns 100 items per page. These are the fields that matter for VMs:

| Field         | Use in this repo                                                                           |
| ------------- | ------------------------------------------------------------------------------------------ |
| `armSkuName`  | The VM size, e.g. `Standard_D2s_v5`                                                        |
| `productName` | Tells Linux meters from Windows ones. Anything containing "Windows" is skipped             |
| `meterName`   | Identifies the meter. Names ending in "Spot" are spot prices, everything else is on-demand |
| `retailPrice` | The price, in USD per hour (`unitOfMeasure` reads "1 Hour")                                |
| `type`        | Filter to `Consumption` to skip reservation prices                                         |

You can query the API by hand without the script:

```bash
curl --fail --silent --show-error --get 'https://prices.azure.com/api/retail/prices' \
  --data-urlencode "\$filter=serviceName eq 'Virtual Machines' and armRegionName eq 'eastus' and type eq 'Consumption' and contains(meterName, 'D2s v5')" \
  | jq '.Items[] | {skuName, productName, meterName, retailPrice}'
```

Specs come from `az vm list-sizes --location <region>`. The pricing API carries no vCPU or memory counts, so the script pulls those from the Azure CLI and joins the two datasets on SKU name (`armSkuName` matches the size's `name` field). For each SKU it keeps the cheapest Linux on-demand meter and, when one exists, the cheapest Linux spot meter, and writes them as two offerings. Architecture comes from the [size name](https://learn.microsoft.com/azure/virtual-machines/vm-naming-conventions): a `p` among the lowercase feature letters means Arm64.

### The catalog format

Each entry in the catalog looks like this:

```json
{
  "name": "Standard_D2s_v5",
  "offerings": [
    {
      "price": 0.096,
      "available": true,
      "compatible": true,
      "requirements": [
        {
          "key": "karpenter.sh/capacity-type",
          "operator": "In",
          "values": ["on-demand"]
        },
        {
          "key": "topology.kubernetes.io/zone",
          "operator": "In",
          "values": ["azure-eastus-1"]
        }
      ]
    }
  ],
  "architecture": "amd64",
  "operatingSystems": ["linux"],
  "resources": { "cpu": "2", "memory": "8192Mi" }
}
```

Three details decide whether provisioning works at all:

1. Capacity type and zone live in each offering's `requirements` array, and the controller reads them from there. It ignores the `capacityType` and `zone` fields you see in the [karpenter example file](https://github.com/kubernetes-sigs/karpenter/blob/main/kwok/examples/instance_types.json), so a catalog built that way gets filtered down to zero instance types.
2. `available` and `compatible` must be `true`. Offerings left `false` are never launchable.
3. The NodePool's `kubernetes.io/arch` requirement must match the catalog's `architecture`.

Each of these took a debugging session to find, and the failure looks the same every time: pods stuck Pending, a `NoCompatibleInstanceTypes` event on the NodePool, and a log line saying the NodePool requirements filtered out all instance types.

To regenerate the catalog, run the script from the root of this repo:

```bash
cd "$SIM_DIR"
./scripts/gen_azure_instance_types.py <region> <output-file> <sku-regex>

# D-series (the default):
./scripts/gen_azure_instance_types.py eastus azure_instance_types.json '^Standard_D'
# E-series:          '^Standard_E'
# NC/ND GPU series:  '^Standard_N[CD]'
# everything:        omit the regex argument
```

If the controller is already running with an older catalog, recreate the ConfigMap as shown in step 6 and restart the controller with `kubectl rollout restart deploy/karpenter -n kube-system`.

## Step 6: Load the catalog into the controller

The controller reads the catalog from the file named in the `INSTANCE_TYPES_FILE_PATH` environment variable. Store the JSON in a ConfigMap:

```bash
kubectl delete configmap azure-instance-types -n kube-system --ignore-not-found
kubectl create configmap azure-instance-types -n kube-system \
  --from-file=instance_types.json="$SIM_DIR/azure_instance_types.json"
```

Then, from the karpenter checkout, mount the ConfigMap into the controller and point the variable at it. `--reuse-values` keeps everything you set in step 3.

```bash
helm upgrade karpenter kwok/charts --namespace kube-system --skip-crds --reuse-values \
  --set 'controller.env[0].name=INSTANCE_TYPES_FILE_PATH' \
  --set 'controller.env[0].value=/config/instance_types.json' \
  --set 'extraVolumes[0].name=instance-types' \
  --set 'extraVolumes[0].configMap.name=azure-instance-types' \
  --set 'controller.extraVolumeMounts[0].name=instance-types' \
  --set 'controller.extraVolumeMounts[0].mountPath=/config'

kubectl rollout status deploy/karpenter -n kube-system
```

Now check that prices drive selection. With the on-demand amd64 NodePool from step 4, any small workload should get the cheapest amd64 on-demand size in the catalog:

```bash
kubectl create deployment web --image=registry.k8s.io/echo:latest --replicas=2
kubectl get nodes -L node.kubernetes.io/instance-type -L karpenter.sh/capacity-type -L kubernetes.io/arch
kubectl delete deployment web   # the fake node drains within ~30s
```

With the shipped catalog, Karpenter picks `Standard_D1_v2` at $0.073/hr.

## Step 7: Simulate a workload profile

You don't need real workloads. The fake nodes mark pods Running without running them, so only the resource requests matter. `workloads.yaml` shows the input format:

```yaml
workloads:
  - name: api
    replicas: 3
    cpu: 500m
    memory: 512Mi
  - name: worker
    replicas: 10
    cpu: "1"
    memory: 2Gi
```

Run the harness from the root of this repo:

```bash
cd "$SIM_DIR"
./scripts/simulate_workloads.py workloads.yaml
```

What it does, in order:

1. Deletes deployments from earlier runs (they carry the label `app.kubernetes.io/managed-by=kwok-sim`) and waits for their fake nodes to drain, so every run starts from an empty cluster.
2. Renders the profile as Deployments of `pause` pods carrying your CPU and memory requests, and applies them.
3. Waits until no simulation pods are Pending and the node count has held steady for 15 seconds.
4. Prints a report: each provisioned node with its SKU, capacity type, and hourly price (looked up from the catalog ConfigMap in the cluster), where each workload landed, and the hourly and monthly totals at 730 hours.

The shipped `workloads.yaml` adds a third workload, `cache`, with 2 replicas at 2 CPU and 8Gi each. That brings the total to 15.5 CPU and 37.5Gi of requests. Here is the report from an on-demand run:

```text
== Nodes provisioned ==
NODE                                                        SKU                 CAPACITY  CPU       PRICE/hr
kwok-default-b6x95-ribrust-2-ozu6xvkuhq-1603920960          Standard_D16as_v5   on-demand 15600m    0.688000

== Workload placement ==
kwok-default-b6x95-ribrust-2-ozu6xvkuhq-1603920960: 15 pod(s) [apix3, cachex2, workerx10]

== Cost ==
hourly:  $0.6880
monthly: $502.24 (730 hours)
```

Karpenter packed all 15 pods onto one 16-vCPU node because it was the cheapest capacity that fit the total. When requests don't fit one node cleanly, the report lists several node types. Pods that can't be placed stay Pending, and the script warns you at the end.

To price spot instead, switch the NodePool's capacity-type requirement from step 4 and run the harness again:

```bash
kubectl patch nodepool default --type=json \
  -p '[{"op":"replace","path":"/spec/template/spec/requirements/2/values","value":["spot"]}]'
./scripts/simulate_workloads.py workloads.yaml
```

The same profile on spot capacity:

```text
== Nodes provisioned ==
NODE                                                        SKU                 CAPACITY  CPU       PRICE/hr
kwok-default-62kv4-raccoontime-3-hdhvujytcg-1767949469      Standard_D16as_v7   spot      15600m    0.135907

== Workload placement ==
kwok-default-62kv4-raccoontime-3-hdhvujytcg-1767949469: 15 pod(s) [apix3, cachex2, workerx10]

== Cost ==
hourly:  $0.1359
monthly: $99.21 (730 hours)
```

### Testing the simulation

The profile parser, manifest renderer, price lookup, and report formatting are pure functions in `simulation.py`, so their tests run without a cluster. pytest isn't in the standard library; install it with `pipx install pytest` or into a venv, then run it from the root of this repo:

```bash
pytest
```

The profile parser handles only the small YAML subset the profile format uses: a list of `key: value` items, quoted or unquoted scalars, and full-line comments. It also checks that each workload name is a valid Kubernetes name and that replicas is a whole number. If you ever need real YAML features, swap that one function for PyYAML; its tests will tell you what breaks.

One end-to-end test runs the whole simulation against a live cluster and checks structural outcomes: a node appeared, every pod was placed, and the cost is positive. It's opt-in because it changes what's running in your cluster:

```bash
KWOK_SIM_CLUSTER_TESTS=1 pytest -m cluster
```

## Interpreting the results

Treat the numbers as Karpenter's provisioning decisions for your request profile, not as an AKS invoice:

- Karpenter fits pods to nodes with the same Kubernetes scheduling logic a real cluster uses. A real migration, though, lands workloads on a mixed cluster with existing nodes, fragmentation, and node selectors this setup doesn't model.
- No daemonset or system-reserved overhead is subtracted. Real nodes have less allocatable capacity, so real costs run a bit higher.
- Zones are simulated (`azure-eastus-1` and `azure-eastus-2`). You can exercise topology spread constraints across them, but the pricing data has no per-zone differences.
- Spot prices are the retail spot rates from when you generated the catalog, and they drift. Regenerate the catalog to refresh them.
- Requests drive the simulation; limits don't. If your real workloads run well above their requests, add headroom to the profile before trusting the total.

## Cleanup

The quickest cleanup is deleting the cluster, for example `kind delete cluster --name karpenter-kwok-azure`. To keep the cluster and remove only what these steps added, run:

```bash
kubectl delete deployments -l app.kubernetes.io/managed-by=kwok-sim --ignore-not-found
kubectl delete nodepool default
helm uninstall karpenter -n kube-system
kubectl delete configmap azure-instance-types -n kube-system --ignore-not-found
kubectl delete -f kwok/charts/crds           # from the karpenter checkout
make uninstall-kwok                          # from the karpenter checkout
kubectl delete secret ghcr-pull -n kube-system
```

Either way, you can then delete the karpenter checkout, remove the `ghcr.io` entry from `~/.docker/config.json`, and delete the GHCR package from the GitHub UI.

## References

- The KWOK provider and its documentation: [kubernetes-sigs/karpenter, kwok/](https://github.com/kubernetes-sigs/karpenter/tree/main/kwok). This repo builds on that provider's custom instance types feature.
- [KWOK](https://kwok.sigs.k8s.io), Kubernetes WithOut Kubelet, from kubernetes-sigs.
- [Azure Retail Prices API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices) for the pricing data.
- [Azure VM size naming conventions](https://learn.microsoft.com/azure/virtual-machines/vm-naming-conventions), used to tell Arm64 sizes from amd64.

## License

[MIT](LICENSE)
