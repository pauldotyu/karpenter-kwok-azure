#!/usr/bin/env bash
# Devcontainer setup: everything the repo needs beyond the installed features.
# Idempotent, so re-running after a container rebuild is safe.
set -euo pipefail

cd "$(dirname "$0")/.."

CLUSTER_NAME=karpenter-kwok-azure
export PATH="$HOME/go/bin:$PATH"

# Go's bin dir does not survive into interactive shells on its own.
# The single quotes are deliberate: the rc file should expand $HOME and $PATH at shell start.
# shellcheck disable=SC2016
for rc in "$HOME/.bashrc" "$HOME/.zshrc"; do
  touch "$rc"
  grep -qsF 'export PATH="$HOME/go/bin:$PATH"' "$rc" || \
    echo 'export PATH="$HOME/go/bin:$PATH"' >> "$rc"
done

# Wait for the docker daemon from the docker-in-docker feature to come up.
docker_ready=false
for _ in $(seq 1 30); do
  if docker info >/dev/null 2>&1; then
    docker_ready=true
    break
  fi
  sleep 2
done
if [ "$docker_ready" != true ]; then
  echo "error: the docker daemon did not come up; kind cannot run without it" >&2
  exit 1
fi

# kind, unless the kubectl feature already provided it
command -v kind >/dev/null 2>&1 || \
  GOBIN="$HOME/go/bin" go install sigs.k8s.io/kind@v0.24.0

# ko, used to build the KWOK controller image in step 1
command -v ko >/dev/null 2>&1 || \
  GOBIN="$HOME/go/bin" go install github.com/google/ko@latest

if ! command -v jq >/dev/null 2>&1; then
  sudo apt-get update -qq && sudo apt-get install -y -qq jq
fi

# pytest for the test suite, in a venv (the system python is externally managed)
if [ ! -x .venv/bin/pytest ]; then
  python3 -m venv .venv 2>/dev/null || {
    sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv
    python3 -m venv .venv
  }
  .venv/bin/pip install --quiet pytest
fi

# The local cluster from step 0
current_clusters=$(kind get clusters 2>/dev/null || true)
if ! grep -qx "$CLUSTER_NAME" <<< "$current_clusters"; then
  kind create cluster --name "$CLUSTER_NAME"
fi

kubectl cluster-info
echo
echo "Devcontainer ready. Run 'az login' and 'gh auth login' (if needed),"
echo "then follow the README from step 1. Skip 'kind create cluster' in step 0."