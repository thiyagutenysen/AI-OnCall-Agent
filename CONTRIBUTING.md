# Contributing

Thanks for helping. Anything is welcome: a runbook, a scenario, a new read-only tool, a fix, or an issue saying something is confusing.

## Setup

0. Python 3.11+. That's all the tests need, no cluster and no API key.
1. Install
   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -e ".[dev]"
   cp .env.example .env
   ```
2. Run the tests
   ```bash
   pytest
   ```
3. For the real thing you need a cluster: Docker with about 8 GB, kind, kubectl and helm, then `scripts/cluster_up.sh`.

## Adding a runbook

The easiest way to help, and the agent gets better from it right away.

0. One file in `runbooks/`, named for the problem. Start with `# AlertName` (or a title), then `alerts: AlertName` if it belongs to an alert, a sentence about what it means, then `## ` sections.
1. Every section is found on its own, so each one has to make sense by itself. The title and the first lines go with every section.
2. Put real queries in it, PromQL and LogQL that work in this setup. That's how the agent learns the metric and label names.
3. Check it comes up
   ```bash
   python -m oncall runbooks "kafka consumer behind"
   ```
4. If it's for an alert rule, `pytest tests/test_runbooks.py` checks the alert finds it first.

## Adding a scenario

0. Pick a flag, `python -m oncall flags` lists them all with their variants.
1. Add it to `scenarios.yaml` with the right answer: the root cause service, other services that are just as right in `also`, and the kind of fault (one of `FAULTS` in `oncall/agent.py`).
2. Add the flag's name to `hide`, so the agent can't read the answer off the flag.
3. If no alert fires for it, it needs an alert rule in `deploy/demo-values.yaml`, and a runbook for that rule.
4. Run it on your cluster
   ```bash
   python -m oncall eval --scenario your_scenario --repeats 1
   ```
   No cluster? Open the PR anyway and say so. A maintainer will run it in the eval workflow.

## Adding a tool

- Tools live in the MCP servers, and they only read. If it can change anything, it doesn't belong there. The Kubernetes server only calls `read_*` and `list_*`, and a test reads the code to check.
- The docstring is what the LLM reads, so say when to use it and give an example.
- Keep answers short: tables, not JSON dumps. Long answers get clipped at 6000 characters anyway.
- Errors are one line (`ToolError`), so the LLM can fix its query and try again.
- Add a test with a fake: respx for Prometheus and Loki, fake API objects for Kubernetes.

## Code style

The code is written the way I write Python:

- snake_case for everything, plain long names (`first_class_index`, not `fci`)
- settings in UPPER_CASE at the top of the file
- a short lowercase comment above a block that says what it does or why, not a docstring on every function (MCP tools are the exception, their docstring is what the LLM reads)
- plain functions first, a class only when it holds state
- type hints on function signatures
- `logging` with the `asctime:levelname:name:message` format, `print` only for what the person running it should see
- no commented out code, no bare `except:`

Black and ruff keep the rest consistent:

```bash
black oncall tests
ruff check oncall tests
```

Commit messages short and plain, like `add a runbook for dns errors`.

## Pull requests

- `pytest`, `black --check` and `ruff check` pass
- new tools only read, and have a test
- a new scenario has its flag in `hide`, and you said whether you ran it
- if behaviour changed, say what and why in the PR

## Questions

Open an issue. There are no silly ones.
