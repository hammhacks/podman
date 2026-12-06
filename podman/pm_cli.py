"""Headless collection runner (like Postman's Newman).

    python podman.py run <collection file | collection name> [options]
"""
import argparse
import json
import os
import sys
import time

import pm_core as core


def _pick_collection(arg, ws):
    if os.path.isfile(arg):
        objs, _ = core.load_postman_file(arg)
        for kind, obj in objs:
            if kind == "collection":
                return obj
        raise SystemExit(f"No collection found in {arg}")
    c = ws.find_collection_by_name(arg)
    if not c:
        names = ", ".join(x["info"]["name"] for x in ws.collections) or "(none)"
        raise SystemExit(f"'{arg}' is neither a file nor a collection in your workspace. Collections: {names}")
    return c


def _pick_env(arg, ws):
    if not arg:
        return None
    if os.path.isfile(arg):
        objs, _ = core.load_postman_file(arg)
        for kind, obj in objs:
            if kind == "environment":
                return obj
        raise SystemExit(f"No environment found in {arg}")
    e = ws.find_env_by_name(arg)
    if not e:
        names = ", ".join(x["name"] for x in ws.environments) or "(none)"
        raise SystemExit(f"Environment '{arg}' not found. Environments: {names}")
    return e


def _color(s, code):
    return f"\033[{code}m{s}\033[0m" if sys.stdout.isatty() else s


def cli_run(argv):
    ap = argparse.ArgumentParser(prog="podman run", description="Run a collection without the GUI.")
    ap.add_argument("collection", help="collection file (.json/.postman) or name of a collection in your workspace")
    ap.add_argument("-e", "--environment", help="environment file or name in your workspace")
    ap.add_argument("-g", "--globals", help="globals file")
    ap.add_argument("-n", "--iteration-count", type=int, default=1)
    ap.add_argument("-d", "--iteration-data", help="CSV or JSON data file")
    ap.add_argument("--folder", action="append", help="only run this folder (repeatable)")
    ap.add_argument("--delay-request", type=int, default=0, help="ms between requests")
    ap.add_argument("--timeout", type=float, help="request timeout in seconds")
    ap.add_argument("-k", "--insecure", action="store_true", help="skip SSL certificate verification")
    ap.add_argument("--bail", action="store_true", help="stop on first failure")
    ap.add_argument("--report", help="write a JSON report to this file")
    ap.add_argument("--export-environment", help="save the environment (with script changes) to this file")
    ap.add_argument("--save", action="store_true",
                    help="write variable changes back to your workspace (when using workspace names)")
    a = ap.parse_args(argv)

    if sys.platform.startswith("win"):
        os.system("")          # enable ANSI colours in Windows terminals
    ws = core.Workspace().load()
    coll = _pick_collection(a.collection, ws)
    env = _pick_env(a.environment, ws)
    glob = ws.globals
    if a.globals:
        objs, _ = core.load_postman_file(a.globals)
        glob = next((o.get("values", []) for k, o in objs if k == "globals"), [])
    seq = core.flatten(coll["item"])
    if a.folder:
        seq = [(it, ps) for it, ps in seq if any(p.get("name") in a.folder for p in ps)]
        if not seq:
            raise SystemExit(f"No requests found in folder(s): {', '.join(a.folder)}")
    data = core.load_data_file(a.iteration_data) if a.iteration_data else None
    settings = dict(ws.settings)
    if a.timeout:
        settings["timeout"] = a.timeout
    if a.insecure:
        settings["verify_ssl"] = False

    print(_color(f"\n{core.APP_NAME} runner  -  {coll['info']['name']}", "1")
          + (f"  [{env['name']}]" if env else ""))
    state = {"iter": -1}

    def on_event(kind, p):
        if kind == "result":
            if p.iteration != state["iter"]:
                state["iter"] = p.iteration
                print(_color(f"\nIteration {p.iteration + 1}", "36"))
            if p.response is not None:
                code = p.response.code
                st = _color(f"{code} {p.response.reason}", "32" if code < 400 else "31")
                print(f"  -> {p.name}\n     {p.method} {p.url}  [{st}, {p.response.elapsed_ms:.0f}ms, "
                      f"{core.human_size(p.response.size)}]")
            elif p.skipped:
                print(f"  -> {p.name}  (skipped)")
            else:
                print(f"  -> {p.name}\n     {_color('ERROR ' + (p.error or ''), '31')}")
            for line in p.console:
                if line.startswith(("[script error]", "[warn]", "[auth]")) or not line.startswith(("GET ", "POST ",
                                                                                                    "PUT ", "PATCH ",
                                                                                                    "DELETE ", "-> ")):
                    print(_color("     │ " + line, "90"))
            for n, ok, m in p.tests:
                print("     " + (_color("✔", "32") if ok else _color("✘", "31")) + f" {n}"
                      + (f"  ({m})" if not ok and m else ""))
        elif kind == "log":
            print(_color(f"  · {p}", "33"))

    runner = core.Runner(coll, seq, env, glob, iterations=a.iteration_count, delay_ms=a.delay_request,
                         data_rows=data, bail=a.bail, settings=settings, on_event=on_event)
    try:
        s = runner.run()
    except KeyboardInterrupt:
        runner.stop()
        s = runner.summary()
        print("\nInterrupted.")

    print(_color("\nSummary", "1"))
    print(f"  requests  {s['requests']}   errors {s['failed_requests']}")
    print(f"  tests     {s['tests']}   passed {s['tests_passed']}   failed {s['tests_failed']}")
    print(f"  avg time  {s['avg_ms']:.0f} ms   total {s.get('duration_s', 0):.1f}s\n")

    if a.report:
        with open(a.report, "w", encoding="utf-8") as fh:
            json.dump({"collection": coll["info"]["name"], "environment": env["name"] if env else None,
                       "run_at": time.strftime("%Y-%m-%d %H:%M:%S"), "summary": s,
                       "results": [r.to_dict() for r in runner.results]}, fh, indent=2, ensure_ascii=False)
        print(f"Report written to {a.report}")
    if a.export_environment and env:
        core.export_environment(env, a.export_environment)
        print(f"Environment written to {a.export_environment}")
    if a.save:
        ws.save()
        print("Workspace updated.")
    return 0 if (s["failed_requests"] == 0 and s["tests_failed"] == 0) else 1
