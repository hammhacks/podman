"""
Podman core engine (no GUI code here).

* Data model  : Postman Collection v2.1 / Postman Environment JSON, used as-is,
                so import/export round-trips with Postman.
* Variables   : {{var}} resolution  global < collection < environment < data < local
* HTTP        : urllib (standard library only), proxies from environment honored
* Auth        : No Auth, Bearer, Basic, API Key, OAuth 2.0 client-credentials/password
                (tokens fetched and cached automatically - ideal for Coupa)
* Scripts     : Python pre-request / test scripts with a Postman-like `pm` object
* Runner      : iterations, data files (CSV/JSON), delays, setNextRequest, bail
"""
from __future__ import annotations

import base64
import copy
import csv
import gzip
import io
import json
import mimetypes
import os
import random
import re
import shutil
import ssl
import string
import threading
import time
import traceback
import uuid
import zlib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from xml.dom import minidom
from xml.sax.saxutils import escape as xml_escape

APP_NAME = "Podman"
APP_VERSION = "1.0.0"
COLLECTION_SCHEMA = "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"
LEGACY_APP_DIR = os.path.join(os.path.expanduser("~"), ".pythonman")     # before the rename to Podman


def _app_dir() -> str:
    """Workspace folder: PODMAN_HOME (or the older PYTHONMAN_HOME), else ~/.podman. The first time,
    an existing ~/.pythonman workspace is copied over (the old folder is left alone as a backup)."""
    env = os.environ.get("PODMAN_HOME") or os.environ.get("PYTHONMAN_HOME")
    if env:
        return env
    new = os.path.join(os.path.expanduser("~"), ".podman")
    if (not os.path.exists(os.path.join(new, "workspace.json"))
            and os.path.exists(os.path.join(LEGACY_APP_DIR, "workspace.json"))):
        try:
            shutil.copytree(LEGACY_APP_DIR, new, dirs_exist_ok=True)
        except OSError:
            return LEGACY_APP_DIR
    return new


APP_DIR = _app_dir()
WORKSPACE_FILE = os.path.join(APP_DIR, "workspace.json")
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
PY_SCRIPT_TYPES = ("text/x-python", "text/python", "python")
AUTH_TYPES = ["noauth", "bearer", "basic", "apikey", "oauth2"]
USER_AGENT = f"{APP_NAME}/{APP_VERSION}"


def new_id() -> str:
    return str(uuid.uuid4())


# --------------------------------------------------------------------------- key/value helpers
def is_on(entry: dict) -> bool:
    """Environments use "enabled", collections/headers/query use "disabled"."""
    if "enabled" in entry:
        return bool(entry["enabled"])
    return not entry.get("disabled", False)


def to_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return v if isinstance(v, str) else str(v)      # keeps Literal values marked as such


def kv_dict(entries) -> dict:
    out = {}
    for e in entries or []:
        if isinstance(e, dict) and e.get("key") not in (None, "") and is_on(e):
            out[str(e["key"])] = to_str(e.get("value"))
    return out


# --------------------------------------------------------------------------- model helpers
def new_collection(name: str) -> dict:
    return {"info": {"_postman_id": new_id(), "name": name, "schema": COLLECTION_SCHEMA},
            "item": [], "variable": []}


def new_folder(name: str) -> dict:
    return {"name": name, "item": []}


def new_request(name: str, method: str = "GET", url: str = "") -> dict:
    return {"name": name, "request": {"method": method, "header": [], "url": url_to_obj(url)}}


def new_environment(name: str, values=None) -> dict:
    return {"id": new_id(), "name": name, "values": values or [],
            "_postman_variable_scope": "environment"}


def is_request(item: dict) -> bool:
    return isinstance(item, dict) and "request" in item


def is_folder(item: dict) -> bool:
    return isinstance(item, dict) and "item" in item and "request" not in item


def flatten(items, parents=()):
    """Return [(request_item, (parent folders...)), ...] in run order."""
    out = []
    for it in items or []:
        if is_request(it):
            out.append((it, tuple(parents)))
        elif is_folder(it):
            out.extend(flatten(it["item"], tuple(parents) + (it,)))
    return out


def find_path(items, target, trail=()):
    """Parent folders of target (list), or None if target is not in items."""
    for it in items or []:
        if it is target:
            return list(trail)
        if is_folder(it):
            r = find_path(it["item"], target, trail + (it,))
            if r is not None:
                return r
    return None


def find_container(items, target):
    """The list that directly contains target."""
    for it in items or []:
        if it is target:
            return items
        if is_folder(it):
            r = find_container(it["item"], target)
            if r is not None:
                return r
    return None


def describe(node) -> str:
    d = node.get("description") if isinstance(node, dict) else None
    if isinstance(d, dict):
        return d.get("content", "") or ""
    return d or ""


# --------------------------------------------------------------------------- scripts in events
def _script_type(ev) -> str:
    return ((ev.get("script") or {}).get("type") or "text/javascript").lower()


def get_script(node: dict, listen: str, python: bool = True) -> str:
    chunks = []
    for ev in node.get("event") or []:
        if ev.get("listen") != listen:
            continue
        if (_script_type(ev) in PY_SCRIPT_TYPES) != python:
            continue
        ex = (ev.get("script") or {}).get("exec") or []
        chunks.append("\n".join(ex) if isinstance(ex, list) else str(ex))
    return "\n".join(c for c in chunks if c.strip())


def set_python_script(node: dict, listen: str, source: str) -> None:
    events = [ev for ev in node.get("event") or []
              if not (ev.get("listen") == listen and _script_type(ev) in PY_SCRIPT_TYPES)]
    if source and source.strip():
        events.append({"listen": listen,
                       "script": {"type": "text/x-python", "exec": source.rstrip("\n").split("\n")}})
    if events:
        node["event"] = events
    else:
        node.pop("event", None)


def js_scripts(node: dict) -> list:
    """[(listen, source)] for imported Postman JavaScript (kept, not executed)."""
    out = []
    for ev in node.get("event") or []:
        if _script_type(ev) not in PY_SCRIPT_TYPES:
            src = get_script({"event": [ev]}, ev.get("listen"), python=False)
            if src.strip():
                out.append((ev.get("listen"), src))
    return out


# Postman JavaScript isn't executed, but one very common pattern is applied natively: pre-request
# scripts that add headers, as Coupa's Postman collection does for every request:
#     pm.request.headers.add({ key: 'ACCEPT', value: pm.variables.get("ACCEPT")})
_JS_HEADER_RE = re.compile(
    r"""pm\.request\.headers\.(?:add|upsert)\(\s*\{\s*key\s*:\s*(['"`])(?P<key>[^'"`]+)\1\s*,\s*"""
    r"""value\s*:\s*(?P<val>.+?)\s*\}\s*\)""")
_JS_VAR_RE = re.compile(r"""^pm\.(?:variables|environment|collectionVariables|globals|iterationData)"""
                        r"""\.get\(\s*(['"`])(?P<name>[^'"`]+)\1\s*\)$""")
_JS_STR_RE = re.compile(r"""^(['"`])(?P<s>[^'"`]*)\1$""")


def js_header_adds(node: dict) -> list:
    """[(header, value_template)] from pm.request.headers.add/upsert lines in a node's JavaScript
    pre-request scripts. Values become {{var}} templates; anything more complex is skipped."""
    out = []
    for listen, src in js_scripts(node):
        if listen != "prerequest":
            continue
        for line in src.split("\n"):
            code = line.split("//", 1)[0]
            m = _JS_HEADER_RE.search(code)
            if not m:
                continue
            val = m.group("val").strip()
            v = _JS_VAR_RE.match(val)
            s = _JS_STR_RE.match(val)
            if v:
                out.append((m.group("key").strip(), "{{" + v.group("name") + "}}"))
            elif s:
                out.append((m.group("key").strip(), s.group("s")))
    return out


def script_headers(item, parents, collection) -> list:
    """Headers added by Postman JavaScript at collection -> folder -> request level. A header set at
    an inner level replaces one from an outer level (case-insensitive). [(key, template, where)]"""
    found = {}
    levels = [(collection or {}, "collection")] + [(p, f"folder '{p.get('name')}'") for p in parents]
    levels.append((item, "request"))
    for node, where in levels:
        for k, v in js_header_adds(node):
            found[k.lower()] = (k, v, where)
    return list(found.values())


def strip_python_scripts(obj):
    """Deep copy without Python events (for handing a collection back to Postman)."""
    obj = copy.deepcopy(obj)

    def walk(n):
        if isinstance(n, dict):
            if "event" in n:
                n["event"] = [e for e in n["event"] if _script_type(e) not in PY_SCRIPT_TYPES]
                if not n["event"]:
                    n.pop("event")
            for c in n.get("item") or []:
                walk(c)
    walk(obj)
    return obj


# --------------------------------------------------------------------------- URL helpers
_SCHEME_RE = re.compile(r"^([a-zA-Z][\w+.-]*)://")


def parse_query(qs: str) -> list:
    out = []
    for part in qs.split("&"):
        if part == "":
            continue
        if "=" in part:
            k, v = part.split("=", 1)
        else:
            k, v = part, None
        out.append({"key": k, "value": v})
    return out


def build_query(entries) -> str:
    parts = []
    for e in entries or []:
        if not is_on(e):
            continue
        k = to_str(e.get("key"))
        v = e.get("value")
        parts.append(k if v is None else f"{k}={to_str(v)}")
    return "&".join(parts)


