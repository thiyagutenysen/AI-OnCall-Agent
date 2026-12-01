import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from oncall import mcp_kubernetes

NOW = datetime.now(UTC)


def pod(name, ready=True, restarts=0, waiting=None, last=None, phase="Running", age_minutes=30):
    last_state = None
    if last:
        last_state = client.V1ContainerState(
            terminated=client.V1ContainerStateTerminated(
                reason=last, exit_code=137, finished_at=NOW - timedelta(minutes=2)
            )
        )
    state = client.V1ContainerState(
        waiting=client.V1ContainerStateWaiting(reason=waiting) if waiting else None,
        running=None if waiting else client.V1ContainerStateRunning(started_at=NOW),
    )
    return client.V1Pod(
        metadata=client.V1ObjectMeta(
            name=name, creation_timestamp=NOW - timedelta(minutes=age_minutes)
        ),
        spec=client.V1PodSpec(
            node_name="oncall-control-plane",
            containers=[
                client.V1Container(
                    name="main",
                    image="ghcr.io/open-telemetry/demo:3.1.0-payment",
                    resources=client.V1ResourceRequirements(limits={"memory": "140Mi"}),
                    readiness_probe=client.V1Probe(
                        grpc=client.V1GRPCAction(port=8080), period_seconds=10, failure_threshold=3
                    ),
                )
            ],
        ),
        status=client.V1PodStatus(
            phase=phase,
            start_time=NOW - timedelta(minutes=age_minutes),
            conditions=[client.V1PodCondition(type="Ready", status=str(ready))],
            container_statuses=[
                client.V1ContainerStatus(
                    name="main",
                    ready=ready,
                    restart_count=restarts,
                    image="x",
                    image_id="x",
                    state=state,
                    last_state=last_state,
                )
            ],
        ),
    )


def event(name, reason, message, minutes_ago, kind="Pod", type_="Warning", count=1):
    return client.CoreV1Event(
        metadata=client.V1ObjectMeta(name=f"{name}.1"),
        involved_object=client.V1ObjectReference(kind=kind, name=name),
        reason=reason,
        message=message,
        type=type_,
        count=count,
        last_timestamp=NOW - timedelta(minutes=minutes_ago),
    )


class FakeCore:
    def __init__(self, pods, events=()):
        self.pods = pods
        self.events = list(events)

    def list_namespaced_pod(self, namespace, label_selector=""):
        return SimpleNamespace(items=self.pods)

    def read_namespaced_pod(self, name, namespace):
        for found in self.pods:
            if found.metadata.name == name:
                return found
        raise ApiException(status=404, reason="Not Found")

    def list_namespaced_event(self, namespace, field_selector=""):
        found = self.events
        if "type=Warning" in field_selector:
            found = [e for e in found if e.type == "Warning"]
        if "involvedObject.name=" in field_selector:
            wanted = field_selector.split("involvedObject.name=")[1]
            found = [e for e in found if e.involved_object.name == wanted]
        return SimpleNamespace(items=found)

    def read_namespaced_pod_log(self, name, namespace, container, tail_lines, previous):
        return "line one\nline two\n"


@pytest.fixture
def cluster(monkeypatch):
    pods = [
        pod("payment-6f7d9c-abcde"),
        pod(
            "email-5c8b7d-fghij",
            ready=False,
            restarts=3,
            waiting="CrashLoopBackOff",
            last="OOMKilled",
        ),
    ]
    events = [
        event("email-5c8b7d-fghij", "BackOff", "Back-off restarting failed container", 1, count=7),
        event("payment-6f7d9c-abcde", "Unhealthy", "Readiness probe failed", 120),
        event("payment-6f7d9c-abcde", "Pulled", "Container image pulled", 5, type_="Normal"),
    ]
    core = FakeCore(pods, events)
    monkeypatch.setattr(mcp_kubernetes, "_apis", {"core": core, "apps": None, "discovery": None})
    return core


def test_list_pods_shows_crash_loops_and_oom_kills(cluster):
    text = mcp_kubernetes.list_pods("otel-demo")
    email = next(line for line in text.splitlines() if line.startswith("email"))
    assert "0/1" in email
    assert "CrashLoopBackOff" in email
    assert "main: OOMKilled exit 137" in email
    payment = next(line for line in text.splitlines() if line.startswith("payment"))
    assert "1/1" in payment and "Running" in payment


def test_describe_pod_takes_a_deployment_name(cluster):
    text = mcp_kubernetes.describe_pod("otel-demo", "email")
    assert text.startswith("pod email-5c8b7d-fghij in otel-demo")
    assert "readiness probe: grpc :8080 every 10s, fails after 3" in text
    assert "limits: memory=140Mi" in text
    assert "last state: terminated: OOMKilled exit 137" in text
    assert "BackOff" in text


