# python -m oncall doctor
# checks that everything the agent needs is there, and asks the kubernetes api itself whether the
# agent's identity can do anything more than read (it shouldn't)
import httpx
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from oncall import flags, settings

# what the agent's service account must and mustn't be able to do: (verb, resource, group, sub)
SHOULD_ALLOW = [
    ("list", "pods", "", ""),
    ("get", "pods", "", "log"),
    ("list", "events", "", ""),
    ("list", "deployments", "apps", ""),
]
SHOULD_DENY = [
    ("get", "secrets", "", ""),
    ("get", "configmaps", "", ""),
    ("delete", "pods", "", ""),
    ("create", "pods", "", "exec"),
    ("patch", "deployments", "apps", ""),
    ("update", "deployments", "apps", "scale"),
]


def say(ok: bool, text: str):
    print(f"{'ok ' if ok else 'BAD'}  {text}")


def allowed(api_client, verb: str, resource: str, group: str, subresource: str) -> bool:
    attributes = client.V1ResourceAttributes(
        verb=verb,
        resource=resource,
        group=group,
        subresource=subresource or None,
        namespace=settings.DEMO_NAMESPACE,
    )
    review = client.V1SelfSubjectAccessReview(
        spec=client.V1SelfSubjectAccessReviewSpec(resource_attributes=attributes)
    )
    answer = client.AuthorizationV1Api(api_client).create_self_subject_access_review(review)
    return bool(answer.status.allowed)


def check_prometheus(problems: list):
    try:
        groups = httpx.get(
            f"{settings.PROMETHEUS_URL}/api/v1/rules", params={"type": "alert"}, timeout=10
        ).json()["data"]["groups"]
        active = httpx.get(f"{settings.PROMETHEUS_URL}/api/v1/alerts", timeout=10).json()
        rules = sum(len(g["rules"]) for g in groups)
        firing = [a["labels"]["alertname"] for a in active["data"]["alerts"]]
        active_now = ", ".join(firing) or "none"
        say(rules > 0, f"prometheus at {settings.PROMETHEUS_URL}: {rules} alert rules")
        say(True, f"alerts active now: {active_now}")
        if rules == 0:
            problems.append("prometheus has no alert rules, they come with deploy/demo-values.yaml")
    except (httpx.HTTPError, KeyError, ValueError) as error:
        say(False, f"prometheus at {settings.PROMETHEUS_URL}: {error}")
        problems.append("prometheus")


def check_loki(problems: list):
    try:
        found = httpx.get(
            f"{settings.LOKI_URL}/loki/api/v1/label/service_name/values", timeout=10
        ).json()["data"]
        say(bool(found), f"loki at {settings.LOKI_URL}: logs from {len(found)} services")
        if not found:
            problems.append("loki has no logs yet")
    except (httpx.HTTPError, KeyError, ValueError) as error:
        say(False, f"loki at {settings.LOKI_URL}: {error}")
        problems.append("loki")


def check_kubernetes(problems: list):
    try:
        if settings.AGENT_KUBECONFIG:
            api_client = config.new_client_from_config(config_file=settings.AGENT_KUBECONFIG)
        else:
            config.load_kube_config()
            api_client = client.ApiClient()
            say(False, "AGENT_KUBECONFIG is empty, so the agent reads with your own kubeconfig")
        pods = client.CoreV1Api(api_client).list_namespaced_pod(settings.DEMO_NAMESPACE).items
        say(bool(pods), f"kubernetes: {len(pods)} pods in {settings.DEMO_NAMESPACE}")
        for verb, resource, group, sub in SHOULD_ALLOW:
            ok = allowed(api_client, verb, resource, group, sub)
            say(ok, f"the agent can {verb} {resource}{'/' + sub if sub else ''}")
            if not ok:
                problems.append(f"agent can't {verb} {resource}")
        for verb, resource, group, sub in SHOULD_DENY:
            ok = not allowed(api_client, verb, resource, group, sub)
            say(ok, f"the agent can't {verb} {resource}{'/' + sub if sub else ''}")
            if not ok:
                problems.append(f"agent can {verb} {resource}, it should be read-only")
    except (ApiException, config.ConfigException, OSError) as error:
        say(False, f"kubernetes: {error}")
        problems.append("kubernetes")


