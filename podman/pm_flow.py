"""Flows: saved requests chained together with data passing, conditions and loops. No GUI code here.

A flow is {"id", "name", "nodes": [...], "edges": [...]}. Each node has an id, a type, a position and a few
settings; each edge goes from one output port of a node to another node. A port has at most one edge, so a flow
always runs one step at a time, in a predictable order.
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation

import pm_core as core
import pm_export

FLOWS_FILE = os.path.join(os.path.dirname(core.WORKSPACE_FILE), "flows.json")
FILE_KIND = "podman-flow"
MAX_REPEATS = 1000          # times one step may repeat through a drawn cycle, outside "For each"

# type -> (label, output ports, default settings)
TYPES = {
    "start": ("Start", ("next",), {}),
    "request": ("Request", ("ok", "fail"), {"ref": None, "inputs": "", "extract": ""}),
    "condition": ("If / else", ("yes", "no"), {"left": "", "op": "equals", "right": ""}),
    "foreach": ("For each", ("each", "done"), {"source": "response", "path": "", "file": "", "var": "item",
                                               "on_error": "stop"}),
    "set": ("Set variables", ("next",), {"values": ""}),
    "delay": ("Wait", ("next",), {"seconds": "1"}),
}
OPS = ("equals", "does not equal", "contains", "does not contain", "is greater than", "is less than", "is empty",
       "is not empty")


# ------------------------------------------------------------------ building and storing
def new_node(type_, x, y, **settings):
    return {"id": core.new_id()[:8], "type": type_, "x": x, "y": y, "title": "",
            **copy.deepcopy(TYPES[type_][2]), **settings}


def new_flow(name):
    return {"id": core.new_id(), "name": name, "nodes": [new_node("start", 40, 60)], "edges": []}


def connect(flow, from_id, port, to_id):
    """Connect a port, replacing what it was connected to."""
    flow["edges"] = [e for e in flow["edges"] if (e["from"], e["port"]) != (from_id, port)]
    flow["edges"].append({"from": from_id, "port": port, "to": to_id})


def target(flow, from_id, port):
    return next((e["to"] for e in flow["edges"] if e["from"] == from_id and e["port"] == port), None)


def _check_shape(f):
    """A readable error for a file that isn't a usable flow."""
    try:
        ids = [n["id"] for n in f["nodes"]]
        for n in f["nodes"]:
            for k, v in TYPES[n["type"]][2].items():
                n.setdefault(k, copy.deepcopy(v))
            n["x"], n["y"] = float(n["x"]), float(n["y"])
            n.setdefault("title", "")
        assert isinstance(f["name"], str) and len(set(ids)) == len(ids)
        assert sum(n["type"] == "start" for n in f["nodes"]) == 1
        types = {n["id"]: n["type"] for n in f["nodes"]}
        for e in f["edges"]:
            assert e["to"] in types and e["port"] in TYPES[types[e["from"]]][1]
    except (KeyError, TypeError, ValueError, AssertionError):
        raise ValueError("this is not a valid Podman flow") from None
    f.setdefault("id", core.new_id())
    return f


def load_flows(path=None) -> list:
    try:
        with open(path or FLOWS_FILE, encoding="utf-8") as fh:
            return [_check_shape(f) for f in json.load(fh)["flows"]]
    except FileNotFoundError:
        return []
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError(f"{path or FLOWS_FILE} can't be read ({e}). It has not been changed.") from None


def save_flows(flows, path=None):
    path = path or FLOWS_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "flows": flows}, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def export_flow(flow, path):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"kind": FILE_KIND, "version": 1, "flow": flow}, fh, indent=2, ensure_ascii=False)


def import_flow(path):
    with open(path, encoding="utf-8-sig") as fh:
        d = json.load(fh)
    if not isinstance(d, dict) or d.get("kind") != FILE_KIND:
        raise ValueError("this is not a Podman flow file")
    return _check_shape(d.get("flow"))


