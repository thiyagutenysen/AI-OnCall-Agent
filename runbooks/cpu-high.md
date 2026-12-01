# HighCpu

alerts: HighCpu
A container uses more than 0.8 cpu cores for 2 minutes.

## What it means
The service works hard. If it's the same amount of traffic as before, something in it got expensive: a hot loop, garbage collection, a bad algorithm for some input. Busy services also get slow, so HighLatency often fires with it.

## Check
1. Cpu over time: `range_query` for `container_cpu_usage{k8s_pod_name=~"SERVICE-.*"}`
2. Its request rate over the same time. Cpu up with traffic flat means each request costs more.
3. Its latency (p95 from the span metrics), and which operations got slow
4. Logs, especially warnings about garbage collection or retries
5. Runtime metrics if the service has them, like `find_metrics("jvm gc")` for Java services

## Usual causes
- expensive code paths, a hot loop
- garbage collection pressure
- more traffic

## Fix
- more traffic and each request costs the same: scale
- each request got more expensive: none, the owning team has to fix it. A rollback if it started with a rollout.
