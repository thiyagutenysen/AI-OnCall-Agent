# read-only kubernetes tools over mcp
# every tool here only calls read_* and list_* on the api. on top of that the agent runs as the
# oncall-agent service account from deploy/rbac.yaml, which can only get, list and watch.
# secrets and configmaps are left out on purpose: they hold things that don't belong in a prompt,
# and in the eval the flagd configmap would hand the agent the answer
#   python -m oncall.mcp_kubernetes      runs it on stdio, for this agent or any mcp client
import functools
import logging
import os
from datetime import UTC, datetime, timedelta

import urllib3
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from oncall.mcp_common import READ_ONLY, age, answer, setup_logging, table

# constants
KUBECONFIG = os.getenv("AGENT_KUBECONFIG", "")
MAX_EVENTS = 50
MAX_LOG_LINES = 300
MAX_LINE_LENGTH = 400
REVISION = "deployment.kubernetes.io/revision"
CHANGE_CAUSE = "kubernetes.io/change-cause"

logger = logging.getLogger("oncall.mcp_kubernetes")

server = MCPServer(
    "kubernetes",
    instructions=(
        "Read-only view of a Kubernetes cluster: pods, events, deployments, rollout history, "
        "container logs, nodes and service endpoints. Nothing here can change the cluster."
    ),
    log_level="WARNING",
)

_apis: dict = {}


def apis() -> dict:
    # connect on the first call, so the server starts even when the cluster isn't up yet
    if not _apis:
        if KUBECONFIG:
            api_client = config.new_client_from_config(config_file=KUBECONFIG)
        else:
            try:
                config.load_incluster_config()
            except config.ConfigException:
                config.load_kube_config()
            api_client = client.ApiClient()
        _apis["core"] = client.CoreV1Api(api_client)
        _apis["apps"] = client.AppsV1Api(api_client)
        _apis["discovery"] = client.DiscoveryV1Api(api_client)
    return _apis


