import argparse
import asyncio
import json
import os
import sys
from dotenv import load_dotenv
from pathlib import Path
from . import eligibility, render
from .engine import cli as target_cli
from .core import CONTRACT, ROOT, VARIANT_RE, folder, home


def variant(value):
    import re

    if value != "default" and not re.fullmatch(VARIANT_RE, value):
        raise argparse.ArgumentTypeError("variant must match " + VARIANT_RE)
    return value


def parser():
    p = argparse.ArgumentParser(
        prog="releasepilot",
        description="Verify a local quote journey and review recovery evidence.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for verb in ("run", "replay"):
        s = sub.add_parser(verb)
        s.add_argument("scenario", choices=CONTRACT["journeys"])
        if verb == "replay":
            from .replay import DATA

            s.add_argument("fixture", choices=DATA)
        s.add_argument("--mode", choices=["baseline", "agent", "assisted"], default="baseline")
        s.add_argument("--variant", type=variant, default="default")
        s.add_argument("--id-only", action="store_true")
    for verb in ("approve", "reject", "resume", "verify", "show", "publish"):
        s = sub.add_parser(verb)
        s.add_argument("run_id")
        if verb == "publish":
            s.add_argument("--repo", required=True)
        if verb == "verify":
            s.add_argument(
                "--verifier",
                choices=["original", "baseline"],
                default="original",
                help="original: rerun in the run's own mode (default). baseline: opt-in deterministic "
                "verifier for the same journey; appends one attempt, never calls the engine.",
            )
            s.add_argument(
                "--check",
                action="store_true",
                help="only report whether this run may be verified (JSON; no browser, no writes). "
                "Exit 0 if eligible, 4 if not.",
            )
        if verb == "show":
            s.add_argument("--summary", action="store_true", help="typed summary, legacy-aware")
            s.add_argument("--text", action="store_true", help="with --summary: short operator-facing text instead of JSON")
    for verb in ("devops-server", "stop-demo-backend", "reset-display", "schema", "freeze"):
        sub.add_parser(verb)
    s = sub.add_parser("eval-show")
    s.add_argument("path")
    s = sub.add_parser("eval-compare", help="offline comparison of saved experiment reports (no network)")
    s.add_argument("reports", nargs="+")
    s.add_argument("--json", dest="json_out", help="write the sanitized comparison here (never overwrites)")
    s.add_argument("--markdown", dest="md_out", help="write the Markdown rendering here (never overwrites)")
    s.add_argument("--allow-unfrozen", action="store_true", help="downgrade an unfrozen report from error to warning")
    s = sub.add_parser("eval")
    s.add_argument(
        "--suite",
        choices=["offline", "seeded", "corrected", "experiment", "experiment-offline", "canary"],
        default="offline",
    )
    s.add_argument("--mode", choices=["baseline", "agent", "assisted", "both", "all"], default="both",
                   help="both = baseline+agent; all = baseline+agent+assisted (experiment only)")
    s.add_argument("--help-notes", choices=["with", "without"], default="with",
                   help="experiment ablation: with/without the page's help notes, for both evaluators")
    s.add_argument("--skip-canary", action="store_true", help="live experiment: proceed without a passing hosted canary (recorded)")
    s.add_argument("--repeats", type=int, default=None, help="experiment only; default 2 live, 1 offline")
    s.add_argument("--state", choices=["seeded", "corrected"], default="seeded", help="experiment: target state")
    s.add_argument("--manifest", help="experiment: operator manifest (live suite only)")
    s.add_argument("--allow-unfrozen", action="store_true")
    s.add_argument("--plan", action="store_true", help="print the run and quota plan, then stop")
    target_cli.register(sub)
    return p


async def dispatch(a):
    from . import workflow

    if a.cmd in ("run", "replay"):
        doc = await workflow.new(
            a.scenario, a.mode, a.variant, getattr(a, "fixture", None)
        )
        if a.id_only:
            print(doc["run"])
            return
    elif a.cmd in ("approve", "reject", "resume"):
        doc = await workflow.invoke(
            a.run_id, None, {"approve": "approved", "reject": "rejected"}.get(a.cmd)
        )
    elif a.cmd == "verify":
        if a.check:
            result = await workflow.check(a.run_id)
            print(json.dumps(result.as_dict(), indent=2))
            raise SystemExit(0 if result.eligible else eligibility.EXIT_INELIGIBLE)
        doc = await workflow.reverify(a.run_id, None if a.verifier == "original" else a.verifier)
    elif a.cmd == "show":
        doc = json.loads((folder(a.run_id) / "report.json").read_text())
        if a.summary and a.text:
            print("\n".join(render.run_lines(render.run_summary(doc))))
        else:
            print(json.dumps(render.run_summary(doc) if a.summary else doc, indent=2))
        return
    elif a.cmd == "eval-show":
        print("\n".join(render.eval_lines(json.loads(Path(a.path).read_text()))))
        return
    elif a.cmd == "eval-compare":
        from . import reportcompare

        res = reportcompare.compare(a.reports, allow_unfrozen=a.allow_unfrozen)
        for path, text in ((a.json_out, json.dumps(res, indent=2) + "\n"), (a.md_out, reportcompare.markdown(res))):
            if path:
                with open(path, "x") as f:  # exclusive: an earlier comparison is never overwritten
                    f.write(text)
        if not (a.json_out or a.md_out):
            print(reportcompare.markdown(res))
        else:
            print(f"compared {res['valid_sources']}/{res['inputs']} report(s) into {len(res['sets'])} set(s); integrity errors: {res['errors']}")
        raise SystemExit(reportcompare.EXIT_FINDINGS if res["errors"] else 0)
    elif a.cmd == "eval":
        from . import evaluation

        if a.suite == "canary":
            doc = await evaluation.canary()
            print("\n".join(render.canary_lines(doc)))
            if not doc["passed"]:
                raise SystemExit(1)
            return
        if a.suite.startswith("experiment"):
            offline = a.suite == "experiment-offline"
            if offline and a.manifest:
                raise ValueError("--manifest needs the live experiment suite")
            result = await evaluation.experiment(
                a.mode,
                offline=offline,
                repeats=a.repeats or (1 if offline else 2),
                state=a.state,
                manifest=Path(a.manifest).resolve() if a.manifest else None,
                allow_unfrozen=a.allow_unfrozen,
                plan_only=a.plan,
                help_notes=a.help_notes == "with",
                skip_canary=a.skip_canary,
            )
            if a.plan:
                print(json.dumps(result, indent=2))
            else:
                print("\n".join(render.eval_lines(result)))
            return  # An experiment reports a comparison; it is not a pass/fail gate.
        result = await evaluation.evaluate(a.suite, a.mode)
        print("\n".join(render.eval_lines(result)))
        if not all(r["correct"] for r in result["rows"]):
            raise SystemExit(1)
        return
    elif a.cmd == "publish":
        from .publish import publish

        print(json.dumps(await publish(a.run_id, a.repo), indent=2))
        return
    elif a.cmd == "schema":
        from .browser import MultiServerMCPClient, browser_config
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            async with MultiServerMCPClient({"browser": browser_config(tmp)}).session(
                "browser"
            ) as session:
                print(
                    json.dumps(
                        {
                            t.name: t.inputSchema
                            for t in (await session.list_tools()).tools
                        },
                        indent=2,
                    )
                )
        return
    print(json.dumps({**render.run_summary(doc), "report": str(folder(doc["run"]) / "report.json")}, indent=2))


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        if a.cmd == "devops-server":
            from .devops import server

            server.run(transport="streamable-http")
            return
        if a.cmd == "stop-demo-backend":
            from .devops import stop_demo

            print(json.dumps(stop_demo(), indent=2))
            return
        if a.cmd == "freeze":
            from .freeze import record

            print(json.dumps(record(), indent=2))
            return
        if a.cmd == "reset-display":
            from .repair import reset

            print(reset())
            return
        load_dotenv(ROOT / ".env", override=False)
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["LANGCHAIN_TRACING_V2"] = "false"
        if a.cmd == "target":
            raise SystemExit(target_cli.run(a))
        asyncio.run(dispatch(a))
    except eligibility.Ineligible as exc:
        r = exc.result
        print(f"verify refused ({r.code}): {r.reason}", file=sys.stderr)
        print(f"  next: {r.next}", file=sys.stderr)
        raise SystemExit(eligibility.EXIT_INELIGIBLE)
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        print(f"{type(exc).__name__}: {str(exc)[:180]}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
