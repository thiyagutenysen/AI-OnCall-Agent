# PodRestarting

alerts: PodRestarting
A container restarted at least once in the last 10 minutes.

## What it means
The container died and Kubernetes started it again. Why it died matters more than that it did. OOMKilled means it went over its memory limit. An exit code like 1 or 2 means the app crashed by itself. Many restarts in a row become CrashLoopBackOff.

## Check
1. `list_pods`: restarts and the LAST TERMINATION column (OOMKilled, Error, exit code)
2. `describe_pod`: the last state, its memory limit, events like BackOff
3. The logs of the run that died: `pod_logs` with previous=true. The last lines before a crash usually say why.
4. For OOMKilled: memory over time, see the memory runbook. A steady climb is a leak, a sudden jump is one big request.

## Usual causes
- OOMKilled after a memory leak, or a limit that's too small
- a crash at start: bad config, a dependency it can't reach at start
- a liveness probe that fails and kills it

## Fix
- a leak: rollout_restart buys time, it doesn't fix it. The owning team has to find the leak. Say so in why.
- crashing since a rollout: rollback
- the limit is too small for normal use: none, a person raises it