def test_events_are_newest_first_and_old_ones_dropped(cluster):
    text = mcp_kubernetes.list_events("otel-demo", minutes=60)
    assert text.startswith("1 warning events in otel-demo in the last 60m")
    assert "BackOff" in text
    assert "Readiness probe failed" not in text
    everything = mcp_kubernetes.list_events("otel-demo", warnings_only=False, minutes=600)
    assert everything.index("BackOff") < everything.index("Pulled") < everything.index("Unhealthy")


def test_pod_logs_by_prefix(cluster):
    text = mcp_kubernetes.pod_logs("otel-demo", "payment")
    assert text.splitlines()[0] == "last 2 lines of payment-6f7d9c-abcde/main"


def test_unknown_pod(cluster):
    with pytest.raises(Exception, match="no pod named cart"):
        mcp_kubernetes.describe_pod("otel-demo", "cart")


def test_rollout_history_newest_first(monkeypatch):
    uid = "d-1"

    def replica_set(revision, minutes_ago, image):
        return client.V1ReplicaSet(
            metadata=client.V1ObjectMeta(
                name=f"payment-{revision}",
                annotations={mcp_kubernetes.REVISION: str(revision)},
                creation_timestamp=NOW - timedelta(minutes=minutes_ago),
                owner_references=[
                    client.V1OwnerReference(
                        api_version="apps/v1", kind="Deployment", name="payment", uid=uid
                    )
                ],
            ),
            spec=client.V1ReplicaSetSpec(
                replicas=1 if revision == 2 else 0,
                selector=client.V1LabelSelector(),
                template=client.V1PodTemplateSpec(
                    spec=client.V1PodSpec(containers=[client.V1Container(name="main", image=image)])
                ),
            ),
            status=client.V1ReplicaSetStatus(replicas=1, ready_replicas=1 if revision == 2 else 0),
        )

    deployment = client.V1Deployment(
        metadata=client.V1ObjectMeta(
            name="payment", uid=uid, annotations={mcp_kubernetes.REVISION: "2"}
        ),
        spec=client.V1DeploymentSpec(
            selector=client.V1LabelSelector(), template=client.V1PodTemplateSpec()
        ),
    )
    apps = SimpleNamespace(
        read_namespaced_deployment=lambda name, namespace: deployment,
        list_namespaced_replica_set=lambda namespace: SimpleNamespace(
            items=[
                replica_set(1, 300, "demo:3.0.0-payment"),
                replica_set(2, 4, "demo:3.1.0-payment"),
            ]
        ),
    )
    monkeypatch.setattr(mcp_kubernetes, "_apis", {"core": None, "apps": apps, "discovery": None})
    lines = mcp_kubernetes.rollout_history("otel-demo", "payment").splitlines()
    assert lines[2].startswith("2 (current)") and "demo:3.1.0-payment" in lines[2]
    assert lines[3].startswith("1 ") and "demo:3.0.0-payment" in lines[3]


def test_service_endpoints_counts_ready_ones(monkeypatch):
    endpoints = client.V1EndpointSlice(
        address_type="IPv4",
        endpoints=[
            client.V1Endpoint(
                addresses=["10.0.0.5"],
                conditions=client.V1EndpointConditions(ready=False, terminating=False),
                target_ref=client.V1ObjectReference(name="cart-1"),
            )
        ],
        ports=[client.DiscoveryV1EndpointPort(name="tcp-service", port=8080)],
    )
    discovery = SimpleNamespace(
        list_namespaced_endpoint_slice=lambda namespace, label_selector: SimpleNamespace(
            items=[endpoints]
        )
    )
    monkeypatch.setattr(
        mcp_kubernetes, "_apis", {"core": None, "apps": None, "discovery": discovery}
    )
    text = mcp_kubernetes.service_endpoints("otel-demo", "cart")
    assert text.startswith("service cart in otel-demo: 1 endpoints, 0 ready")


def test_the_kubernetes_tools_only_ever_read():
    # every call on a kubernetes api object in the module is a read_* or list_* call.
    # the rbac in deploy/rbac.yaml says the same, this checks the code too
    source = Path(mcp_kubernetes.__file__).read_text()
    called = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            target = node.func.value
            if (
                isinstance(target, ast.Subscript)
                or (isinstance(target, ast.Call) and getattr(target.func, "attr", "") == "apis")
                or (isinstance(target, ast.Name) and target.id in ("core", "apps", "discovery"))
            ):
                called.add(node.func.attr)
    assert called, "found no api calls, the check is broken"
    assert all(name.startswith(("read_", "list_")) for name in called), called
    for word in ("create_", "patch_", "delete_", "replace_", "connect_"):
        assert word not in source
