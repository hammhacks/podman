"""Coupa Core API starter collection + environments for Podman.

Coupa authenticates with OAuth 2.0 client credentials:
    POST {{coupa_base_url}}/oauth2/token   (client_id, client_secret, grant_type, scope in the form body)
and every API call sends  Authorization: Bearer <token>  and  Accept: application/json.
The collection-level auth below does that automatically for every request (tokens are cached
until they expire), so individual requests just "inherit auth from parent".
"""
from pm_core import COLLECTION_SCHEMA, new_environment, new_id, url_to_obj

JSON_HEADERS = [{"key": "Accept", "value": "application/json"}]
JSON_BODY_HEADERS = JSON_HEADERS + [{"key": "Content-Type", "value": "application/json"}]

DEFAULT_SCOPES = ("core.common.read core.invoice.read core.invoice.write core.purchase_order.read "
                  "core.purchase_order.write core.supplier.read core.supplier.write core.user.read "
                  "core.requisition.read")


def _q(key, value, disabled=False, description=""):
    e = {"key": key, "value": value}
    if disabled:
        e["disabled"] = True
    if description:
        e["description"] = description
    return e


def _req(name, method, path, query=None, body=None, tests=None, pre=None, auth=None, description=""):
    q = query or []
    enabled = [x for x in q if not x.get("disabled")]
    raw = "{{coupa_base_url}}" + path
    if enabled:
        raw += "?" + "&".join(f"{x['key']}={x['value']}" for x in enabled)
    req = {"method": method, "header": [dict(h) for h in (JSON_BODY_HEADERS if body else JSON_HEADERS)],
           "url": url_to_obj(raw, q if q else None)}
    if body is not None:
        req["body"] = {"mode": "raw", "raw": body, "options": {"raw": {"language": "json"}}}
    if auth is not None:
        req["auth"] = auth
    if description:
        req["description"] = description
    item = {"name": name, "request": req}
    events = []
    if pre:
        events.append({"listen": "prerequest", "script": {"type": "text/x-python", "exec": pre.strip().split("\n")}})
    if tests:
        events.append({"listen": "test", "script": {"type": "text/x-python", "exec": tests.strip().split("\n")}})
    if events:
        item["event"] = events
    return item


def _list_params(extra=None):
    return (extra or []) + [
        _q("limit", "{{page_limit}}", description="Coupa returns at most 50 records per call"),
        _q("offset", "0"),
        _q("order_by", "id"),
        _q("dir", "desc"),
        _q("return_object", "shallow", disabled=True, description="limited | shallow | none"),
        _q("updated_at[gt]", "{{since}}", disabled=True, description="only records changed after {{since}}"),
    ]


def _capture_first_id(var):
    return f'''
rows = pm.response.json() if pm.response.code == 200 else []
pm.test("Returned a list", isinstance(rows, list))
print(f"{{len(rows)}} record(s) returned")
if rows:
    pm.environment.set("{var}", rows[0]["id"])
    print("Saved {var} =", rows[0]["id"])
'''