def readable_errors(tool):
    # no kubeconfig, or no api server answering, comes back as one line instead of a traceback
    @functools.wraps(tool)
    def wrapper(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except (config.ConfigException, urllib3.exceptions.HTTPError, OSError) as error:
            raise ToolError(f"can't talk to the kubernetes api: {error}") from error

    return wrapper


def api_error(error: ApiException, what: str) -> ToolError:
    # one line the llm can act on, instead of the api's whole json body
    if error.status == 404:
        return ToolError(f"{what} not found")
    if error.status == 403:
        return ToolError(f"forbidden: the agent's read-only service account can't read {what}")
    return ToolError(f"kubernetes api said {error.status} {error.reason} for {what}")


def one_line(text: str | None, limit: int = 200) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def short_image(image: str) -> str:
    # ghcr.io/open-telemetry/demo:2.1.3-payment -> demo:2.1.3-payment
    return image.rsplit("/", 1)[-1]


def pod_status(pod) -> str:
    # roughly what kubectl shows in the STATUS column
    if pod.metadata.deletion_timestamp:
        return "Terminating"
    for status in pod.status.container_statuses or []:
        state = status.state
        if state and state.waiting and state.waiting.reason:
            return state.waiting.reason
        if state and state.terminated and state.terminated.reason:
            return state.terminated.reason
    return pod.status.reason or pod.status.phase or "Unknown"


def ready_count(pod) -> str:
    statuses = pod.status.container_statuses or []
    return f"{sum(1 for s in statuses if s.ready)}/{len(pod.spec.containers)}"


def restart_count(pod) -> int:
    return sum(s.restart_count or 0 for s in pod.status.container_statuses or [])


def last_termination(pod) -> str:
    # why a container died the last time, the OOMKilled you want to see first
    parts = []
    for status in pod.status.container_statuses or []:
        last = status.last_state.terminated if status.last_state else None
        if last:
            parts.append(
                f"{status.name}: {last.reason} exit {last.exit_code} {age(last.finished_at)} ago"
            )
    return "; ".join(parts) or "-"


def container_state(state) -> str:
    if state is None:
        return "-"
    if state.running:
        return f"running, started {age(state.running.started_at)} ago"
    if state.waiting:
        return one_line(f"waiting: {state.waiting.reason} {state.waiting.message or ''}")
    if state.terminated:
        done = state.terminated
        return f"terminated: {done.reason} exit {done.exit_code}, {age(done.finished_at)} ago"
    return "-"


def probe_text(probe) -> str:
    if probe.http_get:
        how = f"http-get :{probe.http_get.port}{probe.http_get.path or ''}"
    elif probe.grpc:
        how = f"grpc :{probe.grpc.port}"
    elif probe.tcp_socket:
        how = f"tcp :{probe.tcp_socket.port}"
    elif probe._exec:
        how = "exec " + " ".join(probe._exec.command or [])
    else:
        how = "unknown"
    return f"{how} every {probe.period_seconds or 10}s, fails after {probe.failure_threshold or 3}"


def resources_text(values: dict | None) -> str:
    if not values:
        return "none"
    return ", ".join(f"{name}={value}" for name, value in sorted(values.items()))


def event_time(event) -> datetime | None:
    if event.series and event.series.last_observed_time:
        return event.series.last_observed_time
    return event.last_timestamp or event.event_time or event.metadata.creation_timestamp


def event_rows(events: list, limit: int = MAX_EVENTS) -> list[list]:
    # newest first
    dated = sorted(
        events,
        key=lambda e: event_time(e) or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    rows = []
    for event in dated[:limit]:
        count = event.count or (event.series.count if event.series else 1)
        target = f"{event.involved_object.kind.lower()}/{event.involved_object.name}"
        rows.append(
            [
                age(event_time(event)),
                event.type,
                event.reason,
                target,
                count,
                one_line(event.message),
            ]
        )
    return rows


def find_pod(namespace: str, name: str):
    # an exact pod name, or the newest pod whose name starts with it (handy with deployment names)
    core = apis()["core"]
    try:
        return core.read_namespaced_pod(name, namespace)
    except ApiException as error:
        if error.status != 404:
            raise api_error(error, f"pod {name} in {namespace}") from error
    try:
        pods = core.list_namespaced_pod(namespace).items
    except ApiException as error:
        raise api_error(error, f"pods in {namespace}") from error
    matches = [p for p in pods if p.metadata.name.startswith(f"{name}-")]
    if not matches:
        raise ToolError(f"no pod named {name} or starting with {name}- in {namespace}")
    # a running one beats a crashed one, then the newest
    matches.sort(
        key=lambda p: (p.status.phase == "Running", p.metadata.creation_timestamp), reverse=True
    )
    return matches[0]


@server.tool(annotations=READ_ONLY)
@readable_errors
def list_pods(namespace: str, label_selector: str = "") -> str:
    """List the pods in a namespace like `kubectl get pods -o wide`: ready containers, status,
    restarts, age, node, and why a container last died (OOMKilled, Error) if it restarted.
    label_selector is optional, for example app.kubernetes.io/name=payment"""
    try:
        pods = apis()["core"].list_namespaced_pod(namespace, label_selector=label_selector).items
    except ApiException as error:
        raise api_error(error, f"pods in {namespace}") from error
    rows = []
    for pod in sorted(pods, key=lambda p: p.metadata.name):
        rows.append(
            [
                pod.metadata.name,
                ready_count(pod),
                pod_status(pod),
                restart_count(pod),
                age(pod.metadata.creation_timestamp),
                pod.spec.node_name or "-",
                last_termination(pod),
            ]
        )
    headers = ["NAME", "READY", "STATUS", "RESTARTS", "AGE", "NODE", "LAST TERMINATION"]
    return answer(f"{len(pods)} pods in {namespace}\n{table(rows, headers)}")


@server.tool(annotations=READ_ONLY)
@readable_errors
def describe_pod(namespace: str, name: str) -> str:
    """Details of one pod like `kubectl describe pod`: conditions, each container's state, last
    termination, restarts, resource requests and limits, probes, and the pod's recent events.
    name can be a full pod name or the start of one, like a deployment name"""
    pod = find_pod(namespace, name)
    pod_name = pod.metadata.name
    lines = [
        f"pod {pod_name} in {namespace}",
        f"status: {pod_status(pod)}  phase: {pod.status.phase}  node: {pod.spec.node_name}"
        f"  started: {age(pod.status.start_time)} ago",
    ]
    conditions = [
        f"{c.type}={c.status}" + (f" ({c.reason})" if c.reason else "")
        for c in pod.status.conditions or []
    ]
    lines.append("conditions: " + ", ".join(conditions))
    statuses = {s.name: s for s in pod.status.container_statuses or []}
    for container in pod.spec.containers:
        status = statuses.get(container.name)
        lines.append(f"container {container.name}")
        lines.append(f"  image: {short_image(container.image)}")
        if status:
            lines.append(f"  ready: {status.ready}  restarts: {status.restart_count}")
            lines.append(f"  state: {container_state(status.state)}")
            if status.last_state and status.last_state.terminated:
                lines.append(f"  last state: {container_state(status.last_state)}")
        if container.resources:
            lines.append(
                f"  requests: {resources_text(container.resources.requests)}"
                f"  limits: {resources_text(container.resources.limits)}"
            )
        for kind in ("liveness", "readiness", "startup"):
            probe = getattr(container, f"{kind}_probe")
            if probe:
                lines.append(f"  {kind} probe: {probe_text(probe)}")
    try:
        events = (
            apis()["core"]
            .list_namespaced_event(namespace, field_selector=f"involvedObject.name={pod_name}")
            .items
        )
        rows = event_rows(events, limit=20)
        lines.append("events:")
        lines.append(table(rows, ["LAST SEEN", "TYPE", "REASON", "OBJECT", "COUNT", "MESSAGE"]))
    except ApiException as error:
        lines.append(f"events: {api_error(error, 'events')}")
    return answer("\n".join(lines))


@server.tool(annotations=READ_ONLY)
@readable_errors
def list_events(
    namespace: str, warnings_only: bool = True, minutes: int = 60, object_name: str = ""
) -> str:
    """Recent events in a namespace like `kubectl get events`, newest first: failed probes, OOM
    kills, back-offs, scheduling problems. warnings_only=false shows normal events too.
    object_name keeps only events about objects whose name starts with it."""
    selector = "type=Warning" if warnings_only else ""
    try:
        events = apis()["core"].list_namespaced_event(namespace, field_selector=selector).items
    except ApiException as error:
        raise api_error(error, f"events in {namespace}") from error
    since = datetime.now(UTC) - timedelta(minutes=minutes)
    recent = []
    for event in events:
        when = event_time(event)
        if when is not None and when < since:
            continue
        if object_name and not (event.involved_object.name or "").startswith(object_name):
            continue
        recent.append(event)
    rows = event_rows(recent)
    kind = "warning events" if warnings_only else "events"
    header = f"{len(recent)} {kind} in {namespace} in the last {minutes}m"
    if len(recent) > len(rows):
        header += f", newest {len(rows)} shown"
    headers = ["LAST SEEN", "TYPE", "REASON", "OBJECT", "COUNT", "MESSAGE"]
    return answer(f"{header}\n{table(rows, headers)}")


@server.tool(annotations=READ_ONLY)
@readable_errors
def pod_logs(
    namespace: str, pod: str, container: str = "", tail_lines: int = 100, previous: bool = False
) -> str:
    """The last lines a pod's container wrote to stdout and stderr, like `kubectl logs`.
    pod can be a pod name or the start of one (a deployment name works). previous=true shows the
    container's previous run, the one that crashed. To search logs across services, Loki is
    usually the better tool."""
    found = find_pod(namespace, pod)
    names = [c.name for c in found.spec.containers]
    container = container or names[0]
    tail_lines = max(1, min(tail_lines, MAX_LOG_LINES))
    try:
        text = apis()["core"].read_namespaced_pod_log(
            found.metadata.name,
            namespace,
            container=container,
            tail_lines=tail_lines,
            previous=previous,
        )
    except ApiException as error:
        raise api_error(error, f"logs of {found.metadata.name}/{container}") from error
    lines = [one_line(line, MAX_LINE_LENGTH) for line in (text or "").splitlines()]
    header = f"last {len(lines)} lines of {found.metadata.name}/{container}"
    if previous:
        header += " (previous run)"
    if len(names) > 1:
        header += f", containers in this pod: {', '.join(names)}"
    return answer(header + "\n" + "\n".join(lines))


@server.tool(annotations=READ_ONLY)
@readable_errors
def list_deployments(namespace: str) -> str:
    """Deployments in a namespace like `kubectl get deployments`: ready replicas, current
    revision, when it last rolled out, and images. A rollout right before an alert is a suspect."""
    apps = apis()["apps"]
    try:
        deployments = apps.list_namespaced_deployment(namespace).items
        replica_sets = apps.list_namespaced_replica_set(namespace).items
    except ApiException as error:
        raise api_error(error, f"deployments in {namespace}") from error
    # the newest replica set of a deployment is its last rollout
    newest = {}
    for replica_set in replica_sets:
        created = replica_set.metadata.creation_timestamp
        for owner in replica_set.metadata.owner_references or []:
            if owner.kind == "Deployment" and (
                owner.uid not in newest or created > newest[owner.uid]
            ):
                newest[owner.uid] = created
    rows = []
    for deployment in sorted(deployments, key=lambda d: d.metadata.name):
        status = deployment.status
        images = ", ".join(short_image(c.image) for c in deployment.spec.template.spec.containers)
        rows.append(
            [
                deployment.metadata.name,
                f"{status.ready_replicas or 0}/{deployment.spec.replicas}",
                status.updated_replicas or 0,
                status.available_replicas or 0,
                age(deployment.metadata.creation_timestamp),
                (deployment.metadata.annotations or {}).get(REVISION, "-"),
                age(newest.get(deployment.metadata.uid)),
                images,
            ]
        )
    headers = [
        "NAME",
        "READY",
        "UP-TO-DATE",
        "AVAILABLE",
        "AGE",
        "REVISION",
        "LAST ROLLOUT",
        "IMAGES",
    ]
    return answer(f"{len(deployments)} deployments in {namespace}\n{table(rows, headers)}")


@server.tool(annotations=READ_ONLY)
@readable_errors
def rollout_history(namespace: str, deployment: str) -> str:
    """A deployment's revisions like `kubectl rollout history`, newest first: when each was
    created, its images, and how many pods it runs now. Shows if something changed right before
    the alert, and what a rollback would go back to."""
    apps = apis()["apps"]
    try:
        found = apps.read_namespaced_deployment(deployment, namespace)
        replica_sets = apps.list_namespaced_replica_set(namespace).items
    except ApiException as error:
        raise api_error(error, f"deployment {deployment} in {namespace}") from error
    current = (found.metadata.annotations or {}).get(REVISION)
    owned = [
        rs
        for rs in replica_sets
        if any(o.uid == found.metadata.uid for o in rs.metadata.owner_references or [])
    ]
    owned.sort(key=lambda rs: int((rs.metadata.annotations or {}).get(REVISION, "0")), reverse=True)
    rows = []
    for replica_set in owned:
        annotations = replica_set.metadata.annotations or {}
        revision = annotations.get(REVISION, "?")
        images = ", ".join(short_image(c.image) for c in replica_set.spec.template.spec.containers)
        rows.append(
            [
                revision + (" (current)" if revision == current else ""),
                age(replica_set.metadata.creation_timestamp),
                f"{replica_set.status.ready_replicas or 0}/{replica_set.spec.replicas or 0}",
                images,
                one_line(annotations.get(CHANGE_CAUSE, "-"), 80),
            ]
        )
    headers = ["REVISION", "CREATED", "PODS", "IMAGES", "CHANGE CAUSE"]
    return answer(f"rollout history of {deployment} in {namespace}\n{table(rows, headers)}")


@server.tool(annotations=READ_ONLY)
@readable_errors
def list_nodes() -> str:
    """Nodes like `kubectl get nodes`: ready or not, any pressure (memory, disk, pid),
    allocatable cpu and memory, kubelet version and age."""
    try:
        nodes = apis()["core"].list_node().items
    except ApiException as error:
        raise api_error(error, "nodes") from error
    rows = []
    for node in sorted(nodes, key=lambda n: n.metadata.name):
        conditions = {c.type: c.status for c in node.status.conditions or []}
        problems = [
            name for name, value in conditions.items() if name != "Ready" and value == "True"
        ]
        allocatable = node.status.allocatable or {}
        rows.append(
            [
                node.metadata.name,
                "Ready" if conditions.get("Ready") == "True" else "NotReady",
                ", ".join(problems) or "-",
                allocatable.get("cpu", "-"),
                allocatable.get("memory", "-"),
                node.status.node_info.kubelet_version,
                age(node.metadata.creation_timestamp),
            ]
        )
    headers = ["NAME", "STATUS", "PRESSURE", "CPU", "MEMORY", "VERSION", "AGE"]
    return answer(table(rows, headers))


@server.tool(annotations=READ_ONLY)
@readable_errors
def service_endpoints(namespace: str, service: str) -> str:
    """Which pods are behind a service right now, from its EndpointSlices: each address, its pod,
    and whether it's ready. A service with no ready endpoints is unreachable for its callers."""
    try:
        slices = (
            apis()["discovery"]
            .list_namespaced_endpoint_slice(
                namespace, label_selector=f"kubernetes.io/service-name={service}"
            )
            .items
        )
    except ApiException as error:
        raise api_error(error, f"endpoints of {service} in {namespace}") from error
    rows = []
    for endpoint_slice in slices:
        ports = ", ".join(f"{p.name or ''}:{p.port}" for p in endpoint_slice.ports or [])
        for endpoint in endpoint_slice.endpoints or []:
            conditions = endpoint.conditions
            target = endpoint.target_ref.name if endpoint.target_ref else "-"
            rows.append(
                [
                    ", ".join(endpoint.addresses or []),
                    target,
                    conditions.ready if conditions else "?",
                    conditions.terminating if conditions else "?",
                    ports,
                ]
            )
    ready = sum(1 for row in rows if row[2] is True)
    header = f"service {service} in {namespace}: {len(rows)} endpoints, {ready} ready"
    if not slices:
        header = f"no endpoint slices for a service called {service} in {namespace}"
    return answer(f"{header}\n{table(rows, ['ADDRESS', 'POD', 'READY', 'TERMINATING', 'PORTS'])}")


def main():
    setup_logging()
    logger.info("kubernetes mcp server starting, kubeconfig %s", KUBECONFIG or "default")
    server.run()


if __name__ == "__main__":
    main()
