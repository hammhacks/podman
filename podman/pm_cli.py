"""Command line: list what's there, send one request, run collections (like Postman's Newman), saved jobs.

    python podman.py list [text]                        what is in the workspace
    python podman.py send "<request>" -e <environment>  send one request
    python podman.py run <collection> [options]         run a collection or folder
    python podman.py flow <name> -e <environment>       run a flow built in the Orchestrator
    python podman.py job <name>                         run a saved job
"""
import argparse
import copy
import json
import os
import subprocess
import sys
import time
from urllib.parse import quote

import pm_core as core
import pm_export
import pm_flow


# ------------------------------------------------------------------ helpers
def _setup_output():
    """UTF-8 output, so logs redirected to a file by a scheduled job don't fail on symbols or names."""
    if sys.platform.startswith("win"):
        os.system("")                       # enable ANSI colours in Windows terminals
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")


def _color(s, code):
    return f"\033[{code}m{s}\033[0m" if sys.stdout.isatty() else s


def _say(s):
    """Status messages go to stderr, so stdout holds only the response body."""
    print(s, file=sys.stderr, flush=True)


def _fold(s):
    return " ".join(str(s or "").split()).casefold()


def _pick(what, arg, objs, name_of, id_of):
    """Exact name (or id) first, then ignoring case. Never picks between two with the same name."""
    hits = ([o for o in objs if arg in (name_of(o), id_of(o))]
            or [o for o in objs if _fold(name_of(o)) == _fold(arg)])
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SystemExit(f"More than one {what} is named '{arg}'. Rename one in the app, or use an id instead:\n"
                         + "\n".join(f"  {id_of(o)}" for o in hits))
    raise SystemExit(f"'{arg}' is neither a file nor a saved {what}. "
                     f"Yours: {', '.join(name_of(o) for o in objs) or '(none)'}")


def _from_file(path, want):
    for kind, obj in core.load_postman_file(path)[0]:
        if kind == want:
            return obj
    raise SystemExit(f"No {want} found in {path}")


def _pick_collection(arg, ws):
    if os.path.isfile(arg):
        return _from_file(arg, "collection")
    return _pick("collection", arg, ws.collections, lambda c: c["info"]["name"],
                 lambda c: c["info"].get("_postman_id"))


def _pick_env(arg, ws):
    if not arg:
        return None
    if os.path.isfile(arg):
        return _from_file(arg, "environment")
    return _pick("environment", arg, ws.environments, lambda e: e["name"], lambda e: e.get("id"))


def _path_of(coll, parents, item):
    return "/".join([coll["info"]["name"]] + [p.get("name") or "" for p in parents] + [item.get("name") or ""])


def _method_url(item):
    r = item.get("request") or {}
    return f"{(r.get('method') or 'GET').upper()} {core.url_raw(r.get('url'))}"


def _pairs(values, flag):
    out = {}
    for v in values or []:
        k, eq, val = v.partition("=")
        if not eq or not k.strip():
            raise SystemExit(f"{flag} needs NAME=VALUE, got '{v}'")
        out[k.strip()] = val
    return out


def _http_failed(r):
    """An error status nobody tested for. (A test can expect a 404, so tests decide when there are any.)"""
    return r.response is not None and r.response.code >= 400 and not r.tests


def _settings(a, ws):
    s = dict(ws.settings)
    if a.timeout:
        s["timeout"] = a.timeout
    if a.insecure:
        s["verify_ssl"] = False
    return s


def _globals(a, ws):
    return _from_file(a.globals, "globals").get("values", []) if a.globals else ws.globals


# ------------------------------------------------------------------ output files
def _add_common_args(ap):
    ap.add_argument("-e", "--environment", help="environment file or name in your workspace")
    ap.add_argument("-g", "--globals", help="globals file")
    ap.add_argument("--timeout", type=float, help="request timeout in seconds")
    ap.add_argument("-k", "--insecure", action="store_true", help="skip SSL certificate verification")
    ap.add_argument("--csv", metavar="FILE", help="write the returned records to this CSV file")
    ap.add_argument("--xlsx", metavar="FILE",
                    help="write the returned records to this Excel file (one sheet per request)")
    ap.add_argument("--expand", metavar="FIELD",
                    help="with --csv/--xlsx: one row per entry of this nested list, e.g. invoice-lines")
    ap.add_argument("--report", metavar="FILE", help="write a JSON report (full responses) to this file")