def check_flags(problems: list):
    try:
        found = flags.read_flags()
        on = {
            name: f["defaultVariant"] for name, f in found.items() if f["defaultVariant"] != "off"
        }
        say(True, f"flagd at {settings.DEMO_URL}/feature: {len(found)} flags, on: {on or 'none'}")
    except (httpx.HTTPError, KeyError, ValueError) as error:
        say(False, f"flagd at {settings.DEMO_URL}/feature: {error} (only the eval needs it)")


def check_llm(problems: list):
    name = settings.missing_key()
    say(not name, f"model {settings.MODEL}" + (f": {name} isn't set" if name else ""))
    if name:
        problems.append(name)


def run_checks() -> list[str]:
    problems: list[str] = []
    check_prometheus(problems)
    check_loki(problems)
    check_kubernetes(problems)
    check_flags(problems)
    check_llm(problems)
    print()
    print("all good" if not problems else f"{len(problems)} problems: {', '.join(problems)}")
    return problems


# what normal looks like, for setting alert thresholds. the queries are the ones the alert rules
# use. the eval keeps a copy from the moment an alert fired, or from the end of a wait with none
SERVER = 'traces_span_metrics_calls_total{span_kind="SPAN_KIND_SERVER"}'
FAILED = (
    'traces_span_metrics_calls_total{span_kind="SPAN_KIND_SERVER", status_code="STATUS_CODE_ERROR"}'
)
DURATION = 'traces_span_metrics_duration_milliseconds_bucket{span_kind="SPAN_KIND_SERVER"}'
SIGNALS = {
    "requests a second": f"sum by (service_name) (rate({SERVER}[5m]))",
    "busiest operations": f"topk(12, sum by (service_name, span_name) (rate({SERVER}[2m])))",
    "error share": (
        f"sum by (service_name) (rate({FAILED}[5m]))"
        f" / sum by (service_name) (rate({SERVER}[5m]))"
    ),
    "p95 ms": f"histogram_quantile(0.95, sum by (service_name, le) (rate({DURATION}[5m])))",
    "cpu cores": (
        "sum by (pod) (rate(container_cpu_usage_seconds_total"
        '{container!="", container!="POD"}[5m]))'
    ),
    "memory share of limit": (
        'max by (pod) (container_memory_working_set_bytes{container!="", container!="POD"})'
        ' / max by (pod) (container_spec_memory_limit_bytes{container!="", container!="POD"} > 0)'
    ),
    "restarts": "max by (k8s_pod_name) (k8s_container_restarts)",
    "kafka lag": "sum by (group, topic) (kafka_consumer_group_lag_ratio)",
    "full gcs a second": (
        "sum by (service_name) (rate(jvm_gc_duration_seconds_count"
        '{jvm_gc_action=~".*major.*"}[5m]))'
    ),
}
METRIC_PREFIXES = (
    "traces_span",
    "container_",
    "k8s_container",
    "k8s_pod",
    "kafka_consumer",
    "jvm_",
)


def signals() -> dict:
    # every signal as rows of [value, "label=value,..."], biggest first, or the error as a string
    found = {}
    for title, promql in SIGNALS.items():
        try:
            body = httpx.get(
                f"{settings.PROMETHEUS_URL}/api/v1/query", params={"query": promql}, timeout=20
            ).json()
            rows = sorted(body["data"]["result"], key=lambda r: float(r["value"][1]), reverse=True)
            found[title] = [
                [
                    round(float(row["value"][1]), 4),
                    ",".join(f"{k}={v}" for k, v in sorted(row["metric"].items())),
                ]
                for row in rows
            ]
        except (httpx.HTTPError, KeyError, ValueError) as error:
            found[title] = f"failed: {error}"
    return found


def print_signals():
    for title, rows in signals().items():
        print(f"## {title}")
        if isinstance(rows, str):
            print(rows)
        elif not rows:
            print("(no data)")
        else:
            for value, labels in rows:
                print(f"{value:12.4g}  {labels}")
        print()
    names = httpx.get(f"{settings.PROMETHEUS_URL}/api/v1/label/__name__/values", timeout=20)
    print("## metric names")
    print("\n".join(n for n in names.json()["data"] if n.startswith(METRIC_PREFIXES)))
    services = httpx.get(f"{settings.LOKI_URL}/loki/api/v1/label/service_name/values", timeout=20)
    print("\n## services in loki")
    print(", ".join(services.json().get("data", [])))
