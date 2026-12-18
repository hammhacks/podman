"""Sample Orchestrator flows for Coupa, with the small collection of requests they use.

Orchestrator > More > Add sample flows installs them. Adding only ever adds: a sample flow or the
sample collection that is already there is left as it is, so changes made to them are kept.
"""
from __future__ import annotations

import os

import pm_flow as flow
from pm_core import COLLECTION_SCHEMA, url_to_obj
from pm_coupa import JSON_BODY_HEADERS, JSON_HEADERS

HERE = os.path.dirname(os.path.abspath(__file__))
COLLECTION_ID = "6f7c1d7e-0c0a-4c55-9c2b-c0a9a0000002"
COLLECTION_NAME = "Podman Samples"
CSV_FILE = os.path.join(HERE, "samples", "invoice_ids.csv")
BEARER = {"type": "bearer", "bearer": [{"key": "token", "value": "{{access_token}}", "type": "string"}]}


def _req(rid, name, method, raw, body=None, description=""):
    req = {"method": method, "header": [dict(h) for h in (JSON_BODY_HEADERS if body else JSON_HEADERS)],
           "url": url_to_obj(raw), "description": description}
    if body is not None:
        req["body"] = {"mode": "raw", "raw": body, "options": {"raw": {"language": "json"}}}
    return {"id": rid, "name": name, "request": req}


def build_collection() -> dict:
    items = [
        _req("sample-list-pos", "List 50 Purchase Orders", "GET",
             "{{URL}}/purchase_orders?status=issued&limit=50&order_by=id&dir=desc",
             description="The 50 newest issued purchase orders, each with its order-lines."),
        _req("sample-update-po-line", "Update Purchase Order Line", "PUT", "{{URL}}/purchase_order_lines/:id",
             body='{\n  "custom-fields": {\n    "podman-note": "{{new_value}}"\n  }\n}',
             description="Change 'podman-note' to the API name of the line field you want to set, "
                         "or replace the body with the fields to update."),
        _req("sample-get-invoice", "Get Invoice", "GET", "{{URL}}/invoices/:id"),
        _req("sample-list-invoices", "List 50 Invoices", "GET",
             "{{URL}}/invoices?limit=50&order_by=id&dir=desc&return_object=shallow",
             description="The 50 newest invoices, with their supplier."),
        _req("sample-get-supplier", "Get Supplier", "GET", "{{URL}}/suppliers/:id"),
    ]
    return {"info": {"_postman_id": COLLECTION_ID, "name": COLLECTION_NAME, "schema": COLLECTION_SCHEMA,
                     "description": "Requests used by the Orchestrator's sample flows. Pick a Coupa environment "
                                    "to run them; access_token is filled in automatically."},
            "auth": BEARER,
            "item": [{"name": "Sample flows", "item": items}]}


def _ref(coll, rid):
    folder = coll["item"][0]
    item = next(i for i in folder["item"] if i["id"] == rid)
    return flow.make_ref(coll, [folder], item)


def _flow(fid, name, coll, steps, links):
    """steps: key -> (type, x, y, settings); links: "a.port>b" ("start" is the Start step)."""
    f = flow.new_flow(name)
    f["id"] = fid
    ids = {"start": f["nodes"][0]["id"]}
    for key, (type_, x, y, settings) in steps.items():
        settings = dict(settings)
        if "request" in settings:
            settings["ref"] = _ref(coll, settings.pop("request"))
        node = flow.new_node(type_, x, y, **settings)
        node["id"] = f"{fid[-6:]}-{key}"
        f["nodes"].append(node)
        ids[key] = node["id"]
    for link in links.split():
        a, b = link.split(">")
        a, _, port = a.partition(".")
        type_ = "start" if a == "start" else steps[a][0]
        flow.connect(f, ids[a], port or flow.TYPES[type_][1][0], ids[b])
    return f


def build_flows(coll) -> list:
    return [
        _flow("sample-flow-po-lines", "Sample: Update every PO line", coll, {
            "value": ("set", 270, 60, {"title": "Value to write", "values": "new_value = Updated by Podman {{$today}}"}),
            "list": ("request", 500, 60, {"request": "sample-list-pos",
                                          "extract": "line_ids = [*].order-lines[*].id\npo_ids = [*].id"}),
            "each": ("foreach", 270, 190, {"title": "Each PO line", "source": "variable", "path": "line_ids",
                                          "var": "line_id"}),
            "update": ("request", 500, 190, {"request": "sample-update-po-line", "inputs": "id = {{line_id}}"}),
        }, "start>value value>list list.ok>each each.each>update"),
        _flow("sample-flow-csv-invoices", "Sample: Get invoices from a CSV", coll, {
            "rows": ("foreach", 270, 60, {"title": "Each CSV row", "source": "file", "file": CSV_FILE, "var": "row",
                                          "on_error": "continue"}),
            "get": ("request", 270, 190, {"request": "sample-get-invoice", "inputs": "id = {{row.invoice_id}}"}),
        }, "start>rows rows.each>get"),
        _flow("sample-flow-invoice-suppliers", "Sample: Look up the suppliers of invoices", coll, {
            "list": ("request", 270, 60, {"request": "sample-list-invoices",
                                          "extract": "supplier_ids = [*].supplier.id"}),
            "each": ("foreach", 270, 190, {"title": "Each supplier", "source": "variable", "path": "supplier_ids",
                                          "var": "supplier_id", "on_error": "continue"}),
            "get": ("request", 500, 190, {"request": "sample-get-supplier", "inputs": "id = {{supplier_id}}"}),
        }, "start>list list.ok>each each.each>get"),
    ]


def install(ws, flows) -> tuple:
    """Add the sample collection and flows that aren't there yet. Returns (collection_added, flows_added)."""
    coll = next((c for c in ws.collections if c["info"].get("_postman_id") == COLLECTION_ID), None)
    added_coll = coll is None
    if added_coll:
        coll = build_collection()
        ws.add_import("collection", coll)
    else:                              # put back sample requests that were deleted from it
        folder = next((i for i in coll["item"] if i.get("name") == "Sample flows" and "item" in i), None)
        if folder is None:
            folder = {"name": "Sample flows", "item": []}
            coll["item"].insert(0, folder)
        if folder is not coll["item"][0]:
            coll["item"].remove(folder)
            coll["item"].insert(0, folder)
        there = {i.get("id") for i in folder["item"]}
        folder["item"] += [i for i in build_collection()["item"][0]["item"] if i["id"] not in there]
    have = {f["id"] for f in flows}
    new = [f for f in build_flows(coll) if f["id"] not in have]
    flows.extend(new)
    return added_coll, new
