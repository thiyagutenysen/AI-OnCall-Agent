# Finding the root cause

How to get from an alert to the service where the problem starts. Read this when the alert names a service that might only be passing on someone else's problem.

## Follow the calls down
Errors and slowness travel up the call chain. If payment fails, checkout fails too, and then the frontend. The alert often fires on all of them, or only on the one at the top. So don't stop at the first service that looks bad. Ask: is it failing by itself, or because something it calls is failing?

The span metrics answer that. Every service reports a server span for each request it serves and a client span for each call it makes:

- errors a service serves: `sum by (span_name) (rate(traces_span_metrics_calls_total{service_name="checkout", span_kind="SPAN_KIND_SERVER", status_code="STATUS_CODE_ERROR"}[5m]))`
- errors in the calls it makes: `sum by (span_name) (rate(traces_span_metrics_calls_total{service_name="checkout", span_kind="SPAN_KIND_CLIENT", status_code="STATUS_CODE_ERROR"}[5m]))`

A client span's name tells you who was called: `oteldemo.PaymentService/Charge` is a call to payment. Then look at that service's own server spans. If it fails there too, go down again. The root cause is the deepest service that fails by itself.

## Check the suspect itself
Before you name a service, see it fail with your own eyes, in at least two ways:
- its own server error rate or latency (span metrics)
- its own logs: `{service_name="payment"} | detected_level=~"error|warn"`
- its pods: restarts, OOMKilled, readiness, events
- its resources: memory and cpu against its limits

If the suspect's own requests are fine but its callers can't reach it, it's a connection problem between them, see the runbook for unreachable services.

## When did it start
`range_query` over 30 minutes shows when a number changed. The service that changed first is usually the cause, the ones that changed a little later are its callers. A rollout right before that time (`list_deployments`, `rollout_history`) is a suspect too.

## Kinds of faults
Name the kind of fault by what the root cause service does, not by what its callers feel:
- errors: it answers requests with errors
- latency: it answers, but slowly
- high_cpu, memory_leak: it is short of cpu, or its memory keeps growing
- crash_loop: its containers keep restarting
- not_ready: its pods fail their readiness probe and get no traffic
- unreachable: callers can't connect to it at all (dns, connection refused)
- queue_lag: a consumer falls behind on a queue
- traffic_spike: it gets far more requests than usual