# ------------------------------------------------------------------ references to saved requests
def make_ref(coll, parents, item) -> dict:
    """How a flow remembers a request: by id, and by names so the flow also works on another computer."""
    item.setdefault("id", core.new_id())
    return {"collection_id": coll["info"].get("_postman_id"), "collection": coll["info"]["name"], "id": item["id"],
            "path": [p.get("name") or "" for p in parents] + [item.get("name") or ""],
            "method": (item["request"].get("method") or "GET").upper()}


def find_ref(ref, collections):
    """(collection, item, parents). Raises ValueError rather than picking between several matches."""
    if not ref:
        raise ValueError("no request chosen")
    label = "/".join([ref.get("collection") or "?"] + ref.get("path", []))
    colls = ([c for c in collections if c["info"].get("_postman_id") == ref.get("collection_id")]
             or [c for c in collections if c["info"]["name"] == ref.get("collection")])
    if not colls:
        raise ValueError(f"the collection '{ref.get('collection')}' isn't in your workspace")
    every = [(c, it, ps) for c in colls for it, ps in core.flatten(c["item"])]

    def same_path(h):
        return ([p.get("name") or "" for p in h[2]] + [h[1].get("name") or ""] == ref.get("path")
                and (h[1]["request"].get("method") or "GET").upper() == ref.get("method"))
    hits = [h for h in every if ref.get("id") and h[1].get("id") == ref["id"]]
    if len(hits) != 1:
        hits = [h for h in (hits or every) if same_path(h)]
    if not hits:
        raise ValueError(f"the request '{label}' wasn't found (was it deleted or renamed?)")
    if len(hits) > 1:
        raise ValueError(f"{len(hits)} requests are named '{label}'. Rename them in the app, then choose it again")
    return hits[0]


def request_variables(item) -> list:
    """Names this request needs: {{variables}} and :path variables."""
    r = item.get("request") or {}
    url = r.get("url")
    path_vars = core.url_path_vars(url)
    text = " ".join([core.url_raw(url), json.dumps(r.get("body") or "", ensure_ascii=False),
                     json.dumps([h for h in r.get("header") or [] if core.is_on(h)], ensure_ascii=False)]
                    + [core.to_str(v.get("value")) for v in path_vars])
    return list(dict.fromkeys([":" + v["key"] for v in path_vars] + core.unresolved(text)))


# ------------------------------------------------------------------ values
_TOKEN = re.compile(r"\[(-?\d+|\*)\]|([^.\[\]]+)")


def lookup(data, path):
    """Value at a path like "[0].supplier.name" or "invoice-lines[0].id". "" or "$" is everything.
    [*] means every entry: "[*].order-lines[*].id" is one flat list of every line id of every order.
    Records missing a field are skipped there. Raises KeyError if a path without [*] isn't there."""
    path = (path or "").strip()
    path = path[1:].lstrip(".") if path.startswith("$") else path
    tokens = _TOKEN.findall(path)
    if any(idx == "*" for idx, _ in tokens):
        return _gather(data, tokens)
    for idx, name in tokens:
        if idx or (isinstance(data, list) and name.isdigit()):
            if not isinstance(data, list) or not -len(data) <= int(idx or name) < len(data):
                raise KeyError(path)
            data = data[int(idx or name)]
        elif isinstance(data, dict) and name in data:
            data = data[name]
        else:
            raise KeyError(path)
    return data


