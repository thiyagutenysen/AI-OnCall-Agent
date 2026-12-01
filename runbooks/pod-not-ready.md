# PodNotReady

alerts: PodNotReady
A container has been not ready for a minute.

## What it means
Kubernetes takes a pod that fails its readiness probe out of its service. If all pods of a service are not ready, nobody can reach that service, and its callers fail with "unavailable" or "connection refused", or their calls time out.

## Check
1. `list_pods` in the namespace: READY 0/1, restarts, status
2. `describe_pod` for the pod: which probe, what it checks (http path or grpc), how often, and the events. "Readiness probe failed" with the probe's answer is the key line.
3. `service_endpoints` for its service: no ready endpoints means callers can't reach it
4. The callers: their client spans to this service fail (unavailable, no healthy upstream)
5. Its logs: the health check failing and why (a dependency it checks, like a database or cache)

## Usual causes
- the readiness check itself fails, because something it checks is down (a cache, a database), or the check is broken
- the app is too slow to answer the probe (cpu starved, garbage collection)
- a bad rollout that never gets ready

## Fix
- since a rollout: rollback
- the check depends on something that is down: fix that, and none for this one
- the app's own health check reports unhealthy for no outside reason: none, the owning team has to look. A rollout_restart only helps if the state is stuck in memory.