def url_raw(url) -> str:
    if url is None:
        return ""
    if isinstance(url, str):
        return url
    if url.get("raw") is not None:
        return url["raw"]
    host = url.get("host") or ""
    host = ".".join(host) if isinstance(host, list) else host
    path = url.get("path") or ""
    if isinstance(path, list):
        path = "/".join(p if isinstance(p, str) else to_str(p.get("value")) for p in path)
    raw = (url["protocol"] + "://" if url.get("protocol") else "") + host
    if url.get("port"):
        raw += ":" + str(url["port"])
    if path:
        raw += "/" + path
    q = build_query(url.get("query"))
    return raw + ("?" + q if q else "")


_PATHVAR_RE = re.compile(r"^:([A-Za-z_][\w.\-]*)$")


def _split_path(raw: str):
    """(prefix incl. scheme://host[:port], path segments, rest incl. ?query#frag) of a raw URL."""
    raw = raw or ""
    m = _SCHEME_RE.match(raw)
    head = m.group(0) if m else ""
    body = raw[len(head):]
    cut = min([i for i in (body.find("?"), body.find("#")) if i >= 0] or [len(body)])
    base, rest = body[:cut], body[cut:]
    hostport, slash, path = base.partition("/")
    return head + hostport + slash, path.split("/") if slash else [], rest


def path_var_names(raw: str) -> list:
    """Names of Postman-style path variables (`/invoices/:id`) in a raw URL, in order, no duplicates."""
    out = []
    for seg in _split_path(raw)[1]:
        m = _PATHVAR_RE.match(seg)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def url_path_vars(url) -> list:
    """Path-variable entries [{key, value, description}] matching the `:names` in the URL."""
    stored = {}
    if isinstance(url, dict):
        for v in url.get("variable") or []:
            if isinstance(v, dict) and v.get("key") is not None:
                stored.setdefault(to_str(v["key"]), v)
    out = []
    for name in path_var_names(url_raw(url)):
        e = dict(stored.get(name) or {})
        e["key"] = name
        e.setdefault("value", "")
        out.append(e)
    return out


def merge_path_vars(raw: str, entries) -> list:
    """Path-variable list for `raw`, keeping values/descriptions from `entries` for names still present."""
    old = {to_str(e.get("key")): e for e in entries or [] if isinstance(e, dict)}
    return [dict(old.get(n) or {}, key=n, value=(old.get(n) or {}).get("value", "")) for n in path_var_names(raw)]


def apply_path_vars(raw: str, url) -> tuple:
    """Replace `:name` path segments with their values. Returns (url, names left without a value).
    Values may contain {{variables}}; they are resolved afterwards with the rest of the URL."""
    values = {e["key"]: to_str(e.get("value")) for e in url_path_vars(url)} if isinstance(url, dict) else {}
    head, segs, rest = _split_path(raw)
    empty = []
    for i, seg in enumerate(segs):
        m = _PATHVAR_RE.match(seg)
        if m:
            v = values.get(m.group(1), "")
            if v == "":
                empty.append(m.group(1))
            else:
                segs[i] = v if "{{" in v else urllib.parse.quote(v, safe="~!$&'()*+,;=:@%")
    return head + "/".join(segs) + rest, empty


def url_to_obj(raw: str, query=None, variables=None) -> dict:
    """Postman url object. `query` (with disabled entries) overrides the parsed query.
    `variables` are path-variable entries (for `:name` segments); only names in the path are kept."""
    raw = raw or ""
    obj = {"raw": raw}
    pv = merge_path_vars(raw, variables)
    if pv:
        obj["variable"] = pv
    rest = raw
    m = _SCHEME_RE.match(rest)
    if m:
        obj["protocol"] = m.group(1)
        rest = rest[m.end():]
    rest = rest.split("#", 1)[0]
    base, _, qs = rest.partition("?")
    hostport, _, path = base.partition("/")
    if hostport:
        host, sep, port = hostport.rpartition(":")
        if sep and port.isdigit():
            obj["host"], obj["port"] = host.split("."), port
        else:
            obj["host"] = hostport.split(".")
    if path:
        obj["path"] = path.split("/")
    q = query if query is not None else (parse_query(qs) if qs else [])
    if q:
        obj["query"] = q
    return obj


def url_query_entries(url) -> list:
    """Query entries incl. disabled ones (for the Params table)."""
    if isinstance(url, dict) and url.get("query") is not None:
        return copy.deepcopy(url["query"])
    raw = url_raw(url)
    return parse_query(raw.split("#", 1)[0].partition("?")[2])


def quote_url(url: str) -> str:
    return urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]{}|")


# --------------------------------------------------------------------------- variables
VAR_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def dynamic_var(name: str):
    n = name[1:]
    if n in ("guid", "randomUUID"):
        return str(uuid.uuid4())
    if n == "timestamp":
        return str(int(time.time()))
    if n == "isoTimestamp":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    if n == "randomInt":
        return str(random.randint(0, 1000))
    if n == "randomAlphaNumeric":
        return random.choice(string.ascii_lowercase + string.digits)
    if n == "randomEmail":
        return "user" + "".join(random.choices(string.digits, k=6)) + "@example.com"
    if n == "today":
        return datetime.now().strftime("%Y-%m-%d")
    return None


class Literal(str):
    """A variable value that came from data (a flow's response or file), not from the user's own setup.
    resolve() never expands {{...}} inside it, and escapes it for the place it goes into."""


class LiteralJson(Literal):
    """A Literal that is already JSON text (a whole object or list)."""


_HIDDEN_BRACE = "\ue000"         # stands in for "{" inside a Literal until resolving is finished


def _place(k, v, fmt, before):
    if fmt == "url" and before:         # not when the variable is the start of the URL ({{URL}}, a next-page link)
        if "?" not in before and v.strip() in ("", ".", ".."):
            raise ValueError(f"{{{{{k}}}}} is empty, and the URL needs it to point at the right record")
        v = urllib.parse.quote(v, safe="")
    elif fmt == "json" and not isinstance(v, LiteralJson):
        v = json.dumps(str(v), ensure_ascii=False)[1:-1]
    elif fmt == "xml":
        v = xml_escape(v, {'"': "&quot;"})
    return v.replace("{", _HIDDEN_BRACE)


def resolve(text, scope: dict, _depth: int = 0, fmt: str = None):
    """Fill in {{variables}}. fmt (url, json or xml) says how to escape Literal values."""
    if not isinstance(text, str) or "{{" not in text:
        return text
    strict = getattr(scope, "strict", False)

    def rep(m):
        k = m.group(1)
        if k.startswith("$"):
            v = dynamic_var(k)
            return m.group(0) if v is None else v
        if k not in scope:
            if strict:
                raise ValueError(f"{{{{{k}}}}} has no value")
            return m.group(0)
        v = scope[k]
        return _place(k, v, fmt, text[:m.start()]) if isinstance(v, Literal) else v

    out = VAR_RE.sub(rep, text)
    if out != text and "{{" in out and _depth < 8:
        out = resolve(out, scope, _depth + 1, fmt)
    return out if _depth else out.replace(_HIDDEN_BRACE, "{")


def unresolved(text) -> list:
    return [m.group(1) for m in VAR_RE.finditer(text or "") if not m.group(1).startswith("$")]


class VarStore:
    """pm.environment / pm.globals / pm.collectionVariables, backed by the real list."""

    def __init__(self, values: list, style: str = "enabled"):
        self.values = values
        self.style = style

    def get(self, key, default=None):
        for v in self.values:
            if v.get("key") == key and is_on(v):
                return SECRET_MASK if is_secret(v) else v.get("value")
        return default

    def has(self, key) -> bool:
        return any(v.get("key") == key and is_on(v) for v in self.values)

    def _guard(self, key):
        for v in self.values:
            if v.get("key") == key and is_secret(v):
                raise SecretError(f"'{key}' is a protected variable; scripts can't change or remove it.")

    def set(self, key, value):
        value = "" if value is None else (value if isinstance(value, str) else to_str(value))
        self._guard(key)
        for v in self.values:
            if v.get("key") == key:
                v["value"] = value
                if self.style == "enabled":
                    v["enabled"] = True
                else:
                    v.pop("disabled", None)
                return
        entry = {"key": key, "value": value}
        if self.style == "enabled":
            entry.update(type="default", enabled=True)
        self.values.append(entry)

    def unset(self, key):
        self._guard(key)
        self.values[:] = [v for v in self.values if v.get("key") != key]

    def clear(self):
        self.values[:] = [v for v in self.values if is_secret(v)]

    def toObject(self) -> dict:
        d = kv_dict(self.values)
        for v in self.values:
            if is_secret(v) and v.get("key") in d:
                d[v["key"]] = SECRET_MASK
        return d

    to_dict = toObject

    def __getitem__(self, key):
        return self.get(key)

    def __setitem__(self, key, value):
        self.set(key, value)

    def __contains__(self, key):
        return self.has(key)


# --------------------------------------------------------------------------- protected secrets
# A hash is one-way, but Coupa needs the real client_secret, so protected values are *encrypted*
# with Windows DPAPI (tied to the current Windows user on this computer). On disk only the
# encrypted blob is stored; the plain value is never shown, exported or given to scripts, and it
# may only be sent to the hosts bound to it when it was entered (the hosts are inside the blob,
# so editing the JSON can't widen them - DPAPI also detects tampering).
SECRET_MASK = "••••••••"
# The storage names below date from when the app was called Pythonman. They are part of the stored
# data (and the DPAPI entropy is needed to decrypt it), so they must stay as they are.
PROTECTED_KEY = "pythonman_protected"      # base64 DPAPI blob of {"v": value, "hosts": [...]}
HOSTS_KEY = "pythonman_hosts"              # display copy of the bound hosts (not trusted)
SENSITIVE_KEY_RE = re.compile(r"(client_?id|client_?secret|secret|password|passwd|api_?key|access_?token)$",
                              re.I)