def _check_outputs(a):
    """Find output files that can't be written before anything is sent."""
    if a.expand and not (a.csv or a.xlsx):
        raise SystemExit("--expand only applies to --csv or --xlsx")
    if a.xlsx and not a.xlsx.lower().endswith(".xlsx"):
        raise SystemExit("--xlsx needs a file name ending in .xlsx")
    for attr in ("csv", "xlsx", "report", "out", "export_environment"):
        path = getattr(a, attr, None)
        if not path:
            continue
        existed = os.path.exists(path)
        try:
            open(path, "ab").close()
        except OSError as e:
            hint = " Is it open in Excel?" if existed and isinstance(e, PermissionError) else ""
            raise SystemExit(f"Can't write {path}: {e.strerror}.{hint} Nothing was sent.")
        if not existed:
            os.remove(path)


def _write_outputs(a, results, summary, coll, env, say):
    """Write --report, --csv and --xlsx. Returns False if one of them could not be written."""
    ok = True

    def attempt(path, fn):
        nonlocal ok
        try:
            got = fn()
            say(f"Wrote {got}" + (f"  ({path} was locked)" if got != path else ""))
        except Exception as e:
            ok = False
            say(f"Could not write {path}: {e}")

    if a.report:
        def report():
            with open(a.report, "w", encoding="utf-8") as fh:
                json.dump({"collection": coll["info"]["name"], "environment": env["name"] if env else None,
                           "run_at": time.strftime("%Y-%m-%d %H:%M:%S"), "summary": summary,
                           "results": [r.to_dict() for r in results]}, fh, indent=2, ensure_ascii=False)
            return a.report
        attempt(a.report, report)
    if not (a.csv or a.xlsx):
        return ok

    tables, notes = pm_export.collect(results, a.expand)
    bad = sum(1 for r in results if r.error or (r.response is not None and r.response.code >= 400))
    if bad:
        notes.append(f"{bad} request(s) failed, so the export has no data from them")
    say(f"{sum(map(len, tables.values()))} row(s) to export")
    if a.csv:
        if tables or not bad:
            attempt(a.csv, lambda: pm_export.write_csv(a.csv, tables))
        else:
            say(f"{a.csv} was not written because no request returned data")
    if a.xlsx:
        runs = [{"request": r.name, "iteration": r.iteration + 1, "method": r.method, "url": r.url,
                 "status": r.response.code if r.response is not None else "skipped" if r.skipped else None,
                 "error": r.error or (r.response.text if r.response is not None and r.response.code >= 400
                                      else None)} for r in results]

        def xlsx():
            sheets = dict(tables)
            sheets["Run summary" if "Run summary" not in sheets else "Podman run summary"] = runs
            path, more = pm_export.write_xlsx(a.xlsx, sheets)
            notes.extend(more)
            return path
        attempt(a.xlsx, xlsx)
    for n in notes:
        say("Note: " + n)
    return ok


# ------------------------------------------------------------------ podman run
def _run_parser():
    ap = argparse.ArgumentParser(prog="podman run", allow_abbrev=False,
                                 description="Run a collection without the GUI.")
    ap.add_argument("collection", help="collection file (.json/.postman) or name of a collection in your workspace")
    _add_common_args(ap)
    ap.add_argument("-n", "--iteration-count", type=int, default=1)
    ap.add_argument("-d", "--iteration-data", metavar="FILE", help="CSV or JSON data file")
    ap.add_argument("--folder", action="append", help="only run this folder (repeatable)")
    ap.add_argument("--delay-request", type=int, default=0, help="ms between requests")
    ap.add_argument("--bail", action="store_true", help="stop on first failure")
    ap.add_argument("--export-environment", metavar="FILE",
                    help="save the environment (with script changes) to this file")
    ap.add_argument("--save", action="store_true",
                    help="write variable changes back to your workspace (when using workspace names)")
    return ap


