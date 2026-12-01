#!/usr/bin/env bash
# a kind cluster with the opentelemetry demo, loki, the alert rules, and the agent's read-only
# service account. needs docker, kind, kubectl and helm, and about 8 GB of memory for docker.
# the first time takes 10 to 15 minutes, most of it pulling the demo's images
set -euo pipefail
cd "$(dirname "$0")/.."

# constants
CLUSTER=oncall
DEMO_CHART_VERSION=0.42.8
NAMESPACE=otel-demo

# the cluster
if ! kind get clusters | grep -qx "$CLUSTER"; then
  kind create cluster --config deploy/kind.yaml --wait 120s
fi
kubectl config use-context "kind-$CLUSTER"

# loki and the agent's service account first, so the collector has somewhere to send logs
kubectl apply -f deploy/rbac.yaml
kubectl apply -f deploy/loki.yaml

# the demo, with our values on top. the chart comes from github releases, which now and then
# answers with an error, so it's fetched first with a few tries
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts >/dev/null
helm repo update open-telemetry >/dev/null
charts=$(mktemp -d)
for try in 1 2 3 4 5; do
  helm pull open-telemetry/opentelemetry-demo --version "$DEMO_CHART_VERSION" -d "$charts" && break
  if [ "$try" = 5 ]; then exit 1; fi
  sleep $((try * 10))
done
if ! helm upgrade --install demo "$charts/opentelemetry-demo-$DEMO_CHART_VERSION.tgz" \
  --namespace "$NAMESPACE" --create-namespace -f deploy/demo-values.yaml --wait --timeout 20m; then
  # show what didn't come up, and why, before giving up
  kubectl -n "$NAMESPACE" get pods
  for pod in $(kubectl -n "$NAMESPACE" get pods --no-headers | awk '{split($2, n, "/"); if (n[1] != n[2]) print $1}'); do
    echo "--- $pod"
    kubectl -n "$NAMESPACE" logs "$pod" --all-containers --tail 40 || true
    kubectl -n "$NAMESPACE" logs "$pod" --all-containers --previous --tail 40 2>/dev/null || true
  done
  exit 1
fi

# cart's readiness probe. the chart's schema only allows http probes and cart only speaks grpc,
# so it goes on after the install. without one the demo's failedReadinessProbe flag does nothing
probe='{"grpc": {"port": 8080}, "periodSeconds": 10, "failureThreshold": 3}'
kubectl -n "$NAMESPACE" patch deployment cart --type json \
  -p "[{\"op\": \"add\", \"path\": \"/spec/template/spec/containers/0/readinessProbe\", \"value\": $probe}]"
kubectl -n "$NAMESPACE" rollout status deployment/cart --timeout 5m

kubectl -n oncall rollout status deployment/loki --timeout 5m

# a kubeconfig for the agent that can only read
scripts/agent_kubeconfig.sh > .agent-kubeconfig.yaml
chmod 600 .agent-kubeconfig.yaml

echo
echo "the shop:    http://localhost:8080"
echo "flags:       http://localhost:8080/feature"
echo "jaeger:      http://localhost:8080/jaeger/ui"
echo "prometheus:  http://localhost:9090"
echo "loki:        http://localhost:3100"
echo "the agent's kubeconfig is .agent-kubeconfig.yaml, now try: python -m oncall doctor"
