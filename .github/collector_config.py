# pulls the collector's config and image out of the rendered demo chart, for ci to check
#   python3 .github/collector_config.py rendered.yaml           prints the config
#   python3 .github/collector_config.py rendered.yaml --image   prints the image
import sys

import yaml

# constants
NAME = "otel-collector-agent"

docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]
if "--image" in sys.argv:
    daemonset = next(d for d in docs if d["kind"] == "DaemonSet" and d["metadata"]["name"] == NAME)
    print(daemonset["spec"]["template"]["spec"]["containers"][0]["image"])
else:
    config_map = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == NAME)
    print(config_map["data"]["relay"])
