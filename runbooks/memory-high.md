# ContainerMemoryHigh

alerts: ContainerMemoryHigh
A container uses more than 85% of its memory limit.

## What it means
At 100% the kernel kills it (OOMKilled). Memory that climbs steadily and never comes down is a leak. Memory that is high but flat is a limit that's too small.

## Check
1. Memory over time: `range_query` for `container_memory_working_set_bytes{k8s_pod_name=~"SERVICE-.*"}` over 30 to 60 minutes. A line going up the whole time is a leak.
2. Its limit: `k8s_container_memory_limit_bytes` for the same pod, or `describe_pod`
3. Restarts and OOMKilled in `list_pods`
4. What the service does differently: logs, request rate, slower requests (a growing cache makes every request slower too)

## Usual causes
- a leak in the code, like a cache that only grows
- more data per request than usual
- a limit that is too small

## Fix
- a leak: rollout_restart frees the memory for a while, a person has to fix the code. Propose the restart only if the service is about to fall over, and say it's a stopgap.
- since a rollout: rollback
