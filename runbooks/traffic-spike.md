# TrafficSpike

alerts: TrafficSpike
One operation (span_name) of a service gets more than 3 times the requests it got 15 minutes ago, and more than 5 a second.

## What it means
Something sends a lot more traffic than usual. It might be real users, a retry storm from a caller, or a client gone wrong. Find where the extra requests come from before scaling anything.

On a cluster or a service younger than about half an hour, 15 minutes ago is its start, when there was hardly any traffic yet, and a normal rate looks like a spike. Check how old the pods are and whether the rate has been flat since they started.

## Check
1. Request rate per operation now and 15 minutes ago:
   `sum by (service_name, span_name) (rate(traces_span_metrics_calls_total{span_kind="SPAN_KIND_SERVER"}[2m]))` and the same with `offset 15m`
2. Did only that operation get busier, or the whole service? One endpoint flooded (like the home page) is a client, everything busier is real traffic.
3. Who sends it: the callers' client spans. In this cluster load-generator plays all the users, so its request rate and its logs (`{service_name="load-generator"}`) show if it changed what it does.
4. Is it hurting: errors and latency of the flooded service, cpu of its pods.

## Usual causes
- a client or a load test sending far more than it should
- retries piling up after errors further down
- a real burst of users

## Fix
- a misbehaving client: none, stop or fix the client. Name it.
- real load and the service is struggling: scale it
- retries after errors: fix the errors first, see the error runbook