def _run_plan(a, ws):
    """(collection, environment, [(request, parents)]) for a run."""
    coll, env = _pick_collection(a.collection, ws), _pick_env(a.environment, ws)
    seq = core.flatten(coll["item"])
    if a.folder:
        seq = [(it, ps) for it, ps in seq if any(p.get("name") in a.folder for p in ps)]
        if not seq:
            raise SystemExit(f"No requests found in folder(s): {', '.join(a.folder)}")
    return coll, env, seq


def cli_run(argv):
    a = _run_parser().parse_args(argv)
    _setup_output()
    ws = core.Workspace().load()
    coll, env, seq = _run_plan(a, ws)
    data = core.load_data_file(a.iteration_data) if a.iteration_data else None
    _check_outputs(a)

    print(_color(f"\n{core.APP_NAME} runner  -  {coll['info']['name']}", "1")
          + (f"  [{env['name']}]" if env else ""))
    state = {"iter": -1}

    def on_event(kind, p):
        if kind == "result":
            if a.bail and _http_failed(p):
                runner.stop()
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
            if a.bail and _http_failed(p):
                print(_color(f"  · Bail: stopping after HTTP {p.response.code} from '{p.name}'", "33"))
        elif kind == "log":
            print(_color(f"  · {p}", "33"))

    runner = core.Runner(coll, seq, env, _globals(a, ws), iterations=a.iteration_count, delay_ms=a.delay_request,
                         data_rows=data, bail=a.bail, settings=_settings(a, ws), on_event=on_event)
    interrupted = False
    try:
        s = runner.run()
    except KeyboardInterrupt:
        runner.stop()
        s = runner.summary()
        interrupted = True
        print("\nInterrupted.")
    http = sum(1 for r in runner.results if _http_failed(r))

    print(_color("\nSummary", "1"))
    print(f"  requests  {s['requests']}   errors {s['failed_requests']}"
          + (f"   HTTP error responses {http}" if http else ""))
    print(f"  tests     {s['tests']}   passed {s['tests_passed']}   failed {s['tests_failed']}")
    print(f"  avg time  {s['avg_ms']:.0f} ms   total {s.get('duration_s', 0):.1f}s\n")

    written = _write_outputs(a, runner.results, s, coll, env, print)
    if a.export_environment and env:
        core.export_environment(env, a.export_environment)
        print(f"Environment written to {a.export_environment}")
    if a.save:
        ws.save()
        print("Workspace updated.")
    good = s["failed_requests"] == 0 and s["tests_failed"] == 0 and not http
    return 0 if good and written and not interrupted else 1


# ------------------------------------------------------------------ podman send
def _send_parser():
    ap = argparse.ArgumentParser(
        prog="podman send", allow_abbrev=False,
        description="Send one saved request. The response body goes to the screen, or to --out/--csv/--xlsx.")
    ap.add_argument("request", help='request name, or more of its path: "Invoices/List Invoices"')
    _add_common_args(ap)
    ap.add_argument("-c", "--collection", help="look only in this collection (name or file)")
    ap.add_argument("--folder", help="look only in this folder")
    ap.add_argument("--pick", type=int, metavar="N", help="which one, when several requests match")
    ap.add_argument("--var", action="append", metavar="NAME=VALUE",
                    help="set a {{variable}} or :path variable for this send (repeatable)")
    ap.add_argument("--param", action="append", metavar="NAME=VALUE",
                    help="add or replace a query parameter for this send (repeatable)")
    ap.add_argument("--body-file", metavar="FILE", help="send this file as the request body")
    ap.add_argument("--out", metavar="FILE", help="write the response body to this file, exactly as received")
    return ap


