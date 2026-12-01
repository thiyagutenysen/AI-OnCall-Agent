# ContainerMemoryHigh

alerts: ContainerMemoryHigh
A container uses more than 90% of its memory limit.

## What it means
At 100% the kernel kills it (OOMKilled). Memory that climbs steadily and never comes down is a leak. Memory that is high but flat is a limit that's too small. A java service keeps the memory its heap once used, so high and flat is normal for it, as long as the heap (`-Xmx`) plus the jvm's own memory fits the limit.

## Check
1. Memory over time: `range_query` for `container_memory_working_set_bytes{namespace="otel-demo", pod=~"SERVICE-.*", container!=""}` over 30 to 60 minutes. A line going up the whole time is a leak. A container that was OOMKilled shows up twice, the old one and the new one.
2. Its limit: `container_spec_memory_limit_bytes` with the same labels, or `describe_pod`. OOM kills so far: `container_oom_events_total`
3. Restarts and OOMKilled in `list_pods`
4. What the service does differently: logs, request rate, slower requests (a growing cache makes every request slower too)

## Usual causes
- a leak in the code, like a cache that only grows
- more data per request than usual
- a limit that is too small

## Fix
- a leak: rollout_restart frees the memory for a while, a person has to fix the code. Propose the restart only if the service is about to fall over, and say it's a stopgap.
- since a rollout: rollback
