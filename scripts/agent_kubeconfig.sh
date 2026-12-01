#!/usr/bin/env bash
# prints a kubeconfig for the oncall-agent service account from deploy/rbac.yaml, with a token
# that lasts a day. point AGENT_KUBECONFIG at it and the agent can only do what that account
# can, which is read
set -euo pipefail

server=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
ca=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
token=$(kubectl -n oncall create token oncall-agent --duration 24h)

cat <<CONFIG
apiVersion: v1
kind: Config
clusters:
  - name: oncall
    cluster:
      server: $server
      certificate-authority-data: $ca
users:
  - name: oncall-agent
    user:
      token: $token
contexts:
  - name: oncall-agent
    context:
      cluster: oncall
      user: oncall-agent
      namespace: otel-demo
current-context: oncall-agent
CONFIG