def _find_request(a, ws):
    """(collection, item, parents) of the one request a.request names. Refuses to guess."""
    colls = [_pick_collection(a.collection, ws)] if a.collection else ws.collections
    every = [(c, it, ps, _path_of(c, ps, it)) for c in colls for it, ps in core.flatten(c["item"])]
    want = _fold(a.request)
    hits = [h for h in every if _fold(h[1].get("name")) == want or ("/" + _fold(h[3])).endswith("/" + want)]
    if a.folder:
        hits = [h for h in hits if any(_fold(p.get("name")) == _fold(a.folder) for p in h[2])]
    if not hits:
        near = [h[3] for h in every if want in _fold(h[3])][:10]
        raise SystemExit(f"No request named '{a.request}'" + (f" in folder '{a.folder}'" if a.folder else "")
                         + (".\nDid you mean:\n  " + "\n  ".join(near) if near
                            else ". Use 'podman list <text>' to search."))
    if a.pick is not None:
        if not 1 <= a.pick <= len(hits):
            raise SystemExit(f"--pick must be between 1 and {len(hits)}")
        return hits[a.pick - 1][:3]
    if len(hits) > 1:
        raise SystemExit(f"{len(hits)} requests match '{a.request}'. Nothing was sent. Use more of the path, or add "
                         "--pick with a number:\n"
                         + "\n".join(f"  {n}. {h[3]}\n       {_method_url(h[1])}" for n, h in enumerate(hits, 1)))
    return hits[0][:3]


def _send_plan(a, ws):
    """(collection, environment, request, parents) for a send."""
    coll, item, parents = _find_request(a, ws)
    if not a.environment and ws.environments:
        raise SystemExit("Choose an environment with -e (or -e none). Nothing was sent. Yours: "
                         + ", ".join(e["name"] for e in ws.environments))
    env = None if _fold(a.environment) == "none" else _pick_env(a.environment, ws)
    return coll, env, item, parents


def _customize(item, variables, params, body_file):
    """A copy of the request with path variables, query parameters and body replaced for this send."""
    item = copy.deepcopy(item)
    r = item.setdefault("request", {})
    path_vars = core.url_path_vars(r.get("url"))
    used = [v for v in path_vars if v["key"] in variables]
    if used or params:
        for v in used:
            v["value"] = variables[v["key"]]
        query = core.url_query_entries(r.get("url"))
        for k, val in params.items():
            entry = {"key": k, "value": quote(val, safe="{}")}
            at = next((i for i, q in enumerate(query) if q.get("key") == k), len(query))
            query = [q for q in query if q.get("key") != k]
            query.insert(at, entry)
        qs = core.build_query(query)
        raw = core.url_raw(r.get("url")).partition("?")[0] + ("?" + qs if qs else "")
        r["url"] = core.url_to_obj(raw, query, path_vars)
    if body_file:
        with open(body_file, encoding="utf-8-sig") as fh:
            body = {"mode": "raw", "raw": fh.read()}
        if (r.get("body") or {}).get("options"):
            body["options"] = r["body"]["options"]
        r["body"] = body
    return item


def cli_send(argv, saved_as=None):
    """saved_as: for a saved job, the "METHOD url" it was saved with (checked when --pick is used)."""
    a = _send_parser().parse_args(argv)
    _setup_output()
    ws = core.Workspace().load()
    coll, env, item, parents = _send_plan(a, ws)
    if saved_as and a.pick is not None and saved_as != _method_url(item):
        raise SystemExit("The collection changed since this job was saved, so its --pick number now means a "
                         "different request. Nothing was sent. Save the job again.\n"
                         f"  saved: {saved_as}\n  now:   {_method_url(item)}")
    variables = _pairs(a.var, "--var")
    item = _customize(item, variables, _pairs(a.param, "--param"), a.body_file)
    _check_outputs(a)
    _say(f"{_path_of(coll, parents, item)}  [{env['name'] if env else 'no environment'}]")
    show = not (a.out or a.csv or a.xlsx)

    def on_event(kind, p):
        if kind == "log":
            _say(f"  · {p}")
        if kind != "result":
            return
        for line in p.console:
            if line.startswith(("[script error]", "[warn]", "[auth]")):
                _say("  │ " + line)
        for n, ok, m in p.tests:
            _say(f"  {'✔' if ok else '✘'} {n}" + (f"  ({m})" if not ok and m else ""))
        if p.response is None:
            _say("  skipped" if p.skipped else f"  ERROR {p.error}")
            return
        _say(f"  {p.method} {p.url}\n  {p.response.code} {p.response.reason}, {p.response.elapsed_ms:.0f} ms, "
             f"{core.human_size(p.response.size)}")
        if show or p.response.code >= 400:
            print(core.pretty_body(p.response), flush=True)

    runner = core.Runner(coll, [(item, parents)], env, _globals(a, ws), settings=_settings(a, ws),
                         data_rows=[variables] if variables else None, on_event=on_event)
    interrupted = False
    try:
        s = runner.run()
    except KeyboardInterrupt:
        interrupted, s = True, runner.summary()
        _say("Interrupted.")
    ok = _write_outputs(a, runner.results, s, coll, env, _say)
    last = next((r.response for r in reversed(runner.results) if r.response is not None), None)
    if a.out and last is not None:
        with open(a.out, "wb") as fh:
            fh.write(last.body)
        _say(f"Wrote {a.out}")
        if len(runner.results) > 1:
            _say(f"Note: this request ran {len(runner.results)} times (paging) and --out holds only the last "
                 "response. Use --csv, --xlsx or --report for all of them")
    good = all(r.passed and not _http_failed(r) for r in runner.results)
    return 0 if good and ok and not interrupted else 1


