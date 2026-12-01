from types import SimpleNamespace

import pytest
from kubernetes import client

from oncall import fixes, settings


class FakeApps:
    # remembers every patch, with the dry run flag it came with
    def __init__(self, current_revision=3):
        self.patches = []
        self.current_revision = current_revision

    def patch_namespaced_deployment(self, name, namespace, body, dry_run=None):
        self.patches.append(("deployment", name, namespace, body, dry_run))

    def patch_namespaced_deployment_scale(self, name, namespace, body, dry_run=None):
        self.patches.append(("scale", name, namespace, body, dry_run))

    def read_namespaced_deployment(self, name, namespace):
        return client.V1Deployment(
            metadata=client.V1ObjectMeta(
                name=name, uid="d-1", annotations={fixes.REVISION: str(self.current_revision)}
            ),
            spec=client.V1DeploymentSpec(
                selector=client.V1LabelSelector(), template=client.V1PodTemplateSpec()
            ),
        )

    def list_namespaced_replica_set(self, namespace):
        def replica_set(revision):
            return client.V1ReplicaSet(
                metadata=client.V1ObjectMeta(
                    name=f"payment-{revision}",
                    annotations={fixes.REVISION: str(revision)},
                    owner_references=[
                        client.V1OwnerReference(
                            api_version="apps/v1", kind="Deployment", name="payment", uid="d-1"
                        )
                    ],
                ),
                spec=client.V1ReplicaSetSpec(
                    selector=client.V1LabelSelector(),
                    template=client.V1PodTemplateSpec(
                        metadata=client.V1ObjectMeta(
                            labels={"app": "payment", "pod-template-hash": f"h{revision}"}
                        ),
                        spec=client.V1PodSpec(
                            containers=[client.V1Container(name="main", image=f"demo:{revision}")]
                        ),
                    ),
                ),
            )

        return SimpleNamespace(items=[replica_set(1), replica_set(2), replica_set(3)])


@pytest.fixture
def apps(monkeypatch):
    fake = FakeApps()
    monkeypatch.setattr(fixes, "_apps", fake)
    return fake


def plan(action, **more):
    return {"action": action, "namespace": "otel-demo", "deployment": "payment", **more}


def test_only_the_allow_list_gets_through():
    assert fixes.problem_with(plan("delete_namespace")).startswith("'delete_namespace' isn't on")
    assert fixes.problem_with({**plan("rollout_restart"), "namespace": "kube-system"})
    assert fixes.problem_with({**plan("rollout_restart"), "deployment": ""})
    assert fixes.problem_with(plan("scale", replicas=0))
    assert fixes.problem_with(plan("scale", replicas=settings.MAX_REPLICAS + 1))
    assert fixes.problem_with(plan("scale", replicas=2)) is None
    assert fixes.problem_with({"action": "none"}) is None


def test_the_dry_run_goes_to_the_api_server_as_a_dry_run(apps):
    result = fixes.run(plan("rollout_restart"), dry_run=True)
    assert (
        result["ok"]
        and result["command"] == "kubectl -n otel-demo rollout restart deployment/payment"
    )
    kind, name, namespace, body, dry_run = apps.patches[0]
    assert (kind, name, namespace, dry_run) == ("deployment", "payment", "otel-demo", "All")
    assert fixes.RESTARTED_AT in body["spec"]["template"]["metadata"]["annotations"]
    fixes.run(plan("rollout_restart"), dry_run=False)
    assert apps.patches[1][4] is None


def test_scale(apps):
    fixes.run(plan("scale", replicas=3), dry_run=True)
    assert apps.patches[0][0] == "scale" and apps.patches[0][3] == {"spec": {"replicas": 3}}


def test_rollback_goes_to_the_revision_before(apps):
    result = fixes.run(plan("rollback"), dry_run=True)
    assert result["to_revision"] == 2
    patch = apps.patches[0][3]
    assert patch[0]["op"] == "replace" and patch[0]["path"] == "/spec/template"
    template = patch[0]["value"]
    assert template["spec"]["containers"][0]["image"] == "demo:2"
    assert "pod-template-hash" not in template["metadata"]["labels"]


def test_rollback_with_nothing_to_go_back_to(apps):
    apps.current_revision = 1
    result = fixes.run(plan("rollback"), dry_run=True)
    assert not result["ok"] and "no revision before 1" in result["error"]
    assert apps.patches == []


def test_bad_fixes_never_reach_the_api(apps):
    result = fixes.run({**plan("rollout_restart"), "namespace": "kube-system"}, dry_run=False)
    assert not result["ok"]
    assert apps.patches == []
