# AI-OnCall-Agent

[![ci](https://github.com/thiyagutenysen/AI-OnCall-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/thiyagutenysen/AI-OnCall-Agent/actions/workflows/ci.yml)

An AI on-call agent for Kubernetes. When a Prometheus alert fires, it investigates with read-only MCP tools for Kubernetes, Prometheus and Loki, checks the team's runbooks, and proposes a fix. A person approves it or sends it back.

And an eval harness that breaks a real microservice shop on purpose, through the feature flags of the [OpenTelemetry Demo](https://opentelemetry.io/docs/demo/), so every incident has a known root cause. It scores the agent on whether it found the right service and the right kind of fault, how long it took and what it cost, with every LLM call and tool call traced.

Python, LangGraph, MCP, Kubernetes, Prometheus, Loki, ChromaDB, OpenTelemetry, kind and GitHub Actions.

## Why

Most of an incident is the first twenty minutes. The alert says checkout is failing, so you open the same dashboards, run the same kubectl commands and read the same logs until you find the service that broke first, which is usually not the one in the alert. When I was on call for a big Kubernetes platform, that part was the same every time. It's a good job for an agent.

Changing production isn't. So this agent can only read, and nothing changes until a person says yes.

And an agent that sounds right isn't the same as an agent that is right. Reading its answers doesn't tell you much, you have to break something for real, where you know the answer, and see if it finds it.

## How it works

```mermaid
flowchart LR
    A[Prometheus alert] --> R[runbooks<br>chromadb + bm25]
    R --> I[investigate<br>LLM]
    I <-->|read-only| T[MCP servers<br>kubernetes, prometheus, loki]
    I --> P[proposal]
    P --> H{person approves?}
    H -->|yes| F[allow-listed fix<br>dry run first]
    H -->|no, because ...| I
    I -.->|traces| J[jaeger, traces/*.jsonl]
```

- **The agent** (`agent.py`) is a LangGraph graph: find the runbooks for the alerts, investigate with the tools until it knows, then hand in a proposal: the root cause service, the kind of fault, the evidence, and a fix. It has a step budget, and when it runs out it has to answer with what it has.
- **Read-only MCP tools** (`mcp_kubernetes.py`, `mcp_prometheus.py`, `mcp_loki.py`), 19 of them: pods, events, logs, rollouts, endpoints, PromQL, LogQL, alerts and their rules. Read-only three times over: the code only calls `read_*` and `list_*` on the Kubernetes API (a test reads the code to check), every tool is marked `readOnlyHint`, and the agent runs as a service account that can only get, list and watch, and can't see secrets or configmaps at all. `python -m oncall doctor` asks the API server itself what that account may do.
- They are plain MCP servers on stdio, so Claude Desktop, Cursor or any other MCP client can use them too. The agent's side of MCP (`mcp_client.py`) is small, so I wrote it.
- **Runbooks** (`runbooks/*.md`) are cut into one chunk per section and searched two ways, by meaning in ChromaDB and by keywords with BM25, then mixed with reciprocal rank fusion. Keywords matter here, an alert called `KafkaConsumerLagHigh` should find its runbook by name. The agent gets the best matches with the alert, and can search again while it works.
- **The fix** can only be one of four things: `rollout_restart`, `rollback`, `scale` (1 to 5 replicas) or `none`, when it needs a person. You see the proposal in the terminal and say yes, no, or no plus why. Yes runs a server side dry run first and then the real thing, with your kubeconfig, never the agent's. No with a reason sends the agent back to look again with that in mind.
- **Tracing** (`tracing.py`). Every incident is one OpenTelemetry trace: each LLM call with its tokens and cost, each tool call with its arguments and how much came back. They go to the demo's own collector, so the agent shows up in the same Jaeger as the shop it's investigating, and to `traces/*.jsonl` too.
- **Record and replay** (`models.py`). The eval saves every LLM answer and every tool answer to a cassette, and the tests replay them, so real incidents run again in CI with no cluster, no API key and no cost.

## The eval

The OpenTelemetry Demo is a shop of about twenty services in eight languages, with Kafka, Postgres and Valkey behind them, and a load generator playing customers all the time. It has feature flags that break it in specific ways: payment starts failing charges, the ad service burns CPU, fraud-detection falls behind on its Kafka topic. So the root cause of every incident is known before the agent starts.

For every scenario in `scenarios.yaml` the harness (`evals.py`):

0. waits until no alert is firing, so every incident starts calm
1. turns one flag on
2. waits for Prometheus to fire a new alert, then a bit longer so related alerts join in, like Alertmanager does. It keeps a snapshot of the cluster's numbers from that moment, or from the end of the wait when nothing fired
3. lets the agent investigate, three times side by side on the same live incident
4. scores each answer: the right root cause service, and the right kind of fault
5. turns the flag off, restarts what a leak left behind, and waits for calm again

A scenario looks like this:

```yaml
- id: payment_unreachable
  flag: paymentUnreachable
  variant: "on"
  expect: {service: checkout, also: [payment], fault: unreachable}
  note: checkout calls payment at an address that doesn't exist, payment itself is fine
```

There are 14, from plain errors to memory leaks, a readiness probe that fails, lock contention in a database, a slow Kafka consumer and a flood of traffic.

Three things keep it honest:

- **The alerts are symptoms.** The rules in `deploy/demo-values.yaml` are the usual ones: error rate, a failing operation, latency, a jump in latency, traffic, consumer lag, pods not ready, restarts, memory, CPU and garbage collection. None of them know about flags. When payment breaks, checkout and the frontend fail too, and the agent has to work out which one started it.
- **The rules are tested.** The eval runs found rules that went off on a calm cluster, one that missed a flood and one that missed a slow checkout. `deploy/alert-tests.yaml` keeps those cases as promtool unit tests, and CI runs them: a rule has to fire on the made-up incident and stay quiet on the calm one.
- **The blindfold.** The demo writes its flag names into its own logs and metrics ("Feature Flag adManualGc enabled ..."). Reading the answer off a flag isn't investigating, so in the eval every tool answer has the flag names hidden (`hide` in `scenarios.yaml`).

The whole eval runs on GitHub's runners (`.github/workflows/eval.yml`), split over as many machines as you like, each with its own kind cluster and the whole demo on it. It's started by hand, because it calls a real LLM.

## How to Use Guide

0. You need Docker with about 8 GB of memory for it, [kind](https://kind.sigs.k8s.io/), kubectl, helm, Python 3.11+, and a DeepSeek API key (or another model, see below).
1. Clone it and install
   ```bash
   git clone https://github.com/thiyagutenysen/AI-OnCall-Agent.git
   cd AI-OnCall-Agent
   python -m venv .venv && source .venv/bin/activate
   pip install -e ".[dev]"
   cp .env.example .env    # then put your DEEPSEEK_API_KEY in it
   ```
2. Run the tests. No cluster or key needed
   ```bash
   pytest
   ```
3. Start a kind cluster with the demo, Loki, the alert rules and the agent's read-only account. The first time takes 10 to 15 minutes
   ```bash
   scripts/cluster_up.sh
   python -m oncall doctor
   ```
4. Give the demo half an hour of normal traffic first, two of the alert rules compare with 15 to 25 minutes ago. Then break something, and wait a few minutes for the alert
   ```bash
   python -m oncall flags --set paymentFailure 50%
   ```
5. Let the agent look. It shows you its proposal and asks before it changes anything
   ```bash
   python -m oncall investigate
   ```
   The incident note lands in `incidents/`. The trace is in Jaeger at http://localhost:8080/jaeger/ui (service `oncall-agent`)
6. Turn it back off, or let the agent watch for every new alert
   ```bash
   python -m oncall flags --off
   python -m oncall watch
   ```
7. Run the eval yourself, one scenario or all of them. It waits for that half hour by itself
   ```bash
   python -m oncall eval --scenario payment_failure --repeats 1
   python -m oncall eval
   ```
8. Done
   ```bash
   scripts/cluster_down.sh
   ```

## On your own cluster

- Apply `deploy/rbac.yaml` and make the agent its kubeconfig with `scripts/agent_kubeconfig.sh > .agent-kubeconfig.yaml`
- Point `PROMETHEUS_URL` and `LOKI_URL` at yours in `.env`
- Write runbooks for your alerts in `runbooks/`. Put the metric and label names of your setup in them, the agent learns those from the runbooks
- `FIX_NAMESPACES` says where an approved fix may run
- `python -m oncall doctor`, then `python -m oncall watch`

## The MCP servers on their own

Any MCP client can use them. For Claude Desktop, in its config file:

```json
{
  "mcpServers": {
    "prometheus": {
      "command": "/path/to/AI-OnCall-Agent/.venv/bin/python",
      "args": ["-m", "oncall.mcp_prometheus"],
      "env": {"PROMETHEUS_URL": "http://localhost:9090"}
    },
    "kubernetes": {
      "command": "/path/to/AI-OnCall-Agent/.venv/bin/python",
      "args": ["-m", "oncall.mcp_kubernetes"],
      "env": {"AGENT_KUBECONFIG": "/path/to/AI-OnCall-Agent/.agent-kubeconfig.yaml"}
    }
  }
}
```

## Other models

The agent goes through LangChain's `init_chat_model`, so the model is one line in `.env`, like `ONCALL_MODEL=openai:gpt-5-mini` or `ONCALL_MODEL=anthropic:claude-haiku-5-5`. Install that provider's LangChain package, put its key in `.env`, and add its price to `prices.yaml` so the cost numbers work. The eval workflow takes the model as an input, so two models can be compared on the same faults.

## Project layout

```
oncall/
  agent.py           the langgraph agent: runbooks, investigate, tools, review, fix
  mcp_kubernetes.py  read-only kubernetes tools
  mcp_prometheus.py  read-only prometheus tools
  mcp_loki.py        read-only loki tools
  mcp_common.py      what the three share: tables, clipping, the blindfold
  mcp_client.py      starts the servers and hands their tools to the agent
  runbooks.py        runbook search, chromadb + bm25
  fixes.py           the allow-listed fixes, dry run first
  models.py          the llm, its cost, record and replay
  tracing.py         opentelemetry
  alerts.py          alerts from prometheus or an alertmanager webhook file
  evals.py           the eval harness
  flags.py           the demo's feature flags
  report.py          incident notes and the eval report
  doctor.py          checks the setup, and what normal looks like
prompts/             the agent's prompt
runbooks/            what the agent knows about this cluster
scenarios.yaml       the eval's faults and their right answers
deploy/              kind, helm values with the alert rules and their tests, loki, rbac
scripts/             cluster up and down, the agent's kubeconfig
cassettes/           recorded incidents, replayed by the tests
results/             eval results
tests/
```

## Contributing

Runbooks and scenarios are the easiest place to start, and both make the agent better straight away. See [CONTRIBUTING.md](CONTRIBUTING.md).

Some ideas:
- an Alertmanager webhook, instead of watching Prometheus
- a Jaeger or Tempo MCP server, traces are the one signal the agent can't read yet
- more scenarios: the demo has more flags, and something like Chaos Mesh can break nodes and the network
- the proposal in Slack, with approve and reject buttons
- past incidents as memory, so the second time is faster
- the same eval for more models

## License

MIT
