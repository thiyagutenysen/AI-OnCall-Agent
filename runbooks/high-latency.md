# HighLatency

alerts: HighLatency, LatencyJump
HighLatency: a service's p95 latency is over 1.5 seconds, from its server spans over 5 minutes. A service that gets only a couple of requests a minute, like checkout, gets there from one slow request, so look at which requests were slow, not only how many. LatencyJump: a service's p95 is more than 4 times what it was 15 minutes ago, for services that are normally fast.

## What it means
Requests get answered, but slowly. Slowness travels up like errors do: a slow shipping makes checkout slow, and a slow checkout makes the frontend slow. Find the deepest service that is slow by itself.

LatencyJump compares with 15 minutes ago, so on a service younger than about half an hour it compares with its start.

## Check
1. p95 per service:
   `histogram_quantile(0.95, sum by (service_name, le) (rate(traces_span_metrics_duration_milliseconds_bucket{span_kind="SPAN_KIND_SERVER"}[5m])))`
2. p95 of the calls the slow service makes, to see if it is waiting on someone:
   `histogram_quantile(0.95, sum by (span_name, le) (rate(traces_span_metrics_duration_milliseconds_bucket{service_name="SERVICE", span_kind="SPAN_KIND_CLIENT"}[5m])))`
   A slow client call to `oteldemo.ShippingService/GetQuote` means shipping is the slow one.
3. Its own operations: the same query with span_kind="SPAN_KIND_SERVER" and by span_name. Only some requests slow (one operation, one kind of input) points at the code. Everything slow points at resources.
4. Resources of its pods: cpu against what it gets, memory against its limit. See the cpu and memory runbooks.
5. Logs around the time it started, warnings especially. Garbage collection, slow queries, lock waits and retries show up there.
6. A database behind it: slow queries or locks in Postgres make the service on top slow.

## Usual causes
- a slow dependency
- not enough cpu, or garbage collection pauses
- a database holding locks or running slow queries
- much more traffic than usual
- a slow path in the code for some inputs (a sleep, a retry loop)

## Fix
- slow since a rollout: rollback
- short of resources with a normal load: scale (more replicas), or a person raises the limits
- slow for some inputs, or a database lock: none, a person has to fix the code or the database
