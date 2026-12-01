# HighErrorRate

alerts: HighErrorRate, OperationFailing
HighErrorRate: a service fails more than 5% of the requests it serves, from its server spans over 2 minutes. OperationFailing: one operation (span_name) of a service fails more than half the time, even if the service as a whole looks fine. It leaves out flagd's EventStream, a stream every flag client keeps open, which ends with an error status every 10 minutes and whenever the flags change.

## What it means
The service named in the alert answers with errors. For OperationFailing it's one operation, so a caller that uses only that operation is hit, and others aren't. It might be broken itself, or it might only be passing on errors from a service it calls. Errors travel up: when payment fails, checkout and the frontend fail with it, and each of them can fire this alert.

## Check
1. Which services fail and how much:
   `sum by (service_name) (rate(traces_span_metrics_calls_total{span_kind="SPAN_KIND_SERVER", status_code="STATUS_CODE_ERROR"}[5m])) / sum by (service_name) (rate(traces_span_metrics_calls_total{span_kind="SPAN_KIND_SERVER"}[5m]))`
2. Which of its operations fail:
   `sum by (span_name) (rate(traces_span_metrics_calls_total{service_name="SERVICE", span_kind="SPAN_KIND_SERVER", status_code="STATUS_CODE_ERROR"}[5m]))`
3. Is it passing on an error from something it calls? Its failing client calls:
   `sum by (span_name) (rate(traces_span_metrics_calls_total{service_name="SERVICE", span_kind="SPAN_KIND_CLIENT", status_code="STATUS_CODE_ERROR"}[5m]))`
   If one shows up, go down to that service and start again from step 2.
4. The error messages: `{service_name="SERVICE"} | detected_level=~"error|warn"` in Loki. The message usually says what failed: a bad token, a connection refused, a timeout, a product that can't be found.
5. Its pods: `list_pods` and `list_events` for restarts, OOM kills and probe failures.

## Usual causes
- the service's own code or config fails some requests (a bad token, one product that always fails)
- a dependency fails, so look further down
- a dependency can't be reached at all, see the runbook for unreachable services
- pods restarting or not ready
- a bad rollout, check `rollout_history`

## Fix
- errors started with a rollout: rollback that deployment
- one pod is broken and the others are fine: rollout_restart
- errors come from the code or a config or flag change: none, the owning team has to change it. Say which service and which error.
- the errors come from a dependency: fix that one, not the one in the alert