def build_coupa_collection() -> dict:
    oauth = {"type": "oauth2", "oauth2": [
        {"key": "accessTokenUrl", "value": "{{coupa_base_url}}/oauth2/token", "type": "string"},
        {"key": "clientId", "value": "{{coupa_client_id}}", "type": "string"},
        {"key": "clientSecret", "value": "{{coupa_client_secret}}", "type": "string"},
        {"key": "scope", "value": "{{coupa_scope}}", "type": "string"},
        {"key": "grant_type", "value": "client_credentials", "type": "string"},
        {"key": "client_authentication", "value": "body", "type": "string"},
        {"key": "addTokenTo", "value": "header", "type": "string"},
        {"key": "headerPrefix", "value": "Bearer", "type": "string"},
        {"key": "tokenName", "value": "Coupa", "type": "string"},
    ]}

    token_req = {
        "name": "Get OAuth Token (debug)",
        "request": {
            "method": "POST",
            "header": [{"key": "Accept", "value": "application/json"}],
            "auth": {"type": "noauth"},
            "body": {"mode": "urlencoded", "urlencoded": [
                {"key": "client_id", "value": "{{coupa_client_id}}"},
                {"key": "client_secret", "value": "{{coupa_client_secret}}"},
                {"key": "grant_type", "value": "client_credentials"},
                {"key": "scope", "value": "{{coupa_scope}}"},
            ]},
            "url": url_to_obj("{{coupa_base_url}}/oauth2/token"),
            "description": "Not needed for normal use (the collection fetches tokens automatically). "
                           "Use it to troubleshoot client id / secret / scope problems.",
        },
        "event": [{"listen": "test", "script": {"type": "text/x-python", "exec": [
            'pm.test("Token issued", pm.response.code == 200)',
            'if pm.response.code == 200:',
            '    body = pm.response.json()',
            '    pm.environment.set("coupa_access_token", body["access_token"])',
            '    print("Token expires in", body.get("expires_in"), "seconds; scopes:", body.get("scope"))',
        ]}}],
    }

    paging_pre = '''
if not pm.environment.get("page_offset"):
    pm.environment.set("page_offset", "0")
    pm.environment.set("page_count", "0")
'''
    paging_tests = '''
rows = pm.response.json() if pm.response.code == 200 else []
offset = int(pm.environment.get("page_offset") or 0)
page = int(pm.environment.get("page_count") or 0) + 1
limit = int(pm.variables.get("page_limit") or 50)
max_pages = int(pm.variables.get("max_pages") or 10)
pm.test(f"Page {page} returned a list", isinstance(rows, list))
print(f"Page {page}: {len(rows)} invoice(s) at offset {offset}")

if len(rows) == limit and page < max_pages:
    pm.environment.set("page_offset", str(offset + limit))
    pm.environment.set("page_count", str(page))
    pm.execution.setNextRequest("Page Through Invoices")   # loop in the Runner
else:
    pm.environment.set("page_offset", "")
    pm.environment.set("page_count", "")
    print("Paging finished")
'''

    items = [
        {"name": "Auth", "item": [token_req]},
        {"name": "Invoices", "item": [
            _req("List Invoices", "GET", "/api/invoices",
                 _list_params([_q("status", "approved", disabled=True),
                               _q("exported", "false", disabled=True)]),
                 tests=_capture_first_id("invoice_id")),
            _req("Get Invoice", "GET", "/api/invoices/{{invoice_id}}",
                 tests='pm.test("Invoice found", pm.response.code == 200)'),
            _req("Mark Invoice Exported", "PUT", "/api/invoices/{{invoice_id}}",
                 body='{\n  "exported": true\n}',
                 tests='pm.test("Updated", pm.response.code == 200)\n'
                       'if pm.response.code == 200:\n'
                       '    pm.test("exported flag set", pm.response.json().get("exported") is True)'),
        ]},
        {"name": "Purchase Orders", "item": [
            _req("List Purchase Orders", "GET", "/api/purchase_orders",
                 _list_params([_q("status", "issued", disabled=True),
                               _q("exported", "false", disabled=True)]),
                 tests=_capture_first_id("po_id")),
            _req("Get Purchase Order", "GET", "/api/purchase_orders/{{po_id}}",
                 tests='pm.test("PO found", pm.response.code == 200)'),
            _req("Mark PO Exported", "PUT", "/api/purchase_orders/{{po_id}}",
                 body='{\n  "exported": true\n}',
                 tests='pm.test("Updated", pm.response.code == 200)'),
        ]},
        {"name": "Suppliers", "item": [
            _req("List Suppliers", "GET", "/api/suppliers",
                 _list_params([_q("status", "active", disabled=True),
                               _q("fields", '["id","name","number","status"]', disabled=True,
                                  description="Coupa field filter: return only these fields")]),
                 tests=_capture_first_id("supplier_id")),
            _req("Get Supplier", "GET", "/api/suppliers/{{supplier_id}}",
                 tests='pm.test("Supplier found", pm.response.code == 200)'),
            _req("Create Supplier", "POST", "/api/suppliers",
                 body='{\n  "name": "Podman Test Supplier {{$timestamp}}",\n  "number": "POD-{{$timestamp}}",\n'
                      '  "status": "draft",\n  "po-method": "prompt"\n}',
                 tests='pm.test("Created", pm.response.code in (200, 201))\n'
                       'if pm.response.code in (200, 201):\n'
                       '    pm.environment.set("supplier_id", pm.response.json()["id"])'),
        ]},
        {"name": "Users", "item": [
            _req("List Active Users", "GET", "/api/users",
                 _list_params([_q("active", "true"), _q("login", "", disabled=True)]),
                 tests=_capture_first_id("user_id")),
            _req("Get User", "GET", "/api/users/{{user_id}}",
                 tests='pm.test("User found", pm.response.code == 200)'),
        ]},
        {"name": "Requisitions", "item": [
            _req("List Requisitions", "GET", "/api/requisitions",
                 _list_params([_q("status", "pending_approval", disabled=True)]),
                 tests=_capture_first_id("requisition_id")),
        ]},
        {"name": "Runner: Paginate Invoices", "item": [
            _req("Page Through Invoices", "GET", "/api/invoices",
                 [_q("limit", "{{page_limit}}"), _q("offset", "{{page_offset}}"), _q("order_by", "id"),
                  _q("return_object", "limited")],
                 pre=paging_pre, tests=paging_tests,
                 description="Run this folder in the Runner: it re-queues itself with "
                             "setNextRequest until a short page comes back (or max_pages)."),
        ]},
    ]

    return {
        "info": {"_postman_id": "6f7c1d7e-0c0a-4c55-9c2b-c0a9a0000001", "name": "Coupa Core API",
                 "schema": COLLECTION_SCHEMA,
                 "description": "Starter collection for the Coupa Core REST API. Pick a Coupa environment, "
                                "fill in coupa_base_url / coupa_client_id / coupa_client_secret / coupa_scope, "
                                "then Send any request. OAuth tokens are fetched and cached automatically."},
        "auth": oauth,
        "event": [{"listen": "test", "script": {"type": "text/x-python", "exec": [
            "# Runs after every request in this collection",
            'pm.test("Status code is 2xx", 200 <= pm.response.code < 300)',
            'if pm.response.code == 401:',
            '    print("401 from Coupa: check client credentials and that the OAuth client has the needed scopes")',
        ]}}],
        "variable": [{"key": "page_limit", "value": "50"}, {"key": "max_pages", "value": "10"}],
        "item": items,
    }


