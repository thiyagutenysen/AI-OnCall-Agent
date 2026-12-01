# command line
#   python -m oncall doctor                 check prometheus, loki, kubernetes (and that the agent
#                                           really is read-only), flagd and the llm key
#   python -m oncall signals                what normal looks like, to set alert thresholds
#   python -m oncall investigate            investigate what's firing now, you approve the fix
#   python -m oncall watch                  keep doing that for every new alert
#   python -m oncall eval                   break the demo on purpose and score the agent
#   python -m oncall merge a.json b.json    put eval shards back together
#   python -m oncall replay                 run the recorded incidents again, no cluster or key
#   python -m oncall runbooks "kafka lag"   try the runbook search
#   python -m oncall flags                  the demo's feature flags (--set NAME VARIANT, --off)
#   python -m oncall mcp prometheus         run one mcp server on stdio for another mcp client
import argparse
import asyncio
import getpass
import logging
import os
import sys
import time
from pathlib import Path

from oncall import settings

# constants
GROUP_WAIT_S = 30
REINVESTIGATE_AFTER_S = 3600

logger = logging.getLogger("oncall")


async def ask_person(payload: dict) -> dict:
    # the human in the loop
    from oncall import report

    print()
    print(report.proposal_text(payload["proposal"]))
    print()
    print("approve it? y = yes, n = no, or type why not and the agent looks again")
    answer = (await asyncio.to_thread(input, "> ")).strip()
    person = getpass.getuser()
    if answer.lower() in ("y", "yes"):
        return {"approved": True, "by": person}
    if answer.lower() in ("n", "no", ""):
        return {"approved": False, "reason": "", "by": person}
    return {"approved": False, "reason": answer, "by": person}


def cmd_investigate(args) -> int:
    from oncall import agent, alerts, report
    from oncall.mcp_client import McpTools
    from oncall.runbooks import RunbookIndex

    if settings.missing_key():
        print(f"the agent needs {settings.missing_key()} in .env")
        return 2
    found = alerts.from_file(args.alert_file) if args.alert_file else alerts.from_prometheus()
    if args.alert:
        found = [a for a in found if a["name"] == args.alert]
    if not found:
        print("nothing is firing, nothing to do")
        return 0
    print(f"investigating {', '.join(a['name'] for a in found)}")

    async def go():
        async with McpTools() as mcp:
            return await agent.handle(
                found, mcp.tools, RunbookIndex(), approval=args.approval, decide=ask_person
            )

    result = asyncio.run(go())
    path = report.save_incident(result)
    print(f"\n{result['outcome']}, incident note: {path}")
    return 0


def cmd_watch(args) -> int:
    from oncall import agent, alerts, report
    from oncall.mcp_client import McpTools
    from oncall.runbooks import RunbookIndex

    if settings.missing_key():
        print(f"the agent needs {settings.missing_key()} in .env")
        return 2

    async def go():
        seen: dict[str, float] = {}
        index = RunbookIndex()
        async with McpTools() as mcp:
            print(f"watching {settings.PROMETHEUS_URL} every {args.every}s, ctrl+c to stop")
            while True:
                fresh = [
                    a
                    for a in await asyncio.to_thread(alerts.from_prometheus)
                    if time.time() - seen.get(alerts.fingerprint(a), 0) > REINVESTIGATE_AFTER_S
                ]
                if fresh:
                    # like alertmanager's group_wait, related alerts usually fire close together
                    await asyncio.sleep(GROUP_WAIT_S)
                    group = [
                        a
                        for a in await asyncio.to_thread(alerts.from_prometheus)
                        if time.time() - seen.get(alerts.fingerprint(a), 0) > REINVESTIGATE_AFTER_S
                    ]
                    for alert in group:
                        seen[alerts.fingerprint(alert)] = time.time()
                    print(f"\ninvestigating {', '.join(a['name'] for a in group)}")
                    result = await agent.handle(
                        group, mcp.tools, index, approval=args.approval, decide=ask_person
                    )
                    print(f"{result['outcome']}, incident note: {report.save_incident(result)}")
                await asyncio.sleep(args.every)

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        print("stopped")
    return 0


def cmd_eval(args) -> int:
    from oncall import evals, report

    if settings.missing_key():
        print(f"the eval calls the real llm, put {settings.missing_key()} in .env first")
        return 2
    out = Path(args.out) if args.out else None
    results = asyncio.run(evals.run_eval(args.scenario, args.repeats, args.shard, out))
    markdown = report.eval_markdown(results)
    print()
    print(markdown)
    write_job_summary(markdown)
    return 0


def cmd_merge(args) -> int:
    from oncall import evals, report

    results = evals.merge([Path(p) for p in args.parts], Path(args.out))
    markdown = report.eval_markdown(results)
    print(markdown)
    write_job_summary(markdown)
    return 0


