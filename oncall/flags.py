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


def set_flag(name: str, variant: str, demo_url: str | None = None) -> dict:
    flags = read_flags(demo_url)
    if name not in flags:
        raise KeyError(f"the demo has no flag called {name}")
    if variant not in flags[name]["variants"]:
        choices = ", ".join(flags[name]["variants"])
        raise KeyError(f"{name} has no variant {variant!r}, it has {choices}")
    flags[name]["defaultVariant"] = variant
    write_flags(flags, demo_url)
    logger.info("flag %s is now %s", name, variant)
    return flags


def all_off(demo_url: str | None = None) -> list[str]:
    # every flag back to "off", returns the ones that weren't
    flags = read_flags(demo_url)
    changed = []
    for name, flag in flags.items():
        if "off" in flag["variants"] and flag["defaultVariant"] != "off":
            flag["defaultVariant"] = "off"
            changed.append(name)
    if changed:
        write_flags(flags, demo_url)
        logger.info("turned off %s", ", ".join(changed))
    return changed


def turned_on(demo_url: str | None = None) -> dict:
    return {
        name: flag["defaultVariant"]
        for name, flag in read_flags(demo_url).items()
        if flag["defaultVariant"] != "off"
    }
