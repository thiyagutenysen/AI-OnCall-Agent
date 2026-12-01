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

## Results

The last full run, on GitHub's runners on 1 December 2026, with `deepseek-flash`: all 14 scenarios, 3 investigations each. The numbers are in `results/deepseek-flash.json`, all 42 investigations are in `cassettes/`, and CI replays them on every push.

| | |
|---|---|
| root cause right (service and kind of fault) | 93% (39/42) |
| right service | 100% (42/42) |
| right kind of fault | 93% (39/42) |
| faults that fired an alert | 14/14 |
| fault to alert, p50 | 150s |
| alert to proposal, p50 / p95 | 109s / 243s |
| cost per incident | $0.016 |
| llm calls / tool calls per incident | 16.2 / 46.2 |
| fixes proposed / passed the dry run | 5 / 5 |

In the eval an approved fix only goes as far as the API server's dry run.

| scenario | what fired | the agent said | right | alert to proposal, p50 |
|---|---|---|---|---|
| payment_failure | HighErrorRate on checkout, payment | payment/errors x3 | 3/3 | 109s |
| payment_unreachable | HighErrorRate on checkout | checkout/unreachable x2, checkout/errors | 2/3 | 182s |
| cart_failure | OperationFailing on cart | cart/unreachable x2, cart/errors | 3/3 | 189s |
| cart_not_ready | PodNotReady on cart | cart/not_ready x3 | 3/3 | 124s |
| ad_failure | HighErrorRate on ad | ad/errors x3 | 3/3 | 122s |
| ad_high_cpu | HighCpu on ad | ad/high_cpu x3 | 3/3 | 47s |
| ad_manual_gc | LatencyJump on ad | ad/latency x3 | 3/3 | 47s |
| recommendation_cache_leak | LatencyJump on recommendation; PodRestarting on recommendation | recommendation/memory_leak x2, recommendation/crash_loop | 3/3 | 145s |
| catalog_failure | HighErrorRate on product-catalog | product-catalog/errors x3 | 3/3 | 109s |
| catalog_lock_contention | HighLatency on recommendation; LatencyJump on frontend, frontend-proxy, product-catalog, recommendation | product-catalog/latency x3 | 3/3 | 94s |
| email_memory_leak | ContainerMemoryHigh on email; PodRestarting on email | email/memory_leak x3 | 3/3 | 68s |
| kafka_slow_consumer | KafkaConsumerLagHigh on fraud-detection | fraud-detection/latency x2, fraud-detection/queue_lag | 1/3 | 243s |
| homepage_flood | TrafficSpike on frontend | load-generator/traffic_spike x3 | 3/3 | 41s |
| intl_shipping_slow | HighLatency on checkout | shipping/latency x3 | 3/3 | 90s |

What I learned from it:

- **It took four full runs, and each of the first three found something wrong in my setup, not in the agent.** In the first one two rules went off on a calm cluster. ad and fraud-detection, both java, sat at 85 to 95% of their memory limit, and flagd's EventStream, a stream every flag client keeps open, ends with an error status every 10 minutes and whenever the flags change. In 6 of the 12 scenarios that ran, those were the only alerts the agent got. It often said so ("The OperationFailing alert is not a real incident"), but a proposal has to name a root cause. Those cases are promtool tests in `deploy/alert-tests.yaml` now.
- **The second run broke things when the cluster was about 12 minutes old.** TrafficSpike and LatencyJump compare with 15 to 25 minutes ago, which was the install, so the frontend's normal traffic looked like a spike. In 6 of the 14 scenarios that was the only alert. The agent noticed again ("a cold-start artifact, not a real change in traffic"). Now the eval waits till the demo is 30 minutes old.
- **Four faults never happened in the first two runs.** checkout and product-catalog are Go, and their flagd provider answered from a cache that never saw the eval's flag changes, so now they ask flagd every time (`FLAGD_CACHE=disabled`). And `productCatalogFailure` answers from a targeting rule that said "off" on both sides, so changing its default did nothing. The snapshot of the cluster's numbers that every scenario keeps is what showed it: minutes after the flags, checkout had no errors, the Kafka lag was 0 and product-catalog's p95 was 37ms.
- **One slow order in a quiet service.** One of the load generator's 9 people lives in Canada, so with the shipping slowdown on, an order every few minutes takes 10 seconds. checkout gets about 2 orders a minute, and over a 2 minute window one slow order fires HighLatency for under a minute, if at all. The third run waited 15 minutes and never got the alert, with checkout's p95 at 13 seconds. Over 5 minutes it fires, and in the last run all three answers followed it from checkout down to shipping.
- **The last run's misses are the kind of fault, never the service.** Twice the agent called the Kafka scenario latency, because fraud-detection reads every message slowly, where I expect queue_lag, what that does to the topic. Once it called payment_unreachable errors, while its own summary says checkout's calls to payment fail "instantly (~0.07ms) without reaching payment". I left the expected answers as they were.
- **The blindfold hides flag names, not what DeepSeek knows.** The OpenTelemetry Demo is public and the model knows its flags: from "Warning: [hidden] '[hidden]' is activated, overloading queue now" in checkout's logs it wrote "the kafkaQueueProblems feature flag". It also sees flagd-ui write a new flag file when the incident starts, and that's fair, a config change at the start of an incident is the first thing to look for. So these scores are on a system the model has read about, your own cluster will be harder.
- The four full runs cost $2.71 in DeepSeek together, the last one $0.66 for 42 investigations. GitHub's runners are free for a public repo.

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