def _gather(data, tokens):
    """Every value the tokens reach, as one flat list (each [*] opens one more level)."""
    found = []

    def walk(value, i):
        while i < len(tokens):
            idx, name = tokens[i]
            if idx == "*":
                if isinstance(value, list):
                    for v in value:
                        walk(v, i + 1)
                elif isinstance(value, dict):          # one record where a list was expected
                    walk(value, i + 1)
                return
            if idx or (isinstance(value, list) and name.isdigit()):
                n = int(idx or name)
                if not isinstance(value, list) or not -len(value) <= n < len(value):
                    return
                value = value[n]
            elif isinstance(value, dict) and name in value:
                value = value[name]
            else:
                return
            i += 1
        found.append(value)

    walk(data, 0)
    if all(isinstance(v, (str, int, float, bool)) or v is None for v in found):
        seen = set()                   # the same supplier on many invoices: keep it once
        found = [v for v in found if not (v in seen or seen.add(v))]
    return found


def parse_lines(text, add=False) -> list:
    """"name = value" lines -> [(name, op, value)]. With add=True, "name += 1" is allowed too."""
    out = []
    for line in (text or "").splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        name, eq, value = line.partition("=")
        op = "="
        if add and name.rstrip().endswith("+"):
            name, op = name.rstrip()[:-1], "+="
        name = name.strip().lstrip(":")
        if not eq or not name or re.search(r"[{}\s]", name):
            raise ValueError(f"'{line.strip()}' should look like: name = value")
        out.append((name, op, value.strip()))
    return out


def _number(s):
    try:
        n = Decimal(str(s).strip())
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def compare(left, op, right) -> bool:
    if op == "is empty":
        return left.strip() == ""
    if op == "is not empty":
        return left.strip() != ""
    if op == "equals":
        return left == right
    if op == "does not equal":
        return left != right
    if op == "contains":
        return right in left
    if op == "does not contain":
        return right not in left
    a, b = _number(left), _number(right)
    if a is None or b is None:
        if left.strip() == "" or right.strip() == "" or (a is None) != (b is None):
            raise ValueError(f"can't compare '{left}' with '{right}'")
        a, b = left, right              # dates such as 2026-01-31 compare correctly as text
    return a > b if op == "is greater than" else a < b


def title(node, collections=None) -> str:
    """What to call a node in the canvas, log and reports."""
    if node.get("title"):
        return node["title"]
    if node["type"] == "request":
        if collections is not None:
            try:
                return find_ref(node["ref"], collections)[1].get("name") or "Request"
            except ValueError:
                pass
        return ((node.get("ref") or {}).get("path") or ["Request"])[-1]
    return TYPES[node["type"]][0]


# ------------------------------------------------------------------ checking
def validate(flow, collections) -> list:
    """[(node id, problem)] for every step that can be reached from Start."""
    nodes = {n["id"]: n for n in flow["nodes"]}
    start = next(n for n in flow["nodes"] if n["type"] == "start")
    out, todo, seen = [], [start["id"]], set()
    while todo:
        nid = todo.pop()
        if nid in seen:
            continue
        seen.add(nid)
        n = nodes[nid]
        todo += [e["to"] for e in flow["edges"] if e["from"] == nid]
        try:
            if n["type"] == "start" and not target(flow, nid, "next"):
                raise ValueError("connect Start to the first step")
            if n["type"] == "request":
                find_ref(n["ref"], collections)
                parse_lines(n["inputs"])
                parse_lines(n["extract"])
            elif n["type"] == "set":
                if not parse_lines(n["values"], add=True):
                    raise ValueError("add at least one line such as: name = value")
            elif n["type"] == "condition":
                if not n["left"].strip():
                    raise ValueError("fill in the value to check")
                if n["op"] not in OPS:
                    raise ValueError("choose a comparison")
            elif n["type"] == "delay":
                if (_number(n["seconds"]) is None or _number(n["seconds"]) < 0) and "{{" not in n["seconds"]:
                    raise ValueError("seconds must be a number")
            elif n["type"] == "foreach":
                if not target(flow, nid, "each"):
                    raise ValueError("connect 'each' to the step to repeat")
                if not re.fullmatch(r"[^\s{}.\[\]]+", n["var"]):
                    raise ValueError("give the current record a one-word name, such as item")
                if n["source"] == "file" and not os.path.isfile(n["file"]):
                    raise ValueError(f"the file '{n['file']}' wasn't found" if n["file"] else "choose a file")
                if n["source"] == "variable" and not n["path"].strip():
                    raise ValueError("say which variable holds the list")
        except ValueError as e:
            out.append((nid, str(e)))
    return out