def cmd_replay(args) -> int:
    from oncall import evals, report

    replayed = asyncio.run(evals.replay_all())
    if not replayed:
        print(f"no cassettes in {settings.CASSETTES_DIR}, record some with: python -m oncall eval")
        return 2
    # group the runs back into scenarios, so the report looks like the eval's
    records: dict[str, dict] = {}
    scenarios = {s["id"]: s for s in evals.load_scenarios()["scenarios"]}
    for run in replayed:
        scenario = scenarios.get(run["scenario"], {"flag": "?", "variant": "?", "expect": {}})
        record = records.setdefault(
            run["scenario"],
            {
                "scenario": run["scenario"],
                "flag": scenario["flag"],
                "variant": scenario["variant"],
                "expect": scenario["expect"],
                "alerts": run["alerts"],
                "runs": [],
            },
        )
        record["runs"].append(run)
    results = {
        "model": replayed[0]["usage"]["model"] + " (replayed)",
        "scenarios": list(records.values()),
    }
    results["summary"] = evals.summarise(results["scenarios"])
    print(report.eval_markdown(results))
    changed = [r for r in replayed if r["recorded_score"] and r["score"] != r["recorded_score"]]
    drifted = sum(r["drift"] for r in replayed)
    print(f"{len(replayed)} runs replayed, {len(changed)} scored differently than when recorded,")
    print(f"{drifted} steps drifted from the recording")
    return 1 if changed else 0


def cmd_runbooks(args) -> int:
    from oncall.runbooks import RunbookIndex

    for hit in RunbookIndex().search(args.query, args.hits):
        print(f"{hit['score']:.4f}  {hit['id']}  {hit['title']} / {hit['heading']}")
    return 0


def cmd_flags(args) -> int:
    from oncall import flags

    if args.off:
        print("turned off:", ", ".join(flags.all_off()) or "nothing was on")
    elif args.set:
        flags.set_flag(args.set[0], args.set[1])
        print(f"{args.set[0]} is now {args.set[1]}")
    for name, flag in sorted(flags.read_flags().items()):
        print(f"{name:32} {flag['defaultVariant']:8} {', '.join(flag['variants'])}")
    return 0


def cmd_doctor(args) -> int:
    from oncall import doctor

    problems = doctor.run_checks()
    return 1 if problems else 0


def cmd_signals(args) -> int:
    from oncall import doctor

    doctor.print_signals()
    return 0


def cmd_mcp(args) -> int:
    import importlib

    module = importlib.import_module(f"oncall.mcp_{args.server}")
    module.main()
    return 0


def write_job_summary(markdown: str):
    # on github actions the report shows up on the run's summary page
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(markdown + "\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="oncall", description="an ai on-call agent for kubernetes"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check the setup").set_defaults(func=cmd_doctor)
    sub.add_parser("signals", help="what normal looks like").set_defaults(func=cmd_signals)

    p = sub.add_parser("investigate", help="investigate the alerts firing now")
    p.add_argument("--alert", help="only this alert name")
    p.add_argument("--alert-file", help="an alertmanager webhook json instead of prometheus")
    p.add_argument("--approval", choices=["human", "dry_run"], default="human")
    p.set_defaults(func=cmd_investigate)

    p = sub.add_parser("watch", help="investigate every new alert")
    p.add_argument("--every", type=int, default=30, help="seconds between looks")
    p.add_argument("--approval", choices=["human", "dry_run"], default="human")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("eval", help="break the demo on purpose and score the agent")
    p.add_argument("--scenario", action="append", help="only this scenario (repeatable)")
    p.add_argument("--repeats", type=int, default=3, help="investigations per incident")
    p.add_argument("--shard", help="like 2/4, run every 4th scenario starting at the 2nd")
    p.add_argument("--out", help="results file, default results/<model>.json")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("merge", help="merge eval shard results")
    p.add_argument("parts", nargs="+")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_merge)

    sub.add_parser("replay", help="replay the recorded incidents").set_defaults(func=cmd_replay)

    p = sub.add_parser("runbooks", help="search the runbooks")
    p.add_argument("query")
    p.add_argument("--hits", type=int, default=5)
    p.set_defaults(func=cmd_runbooks)

    p = sub.add_parser("flags", help="the demo's feature flags")
    p.add_argument("--set", nargs=2, metavar=("NAME", "VARIANT"))
    p.add_argument("--off", action="store_true", help="turn every flag off")
    p.set_defaults(func=cmd_flags)

    p = sub.add_parser("mcp", help="run one mcp server on stdio")
    p.add_argument("server", choices=["kubernetes", "prometheus", "loki"])
    p.set_defaults(func=cmd_mcp)

    args = parser.parse_args(argv)
    if args.command == "mcp":
        # stdout is the mcp channel, nothing else may print there
        return args.func(args)
    settings.setup_logging()
    from oncall import tracing

    tracing.setup_tracing()
    try:
        return args.func(args)
    finally:
        tracing.flush()


if __name__ == "__main__":
    sys.exit(main())