_ENTROPY = b"Pythonman protected variable v1"


class SecretError(Exception):
    pass


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [ctypes.POINTER(_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_BLOB),
                                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_BLOB)]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.POINTER(_BLOB),
                                            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(_BLOB)]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _mkblob(data: bytes):
        buf = ctypes.create_string_buffer(data, len(data))
        return _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _dpapi(data: bytes, protect: bool) -> bytes:
        src, _keep1 = _mkblob(data)
        ent, _keep2 = _mkblob(_ENTROPY)
        out = _BLOB()
        if protect:
            ok = _crypt32.CryptProtectData(ctypes.byref(src), "Pythonman", ctypes.byref(ent), None, None,
                                           0x1, ctypes.byref(out))
        else:
            ok = _crypt32.CryptUnprotectData(ctypes.byref(src), None, ctypes.byref(ent), None, None,
                                             0x1, ctypes.byref(out))
        if not ok:
            raise SecretError(f"Windows could not {'encrypt' if protect else 'decrypt'} the value "
                              f"(error {ctypes.get_last_error()}).")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))
else:
    def _dpapi(data: bytes, protect: bool) -> bytes:
        raise SecretError("Protected variables need Windows (DPAPI).")


def is_secret(entry) -> bool:
    return isinstance(entry, dict) and entry.get("type") == "secret"


def is_protected(entry) -> bool:
    return is_secret(entry) and bool(entry.get(PROTECTED_KEY))


def normalize_hosts(hosts) -> list:
    items = re.split(r"[,;\s]+", hosts) if isinstance(hosts, str) else list(hosts or [])
    out = []
    for h in items:
        h = (h or "").strip().lower()
        if not h:
            continue
        if "://" in h or "/" in h:
            h = urllib.parse.urlsplit(h if "://" in h else "https://" + h).hostname or ""
        h = h.rstrip(".")
        if h and h not in out:
            out.append(h)
    return out


def host_allowed(host: str, patterns) -> bool:
    host = (host or "").lower().rstrip(".")
    for p in patterns or []:
        if p.startswith("*."):
            if host == p[2:] or host.endswith(p[1:]):
                return True
        elif host == p:
            return True
    return False


def protect_secret(value: str, hosts) -> str:
    payload = json.dumps({"v": value, "hosts": normalize_hosts(hosts)}).encode("utf-8")
    return base64.b64encode(_dpapi(payload, True)).decode("ascii")


def _unprotect(entry):
    try:
        d = json.loads(_dpapi(base64.b64decode(entry[PROTECTED_KEY]), False).decode("utf-8"))
    except SecretError:
        raise
    except Exception as e:
        raise SecretError(f"protected value is damaged ({e})")
    return d.get("v"), normalize_hosts(d.get("hosts"))


def set_protected(entry: dict, value: str, hosts) -> dict:
    """Encrypt value into entry (in place). The entry's plain 'value' is blanked."""
    hosts = normalize_hosts(hosts)
    entry[PROTECTED_KEY] = protect_secret(value, hosts)
    entry[HOSTS_KEY] = hosts
    entry["type"] = "secret"
    entry["value"] = ""
    return entry


def set_secret(values: list, key: str, value: str, hosts) -> dict:
    for e in values:
        if e.get("key") == key:
            break
    else:
        e = {"key": key, "enabled": True}
        values.append(e)
    return set_protected(e, value, hosts)


def default_secret_hosts(values) -> list:
    """Hosts of URL / token_url / *base_url / *_host variables: the default binding for new secrets."""
    hosts = []
    for e in values or []:
        k = to_str(e.get("key")).lower()
        if k in ("url", "token_url") or k.endswith("base_url") or k.endswith("_host") or k == "host":
            v = to_str(e.get("value")).strip()
            if v and "{{" not in v:
                hosts.extend(normalize_hosts([v]))
    return normalize_hosts(hosts)


def protect_plaintext(values, default_hosts=None) -> int:
    """Encrypt every secret (or secret-looking: client_id, client_secret, password, api_key) variable
    that still holds plain text. Returns how many were encrypted."""
    n = 0
    hosts = default_hosts if default_hosts is not None else default_secret_hosts(values)
    for e in values or []:
        if not isinstance(e, dict):
            continue
        sensitive = is_secret(e) or bool(SENSITIVE_KEY_RE.search(to_str(e.get("key"))))
        if not sensitive:
            continue
        val = e.get("value")
        if val not in (None, "") and val != SECRET_MASK:
            set_protected(e, to_str(val), hosts)
            n += 1
        else:
            e["type"] = "secret"
            e["value"] = ""
    return n


def sanitize_values(values) -> list:
    """Copy of a variable list with every protected/secret value removed (for exports)."""
    out = []
    for e in values or []:
        c = dict(e)
        if is_secret(c) or c.get(PROTECTED_KEY) or SENSITIVE_KEY_RE.search(to_str(c.get("key"))):
            c.pop(PROTECTED_KEY, None)
            c.pop(HOSTS_KEY, None)
            c["type"], c["value"] = "secret", ""
        out.append(c)
    return out


class SecretScope(dict):
    """Variable scope holding real secret values. Records which secrets get resolved so they can
    be checked against their allowed hosts before anything is sent."""
    strict = False                        # True: resolve() raises on a variable without a value

    def __init__(self, data, secrets):
        super().__init__(data)
        self.secrets = secrets            # key -> (value or None, hosts list or None)
        self.used = set()
        self.touched = set()

    def __getitem__(self, k):
        if k in self.secrets:
            self.used.add(k)
            self.touched.add(k)
        return dict.__getitem__(self, k)

    def guard(self, url: str, purpose: str):
        if not self.used:
            return
        used, self.used = sorted(self.used), set()
        host = (urllib.parse.urlsplit(url if _SCHEME_RE.match(url or "") else "https://" + (url or "")).hostname
                or "").lower()
        for k in used:
            val, hosts = self.secrets[k]
            if val is None:
                raise SecretError(f"Protected variable '{k}' can't be decrypted by this Windows account on this "
                                  "computer. Re-enter it under Environments.")
            if hosts is None:            # plain value from a file the user supplied (CLI)
                continue
            if not hosts:
                raise SecretError(f"Protected variable '{k}' has no allowed host. Re-enter it under Environments "
                                  "and list the host(s) it may be sent to.")
            if not host_allowed(host, hosts):
                raise SecretError(f"Blocked: protected variable '{k}' may only be sent to {', '.join(hosts)}, "
                                  f"but this {purpose} goes to '{host or '?'}'.")

    def secret_values(self) -> list:
        return [self.secrets[k][0] for k in self.touched if self.secrets[k][0]]


# --------------------------------------------------------------------------- HTTP
class HeaderList(list):
    """List of (name, value) tuples with case-insensitive .get()."""

    def get(self, name, default=None):
        n = name.lower()
        for k, v in self:
            if k.lower() == n:
                return v
        return default

    def has(self, name) -> bool:
        return self.get(name) is not None

    def to_dict(self) -> dict:
        return {k: v for k, v in self}


class Response:
    def __init__(self, code, reason, headers, body: bytes, elapsed_ms: float, url: str):
        self.code = code
        self.reason = reason or ""
        self.status = self.reason           # Postman: pm.response.status == "OK"
        self.headers = HeaderList(headers)
        self.body = body or b""
        self.elapsed_ms = elapsed_ms
        self.responseTime = elapsed_ms
        self.url = url
        self._text = None

    @property
    def content_type(self) -> str:
        return self.headers.get("Content-Type", "") or ""

    @property
    def size(self) -> int:
        return len(self.body)

    @property
    def text(self) -> str:
        if self._text is None:
            m = re.search(r"charset=([\w\-]+)", self.content_type, re.I)
            enc = m.group(1) if m else "utf-8"
            try:
                self._text = self.body.decode(enc, errors="replace")
            except LookupError:
                self._text = self.body.decode("utf-8", errors="replace")
        return self._text

    def json(self):
        return json.loads(self.text)

    def header(self, name, default=None):
        return self.headers.get(name, default)

    def __repr__(self):
        return f"<Response {self.code} {self.reason} {self.size}B {self.elapsed_ms:.0f}ms>"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None          # return the 3xx as-is instead of following it


def send_http(method, url, headers, body=None, timeout=30.0, verify_ssl=True, follow_redirects=True) -> Response:
    url = quote_url(url.strip())
    if not _SCHEME_RE.match(url):
        url = "https://" + url
    ctx = ssl.create_default_context()
    if not verify_ssl:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    handlers = [urllib.request.HTTPSHandler(context=ctx)]
    if not follow_redirects:              # a redirect could carry protected values to another host
        handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=body, method=method.upper())
    for k, v in headers:
        req.add_header(k, v)
    t0 = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout) as r:
            data, code, reason = r.read(), r.status, r.reason
            hdrs, final = list(r.headers.items()), r.geturl()
    except urllib.error.HTTPError as e:
        data = e.read() if e.fp else b""
        code, reason = e.code, e.reason
        hdrs, final = (list(e.headers.items()) if e.headers else []), url
    elapsed = (time.perf_counter() - t0) * 1000
    enc = (HeaderList(hdrs).get("Content-Encoding") or "").lower()
    try:
        if enc == "gzip":
            data = gzip.decompress(data)
        elif enc == "deflate":
            data = zlib.decompress(data)
    except Exception:
        pass
    return Response(code, reason, hdrs, data, elapsed, final)


