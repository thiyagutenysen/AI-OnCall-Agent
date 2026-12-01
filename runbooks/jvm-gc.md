# FrequentFullGc

alerts: FrequentFullGc
A Java service runs more than one full (major) garbage collection every 10 seconds.

## What it means
A full collection stops the whole JVM while it runs, so every request in flight waits. One now and then is normal. Many in a row mean the heap is nearly full all the time, or something asks for collections it shouldn't. Either way the service gets slow, and LatencyJump often fires with it.

## Check
1. Full collections per second and how long they take:
   `sum by (service_name, jvm_gc_name) (rate(jvm_gc_duration_seconds_count{jvm_gc_action=~".*major.*"}[2m]))` and `rate(jvm_gc_duration_seconds_sum[2m])` for the time spent in them
2. Heap after each collection: `jvm_memory_used_after_last_gc_bytes` for the service. Rising after every collection is a leak. Low after every collection means the heap isn't the problem, something triggers the collections.
3. Its latency, p95 from the span metrics, against the time the collections started
4. Its logs, warnings and anything about gc or memory
5. Its pods: memory limit, restarts, OOMKilled

## Usual causes
- a heap too small for the load
- a leak that fills the heap
- code that calls for a collection itself

## Fix
- heap too small with normal load: none, a person raises the heap or the limit
- a leak or code that forces collections: none, the owning team fixes the code. A rollout_restart only helps a leak for a while.
- since a rollout: rollback