# ------------------------------------------------------------------ podman flow
def _flow_parser():
    ap = argparse.ArgumentParser(prog="podman flow", allow_abbrev=False,
                                 description="Run a flow built in the Orchestrator.")
    ap.add_argument("flow", help="flow name, or an exported flow file")
    _add_common_args(ap)
    ap.add_argument("--var", action="append", metavar="NAME=VALUE", help="give the flow a variable (repeatable)")
    return ap


def _load_flows():
    try:
        return pm_flow.load_flows()
    except ValueError as e:
        raise SystemExit(str(e))


def _flow_plan(a, ws):
    """(flow, environment). Refuses a flow with problems before anything is sent."""
    if os.path.isfile(a.flow):
        try:
            f = pm_flow.import_flow(a.flow)
        except ValueError as e:
            raise SystemExit(f"{a.flow}: {e}")
    else:
        f = _pick("flow", a.flow, _load_flows(), lambda x: x["name"], lambda x: x["id"])
    if not a.environment and ws.environments:
        raise SystemExit("Choose an environment with -e (or -e none). Nothing was sent. Yours: "
                         + ", ".join(e["name"] for e in ws.environments))
    env = None if _fold(a.environment) == "none" else _pick_env(a.environment, ws)
    bad = pm_flow.validate(f, ws.collections)
    if bad:
        nodes = {n["id"]: n for n in f["nodes"]}
        raise SystemExit("This flow isn't ready. Nothing was sent.\n" + "\n".join(
            f"  {pm_flow.title(nodes[i], ws.collections)}: {m}" for i, m in bad))
    return f, env


def cli_flow(argv):
    a = _flow_parser().parse_args(argv)
    _setup_output()
    ws = core.Workspace().load()
    f, env = _flow_plan(a, ws)
    variables = _pairs(a.var, "--var")
    _check_outputs(a)
    print(_color(f"\n{core.APP_NAME} flow  -  {f['name']}", "1") + (f"  [{env['name']}]" if env else ""))
    nodes = {n["id"]: n for n in f["nodes"]}

    def on_event(kind, p):
        if kind == "step" and p["status"] != "running" and nodes[p["id"]]["type"] != "start":
            mark, color = {"ok": ("✔", "32"), "warn": ("⚠", "33")}.get(p["status"], ("✘", "31"))
            print(f"  {_color(mark, color)} "
                  f"{pm_flow.title(nodes[p['id']], ws.collections)}  {' '.join(p['text'].split())}", flush=True)
        elif kind == "result":
            res = p[1]
            print(f"  -> {res.method} {res.url}")
            for line in res.console:
                if line.startswith(("[script error]", "[warn]", "[auth]", "[flow]")):
                    print(_color("     │ " + line, "90"))
        elif kind == "log":
            print(_color(f"  · {p}", "33"))

    runner = pm_flow.FlowRunner(f, ws.collections, env, _globals(a, ws), _settings(a, ws), variables, on_event)
    interrupted = False
    try:
        s = runner.run()
    except KeyboardInterrupt:
        interrupted = True
        s = {"requests": len(runner.results), "failures": len(runner.failures), "stopped": True, "ok": False,
             "error": "interrupted", "duration_s": 0}
        print("\nInterrupted.")
    print(_color("\nSummary", "1"))
    print(f"  {'finished' if s['ok'] else 'stopped' if s['stopped'] else 'failed'}   requests {s['requests']}   "
          f"failures {s['failures']}   total {s['duration_s']:.1f}s")
    for where, msg in runner.failures[:20]:
        print(_color(f"  ✘ {where}: {' '.join(msg.split())}", "31"))
    if len(runner.failures) > 20:
        print(f"  … and {len(runner.failures) - 20} more")
    print()
    written = _write_outputs(a, runner.results, s, {"info": {"name": f["name"]}}, env, print)
    return 0 if s["ok"] and written and not interrupted else 1