# --------------------------------------------------------------------------- auth
class AuthError(Exception):
    pass


_token_cache: dict = {}
_token_lock = threading.Lock()


def auth_params(auth) -> dict:
    if not auth or not auth.get("type"):
        return {}
    params = auth.get(auth["type"]) or []
    if isinstance(params, dict):
        return dict(params)
    return {p.get("key"): p.get("value") for p in params if isinstance(p, dict)}


def make_auth(atype: str, params: dict) -> dict:
    if atype == "noauth":
        return {"type": "noauth"}
    return {"type": atype,
            atype: [{"key": k, "value": v, "type": "string"} for k, v in params.items()]}


def effective_auth(item, parents, collection):
    """(auth, owner_name) - walks request -> folders -> collection, like Postman."""
    chain = [(item.get("request") or {}, item.get("name", "request"))]
    chain += [(p, p.get("name", "folder")) for p in reversed(list(parents))]
    chain.append((collection or {}, (collection or {}).get("info", {}).get("name", "collection")))
    for node, name in chain:
        a = node.get("auth")
        if a and a.get("type") and a.get("type") != "inherit":
            return a, name
    return None, None


def clear_token_cache():
    with _token_lock:
        _token_cache.clear()


def fetch_oauth2_token(p: dict, verify_ssl=True, timeout=30.0, force=False, log=None):
    """p: resolved oauth2 params. Returns (access_token, expires_at_epoch)."""
    url = (p.get("accessTokenUrl") or "").strip()
    cid = to_str(p.get("clientId"))
    secret = to_str(p.get("clientSecret"))
    scope = to_str(p.get("scope")).strip()
    grant = to_str(p.get("grant_type")) or "client_credentials"
    if not url:
        raise AuthError("OAuth 2.0: Access Token URL is empty.")
    missing = unresolved(url) + unresolved(cid) + unresolved(secret) + unresolved(scope)
    if missing:
        raise AuthError("OAuth 2.0: unresolved variable(s) " + ", ".join(sorted(set(missing)))
                        + " - pick the right environment or define them.")
    key = (url, cid, scope, grant)
    with _token_lock:
        cached = _token_cache.get(key)
    if cached and not force and cached[1] > time.time() + 60:
        return cached
    form = {"grant_type": grant}
    if scope:
        form["scope"] = scope
    if grant == "password":
        form["username"] = to_str(p.get("username"))
        form["password"] = to_str(p.get("password"))
    headers = [("Content-Type", "application/x-www-form-urlencoded"), ("Accept", "application/json"),
               ("User-Agent", USER_AGENT)]
    if (p.get("client_authentication") or "header") == "body":
        form["client_id"] = cid
        form["client_secret"] = secret
    else:
        headers.append(("Authorization", "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()))
    if log:
        log(f"[auth] Requesting OAuth 2.0 token from {url} (scope: {scope or '-'})")
    resp = send_http("POST", url, headers, urllib.parse.urlencode(form).encode(), timeout, verify_ssl,
                     follow_redirects=False)
    if resp.code != 200:
        raise AuthError(f"OAuth 2.0 token request failed: HTTP {resp.code} {resp.reason}\n{resp.text[:1500]}")
    try:
        data = resp.json()
    except ValueError:
        raise AuthError("OAuth 2.0 token endpoint did not return JSON:\n" + resp.text[:1500])
    tok = data.get("access_token")
    if not tok:
        raise AuthError("OAuth 2.0 response had no access_token:\n" + resp.text[:1500])
    exp = time.time() + float(data.get("expires_in") or 3600)
    with _token_lock:
        _token_cache[key] = (tok, exp)
    if log:
        log(f"[auth] Token received, expires in {int(exp - time.time())}s")
    return tok, exp


# ---- Coupa-style environment tokens -------------------------------------------------------------
# Coupa's Postman collection keeps the token in the environment: URL, token_url, client_id,
# client_secret, scope, access_token and token_life_time. Requests send "Bearer {{access_token}}".
# Postman refreshes it with a JavaScript pre-request script; Podman does the same natively.
ENV_TOKEN_KEYS = ("token_url", "client_id", "client_secret")
COUPA_TOKEN_RENEW_S = 20 * 60 * 60
_ACCESS_TOKEN_RE = re.compile(r"\{\{\s*access_token\s*\}\}")


def _env_entry(values, key):
    for e in values or []:
        if isinstance(e, dict) and e.get("key") == key and is_on(e):
            return e
    return None


def env_token_capable(environment) -> bool:
    vals = (environment or {}).get("values") or []
    return all(_env_entry(vals, k) is not None for k in ENV_TOKEN_KEYS)


def parse_token_life_time(value):
    """Expiry (epoch seconds) from a token_life_time value, or None if unknown.
    Podman writes epoch milliseconds; epoch seconds and ISO-8601 times are accepted too."""
    s = to_str(value).strip()
    if not s:
        return None
    try:
        n = float(s)
        if n > 1e11:
            return n / 1000.0
        if n > 1e9:
            return n
        return None                  # a bare duration: no start time, so treat as unknown
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def uses_access_token(item, parents, collection) -> bool:
    r = item.get("request") or {}
    auth, _ = effective_auth(item, parents, collection)
    blob = json.dumps([r.get("url"), r.get("header"), r.get("body"), auth], default=str)
    return bool(_ACCESS_TOKEN_RE.search(blob))


def ensure_env_token(ctx, force=False) -> bool:
    """Make sure the environment's access_token is present and not about to expire, fetching a new
    one from token_url if needed. Stores access_token (encrypted, bound to the token_url/URL hosts)
    and token_life_time (expiry, epoch ms). Returns True if a new token was fetched."""
    env = ctx.environment
    if not env_token_capable(env):
        return False
    vals = env["values"]
    tok_e = _env_entry(vals, "access_token")
    have = tok_e is not None and (tok_e.get(PROTECTED_KEY) or to_str(tok_e.get("value")))
    exp = parse_token_life_time((_env_entry(vals, "token_life_time") or {}).get("value"))
    if have and exp and exp > time.time() + 60 and not force:
        return False
    scope = ctx.scope(real=True)
    p = {"accessTokenUrl": resolve(to_str(_env_entry(vals, "token_url").get("value")), scope).strip(),
         "clientId": resolve("{{client_id}}", scope), "clientSecret": resolve("{{client_secret}}", scope),
         # Coupa's script turns commas into spaces: "core.invoice.read,core.user.read" works too
         "scope": " ".join(resolve(to_str((_env_entry(vals, "scope") or {}).get("value")), scope)
                           .replace(",", " ").split()),
         "grant_type": "client_credentials", "client_authentication": "body"}
    if not p["accessTokenUrl"]:
        raise AuthError("token_url is empty - set it in the environment (e.g. https://<instance>/oauth2/token).")
    if isinstance(scope, SecretScope):
        scope.guard(p["accessTokenUrl"], "OAuth token request")
    tok, exp = fetch_oauth2_token(p, ctx.settings.get("verify_ssl", True), ctx.settings.get("timeout", 30),
                                  force=force, log=ctx.log)
    hosts = normalize_hosts([p["accessTokenUrl"]] + default_secret_hosts(vals))
    try:
        set_secret(vals, "access_token", tok, hosts)
    except SecretError:                       # no DPAPI (not Windows): keep it as a plain secret
        e = _env_entry(vals, "access_token") or {"key": "access_token", "enabled": True}
        if e not in vals:
            vals.append(e)
        e.update(value=tok, type="secret")
    # like Coupa's Postman script: renew after 20 hours (tokens last 24), stored as epoch milliseconds
    life = min(exp, time.time() + COUPA_TOKEN_RENEW_S)
    VarStore(vals).set("token_life_time", str(int(life * 1000)))
    ctx.log(f"[auth] Saved access_token and token_life_time to environment '{env.get('name')}'")
    return True


def resolved_auth_params(auth, scope) -> dict:
    return {k: (resolve(v, scope) if isinstance(v, str) else v) for k, v in auth_params(auth).items()}


def fetch_token_for(raw_params: dict, ctx, force=True):
    """'Get New Access Token' button: resolve OAuth params (incl. protected values), enforce the
    host binding, and fetch a token. Returns (token, expires_at)."""
    scope = ctx.scope(real=True)
    p = {k: (resolve(v, scope) if isinstance(v, str) else v) for k, v in raw_params.items()}
    if p.get("accessTokenUrl"):
        scope.guard(p["accessTokenUrl"], "OAuth token request")
    return fetch_oauth2_token(p, ctx.settings.get("verify_ssl", True), ctx.settings.get("timeout", 30), force=force)


def apply_auth(auth, scope, headers: list, query_add: list, settings: dict, log=None):
    if not auth:
        return
    t = auth.get("type")
    p = resolved_auth_params(auth, scope)
    if t == "noauth":
        return
    if t == "bearer":
        headers.append(("Authorization", f"Bearer {to_str(p.get('token'))}"))
    elif t == "basic":
        cred = f"{to_str(p.get('username'))}:{to_str(p.get('password'))}"
        headers.append(("Authorization", "Basic " + base64.b64encode(cred.encode()).decode()))
    elif t == "apikey":
        k, v = to_str(p.get("key")), to_str(p.get("value"))
        if (p.get("in") or "header") == "query":
            query_add.append((k, v))
        else:
            headers.append((k, v))
    elif t == "oauth2":
        token = None
        if p.get("accessTokenUrl") and isinstance(scope, SecretScope):
            # client id/secret go to the token endpoint, so that is the host they must be bound to
            scope.guard(p["accessTokenUrl"], "OAuth token request")
        if p.get("accessTokenUrl") and settings.get("_no_token_fetch"):
            key = (p.get("accessTokenUrl", "").strip(), to_str(p.get("clientId")), to_str(p.get("scope")).strip(),
                   to_str(p.get("grant_type")) or "client_credentials")
            with _token_lock:
                cached = _token_cache.get(key)
            token = cached[0] if cached and cached[1] > time.time() else "<ACCESS_TOKEN>"
        elif p.get("accessTokenUrl"):
            token, _ = fetch_oauth2_token(p, settings.get("verify_ssl", True),
                                          settings.get("timeout", 30), log=log)
        elif p.get("accessToken"):
            token = to_str(p["accessToken"])
        if not token:
            raise AuthError("OAuth 2.0: no Access Token URL and no access token configured.")
        if (p.get("addTokenTo") or "header") == "queryParams":
            query_add.append(("access_token", token))
        else:
            prefix = to_str(p.get("headerPrefix")) if p.get("headerPrefix") is not None else "Bearer"
            headers.append(("Authorization", f"{prefix} {token}".strip()))
    else:
        if log:
            log(f"[auth] Auth type '{t}' is not supported by Podman; request sent without it.")


# --------------------------------------------------------------------------- bodies
RAW_CONTENT_TYPES = {"json": "application/json", "xml": "application/xml", "text": "text/plain",
                     "html": "text/html", "javascript": "application/javascript"}


def build_multipart(fields):
    boundary = "----PodmanBoundary" + uuid.uuid4().hex
    buf = io.BytesIO()
    for name, val in fields:
        buf.write(f"--{boundary}\r\n".encode())
        if isinstance(val, tuple):
            fn, data, ct = val
            buf.write(f'Content-Disposition: form-data; name="{name}"; filename="{fn}"\r\n'
                      f"Content-Type: {ct}\r\n\r\n".encode())
            buf.write(data)
        else:
            buf.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
            buf.write(val.encode("utf-8"))
        buf.write(b"\r\n")
    buf.write(f"--{boundary}--\r\n".encode())
    return buf.getvalue(), f"multipart/form-data; boundary={boundary}"


def build_body(body, scope):
    """Returns (bytes|None, default_content_type|None, display_text)."""
    if not body or not body.get("mode") or body.get("disabled"):
        return None, None, ""
    mode = body["mode"]
    if mode == "raw":
        raw = body.get("raw") or ""
        lang = (((body.get("options") or {}).get("raw") or {}).get("language")) or "text"
        start = raw.lstrip()[:1]
        fmt = lang if lang in ("json", "xml") else "json" if start in ("{", "[") else "xml" if start == "<" else None
        text = resolve(raw, scope, fmt=fmt)
        if text == "":
            return None, None, ""
        return text.encode("utf-8"), RAW_CONTENT_TYPES.get(lang, "text/plain"), text
    if mode == "urlencoded":
        pairs = [(resolve(to_str(e.get("key")), scope), resolve(to_str(e.get("value")), scope))
                 for e in body.get("urlencoded") or [] if is_on(e)]
        text = urllib.parse.urlencode(pairs)
        return text.encode(), "application/x-www-form-urlencoded", text
    if mode == "formdata":
        fields, shown = [], []
        for e in body.get("formdata") or []:
            if not is_on(e):
                continue
            k = resolve(to_str(e.get("key")), scope)
            if e.get("type") == "file":
                src = e.get("src")
                src = src[0] if isinstance(src, list) and src else src
                src = resolve(to_str(src), scope)
                if not src or not os.path.isfile(src):
                    raise ValueError(f"form-data file for '{k}' not found: {src!r}")
                with open(src, "rb") as fh:
                    data = fh.read()
                ct = mimetypes.guess_type(src)[0] or "application/octet-stream"
                fields.append((k, (os.path.basename(src), data, ct)))
                shown.append(f"{k}=@{src}")
            else:
                v = resolve(to_str(e.get("value")), scope)
                fields.append((k, v))
                shown.append(f"{k}={v}")
        data, ct = build_multipart(fields)
        return data, ct, "multipart/form-data\n" + "\n".join(shown)
    if mode == "file":
        src = resolve(to_str((body.get("file") or {}).get("src")), scope)
        if not src or not os.path.isfile(src):
            raise ValueError(f"binary body file not found: {src!r}")
        with open(src, "rb") as fh:
            return fh.read(), mimetypes.guess_type(src)[0] or "application/octet-stream", f"<file {src}>"
    if mode == "graphql":
        g = body.get("graphql") or {}
        variables = resolve(g.get("variables") or "", scope, fmt="json")
        try:
            variables = json.loads(variables) if variables.strip() else {}
        except ValueError:
            pass
        text = json.dumps({"query": resolve(g.get("query") or "", scope), "variables": variables})
        return text.encode(), "application/json", text
    return None, None, ""


# --------------------------------------------------------------------------- execution context
_UNSET = object()


class RunContext:
    def __init__(self, collection, environment=None, globals_list=None, data=None, settings=None,
                 iteration=0, iteration_count=1):
        self.collection = collection or new_collection("(none)")
        self.environment = environment
        self.globals = globals_list if globals_list is not None else []
        self.data = data or {}
        self.settings = {"timeout": 30.0, "verify_ssl": True}
        self.settings.update(settings or {})
        self.iteration = iteration
        self.iteration_count = iteration_count
        self.locals = {}
        self.next_request = _UNSET
        self.skip = False
        self.extra_headers = []
        self.console = []
        self._scratch_env = []

    def scope(self, real=False) -> dict:
        """Variables for {{...}} resolution. Protected values appear as SECRET_MASK unless real=True,
        which only the request builder uses (it returns a SecretScope that enforces host binding)."""
        d, secret_src = {}, {}
        coll_vars = self.collection.get("variable") or []
        env_vals = (self.environment.get("values") or []) if self.environment is not None else []
        for layer in (self.globals, coll_vars, env_vals):
            for e in layer or []:
                if isinstance(e, dict) and e.get("key") not in (None, "") and is_on(e):
                    k = str(e["key"])
                    d[k] = to_str(e.get("value"))
                    secret_src[k] = e if (is_secret(e) and layer is not coll_vars) else None
        overrides = {str(k): to_str(v) for k, v in self.data.items()}
        overrides.update({str(k): to_str(v) for k, v in self.locals.items()})
        for k in overrides:
            secret_src.pop(k, None)
        secrets = {}
        for k, e in secret_src.items():
            if e is None:
                continue
            if not real:
                d[k] = SECRET_MASK
                continue
            if e.get(PROTECTED_KEY):
                try:
                    v, hosts = _unprotect(e)
                except SecretError:
                    v, hosts = None, []
            else:
                v, hosts = to_str(e.get("value")), None      # plain secret from a user-supplied file
                if not v:
                    continue
            secrets[k] = (v, hosts)
            d[k] = v or ""
        d.update(overrides)
        return SecretScope(d, secrets) if real else d

    def log(self, msg):
        self.console.append(str(msg))


class _Execution:
    def __init__(self, ctx):
        self._ctx = ctx

    def setNextRequest(self, name):
        self._ctx.next_request = name

    def skipRequest(self):
        self._ctx.skip = True


class _Variables:
    def __init__(self, ctx):
        self._ctx = ctx

    def get(self, key, default=None):
        return self._ctx.scope().get(key, default)

    def set(self, key, value):
        self._ctx.locals[key] = value

    def has(self, key):
        return key in self._ctx.scope()

    def replaceIn(self, text):
        return resolve(text, self._ctx.scope())

    def toObject(self):
        return self._ctx.scope()


class _RequestInfo:
    def __init__(self, ctx, item):
        r = item.get("request") or {}
        self._ctx = ctx
        self.name = item.get("name")
        self.method = r.get("method", "GET")
        self.url = url_raw(r.get("url"))
        self.headers = HeaderList((h.get("key"), h.get("value")) for h in r.get("header") or [] if is_on(h))

    def addHeader(self, key, value):
        self._ctx.extra_headers.append((key, to_str(value)))

    add_header = addHeader


class PM:
    """The `pm` object available inside Python scripts (mirrors Postman's API)."""

    def __init__(self, ctx: RunContext, item: dict):
        self._ctx = ctx
        env_vals = ctx.environment["values"] if ctx.environment is not None else ctx._scratch_env
        if ctx.environment is not None:
            ctx.environment.setdefault("values", [])
            env_vals = ctx.environment["values"]
        ctx.collection.setdefault("variable", [])
        self.environment = VarStore(env_vals, "enabled")
        self.globals = VarStore(ctx.globals, "enabled")
        self.collectionVariables = VarStore(ctx.collection["variable"], "disabled")
        self.variables = _Variables(ctx)
        self.iterationData = VarStore([{"key": k, "value": v} for k, v in ctx.data.items()], "disabled")
        self.execution = _Execution(ctx)
        self.request = _RequestInfo(ctx, item)
        self.response = None
        self.tests = []
        self.info = {"requestName": item.get("name"), "iteration": ctx.iteration,
                     "iterationCount": ctx.iteration_count}

    # Postman compatibility shims
    def setNextRequest(self, name):
        self._ctx.next_request = name

    def test(self, name, fn=None):
        """pm.test("name", bool)  |  pm.test("name", func)  |  @pm.test("name") decorator."""
        if fn is None:
            def deco(f):
                self.test(name, f)
                return f
            return deco
        if callable(fn):
            try:
                r = fn()
                ok = True if r is None else bool(r)
                self.tests.append((name, ok, "" if ok else "returned False"))
            except AssertionError as e:
                self.tests.append((name, False, str(e) or "assertion failed"))
            except Exception as e:
                self.tests.append((name, False, f"{type(e).__name__}: {e}"))
        else:
            self.tests.append((name, bool(fn), "" if fn else "condition was False"))

    def sendRequest(self, method, url, headers=None, body=None):
        """Synchronous helper request from inside a script. Returns a Response."""
        scope = self._ctx.scope()
        hdrs = [(resolve(k, scope), resolve(to_str(v), scope)) for k, v in (headers or {}).items()]
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
            if not any(k.lower() == "content-type" for k, _ in hdrs):
                hdrs.append(("Content-Type", "application/json"))
        data = resolve(body, scope).encode() if isinstance(body, str) else body
        return send_http(method, resolve(url, scope), hdrs, data,
                         self._ctx.settings["timeout"], self._ctx.settings["verify_ssl"])


def run_script(source: str, pm: PM, ctx: RunContext, label: str):
    def _print(*args, sep=" ", end="", **_):
        ctx.log(sep.join(str(a) for a in args) + (end if end != "\n" else ""))
    g = {"pm": pm, "json": json, "re": re, "time": time, "datetime": datetime,
         "print": _print, "__name__": "__podman_script__"}
    try:
        exec(compile(source, f"<{label}>", "exec"), g)
    except Exception as e:
        tb = traceback.format_exc(limit=3).strip().splitlines()
        ctx.log(f"[script error] {label}: {type(e).__name__}: {e}")
        for line in tb[-3:]:
            ctx.log("    " + line)
        pm.tests.append((f"Script error in {label}", False, f"{type(e).__name__}: {e}"))


# --------------------------------------------------------------------------- execute
class Result:
    def __init__(self, name):
        self.name = name
        self.method = ""
        self.url = ""
        self.request = None          # prepared request dict
        self.response = None         # Response
        self.tests = []              # [(name, passed, message)]
        self.error = None
        self.console = []
        self.skipped = False
        self.iteration = 0

    @property
    def passed(self) -> bool:
        return not self.error and all(t[1] for t in self.tests)

    def to_dict(self, include_body=True) -> dict:
        d = {"name": self.name, "iteration": self.iteration, "method": self.method, "url": self.url,
             "skipped": self.skipped, "error": self.error,
             "tests": [{"name": n, "passed": p, "message": m} for n, p, m in self.tests],
             "console": self.console}
        if self.response is not None:
            d["response"] = {"code": self.response.code, "status": self.response.reason,
                             "time_ms": round(self.response.elapsed_ms, 1), "size": self.response.size,
                             "headers": list(self.response.headers)}
            if include_body:
                d["response"]["body"] = self.response.text
        return d


def prepare_request(item, parents, ctx: RunContext) -> dict:
    r = item.get("request") or {}
    if (not ctx.settings.get("_no_token_fetch") and env_token_capable(ctx.environment)
            and uses_access_token(item, parents, ctx.collection)):
        ensure_env_token(ctx)                   # Coupa-style {{access_token}} kept fresh automatically
    scope = ctx.scope(real=True)
    method = (r.get("method") or "GET").upper()
    url, empty_pv = apply_path_vars(url_raw(r.get("url")), r.get("url"))
    if empty_pv:
        raise ValueError("Path variable(s) without a value: " + ", ".join(":" + n for n in empty_pv)
                         + "  (fill them in under Params > Path Variables)")
    url = resolve(url, scope, fmt="url").strip()
    missing = unresolved(url)
    if missing:
        raise ValueError("Unresolved variable(s) in URL: " + ", ".join(missing)
                         + "  (select an environment or define them)")
    headers = []
    for h in r.get("header") or []:
        if is_on(h) and h.get("key"):
            headers.append((resolve(to_str(h["key"]), scope), resolve(to_str(h.get("value")), scope)))
    body_mode = (r.get("body") or {}).get("mode")
    for k, tmpl, where in script_headers(item, parents, ctx.collection):
        if HeaderList(headers).has(k):
            continue                            # the request's own header wins
        if k.lower() == "content-type" and body_mode != "raw":
            continue                            # no body, or Podman sets the form/multipart type itself
        val = resolve(tmpl, scope)
        if unresolved(val):
            ctx.log(f"[js] Skipped header {k}: {tmpl} isn't defined (from the {where} Postman script)")
            continue
        headers.append((k, val))
        ctx.log(f"[js] Added header {k}: {val}  (from the {where} Postman script)")
    headers.extend(ctx.extra_headers)
    scope.strict = bool(ctx.settings.get("_strict_body"))       # flows never send a body with gaps in it
    data, ctype, body_text = build_body(r.get("body"), scope)
    scope.strict = False
    hl = HeaderList(headers)
    if ctype and not hl.has("Content-Type"):
        headers.append(("Content-Type", ctype))
    scope.guard(url, "request")                 # protected values used in URL / headers / body
    query_add = []
    auth, owner = effective_auth(item, parents, ctx.collection)
    if auth and not hl.has("Authorization"):
        apply_auth(auth, scope, headers, query_add, ctx.settings, log=ctx.log)
    scope.guard(url, "request")                 # protected values used by bearer / basic / API-key auth
    if query_add:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query_add)
    if not HeaderList(headers).has("User-Agent"):
        headers.append(("User-Agent", USER_AGENT))
    if not HeaderList(headers).has("Accept"):
        headers.append(("Accept", "*/*"))
    for k, v in headers:
        miss = unresolved(v)
        if miss:
            ctx.log(f"[warn] header {k} has unresolved variable(s): {', '.join(miss)}")

    # What is shown (Request Sent tab, cURL, console) never contains protected values.
    hidden = [v for v in scope.secret_values() if len(v) >= 4]

    def mask(s):
        for v in hidden:
            for form in {v, urllib.parse.quote_plus(v), urllib.parse.quote(v, safe="")}:
                s = s.replace(form, SECRET_MASK)
        return s
    shown_headers = []
    for k, v in headers:
        if hidden and k.lower() == "authorization" and v.lower().startswith("basic "):
            v = "Basic " + SECRET_MASK
        shown_headers.append((k, mask(v)))
    shown_text = mask(body_text)
    return {"method": method, "url": mask(url), "headers": shown_headers,
            "body": shown_text.encode("utf-8") if data is not None else None, "body_text": shown_text,
            "auth": (auth or {}).get("type"), "auth_from": owner,
            # the real request; execute_item pops this before the dict is stored anywhere
            "_send": (method, url, headers, data, not scope.touched)}


def execute_item(item, parents, ctx: RunContext) -> Result:
    res = Result(item.get("name", "request"))
    res.iteration = ctx.iteration
    ctx.console = res.console
    ctx.locals, ctx.skip, ctx.extra_headers = {}, False, []
    r = item.get("request") or {}
    res.method = (r.get("method") or "GET").upper()
    res.url = url_raw(r.get("url"))
    chain = [ctx.collection] + list(parents) + [item]
    pm = PM(ctx, item)
    for node in chain:
        src = get_script(node, "prerequest")
        if src:
            run_script(src, pm, ctx, f"pre-request: {node.get('name') or node.get('info', {}).get('name')}")
    if ctx.skip:
        res.skipped = True
        res.tests = pm.tests
        ctx.log("[runner] request skipped by pm.execution.skipRequest()")
        return res
    try:
        prep = prepare_request(item, parents, ctx)
        method, url, headers, body, follow = prep.pop("_send")
        res.request, res.url = prep, prep["url"]
        ctx.log(f"{prep['method']} {prep['url']}")
        res.response = send_http(method, url, headers, body, ctx.settings["timeout"], ctx.settings["verify_ssl"],
                                 follow_redirects=follow)
        ctx.log(f"-> {res.response.code} {res.response.reason} ({res.response.elapsed_ms:.0f} ms, "
                f"{res.response.size} bytes)")
    except urllib.error.URLError as e:
        res.error = f"Could not connect: {e.reason}"
    except Exception as e:
        res.error = (str(e) if isinstance(e, (AuthError, ValueError, SecretError))
                     else f"{type(e).__name__}: {e}")
    if res.error:
        ctx.log("[error] " + res.error)
    if res.response is not None:
        pm.response = res.response
        for node in chain:
            src = get_script(node, "test")
            if src:
                run_script(src, pm, ctx, f"tests: {node.get('name') or node.get('info', {}).get('name')}")
    res.tests = pm.tests
    return res


# --------------------------------------------------------------------------- runner
def load_data_file(path: str) -> list:
    if path.lower().endswith(".json"):
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            raise ValueError("JSON data file must be a list of objects")
        return data
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


class Runner:
    """Collection runner. on_event(kind, payload) is called from the worker thread:
       ("start", {"total": n}), ("result", Result), ("log", str), ("done", summary)."""

    MAX_STEPS_PER_ITERATION = 5000

    def __init__(self, collection, sequence, environment=None, globals_list=None, iterations=1,
                 delay_ms=0, data_rows=None, bail=False, settings=None, on_event=None):
        self.collection = collection
        self.sequence = list(sequence)            # [(item, parents)]
        self.environment = environment
        self.globals = globals_list if globals_list is not None else []
        self.data_rows = data_rows or []
        self.iterations = max(1, int(iterations or 1))
        if self.data_rows and iterations in (None, 0, 1):
            self.iterations = len(self.data_rows)
        self.delay_ms = max(0, int(delay_ms or 0))
        self.bail = bail
        self.settings = settings or {}
        self.on_event = on_event or (lambda kind, payload: None)
        self._stop = threading.Event()
        self.results = []

    def stop(self):
        self._stop.set()

    def _emit(self, kind, payload):
        try:
            self.on_event(kind, payload)
        except Exception:
            pass

    def run(self) -> dict:
        t0 = time.time()
        names = [it.get("name") for it, _ in self.sequence]
        self._emit("start", {"total": len(self.sequence) * self.iterations, "iterations": self.iterations})
        bailed = False
        for n in range(self.iterations):
            if self._stop.is_set() or bailed:
                break
            data = self.data_rows[n] if n < len(self.data_rows) else {}
            ctx = RunContext(self.collection, self.environment, self.globals, data, self.settings, n,
                             self.iterations)
            i, steps = 0, 0
            while 0 <= i < len(self.sequence) and not self._stop.is_set():
                steps += 1
                if steps > self.MAX_STEPS_PER_ITERATION:
                    self._emit("log", f"Iteration {n + 1}: stopped after {steps - 1} requests (loop guard)")
                    break
                item, parents = self.sequence[i]
                res = execute_item(item, parents, ctx)
                self.results.append(res)
                self._emit("result", res)
                if self.bail and not res.passed:
                    bailed = True
                    self._emit("log", f"Bail: stopping after failure in '{res.name}'")
                    break
                nxt, ctx.next_request = ctx.next_request, _UNSET
                if nxt is _UNSET:
                    i += 1
                elif nxt is None:
                    self._emit("log", "setNextRequest(None): ending iteration")
                    break
                elif nxt in names:
                    i = names.index(nxt)
                else:
                    self._emit("log", f"setNextRequest('{nxt}'): no such request in this run; continuing")
                    i += 1
                if self.delay_ms and not self._stop.is_set():
                    self._stop.wait(self.delay_ms / 1000.0)
        summary = self.summary(time.time() - t0)
        summary["stopped"] = self._stop.is_set()
        self._emit("done", summary)
        return summary

    def summary(self, duration_s=0.0) -> dict:
        tests = [t for r in self.results for t in r.tests]
        times = [r.response.elapsed_ms for r in self.results if r.response is not None]
        return {"requests": len(self.results),
                "failed_requests": sum(1 for r in self.results if r.error),
                "tests": len(tests), "tests_passed": sum(1 for t in tests if t[1]),
                "tests_failed": sum(1 for t in tests if not t[1]),
                "avg_ms": (sum(times) / len(times)) if times else 0.0,
                "duration_s": duration_s}


# --------------------------------------------------------------------------- Postman import / export
def _norm_auth(a):
    if not isinstance(a, dict) or not a.get("type"):
        return None
    t = a["type"]
    if isinstance(a.get(t), dict):                      # v2.0 style {"bearer": {"token": ".."}}
        a[t] = [{"key": k, "value": v, "type": "string"} for k, v in a[t].items()]
    return a


def _norm_headers(h):
    if isinstance(h, str):
        out = []
        for line in h.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                out.append({"key": k.strip(), "value": v.strip()})
        return out
    return [x for x in (h or []) if isinstance(x, dict)]


def _norm_node(n):
    if "auth" in n:
        a = _norm_auth(n["auth"])
        if a:
            n["auth"] = a
        else:
            n.pop("auth")
    if "request" in n:
        r = n["request"]
        if isinstance(r, str):
            r = {"method": "GET", "url": r}
            n["request"] = r
        r["header"] = _norm_headers(r.get("header"))
        r.setdefault("method", "GET")
        if "auth" in r:
            a = _norm_auth(r["auth"])
            if a:
                r["auth"] = a
            else:
                r.pop("auth")
    for c in n.get("item") or []:
        _norm_node(c)


def normalize_collection(c: dict) -> dict:
    info = c.setdefault("info", {})
    info.setdefault("_postman_id", new_id())
    info.setdefault("name", "Imported collection")
    info["schema"] = COLLECTION_SCHEMA
    c.setdefault("item", [])
    c.setdefault("variable", [])
    _norm_node(c)
    return c


def normalize_environment(e: dict) -> dict:
    e.setdefault("id", new_id())
    e.setdefault("name", "Imported environment")
    vals = []
    for v in e.get("values") or []:
        if isinstance(v, dict) and v.get("key") is not None:
            v.setdefault("enabled", True)
            v.setdefault("type", "default")
            vals.append(v)
    e["values"] = vals
    e["_postman_variable_scope"] = "environment"
    return e


def classify(data, warnings: list) -> list:
    """Return [(kind, obj)] with kind in collection|environment|globals."""
    out = []
    if isinstance(data, list):
        for d in data:
            out.extend(classify(d, warnings))
        return out
    if not isinstance(data, dict):
        raise ValueError("Not a Postman/Podman JSON document.")
    if "info" in data and "item" in data:
        return [("collection", normalize_collection(data))]
    if isinstance(data.get("collection"), dict) and "info" in data["collection"]:
        return [("collection", normalize_collection(data["collection"]))]
    if isinstance(data.get("environment"), dict) and "values" in data["environment"]:
        return [("environment", normalize_environment(data["environment"]))]
    if "values" in data and isinstance(data["values"], list):
        if data.get("_postman_variable_scope") == "globals":
            return [("globals", data)]
        return [("environment", normalize_environment(data))]
    if "collections" in data or "environments" in data:      # Podman bundle / Postman dump
        for c in data.get("collections") or []:
            if isinstance(c, dict) and "info" in c:
                out.append(("collection", normalize_collection(c)))
            else:
                warnings.append("Skipped a Postman v1 collection (re-export it from Postman as v2.1).")
        for e in data.get("environments") or []:
            out.append(("environment", normalize_environment(e)))
        g = data.get("globals")
        if isinstance(g, list) and g:
            out.append(("globals", {"values": g}))
        elif isinstance(g, dict) and g.get("values"):
            out.append(("globals", g))
        return out
    if "requests" in data and "order" in data:
        raise ValueError("This is a Postman v1 collection. In Postman choose Export > Collection v2.1.")
    raise ValueError("Unrecognised file: expected a Postman collection, environment, globals or a "
                     "Podman .postman bundle.")


def load_postman_file(path: str):
    with open(path, encoding="utf-8-sig") as fh:
        data = json.load(fh)
    warnings = []
    return classify(data, warnings), warnings


def _write_json(path, obj):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def export_collection(coll, path, strip_python=False):
    obj = strip_python_scripts(coll) if strip_python else copy.deepcopy(coll)
    obj["info"]["schema"] = COLLECTION_SCHEMA
    _write_json(path, obj)


def _sanitized_env(env) -> dict:
    obj = copy.deepcopy(env)
    obj["values"] = sanitize_values(obj.get("values"))
    return obj


def count_secrets(values) -> int:
    return sum(1 for e in values or [] if is_secret(e) or e.get(PROTECTED_KEY))


def export_environment(env, path) -> int:
    """Writes the environment with every protected value blanked. Returns how many were blanked."""
    obj = _sanitized_env(env)
    obj["_postman_variable_scope"] = "environment"
    obj["_postman_exported_at"] = datetime.now(timezone.utc).isoformat()
    obj["_postman_exported_using"] = f"{APP_NAME}/{APP_VERSION}"
    _write_json(path, obj)
    return count_secrets(obj["values"])


def export_globals(values, path) -> int:
    vals = sanitize_values(values)
    _write_json(path, {"id": new_id(), "name": "Globals", "values": vals,
                       "_postman_variable_scope": "globals",
                       "_postman_exported_using": f"{APP_NAME}/{APP_VERSION}"})
    return count_secrets(vals)


def export_bundle(ws, path):
    _write_json(path, {"podman_bundle": 1, "exported_at": datetime.now(timezone.utc).isoformat(),
                       "collections": ws.collections,
                       "environments": [_sanitized_env(e) for e in ws.environments],
                       "globals": sanitize_values(ws.globals)})


# --------------------------------------------------------------------------- workspace persistence
_COUPA_RENAMES = {"coupa_client_id": "client_id", "coupa_client_secret": "client_secret",
                  "coupa_scope": "scope", "coupa_access_token": "access_token"}


def _migrate_coupa_collection(coll) -> tuple:
    """Rewrite {{coupa_*}} references to the Coupa Postman names. Returns (changed, still_uses_base_url)."""
    text = json.dumps(coll, ensure_ascii=False)
    if "coupa_" not in text:
        return False, False
    new = (text.replace("{{coupa_base_url}}/api", "{{URL}}")
               .replace("{{coupa_base_url}}/oauth2/token", "{{token_url}}"))
    for old, nm in _COUPA_RENAMES.items():
        new = new.replace("{{" + old + "}}", "{{" + nm + "}}")
    new = new.replace("coupa_base_url / coupa_client_id / coupa_client_secret / coupa_scope",
                      "URL / token_url / client_id / client_secret / scope")     # starter description
    if new == text:
        return False, "{{coupa_base_url}}" in text
    coll.clear()
    coll.update(json.loads(new))

    def walk(node):
        for ev in node.get("event") or []:       # the old debug request saved coupa_access_token itself
            ex = (ev.get("script") or {}).get("exec")
            if isinstance(ex, list):
                ev["script"]["exec"] = [ln for ln in ex if 'pm.environment.set("coupa_access_token"' not in ln]
        r = node.get("request")
        if isinstance(r, dict) and isinstance(r.get("url"), dict):
            u = r["url"]                         # rebuild host/path from the rewritten raw URL
            r["url"] = url_to_obj(url_raw(u), u.get("query"), u.get("variable"))
        for ch in node.get("item") or []:
            walk(ch)
    walk(coll)
    new = json.dumps(coll, ensure_ascii=False)
    a = coll.get("auth") or {}
    if a.get("type") == "oauth2" and auth_params(a).get("accessTokenUrl") == "{{token_url}}":
        coll["auth"] = {"type": "bearer", "bearer": [{"key": "token", "value": "{{access_token}}",
                                                      "type": "string"}]}
    return True, "{{coupa_base_url}}" in new


def _migrate_coupa_env(env, keep_base_url) -> bool:
    vals = env.get("values") or []
    if not any(isinstance(v, dict) and v.get("key") == "coupa_base_url" for v in vals):
        return False
    have = {v.get("key") for v in vals if isinstance(v, dict)}
    out = []
    for v in vals:
        k = v.get("key") if isinstance(v, dict) else None
        if k == "coupa_base_url":
            base = to_str(v.get("value")).strip().rstrip("/")
            if "URL" not in have:
                url = base if (not base or "{{" in base or base.endswith("/api")) else base + "/api"
                out.append({"key": "URL", "value": url, "type": "default", "enabled": is_on(v)})
            if "token_url" not in have:
                root = base[:-4] if base.endswith("/api") else base
                out.append({"key": "token_url", "value": root + "/oauth2/token" if root else "",
                            "type": "default", "enabled": True})
            if keep_base_url:
                out.append(v)
        elif k in _COUPA_RENAMES and _COUPA_RENAMES[k] not in have:
            v = dict(v, key=_COUPA_RENAMES[k])
            if k == "coupa_access_token":        # tokens are re-fetched; don't carry an old one over
                v.pop(PROTECTED_KEY, None)
                v.pop(HOSTS_KEY, None)
                v.update(value="", type="secret")
            out.append(v)
        elif k in _COUPA_RENAMES:
            continue                              # the new name already exists: drop the old duplicate
        else:
            out.append(v)
    keys = {v.get("key") for v in out if isinstance(v, dict)}
    if "access_token" not in keys:
        out.append({"key": "access_token", "value": "", "type": "secret", "enabled": True})
    if "token_life_time" not in keys:
        out.append({"key": "token_life_time", "value": "", "type": "default", "enabled": True})
    env["values"] = out
    return True


def migrate_coupa_format(ws) -> bool:
    """Workspaces made before Podman switched to Coupa's Postman variable names (URL, token_url,
    client_id, client_secret, scope, access_token, token_life_time). Protected values keep working:
    the encrypted data doesn't depend on the variable's name."""
    changed, keep_base = False, False
    for c in ws.collections:
        ch, keep = _migrate_coupa_collection(c)
        changed |= ch
        keep_base |= keep
    for e in ws.environments:
        changed |= _migrate_coupa_env(e, keep_base)
    return changed


class Workspace:
    def __init__(self, path=WORKSPACE_FILE):
        self.path = path
        self.collections = []
        self.environments = []
        self.globals = []
        self.active_env_id = None
        self.settings = {"timeout": 30.0, "verify_ssl": True}
        self.is_new = True

    def load(self):
        if not os.path.exists(self.path):
            return self
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            bad = self.path + f".corrupt-{int(time.time())}"
            os.replace(self.path, bad)
            return self
        self.is_new = False
        self.collections = [normalize_collection(c) for c in d.get("collections", [])]
        self.environments = [normalize_environment(e) for e in d.get("environments", [])]
        self.globals = d.get("globals", [])
        self.active_env_id = d.get("active_env_id")
        self.settings.update(d.get("settings", {}))
        changed = False
        if migrate_coupa_format(self):      # old coupa_* names -> Coupa Postman names (backup first)
            backup = os.path.join(os.path.dirname(self.path), "workspace.before-coupa-format.json")
            if not os.path.exists(backup):
                shutil.copyfile(self.path, backup)
            changed = True
        if self.protect_all() or changed:
            self.save()                     # get plain-text secrets off the disk straight away
        return self

    def protect_all(self) -> int:
        """Encrypt any plain-text secret in environments/globals. Returns how many were encrypted."""
        n = 0
        try:
            for e in self.environments:
                n += protect_plaintext(e.get("values"))
            act = self.active_env()
            n += protect_plaintext(self.globals, default_secret_hosts(act.get("values")) if act else [])
        except SecretError:
            pass                            # non-Windows: leave as is
        return n

    def save(self):
        self.protect_all()
        _write_json(self.path, {"version": 1, "collections": self.collections,
                                "environments": self.environments, "globals": self.globals,
                                "active_env_id": self.active_env_id, "settings": self.settings})
        self.is_new = False

    def active_env(self):
        return self.find_env(self.active_env_id)

    def find_env(self, env_id):
        for e in self.environments:
            if e.get("id") == env_id:
                return e
        return None

    def find_env_by_name(self, name):
        for e in self.environments:
            if e.get("name") == name:
                return e
        return None

    def find_collection_by_name(self, name):
        for c in self.collections:
            if c["info"].get("name") == name:
                return c
        return None

    def add_import(self, kind, obj, replace=True):
        """Add an imported object. Same id replaces the existing copy (re-import = update)."""
        if kind == "collection":
            cid = obj["info"].get("_postman_id")
            for i, c in enumerate(self.collections):
                if replace and c["info"].get("_postman_id") == cid:
                    self.collections[i] = obj
                    return "updated"
            self.collections.append(obj)
            return "added"
        if kind == "environment":
            for i, e in enumerate(self.environments):
                if replace and e.get("id") == obj.get("id"):
                    # re-import of an export: keep protected values already stored here
                    old = {v.get("key"): v for v in e.get("values") or [] if is_protected(v)}
                    for v in obj.get("values") or []:
                        if v.get("key") in old and v.get("value") in (None, ""):
                            v.update({k: old[v["key"]][k] for k in (PROTECTED_KEY, HOSTS_KEY, "type")})
                    self.environments[i] = obj
                    self.protect_all()
                    return "updated"
            self.environments.append(obj)
            self.protect_all()
            return "added"
        if kind == "globals":
            store = VarStore(self.globals)
            for v in obj.get("values") or []:
                if v.get("key"):
                    try:
                        store.set(v["key"], v.get("value"))
                    except SecretError:
                        pass                # never overwrite a protected value by import
            self.protect_all()
            return "merged"
        raise ValueError(kind)


# --------------------------------------------------------------------------- misc
def pretty_xml(data) -> str:
    """Indent XML (str or bytes) two spaces per level. Whitespace-only text between tags is dropped first,
    so already-indented XML (like Coupa's) doesn't come out with blank lines or doubled indentation."""
    doc = minidom.parseString(data.encode() if isinstance(data, str) else data)

    def strip(node):
        for ch in list(node.childNodes):
            if ch.nodeType == ch.TEXT_NODE and not ch.data.strip():
                node.removeChild(ch)
            elif ch.hasChildNodes():
                strip(ch)
    strip(doc)
    out = doc.toprettyxml(indent="  ")
    return "\n".join(line for line in out.splitlines() if line.strip())


def pretty_body_kind(resp: Response):
    """(text, kind): the beautified body and "json"/"xml", or the raw text and None if it isn't either."""
    text = resp.text
    ct = resp.content_type.lower()
    s = text.lstrip()
    if "json" in ct or s[:1] in ("[", "{"):
        try:
            return json.dumps(json.loads(text), indent=2, ensure_ascii=False), "json"
        except ValueError:
            pass
    if "xml" in ct or s.startswith("<"):
        try:
            return pretty_xml(resp.body), "xml"
        except Exception:
            pass
    return text, None


def pretty_body(resp: Response) -> str:
    return pretty_body_kind(resp)[0]


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def fold_regions(text: str, kind: str):
    """Collapsible blocks in text from pretty_body_kind (2-space indent).

    Returns [(open_line, close_line, summary, depth)] sorted by open_line; lines are 0-based. The summary
    is what to show after the opening line when the block is collapsed, e.g. "… 3 items ],".
    """
    if kind not in ("json", "xml"):
        return []
    out, stack = [], []          # stack entries: [open_line, indent, children]
    for i, line in enumerate(text.split("\n")):
        st = line.strip()
        ind = len(line) - len(line.lstrip(" "))
        if kind == "json":
            closes = st[:1] in ("}", "]")
            opens = st.endswith(("{", "["))
        else:
            closes = st.startswith("</")
            opens = (st.startswith("<") and not st.startswith(("</", "<?", "<!")) and not st.endswith("/>")
                     and "</" not in st)
        if closes and stack and stack[-1][1] == ind:
            o, _, n, ch = stack.pop()
            if kind == "json":
                label = _plural(n, "item") if ch == "[" else _plural(n, "key")
            else:
                label = _plural(n, "child").replace("childs", "children")
            out.append((o, i, f"… {label} {st}", len(stack)))
            continue
        if stack and ind == stack[-1][1] + 2:
            stack[-1][2] += 1
        if opens:
            stack.append([i, ind, 0, st[-1:]])
    out.sort()
    return out


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0


def _sh(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def to_curl(prep: dict) -> str:
    parts = [f"curl -X {prep['method']} {_sh(quote_url(prep['url']))}"]
    multipart = (prep.get("body_text") or "").startswith("multipart/form-data")
    for k, v in prep["headers"]:
        if multipart and k.lower() == "content-type":
            continue                      # curl writes its own boundary
        parts.append("-H " + _sh(f"{k}: {v}"))
    if prep.get("body") is not None:
        bt = prep.get("body_text") or ""
        if multipart:
            parts += ["-F " + _sh(line) for line in bt.splitlines()[1:]]
        else:
            parts.append("--data-raw " + _sh(bt))
    return " \\\n  ".join(parts)
