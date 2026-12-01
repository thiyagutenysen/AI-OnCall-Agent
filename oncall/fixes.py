# the only changes the agent can make, and only after a person said yes:
#   rollout_restart  restart a deployment's pods, one by one
#   rollback         put a deployment back on its previous revision
#   scale            set a deployment's replicas, 1 to MAX_REPLICAS
# a fix always runs as a server side dry run first, and for real only if that passes.
# it runs with your kubeconfig (FIX_KUBECONFIG), never with the agent's read-only one
import logging
from datetime import UTC, datetime

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from oncall import settings

# constants
ACTIONS = ("rollout_restart", "rollback", "scale", "none")
REVISION = "deployment.kubernetes.io/revision"
RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"

logger = logging.getLogger(__name__)

_apps = None


def apps_api():
    global _apps
    if _apps is None:
        if settings.FIX_KUBECONFIG:
            api_client = config.new_client_from_config(config_file=settings.FIX_KUBECONFIG)
        else:
            config.load_kube_config()
            api_client = client.ApiClient()
        _apps = client.AppsV1Api(api_client)
    return _apps


def problem_with(fix: dict) -> str | None:
    # anything that stops a fix before it gets near the cluster
    action = fix.get("action")
    if action not in ACTIONS:
        return f"{action!r} isn't on the allow-list ({', '.join(ACTIONS)})"
    if action == "none":
        return None
    if not fix.get("deployment"):
        return "a fix needs a deployment"
    namespace = fix.get("namespace") or ""
    if namespace not in settings.FIX_NAMESPACES:
        allowed = ", ".join(settings.FIX_NAMESPACES)
        return f"fixes only run in {allowed}, not in {namespace!r}"
    if action == "scale":
        replicas = fix.get("replicas")
        if not isinstance(replicas, int) or not 1 <= replicas <= settings.MAX_REPLICAS:
            return f"scale needs replicas between 1 and {settings.MAX_REPLICAS}, got {replicas}"
    return None


def command_for(fix: dict) -> str:
    # the kubectl command a person would type for the same fix, for the incident note
    namespace, name = fix.get("namespace"), fix.get("deployment")
    if fix.get("action") == "rollout_restart":
        return f"kubectl -n {namespace} rollout restart deployment/{name}"
    if fix.get("action") == "rollback":
        return f"kubectl -n {namespace} rollout undo deployment/{name}"
    if fix.get("action") == "scale":
        return f"kubectl -n {namespace} scale deployment/{name} --replicas={fix.get('replicas')}"
    return ""


def revision_of(obj) -> int:
    return int((obj.metadata.annotations or {}).get(REVISION, "0"))


def previous_template(api, namespace: str, name: str) -> tuple[dict, int]:
    # what `kubectl rollout undo` does: find the replica set of the revision before the current
    # one and put its pod template back on the deployment
    deployment = api.read_namespaced_deployment(name, namespace)
    current = revision_of(deployment)
    owned = [
        rs
        for rs in api.list_namespaced_replica_set(namespace).items
        if any(o.uid == deployment.metadata.uid for o in rs.metadata.owner_references or [])
    ]
    older = [rs for rs in owned if revision_of(rs) < current]
    if not older:
        raise LookupError(f"{name} has no revision before {current} to roll back to")
    previous = max(older, key=revision_of)
    template = client.ApiClient().sanitize_for_serialization(previous.spec.template)
    template.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)
    return template, revision_of(previous)


def run(fix: dict, dry_run: bool) -> dict:
    # one go at the fix. dry_run=True asks the api server to check everything (rbac, admission,
    # the object itself) without saving the change
    problem = problem_with(fix)
    if problem:
        return {"ok": False, "dry_run": dry_run, "error": problem}
    if fix["action"] == "none":
        return {"ok": True, "dry_run": dry_run, "note": "nothing to run, it needs a person"}
    api = apps_api()
    namespace, name = fix["namespace"], fix["deployment"]
    dry = "All" if dry_run else None
    result = {"ok": True, "dry_run": dry_run, "command": command_for(fix)}
    try:
        if fix["action"] == "rollout_restart":
            stamp = datetime.now(UTC).isoformat(timespec="seconds")
            body = {"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: stamp}}}}}
            api.patch_namespaced_deployment(name, namespace, body, dry_run=dry)
        elif fix["action"] == "scale":
            body = {"spec": {"replicas": fix["replicas"]}}
            api.patch_namespaced_deployment_scale(name, namespace, body, dry_run=dry)
        elif fix["action"] == "rollback":
            template, revision = previous_template(api, namespace, name)
            patch = [{"op": "replace", "path": "/spec/template", "value": template}]
            api.patch_namespaced_deployment(name, namespace, patch, dry_run=dry)
            result["to_revision"] = revision
    except ApiException as error:
        return {"ok": False, "dry_run": dry_run, "error": f"{error.status} {error.reason}"}
    except LookupError as error:
        return {"ok": False, "dry_run": dry_run, "error": str(error)}
    logger.info(
        "fix %s on %s/%s %s", fix["action"], namespace, name, "checked" if dry_run else "done"
    )
    return result
