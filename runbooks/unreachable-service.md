# A service can't reach another one

No alert of its own. It shows up as HighErrorRate on the caller, with errors like "unavailable", "connection refused", "no such host", "name resolver error", "produced zero addresses" or "deadline exceeded".

## What it means
The caller can't connect at all. The service it wants might be down, have no ready pods, or the caller might be calling the wrong address. Check the callee's side before you blame it.

## Check
1. The caller's failing client spans: which call fails (span_name names the callee)
2. The caller's logs for the exact error. The address in it tells you where it tried to go. A name that isn't a service in the cluster means the caller is misconfigured.
3. The callee's own server spans: does it still serve requests from anyone? Fine for others means the problem is on the caller's side.
4. The callee's pods and endpoints: `list_pods`, `service_endpoints`. No ready endpoints means it's really unreachable for everyone.
5. A recent rollout of the caller that changed where it points

## Usual causes
- the callee has no ready pods
- the caller points at the wrong address (config, flag, a typo in a rollout)
- dns or network trouble, which usually hits more than one pair of services

## Fix
- callee not ready: see the not ready runbook
- caller misconfigured since a rollout: rollback the caller
- caller misconfigured otherwise: none, someone has to fix its config. Name the caller as the root cause and the fault as unreachable.