def build_coupa_environments() -> list:
    def env(name, base, env_id):
        e = new_environment(name, [
            {"key": "coupa_base_url", "value": base, "type": "default", "enabled": True},
            {"key": "coupa_client_id", "value": "", "type": "secret", "enabled": True},
            {"key": "coupa_client_secret", "value": "", "type": "secret", "enabled": True},
            {"key": "coupa_scope", "value": DEFAULT_SCOPES, "type": "default", "enabled": True},
            {"key": "since", "value": "2026-01-01T00:00:00Z", "type": "default", "enabled": True},
            {"key": "invoice_id", "value": "", "type": "default", "enabled": True},
            {"key": "po_id", "value": "", "type": "default", "enabled": True},
            {"key": "supplier_id", "value": "", "type": "default", "enabled": True},
            {"key": "user_id", "value": "", "type": "default", "enabled": True},
            {"key": "requisition_id", "value": "", "type": "default", "enabled": True},
        ])
        e["id"] = env_id
        return e
    return [env("Coupa - Sandbox", "https://yourcompany-test.coupahost.com",
                "6f7c1d7e-0c0a-4c55-9c2b-c0a9a00000e1"),
            env("Coupa - Production", "https://yourcompany.coupahost.com",
                "6f7c1d7e-0c0a-4c55-9c2b-c0a9a00000e2")]


_ = new_id  # re-exported for convenience