# ------------------------------------------------------------------ running
class FlowError(Exception):
    def __init__(self, node, message):
        super().__init__(message)
        self.node = node


class _Stopped(Exception):
    pass


class _StrictScope(dict):
    strict = True


class FlowRunner:
    """Runs a flow. on_event(kind, payload), called from the worker thread:
       ("step", {"id", "status": running|ok|warn|fail, "text"}), ("result", (node id, Result)), ("log", text),
       ("done", summary)."""

    def __init__(self, flow, collections, environment=None, globals_list=None, settings=None, variables=None,
                 on_event=None):
        self.flow = copy.deepcopy(flow)         # edits made while it runs don't affect this run
        self.nodes = {n["id"]: n for n in self.flow["nodes"]}
        self.collections = collections
        self.environment = environment
        self.globals = globals_list if globals_list is not None else []
        self.settings = {**(settings or {}), "_strict_body": True}
        self.vars = dict(variables or {})       # name -> str, number, list or dict
        self.on_event = on_event or (lambda kind, payload: None)
        self.results = []                       # [Result]
        self.failures = []                      # [(step title, message)] that no "fail" arrow handled
        self.last = None                        # last Response
        self._stop = threading.Event()
        self._row = 0

    def stop(self):
        self._stop.set()

    def _emit(self, kind, payload):
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    def _step(self, node, status, text=""):
        self._emit("step", {"id": node["id"], "status": status, "text": text})

    # ---- variables
    def _data(self, extra=None) -> dict:
        """Flow variables as {{names}}; records also give {{item.field}}. All of them count as data (Literal)."""
        out = {}
        for k, v in {**self.vars, **(extra or {})}.items():
            if isinstance(v, (dict, list)):
                out[k] = core.LiteralJson(json.dumps(v, ensure_ascii=False))
                if isinstance(v, dict):
                    self._flatten(v, k + ".", out)
                else:       # {{ids_joined}} = 1,2,3 for one call that takes many; {{ids_count}} = 3
                    out.setdefault(k + "_joined", core.Literal(",".join(
                        core.to_str(x) for x in v if not isinstance(x, (dict, list)))))
                    out.setdefault(k + "_count", core.Literal(str(len(v))))
            else:
                out[k] = core.Literal(core.to_str(v))
        return out

    def _flatten(self, d, prefix, out):
        for k, v in d.items():
            if isinstance(v, dict):
                out[f"{prefix}{k}"] = core.LiteralJson(json.dumps(v, ensure_ascii=False))
                self._flatten(v, f"{prefix}{k}.", out)
            elif isinstance(v, list):
                out[f"{prefix}{k}"] = core.LiteralJson(json.dumps(v, ensure_ascii=False))
            else:
                out[f"{prefix}{k}"] = core.Literal(core.to_str(v))

    def _context(self, coll=None, extra=None):
        return core.RunContext(coll, self.environment, self.globals, self._data(extra), self.settings, self._row)

    def _value(self, text):
        """Like _fill, but a lone {{variable}} holding a whole record or list keeps it as data."""
        m = core.VAR_RE.fullmatch(text.strip())
        v = self._data().get(m.group(1)) if m else None
        return json.loads(v) if isinstance(v, core.LiteralJson) else self._fill(text)

    def _fill(self, text) -> str:
        """Text with {{variables}} filled in. Raises ValueError if one has no value."""
        return str(core.resolve(text, _StrictScope(self._context().scope())))

    # ---- walking the flow
    def run(self) -> dict:
        t0 = time.time()
        stopped, error = False, None
        try:
            start = next(n for n in self.flow["nodes"] if n["type"] == "start")
            self._step(start, "ok")
            self._chain(target(self.flow, start["id"], "next"), ())
        except _Stopped:
            stopped = True
        except FlowError as e:
            error = str(e)
            self.failures.append((title(e.node, self.collections), error))
        except Exception as e:                  # a bug here must still end the run visibly
            error = f"{type(e).__name__}: {e}"
            self.failures.append(("Flow", error))
        s = {"requests": len(self.results), "failures": len(self.failures), "stopped": stopped, "error": error,
             "ok": not self.failures and not stopped, "duration_s": time.time() - t0}
        self._emit("done", s)
        return s

    def _chain(self, nid, loops):
        """Follow arrows from nid until they end, or lead back to the loop this chain is inside."""
        visits = {}
        while nid is not None:
            if self._stop.is_set():
                raise _Stopped()
            node = self.nodes[nid]
            if loops and nid == loops[-1]:
                return
            if nid in loops:
                raise FlowError(node, "a step inside an inner loop is connected back to the outer loop")
            visits[nid] = visits.get(nid, 0) + 1
            if visits[nid] > MAX_REPEATS:
                raise FlowError(node, f"stopped after repeating this step {MAX_REPEATS:,} times")
            self._step(node, "running")
            try:
                port, text = getattr(self, "_do_" + node["type"])(node, loops)
                if port == "fail":
                    self._step(node, "fail", text)
                    if target(self.flow, nid, "fail") is None:
                        raise FlowError(node, text)
                    self.vars["error"] = text
                else:
                    self._step(node, "warn" if node.pop("_failed", 0) else "ok", text)
            except FlowError as e:
                if e.node is not node:
                    self._step(node, "fail", "stopped")
                raise
            except _Stopped:
                self._step(node, "fail", "stopped")
                raise
            except (ValueError, KeyError, OSError) as e:
                self._step(node, "fail", str(e))
                raise FlowError(node, str(e)) from None
            nid = target(self.flow, nid, port)

    # ---- steps: each returns (output port, text for the log)
    def _do_request(self, node, loops):
        coll, item, parents = find_ref(node["ref"], self.collections)
        item = copy.deepcopy(item)
        item["name"] = title(node, self.collections)
        inputs = {}
        for name, _, value in parse_lines(node["inputs"]):
            try:
                inputs[name] = self._value(value)
            except ValueError as e:
                return "fail", f"input '{name}': {e}"
        # an input named like a :path variable fills it
        pv = core.url_path_vars(item["request"].get("url"))
        if any(v["key"] in inputs for v in pv):
            for v in pv:
                if v["key"] in inputs:
                    v["value"] = "{{" + v["key"] + "}}"
            u = item["request"]["url"]
            item["request"]["url"] = core.url_to_obj(core.url_raw(u), core.url_query_entries(u), pv)
        ctx = self._context(coll, inputs)
        res = core.execute_item(item, parents, ctx)
        res.iteration = self._row
        if ctx.next_request is not core._UNSET:
            res.console.append("[flow] setNextRequest() is ignored in flows. Draw an arrow instead")
        self.results.append(res)
        self._emit("result", (node["id"], res))
        if res.skipped:
            return "ok", "skipped by its script"
        if res.response is not None:
            self.last = res.response
            self.vars["last_status"] = res.response.code
        if res.error:
            return "fail", res.error
        code = f"{res.response.code} {res.response.reason}".strip()
        bad = [f"{n}{': ' + m if m else ''}" for n, ok, m in res.tests if not ok]
        if bad:
            return "fail", f"{code}, test failed: {bad[0]}"
        if res.response.code >= 400 and not res.tests:
            return "fail", f"{code} {res.response.text.strip()[:300]}"
        self.vars["last_count"] = len(pm_export.records(res.response) or [])
        wanted = parse_lines(node["extract"])
        if wanted:
            try:
                data = pm_export.parse(res.response)
            except ValueError as e:
                return "fail", f"{code}, but {e}"
            got = {}
            for name, _, path in wanted:
                try:
                    got[name] = lookup(data, path)
                except KeyError:
                    return "fail", f"{code}, but the response has no '{path}' (for {name})"
            self.vars.update(got)
        return "ok", code

    def _do_condition(self, node, loops):
        op = node["op"]
        try:
            left = self._fill(node["left"])
        except ValueError:                      # Coupa leaves some fields out instead of sending them empty
            if op not in ("is empty", "is not empty"):
                raise
            left = ""
        right = self._fill(node["right"]) if op not in ("is empty", "is not empty") else ""
        yes = compare(left, op, right)
        short = left if len(left) <= 40 else left[:40] + "…"
        return ("yes" if yes else "no"), f"'{short}' {op}" + (f" '{right}'" if right else "") + (
            ": yes" if yes else ": no")

    def _do_set(self, node, loops):
        done = []
        for name, op, value in parse_lines(node["values"], add=True):
            value = self._value(value)
            if op == "+=":
                old, add = _number(core.to_str(self.vars.get(name, 0))), _number(value)
                if old is None or add is None:
                    raise ValueError(f"'{name} += {value}' needs numbers")
                value = format(old + add, "f")
            self.vars[name] = value
            done.append(f"{name} = {core.to_str(value)[:40]}")
        return "next", ", ".join(done)

    def _do_delay(self, node, loops):
        n = _number(self._fill(node["seconds"]))
        if n is None or n < 0:
            raise ValueError("seconds must be a number")
        if self._stop.wait(float(n)):
            raise _Stopped()
        return "next", f"waited {n} s"

    def _items(self, node):
        if node["source"] == "file":
            return core.load_data_file(node["file"])
        if node["source"] == "response":
            if self.last is None:
                raise ValueError("no request has run yet, so there is no response to go through")
            data, what = pm_export.parse(self.last), "the last response"
        else:
            data, what = self.vars, "the flow's variables"
        path = node["path"].strip().strip("{}").strip()
        try:
            data = lookup(data, path)
        except KeyError:
            parent, _, field = path.rpartition(".")
            try:
                record = lookup(data, parent) if parent else data
            except KeyError:
                record = None
            if not isinstance(record, dict) or not field or "[" in field:
                raise ValueError(f"{what} has no '{path}'") from None
            self._emit("log", f"'{parent or what}' has no '{field}', so there is nothing to repeat for it")
            return []
        if isinstance(data, dict):
            return [data]
        if data in (None, ""):
            return []
        if not isinstance(data, list):
            raise ValueError(f"'{path}' is a single value, not a list")
        return list(data)

    def _do_foreach(self, node, loops):
        items, var = self._items(node), node["var"]
        keep = {k: self.vars[k] for k in (var, var + "_number") if k in self.vars}
        body, failed, outer_row = target(self.flow, node["id"], "each"), 0, self._row
        try:
            for i, it in enumerate(items, 1):
                if self._stop.is_set():
                    raise _Stopped()
                self._step(node, "running", f"{i} of {len(items)}")
                self.vars[var], self.vars[var + "_number"] = it, i
                if not loops:
                    self._row = i - 1
                try:
                    self._chain(body, loops + (node["id"],))
                except FlowError as e:
                    if node["on_error"] != "continue":
                        raise
                    failed += 1
                    where = title(e.node, self.collections)
                    self.failures.append((where, f"{var} {i}: {e}"))
                    self._emit("log", f"{var} {i} failed at '{where}': {e}. Continuing with the next one")
        finally:
            self._row = outer_row
            for k in (var, var + "_number"):
                self.vars.pop(k, None)
            self.vars.update(keep)
        node["_failed"] = failed
        return "done", f"{len(items)} done" if not failed else f"{len(items) - failed} done, {failed} failed"
