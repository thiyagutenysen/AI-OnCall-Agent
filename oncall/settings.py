# AI-OnCall-Agent settings
# every setting here can be changed with an environment variable of the same name
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

# folders
ROOT = Path(__file__).resolve().parent.parent

# a .env file in the repo fills in anything the environment doesn't already set
load_dotenv(ROOT / ".env")


def repo_path(value: str) -> str:
    # relative paths in .env are relative to the repo, wherever you run it from
    if not value:
        return ""
    path = Path(value).expanduser()
    return str(path if path.is_absolute() else ROOT / path)


RUNBOOKS_DIR = Path(os.getenv("RUNBOOKS_DIR", ROOT / "runbooks"))
PROMPTS_DIR = Path(os.getenv("PROMPTS_DIR", ROOT / "prompts"))
SCENARIOS_FILE = Path(os.getenv("SCENARIOS_FILE", ROOT / "scenarios.yaml"))
CASSETTES_DIR = Path(os.getenv("CASSETTES_DIR", ROOT / "cassettes"))
RESULTS_DIR = Path(os.getenv("RESULTS_DIR", ROOT / "results"))
INCIDENTS_DIR = Path(os.getenv("INCIDENTS_DIR", ROOT / "incidents"))
TRACES_DIR = Path(os.getenv("TRACES_DIR", ROOT / "traces"))
INDEX_DIR = Path(os.getenv("INDEX_DIR", ROOT / ".index"))
PRICES_FILE = Path(os.getenv("PRICES_FILE", ROOT / "prices.yaml"))
LOG_FILE = Path(os.getenv("LOG_FILE", ROOT / "logs" / "history.log"))

# the llm, any "provider:model" that langchain's init_chat_model knows
MODEL = os.getenv("ONCALL_MODEL", "deepseek:deepseek-flash")
TEMPERATURE = float(os.getenv("ONCALL_TEMPERATURE", "0"))

# the env var each provider's api key lives in
KEY_NAMES = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}

# where the agent looks. with deploy/kind.yaml these are node ports mapped to localhost
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
LOKI_URL = os.getenv("LOKI_URL", "http://localhost:3100")

# kubeconfig of the agent's read-only service account (deploy/rbac.yaml).
# empty means your default kubeconfig. fine for a first try, but then rbac isn't what keeps it
# read-only, only the code is
AGENT_KUBECONFIG = repo_path(os.getenv("AGENT_KUBECONFIG", ""))

# kubeconfig an approved fix runs with, empty means the default one (yours, not the agent's)
FIX_KUBECONFIG = repo_path(os.getenv("FIX_KUBECONFIG", ""))

# fixes only ever run in these namespaces, and scale never goes past MAX_REPLICAS
FIX_NAMESPACES = [n.strip() for n in os.getenv("FIX_NAMESPACES", "otel-demo").split(",") if n]
MAX_REPLICAS = int(os.getenv("MAX_REPLICAS", "5"))

# the opentelemetry demo: its namespace, and its frontend-proxy (the shop, flagd-ui and jaeger)
DEMO_NAMESPACE = os.getenv("DEMO_NAMESPACE", "otel-demo")
DEMO_URL = os.getenv("DEMO_URL", "http://localhost:8080")

# how far one investigation can go
MAX_STEPS = int(os.getenv("MAX_STEPS", "24"))
MAX_TOOL_OUTPUT = int(os.getenv("MAX_TOOL_OUTPUT", "6000"))
MAX_REJECTIONS = int(os.getenv("MAX_REJECTIONS", "2"))
TOOL_TIMEOUT_S = float(os.getenv("TOOL_TIMEOUT_S", "45"))

# runbook search. "default" is chromadb's built in onnx model (downloads ~80 MB the first time),
# "none" is keywords only
EMBEDDINGS = os.getenv("ONCALL_EMBEDDINGS", "default")
RUNBOOK_HITS = int(os.getenv("RUNBOOK_HITS", "4"))

# one regex, anything matching it is hidden from every tool answer.
# the eval uses it to hide the demo's feature flag names, see scenarios.yaml
HIDE = os.getenv("ONCALL_HIDE", "")


def missing_key() -> str | None:
    # the key the llm needs but doesn't have
    name = KEY_NAMES.get(MODEL.split(":")[0])
    return name if name and not os.getenv(name) else None


def setup_logging():
    # same log format i always use, file for history and console for the person running it
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s:%(levelname)s:%(name)s:%(message)s",
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    # these are very chatty at info level
    for name in ("httpx", "httpcore", "chromadb", "mcp", "kubernetes", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