# ------------------------------------------------------------------ podman list
def cli_list(argv):
    ap = argparse.ArgumentParser(prog="podman list", allow_abbrev=False,
                                 description="Show collections, folders, requests, environments, flows and jobs.")
    ap.add_argument("text", nargs="?", help="show the requests whose path, method or URL contains this")
    ap.add_argument("-c", "--collection", help="only this collection (name or file)")
    ap.add_argument("--requests", action="store_true", help="show every request, not just the folders")
    a = ap.parse_args(argv)
    _setup_output()
    ws = core.Workspace().load()
    colls = [_pick_collection(a.collection, ws)] if a.collection else ws.collections

    if a.text:
        want, n = _fold(a.text), 0
        for c in colls:
            for it, ps in core.flatten(c["item"]):
                path = _path_of(c, ps, it)
                if want in _fold(path) or want in _fold(_method_url(it)):
                    n += 1
                    print(f"{path}\n    {_method_url(it)}")
        print(f"\n{n} request(s) match '{a.text}'")
        return 0 if n else 1

    def walk(items, depth):
        for it in items or []:
            if core.is_folder(it):
                print("  " * depth + f"{it.get('name')}/  ({len(core.flatten(it['item']))})")
                walk(it["item"], depth + 1)
            elif a.requests and core.is_request(it):
                print("  " * depth + f"{_method_url(it).split()[0]:<6} {it.get('name')}")

    print(_color("Collections", "1"))
    for c in colls:
        print(f"  {c['info']['name']}  ({len(core.flatten(c['item']))} requests)")
        walk(c["item"], 2)
    if not colls:
        print("  (none - open the app once, or use: podman import <file>)")
    if not a.collection:
        print(_color("\nEnvironments", "1"))
        for e in ws.environments:
            url = core.VarStore(e.get("values") or []).get("URL", "")
            print(f"  {e['name']}" + (f"  {url}" if url else ""))
        if not ws.environments:
            print("  (none)")
        print(_color("\nOrchestrator flows", "1"))
        for f in (flows := _load_flows()):
            print(f"  {f['name']}  ({len(f['nodes']) - 1} steps)")
        if not flows:
            print("  (none)")
        print(_color("\nJobs", "1"))
        _print_jobs(_load_jobs())
    if not a.requests:
        print('\nUse "podman list --requests" for every request, or "podman list <text>" to search.')
    return 0


# ------------------------------------------------------------------ podman job
# Jobs live in their own file: the app keeps the workspace in memory and would overwrite them there.
JOBS_FILE = os.path.join(os.path.dirname(core.WORKSPACE_FILE), "jobs.json")
_COMMANDS = {"run": _run_parser, "send": _send_parser, "flow": _flow_parser}
_FILE_FLAGS = ("-g", "--globals", "-d", "--iteration-data", "--csv", "--xlsx", "--report", "--export-environment",
               "--body-file", "--out")
_MAYBE_FILE_FLAGS = ("-e", "--environment", "-c", "--collection")

JOB_HELP = """usage: podman job <name> [extra options]          run a saved job
       podman job list                           show saved jobs
       podman job save <name> [--replace] run|send|flow <arguments...>
       podman job delete <name>

example:
  podman job save open-invoices send "List Invoices" -e "Coupa - Sandbox" --xlsx invoices.xlsx
  podman job open-invoices

Extra options are added after the saved ones, so an extra option replaces the same saved option.
(--folder, --var and --param can repeat, so those add to the saved ones.)
"""


def _load_jobs():
    try:
        with open(JOBS_FILE, encoding="utf-8") as fh:
            return json.load(fh)["jobs"]
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"{JOBS_FILE} is damaged ({e}). Fix or rename it; it has not been changed.")


