# every scenario's flag and variant has to exist in the demo version deploy/ installs.
# the demo's main branch has flags its releases don't, which is easy to trip over
#   python3 .github/check_flags.py rendered.yaml
import json
import sys

import yaml

rendered = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]
config = next(
    d for d in rendered if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "flagd-config"
)
flags = json.loads(config["data"]["demo.flagd.json"])["flags"]
missing = []
for scenario in yaml.safe_load(open("scenarios.yaml"))["scenarios"]:
    if scenario["variant"] not in flags.get(scenario["flag"], {}).get("variants", {}):
        missing.append(f"{scenario['id']} ({scenario['flag']}={scenario['variant']})")
if missing:
    print("not in this demo version:", ", ".join(missing))
    sys.exit(1)
print(f"all scenario flags exist, the demo has {len(flags)} flags")
