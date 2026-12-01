#!/usr/bin/env bash
# deletes the kind cluster and everything in it
set -euo pipefail
cd "$(dirname "$0")/.."
kind delete cluster --name oncall
rm -f .agent-kubeconfig.yaml