def _save_jobs(jobs):
    os.makedirs(os.path.dirname(JOBS_FILE), exist_ok=True)
    tmp = JOBS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "jobs": jobs}, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, JOBS_FILE)


def _print_jobs(jobs):
    for name in sorted(jobs, key=str.casefold):
        print(f"  {name}\n      podman {subprocess.list2cmdline(jobs[name]['args'])}")
    if not jobs:
        print("  (none)")


def _absolute_paths(args):
    """File names in a saved job are made absolute, so it works from any folder (and from Task Scheduler)."""
    def fix(flag, value):
        is_path = flag in _FILE_FLAGS or (flag in _MAYBE_FILE_FLAGS and os.path.isfile(value))
        return os.path.abspath(value) if is_path else value

    out, flag = [args[0]], None
    for i, t in enumerate(args[1:], 1):
        name, eq, value = t.partition("=")
        if flag:
            t, flag = fix(flag, t), None
        elif eq and name in _FILE_FLAGS + _MAYBE_FILE_FLAGS:
            t = f"{name}={fix(name, value)}"
        elif t in _FILE_FLAGS + _MAYBE_FILE_FLAGS:
            flag = t
        elif args[0] in ("run", "flow") and not t.startswith("-") and os.path.isfile(t):
            t = os.path.abspath(t)              # the collection or flow itself
        out.append(t)
    return out


def _job_key(jobs, name):
    return next((n for n in jobs if n.casefold() == name.casefold()), None)


def _job_name(jobs, name):
    hit = _job_key(jobs, name)
    if not hit:
        raise SystemExit(f"No job named '{name}'. Yours: {', '.join(sorted(jobs)) or '(none)'}")
    return hit


def _job_save(rest, jobs):
    replace = "--replace" in rest[:2]
    if replace:
        rest.remove("--replace")
    if len(rest) < 3 or rest[1] not in _COMMANDS:
        raise SystemExit(JOB_HELP)
    name, args = rest[0], _absolute_paths(rest[1:])
    if name.startswith("-") or name.casefold() in ("list", "save", "delete", "help"):
        raise SystemExit(f"'{name}' can't be used as a job name")
    old = _job_key(jobs, name)
    if old and not replace:
        raise SystemExit(f"Job '{old}' already exists. Add --replace after the name to change it.")
    a = _COMMANDS[args[0]]().parse_args(args[1:])
    ws = core.Workspace().load()
    job = {"args": args}
    if args[0] == "run":                    # catches misspelled names now instead of when the job runs
        _run_plan(a, ws)
    else:
        for k in {**_pairs(a.var, "--var"), **_pairs(getattr(a, "param", None), "--param")}:
            if core.SENSITIVE_KEY_RE.search(k):
                raise SystemExit(f"'{k}' looks like a credential, and jobs are saved as plain text. "
                                 "Keep it in the environment instead.")
        if args[0] == "flow":
            _flow_plan(a, ws)
        else:
            job["request"] = _method_url(_send_plan(a, ws)[2])
    if old:
        del jobs[old]
    jobs[name] = job
    _save_jobs(jobs)
    print(f"Saved job '{name}'. Run it with: podman job {subprocess.list2cmdline([name])}")
    return 0


def cli_job(argv):
    _setup_output()
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(JOB_HELP)
        return 0
    cmd, jobs = argv[0], _load_jobs()
    if cmd == "list":
        _print_jobs(jobs)
        return 0
    if cmd == "save":
        return _job_save(list(argv[1:]), jobs)
    if cmd == "delete":
        if len(argv) != 2:
            raise SystemExit(JOB_HELP)
        name = _job_name(jobs, argv[1])
        del jobs[name]
        _save_jobs(jobs)
        print(f"Deleted job '{name}'")
        return 0
    job, extra = jobs[_job_name(jobs, cmd)], list(argv[1:])
    args = job["args"] + extra
    _say(f"podman {subprocess.list2cmdline(args)}")
    if args[0] == "run":
        return cli_run(args[1:])
    if args[0] == "flow":
        return cli_flow(args[1:])
    repicked = any(x.split("=")[0] == "--pick" for x in extra)
    return cli_send(args[1:], saved_as=None if repicked else job.get("request"))
