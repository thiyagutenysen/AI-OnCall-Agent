# the opentelemetry demo's feature flags, the eval's way of breaking things on purpose.
# flagd-ui sits behind the demo's frontend-proxy at /feature, reads and writes the flag file
# flagd watches, so a change takes effect in a few seconds without restarting anything
import logging

import httpx

from oncall import settings

# constants
SCHEMA = "https://flagd.dev/schema/v0/flags.json"
TIMEOUT_S = 15

logger = logging.getLogger(__name__)


def read_flags(demo_url: str | None = None) -> dict:
    response = httpx.get(f"{demo_url or settings.DEMO_URL}/feature/api/read", timeout=TIMEOUT_S)
    response.raise_for_status()
    return response.json()["flags"]


def write_flags(flags: dict, demo_url: str | None = None):
    body = {"data": {"$schema": SCHEMA, "flags": flags}}
    url = f"{demo_url or settings.DEMO_URL}/feature/api/write"
    response = httpx.post(url, json=body, timeout=TIMEOUT_S)
    response.raise_for_status()


def rule_of(flag: dict) -> list | None:
    # a flag with a targeting rule answers from the rule, not from its default. the demo has one,
    # productCatalogFailure: {"if": [product_id is OLJCESPC7Z, "off", "off"]}, and turning it on
    # means the product it targets gets the variant, so setting only the default does nothing
    rule = (flag.get("targeting") or {}).get("if")
    if isinstance(rule, list) and len(rule) >= 2 and isinstance(rule[1], str):
        return rule
    return None


def set_variant(flag: dict, variant: str):
    flag["defaultVariant"] = variant
    rule = rule_of(flag)
    if rule:
        rule[1] = variant


def variant_of(flag: dict) -> str:
    rule = rule_of(flag)
    if rule and rule[1] != "off":
        return rule[1]
    return flag["defaultVariant"]


def set_flag(name: str, variant: str, demo_url: str | None = None) -> dict:
    flags = read_flags(demo_url)
    if name not in flags:
        raise KeyError(f"the demo has no flag called {name}")
    if variant not in flags[name]["variants"]:
        choices = ", ".join(flags[name]["variants"])
        raise KeyError(f"{name} has no variant {variant!r}, it has {choices}")
    set_variant(flags[name], variant)
    write_flags(flags, demo_url)
    logger.info("flag %s is now %s", name, variant)
    return flags


def all_off(demo_url: str | None = None) -> list[str]:
    # every flag back to "off", returns the ones that weren't
    flags = read_flags(demo_url)
    changed = []
    for name, flag in flags.items():
        if "off" in flag["variants"] and variant_of(flag) != "off":
            set_variant(flag, "off")
            changed.append(name)
    if changed:
        write_flags(flags, demo_url)
        logger.info("turned off %s", ", ".join(changed))
    return changed


def turned_on(demo_url: str | None = None) -> dict:
    return {
        name: variant_of(flag)
        for name, flag in read_flags(demo_url).items()
        if variant_of(flag) != "off"
    }
