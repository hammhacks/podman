"""Podman desktop GUI (Tkinter, standard library only)."""
from __future__ import annotations

import bisect
import copy
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import pm_core as core
import pm_logo
import pm_theme as theme
from pm_theme import MONO, UI, P, dp, fit_window, method_color, themed, wrap_to_width

POSTMAN_TYPES = [("Postman / Podman files", "*.json *.postman *.postman_collection *.postman_environment"),
                 ("All files", "*.*")]


def _safe_name(s: str) -> str:
    return "".join(c if c.isalnum() or c in " -_." else "_" for c in s).strip() or "export"


def make_text(parent, height=10, wrap="none", font=MONO, readonly=False):
    """Text widget with scrollbars inside a frame. Returns (frame, text)."""
    f = ttk.Frame(parent)
    t = tk.Text(f, height=height, wrap=wrap, font=font, undo=not readonly, relief="flat",
                borderwidth=1, highlightthickness=1, padx=6, pady=4, tabs=("1c",))
    themed(lambda: t.configure(bg=P["surface"], fg=P["fg"], insertbackground=P["fg"],
                               selectbackground=P["select_bg"], selectforeground=P["select_fg"],
                               inactiveselectbackground=P["select_bg"], highlightbackground=P["border"],
                               highlightcolor=P["accent"]))
    ys = ttk.Scrollbar(f, orient="vertical", command=t.yview)
    t.configure(yscrollcommand=ys.set)
    f.rowconfigure(0, weight=1)
    f.columnconfigure(0, weight=1)
    t.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    if wrap == "none":
        xs = ttk.Scrollbar(f, orient="horizontal", command=t.xview)
        t.configure(xscrollcommand=xs.set)
        xs.grid(row=1, column=0, sticky="ew")
    if readonly:
        t.bind("<Key>", lambda e: None if (e.state & 0x4 and e.keysym.lower() in ("c", "a")) else "break")
    t.bind("<Control-a>", lambda e: (t.tag_add("sel", "1.0", "end"), "break")[1])
    return f, t


def set_text(t: tk.Text, s: str):
    t.delete("1.0", "end")
    t.insert("1.0", s or "")
    t.edit_reset()


def get_text(t: tk.Text) -> str:
    return t.get("1.0", "end-1c")


# =============================================================================== KV editor
BULK_SECRET = "<protected>"


class SecretDialog(tk.Toplevel):
    """Write-only entry of a protected value plus the hosts it may be sent to."""

    def __init__(self, master, key, hosts, initial=""):
        super().__init__(master)
        self.title("Protected value")
        self.transient(master.winfo_toplevel())
        self.resizable(False, False)
        self.result = None
        f = ttk.Frame(self, padding=14)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text=f"🔒  {key or '(new variable)'}", style="Heading2.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, wraplength=dp(self, 470), style="Muted.TLabel", justify="left",
                  text="The value is encrypted with your Windows account (DPAPI). Once saved it can't be "
                       "viewed, copied or exported, scripts can't read it, and Podman only sends it to the "
                       "hosts listed below. To change the hosts, enter the value again.").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 10))
        ttk.Label(f, text="Value").grid(row=2, column=0, sticky="w", padx=(0, 8))
        self.val = ttk.Entry(f, show="•", width=48)
        self.val.grid(row=2, column=1, sticky="ew", pady=2)
        if initial:
            self.val.insert(0, initial)
        ttk.Label(f, text="Allowed hosts").grid(row=3, column=0, sticky="w", padx=(0, 8))
        self.hosts = ttk.Entry(f, width=48)
        self.hosts.grid(row=3, column=1, sticky="ew", pady=2)
        self.hosts.insert(0, ", ".join(hosts or []))
        ttk.Label(f, style="Subtle.TLabel", text="Comma separated, e.g.  yourcompany.coupahost.com   or   "
                                               "*.coupahost.com").grid(row=4, column=1, sticky="w")
        b = ttk.Frame(f)
        b.grid(row=5, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(b, text="Encrypt && Save", style="Accent.TButton", command=self._ok).pack(side="right")
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right", padx=4)
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())
        self.val.focus_set()
        self.grab_set()
        self.wait_window(self)          # modal: returns once Save/Cancel closes it

    def _ok(self):
        value = self.val.get()
        hosts = core.normalize_hosts(self.hosts.get())
        if not value:
            messagebox.showwarning("Protected value", "Enter the value.", parent=self)
            return
        if not hosts:
            messagebox.showwarning("Protected value", "List at least one host the value may be sent to.", parent=self)
            return
        self.result = (value, hosts)
        self.destroy()


class KVEditor(ttk.Frame):
    COLS = {"on": ("", 34), "key": ("Key", 200), "value": ("Value", 300), "description": ("Description", 180),
            "type": ("Type", 70), "ftype": ("Type", 60)}

    def __init__(self, master, columns=("on", "key", "value", "description"), style="disabled",
                 on_change=None, height=7, hint="Double-click a cell to edit", secret_handler=None,
                 fixed_keys=False, title=None):
        super().__init__(master)
        self.columns, self.style, self.on_change = columns, style, on_change
        self.secret_handler = secret_handler      # (row, initial_value) -> bool; enables protected values
        self.fixed_keys = fixed_keys              # rows come from elsewhere: keys can't be added/removed/edited
        self.rows: list = []
        self._edit = None
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 3))
        if title:
            ttk.Label(bar, text=title, style="Heading.TLabel").pack(side="left", padx=(2, 8))
        if not fixed_keys:
            ttk.Button(bar, text="+ Add", width=7, command=self.add_row).pack(side="left")
            ttk.Button(bar, text="Remove", width=8, command=self.remove_selected).pack(side="left", padx=3)
            ttk.Button(bar, text="Bulk Edit", command=self.bulk_edit).pack(side="left")
        self.extra_bar = ttk.Frame(bar)
        self.extra_bar.pack(side="left", padx=6)
        ttk.Label(bar, text=hint, style="Subtle.TLabel").pack(side="right")
        f = ttk.Frame(self)
        f.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(f, columns=columns, show="headings", height=height, selectmode="extended")
        for c in columns:
            label, w = self.COLS[c]
            self.tree.heading(c, text=label)
            self.tree.column(c, width=dp(self, w), minwidth=dp(self, 30), stretch=c in ("key", "value", "description"),
                             anchor="center" if c in ("on", "type", "ftype") else "w")
        sb = ttk.Scrollbar(f, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        themed(lambda: self.tree.tag_configure("off", foreground=P["fg_faint"]))
        self.tree.bind("<Button-1>", self._click)
        self.tree.bind("<Double-1>", self._double)
        self.tree.bind("<Delete>", lambda e: self.remove_selected())
        self.tree.bind("<Return>", self._enter_key)

    # ---- data in/out
    def set_items(self, entries):
        self._cancel_edit()
        self.rows = []
        for e in entries or []:
            if not isinstance(e, dict):
                continue
            desc = e.get("description", "")
            if isinstance(desc, dict):
                desc = desc.get("content", "")
            ftype = "file" if e.get("type") == "file" else "text"
            val = e.get("value")
            if ftype == "file":
                src = e.get("src")
                val = (src[0] if isinstance(src, list) and src else src) or ""
            self.rows.append({"on": core.is_on(e), "key": core.to_str(e.get("key")),
                              "value": None if val is None else core.to_str(val),
                              "description": desc or "",
                              "type": e.get("type") if e.get("type") in ("default", "secret") else "default",
                              "ftype": ftype, "_extra": e})
        self.refresh()

    def get_items(self) -> list:
        self._commit_edit()
        out = []
        for r in self.rows:
            if not r["key"] and not r["value"]:
                continue
            e = {k: v for k, v in r["_extra"].items()
                 if k not in ("key", "value", "disabled", "enabled", "description", "type", "src")}
            e["key"] = r["key"]
            if "ftype" in self.columns:
                if r["ftype"] == "file":
                    e["type"], e["src"] = "file", r["value"] or ""
                else:
                    e["type"], e["value"] = "text", r["value"] or ""
            else:
                e["value"] = r["value"]
            if "type" in self.columns:
                e["type"] = r["type"]
            if r["description"]:
                e["description"] = r["description"]
            if self.style == "enabled":
                e["enabled"] = r["on"]
            elif not r["on"]:
                e["disabled"] = True
            out.append(e)
        return out

    def refresh(self):
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(self.rows):
            vals = []
            for c in self.columns:
                if c == "on":
                    vals.append("☑" if r["on"] else "☐")
                elif c == "value" and r["type"] == "secret" and "type" in self.columns:
                    vals.append(self._secret_label(r))
                elif c == "value" and r.get("ftype") == "file" and "ftype" in self.columns:
                    vals.append("📄 " + (r["value"] or "(double-click to choose file)"))
                else:
                    vals.append("" if r.get(c) is None else r.get(c))
            self.tree.insert("", "end", iid=str(i), values=vals, tags=() if r["on"] else ("off",))
        for s in sel:
            if self.tree.exists(s):
                self.tree.selection_add(s)

    def _changed(self):
        if self.on_change:
            self.on_change()

    @staticmethod
    def _secret_label(r):
        ex = r["_extra"]
        if ex.get(core.PROTECTED_KEY):
            hosts = ex.get(core.HOSTS_KEY) or []
            if hosts:
                return "🔒 protected   ·   only sent to " + ", ".join(hosts)
            return "🔒 protected   ·   ⚠ no allowed host - double-click to re-enter"
        if r["value"]:
            return "🔒 will be encrypted when saved"
        return "🔒 not set - double-click to enter"

    # ---- actions
    def add_row(self, key="", value="", start_edit=True):
        self._commit_edit()
        self.rows.append({"on": True, "key": key, "value": value, "description": "", "type": "default",
                          "ftype": "text", "_extra": {}})
        self.refresh()
        iid = str(len(self.rows) - 1)
        self.tree.see(iid)
        self.tree.selection_set(iid)
        if start_edit:
            self.after(30, lambda: self._begin_edit(iid, "key"))
        else:
            self._changed()

    def set_or_add(self, key, value):
        for r in self.rows:
            if r["key"].lower() == key.lower():
                r["value"], r["on"] = value, True
                break
        else:
            self.rows.append({"on": True, "key": key, "value": value, "description": "", "type": "default",
                              "ftype": "text", "_extra": {}})
        self.refresh()
        self._changed()

    def remove_selected(self):
        if self.fixed_keys:
            return
        self._cancel_edit()
        idx = sorted((int(i) for i in self.tree.selection()), reverse=True)
        for i in idx:
            del self.rows[i]
        if idx:
            self.refresh()
            self._changed()

    def bulk_edit(self):
        self._commit_edit()
        win = tk.Toplevel(self)
        win.title("Bulk edit  -  one 'key: value' per line, prefix // to disable")
        fit_window(win, 640, 380)
        win.transient(self.winfo_toplevel())
        fr, txt = make_text(win, wrap="none")
        fr.pack(fill="both", expand=True, padx=8, pady=8)
        lines = []
        for r in self.rows:
            v = r["value"] if r["value"] is not None else ""
            if r["type"] == "secret" and "type" in self.columns:
                v = BULK_SECRET          # never put a protected value in the editable text
            lines.append(("" if r["on"] else "//") + f"{r['key']}:{v}")
        set_text(txt, "\n".join(lines))

        def ok():
            old = {r["key"]: r for r in self.rows}
            rows = []
            for line in get_text(txt).splitlines():
                if not line.strip():
                    continue
                on = not line.lstrip().startswith("//")
                line = line.lstrip()[2:] if not on else line
                k, _, v = line.partition(":")
                k, v = k.strip(), v.strip()
                base = old.get(k, {})
                if v == BULK_SECRET:
                    v = base.get("value", "") if base.get("type") == "secret" else ""
                rows.append({"on": on, "key": k, "value": v, "description": base.get("description", ""),
                             "type": base.get("type", "default"), "ftype": base.get("ftype", "text"),
                             "_extra": base.get("_extra", {})})
            self.rows = rows
            self.refresh()
            self._changed()
            win.destroy()
        b = ttk.Frame(win)
        b.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(b, text="Apply", command=ok).pack(side="right")
        ttk.Button(b, text="Cancel", command=win.destroy).pack(side="right", padx=4)

    # ---- mouse / inline editing
    def _col_at(self, x):
        col = self.tree.identify_column(x)
        try:
            return self.columns[int(col[1:]) - 1]
        except (ValueError, IndexError):
            return None

    def _click(self, e):
        if self.tree.identify_region(e.x, e.y) != "cell":
            return
        iid, col = self.tree.identify_row(e.y), self._col_at(e.x)
        if not iid:
            return
        r = self.rows[int(iid)]
        if col == "on":
            r["on"] = not r["on"]
        elif col == "type":
            self._commit_edit()
            if r["type"] == "default":
                r["type"] = "secret"
                if self.secret_handler and not self.secret_handler(r, r["value"] or ""):
                    r["type"] = "default"
                    return "break"
            else:
                if r["_extra"].get(core.PROTECTED_KEY) or r["value"]:
                    if not messagebox.askyesno(
                            "Remove protection",
                            f"Turn off protection for '{r['key']}'?\n\nThe stored value is erased (it is never "
                            "revealed). You'll need to enter it again.", parent=self):
                        return "break"
                r["type"], r["value"] = "default", ""
                r["_extra"] = {k: v for k, v in r["_extra"].items()
                               if k not in (core.PROTECTED_KEY, core.HOSTS_KEY)}
            self.refresh()
            self._changed()
            return "break"
        elif col == "ftype":
            r["ftype"] = "file" if r["ftype"] == "text" else "text"
            r["value"] = ""
        else:
            return
        self._commit_edit()
        self.refresh()
        self._changed()

    def _double(self, e):
        if self.tree.identify_region(e.x, e.y) != "cell":
            if not self.tree.identify_row(e.y) and not self.fixed_keys:
                self.add_row()
            return
        iid, col = self.tree.identify_row(e.y), self._col_at(e.x)
        if self.fixed_keys and col == "key":
            col = "value"
        if iid and col in ("key", "value", "description"):
            r = self.rows[int(iid)]
            if col == "value" and r.get("ftype") == "file" and "ftype" in self.columns:
                p = filedialog.askopenfilename(parent=self)
                if p:
                    r["value"] = p
                    self.refresh()
                    self._changed()
                return
            self._begin_edit(iid, col)

    def _enter_key(self, e):
        sel = self.tree.selection()
        if sel:
            self._begin_edit(sel[0], "value")

    def _begin_edit(self, iid, col):
        self._commit_edit()
        if not self.tree.exists(iid):
            return
        r = self.rows[int(iid)]
        if col == "value" and "type" in self.columns and r["type"] == "secret":
            # protected values are write-only: open the secret dialog instead of an inline editor
            if self.secret_handler and self.secret_handler(r, ""):
                self.refresh()
                self._changed()
            return
        self.tree.see(iid)
        self.update_idletasks()
        bbox = self.tree.bbox(iid, col)
        if not bbox:
            return
        x, y, w, h = bbox
        r = self.rows[int(iid)]
        ent = ttk.Entry(self.tree, font=UI)
        ent.insert(0, r.get(col) or "")
        ent.select_range(0, "end")
        ent.place(x=x, y=y, width=w, height=h)
        ent.focus_set()
        self._edit = (ent, iid, col)
        ent.bind("<Return>", lambda ev: (self._commit_edit(), "break")[1])
        ent.bind("<KP_Enter>", lambda ev: (self._commit_edit(), "break")[1])
        ent.bind("<Escape>", lambda ev: (self._cancel_edit(), "break")[1])
        ent.bind("<Tab>", lambda ev: (self._tab(iid, col), "break")[1])
        ent.bind("<FocusOut>", lambda ev: self._commit_edit())

    def _tab(self, iid, col):
        order = [c for c in ("key", "value", "description") if c in self.columns
                 and not (self.fixed_keys and c == "key")]
        self._commit_edit()
        i = order.index(col)
        if i + 1 < len(order):
            self._begin_edit(iid, order[i + 1])
        elif int(iid) + 1 < len(self.rows):
            self._begin_edit(str(int(iid) + 1), order[0])

    def _commit_edit(self):
        if not self._edit:
            return
        ent, iid, col = self._edit
        self._edit = None
        try:
            val = ent.get()
            ent.destroy()
        except tk.TclError:
            return
        i = int(iid)
        if i < len(self.rows) and (self.rows[i].get(col) or "") != val:
            self.rows[i][col] = val
            self.refresh()
            self._changed()

    def _cancel_edit(self):
        if self._edit:
            ent = self._edit[0]
            self._edit = None
            try:
                ent.destroy()
            except tk.TclError:
                pass


# =============================================================================== Auth panel
AUTH_CHOICES = [("inherit", "Inherit auth from parent"), ("noauth", "No Auth"), ("bearer", "Bearer Token"),
                ("basic", "Basic Auth"), ("apikey", "API Key"), ("oauth2", "OAuth 2.0")]
AUTH_FIELDS = {
    "bearer": [("token", "Token", True)],
    "basic": [("username", "Username", False), ("password", "Password", True)],
    "apikey": [("key", "Key (header / param name)", False), ("value", "Value", True),
               ("in", "Add to", ["header", "query"])],
    "oauth2": [("grant_type", "Grant type", ["client_credentials", "password"]),
               ("accessTokenUrl", "Access Token URL", False), ("clientId", "Client ID", False),
               ("clientSecret", "Client Secret", True), ("scope", "Scope (space separated)", False),
               ("client_authentication", "Client authentication", ["body", "header"]),
               ("username", "Username (password grant only)", False),
               ("password", "Password (password grant only)", True),
               ("headerPrefix", "Header prefix", False), ("addTokenTo", "Add token to", ["header", "queryParams"]),
               ("accessToken", "Static access token (used if no token URL)", True)],
}
AUTH_DEFAULTS = {"apikey": {"in": "header"},
                 "oauth2": {"grant_type": "client_credentials", "client_authentication": "header",
                            "headerPrefix": "Bearer", "addTokenTo": "header"}}
AUTH_HELP = {
    "oauth2": "Tokens are fetched automatically before each request and cached until they expire. "
              "Coupa: Access Token URL = {{token_url}}, client authentication = body. (The Coupa starter "
              "uses Bearer {{access_token}} instead; Podman refreshes it from token_url automatically.) "
              "Keep Client ID / Secret as {{variables}} that point to protected environment values - anything "
              "typed here directly is stored in the collection as plain text.",
    "apikey": "Legacy Coupa API keys: Key = X-COUPA-API-KEY, Add to = header.",
}


class AuthPanel(ttk.Frame):
    def __init__(self, master, allow_inherit=True, on_get_token=None, on_change=None):
        super().__init__(master)
        self.allow_inherit, self.on_get_token, self.on_change = allow_inherit, on_get_token, on_change
        choices = [c for c in AUTH_CHOICES if allow_inherit or c[0] != "inherit"]
        self.codes = [c[0] for c in choices]
        self.labels = [c[1] for c in choices]
        top = ttk.Frame(self)
        top.pack(fill="x", pady=4)
        ttk.Label(top, text="Type").pack(side="left")
        self.type_cb = ttk.Combobox(top, values=self.labels, state="readonly", width=28)
        self.type_cb.pack(side="left", padx=6)
        self.type_cb.bind("<<ComboboxSelected>>", lambda e: self._switch(self.codes[self.type_cb.current()]))
        self.show_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Show secrets", variable=self.show_var,
                        command=lambda: self._build()).pack(side="right")
        self.note = ttk.Label(self, style="Muted.TLabel", wraplength=dp(self, 640), justify="left")
        self.note.pack(fill="x", pady=(0, 4))
        self.body = ttk.Frame(self)
        self.body.pack(fill="both", expand=True)
        self.values = {}          # type -> {key: value}
        self.extra = {}           # type -> original param list (keeps unknown Postman keys)
        self.type = "inherit" if allow_inherit else "noauth"
        self.unsupported = None
        self.inherit_note = ""
        self.vars = {}

    def set_auth(self, auth, inherit_note=""):
        self.values, self.extra, self.unsupported = {}, {}, None
        self.inherit_note = inherit_note
        if not auth or not auth.get("type") or auth.get("type") == "inherit":
            t = "inherit" if self.allow_inherit else "noauth"
        else:
            t = auth["type"]
            params = auth.get(t) or []
            self.extra[t] = params if isinstance(params, list) else []
            self.values[t] = core.auth_params(auth)
            if t not in self.codes:
                self.unsupported = copy.deepcopy(auth)
        self._switch(t, rebuild_values=False)

    def get_auth(self):
        self._pull()
        t = self.type
        if t == "inherit":
            return None
        if self.unsupported and t == self.unsupported.get("type"):
            return self.unsupported
        if t == "noauth":
            return {"type": "noauth"}
        vals = dict(AUTH_DEFAULTS.get(t, {}))
        vals.update(self.values.get(t, {}))
        known = [f[0] for f in AUTH_FIELDS.get(t, [])]
        params, seen = [], set()
        for p in self.extra.get(t, []):
            k = p.get("key")
            if k in known or k in vals:
                v = vals.get(k, p.get("value"))
                if v in ("", None) and k not in ("token",):
                    seen.add(k)
                    continue
                q = dict(p)
                q["value"] = v
                params.append(q)
            else:
                params.append(p)
            seen.add(k)
        for k in known:
            if k not in seen and vals.get(k) not in ("", None):
                params.append({"key": k, "value": vals[k], "type": "string"})
        return {"type": t, t: params}

    def _pull(self):
        if self.type in AUTH_FIELDS:
            d = self.values.setdefault(self.type, {})
            for k, var in self.vars.items():
                d[k] = var.get()

    def _switch(self, t, rebuild_values=True):
        if rebuild_values:
            self._pull()
        self.type = t
        if t in self.codes:
            self.type_cb.current(self.codes.index(t))
        else:
            self.type_cb.set(f"{t} (not supported - kept as imported)")
        self._build()
        if rebuild_values and self.on_change:
            self.on_change()

    def _build(self):
        self._pull()
        for w in self.body.winfo_children():
            w.destroy()
        self.vars = {}
        t = self.type
        note = ""
        if t == "inherit":
            note = self.inherit_note or "This request uses the authorization of its parent folder/collection."
        elif t == "noauth":
            note = "No authorization header will be sent."
        elif t not in AUTH_FIELDS and t != "noauth":
            note = (f"Auth type '{t}' came from Postman. Podman keeps it in the file but does not apply it.")
        else:
            note = AUTH_HELP.get(t, "Values may use {{variables}}.")
        self.note.configure(text=note)
        if t not in AUTH_FIELDS:
            return
        vals = dict(AUTH_DEFAULTS.get(t, {}))
        vals.update(self.values.get(t, {}))
        grid = ttk.Frame(self.body)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        for row, (key, label, kind) in enumerate(AUTH_FIELDS[t]):
            ttk.Label(grid, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            var = tk.StringVar(value=core.to_str(vals.get(key, "")))
            self.vars[key] = var
            if isinstance(kind, list):
                w = ttk.Combobox(grid, textvariable=var, values=kind, state="readonly", width=24)
                w.grid(row=row, column=1, sticky="w", pady=2)
            else:
                w = ttk.Entry(grid, textvariable=var, show="" if (not kind or self.show_var.get()) else "•")
                w.grid(row=row, column=1, sticky="ew", pady=2)
        if t == "oauth2" and self.on_get_token:
            b = ttk.Frame(self.body)
            b.pack(fill="x", pady=8)
            ttk.Button(b, text="Get New Access Token", command=self._get_token).pack(side="left")
            ttk.Button(b, text="Clear Token Cache", command=self._clear_cache).pack(side="left", padx=6)

    def _get_token(self):
        self._pull()
        vals = dict(AUTH_DEFAULTS["oauth2"])
        vals.update(self.values.get("oauth2", {}))
        self.on_get_token(vals)

    def _clear_cache(self):
        core.clear_token_cache()
        messagebox.showinfo("Podman", "Cached OAuth tokens cleared. The next request fetches a new token.",
                            parent=self)


# =============================================================================== response view
class ResponseView(ttk.Frame):
    def __init__(self, master, app=None):
        super().__init__(master)
        self.app = app
        self.result = None
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=(4, 2))
        ttk.Button(bar, text="Save Body…", command=self.save_body).pack(side="right")
        ttk.Button(bar, text="Copy Body", command=self.copy_body).pack(side="right", padx=4)
        self.find_var = tk.StringVar()
        fe = ttk.Entry(bar, textvariable=self.find_var, width=15)
        fe.pack(side="right", padx=4)
        fe.bind("<Return>", lambda e: self.find_next())
        ttk.Label(bar, text="Find").pack(side="right")
        self.collapse_btn = ttk.Button(bar, text="Collapse All", command=lambda: self.fold_all(True))
        self.collapse_btn.pack(side="right", padx=(0, 8))
        self.expand_btn = ttk.Button(bar, text="Expand All", command=lambda: self.fold_all(False))
        self.expand_btn.pack(side="right", padx=4)
        self.pretty_var = tk.BooleanVar(value=True)
        ttk.Radiobutton(bar, text="Raw", value=False, variable=self.pretty_var,
                        command=self._render_body).pack(side="right", padx=(2, 8))
        ttk.Radiobutton(bar, text="Pretty", value=True, variable=self.pretty_var,
                        command=self._render_body).pack(side="right", padx=(8, 2))
        # left side packed last so it is the part that shrinks on narrow windows
        ttk.Label(bar, text="Response", style="Heading.TLabel").pack(side="left")
        self.status_lbl = tk.Label(bar, text="", font=("Segoe UI Semibold", 9), padx=8)
        self._badge = None                     # palette key of the status badge colour, or None
        self.status_lbl.pack(side="left", padx=(10, 4))
        self.meta_lbl = ttk.Label(bar, text="", style="Muted.TLabel")
        self.meta_lbl.pack(side="left")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        f, self.body_txt = make_text(self.nb, readonly=True)
        self.nb.add(f, text="Body")
        hf = ttk.Frame(self.nb)
        self.hdr_tree = ttk.Treeview(hf, columns=("k", "v"), show="headings")
        self.hdr_tree.heading("k", text="Header")
        self.hdr_tree.heading("v", text="Value")
        self.hdr_tree.column("k", width=dp(self, 220), stretch=False)
        self.hdr_tree.pack(fill="both", expand=True)
        self.nb.add(hf, text="Headers")
        tf = ttk.Frame(self.nb)
        self.test_tree = ttk.Treeview(tf, columns=("r", "n", "m"), show="headings")
        for c, t, w in (("r", "Result", 70), ("n", "Test", 320), ("m", "Message", 400)):
            self.test_tree.heading(c, text=t)
            self.test_tree.column(c, width=dp(self, w), stretch=c != "r")
        self.test_tree.pack(fill="both", expand=True)
        self.nb.add(tf, text="Tests")
        f, self.req_txt = make_text(self.nb, readonly=True)
        self.nb.add(f, text="Request Sent")
        f, self.con_txt = make_text(self.nb, readonly=True, wrap="word")
        self.nb.add(f, text="Console")
        self._hits, self._hit_i, self._last_find = [], -1, ""
        self._plain, self._folds, self._collapsed, self._fold_at, self._opens = "", [], [], {}, []
        t = self.body_txt
        t.tag_configure("hide", elide=True)
        t.tag_bind("foldmark", "<Button-1>", self._on_fold_click)
        t.tag_bind("foldmark", "<Enter>", lambda e: t.configure(cursor="hand2"))
        t.tag_bind("foldmark", "<Leave>", lambda e: t.configure(cursor="xterm"))
        t.bind("<<Copy>>", self._copy_selection)
        self._fold_buttons()
        themed(self._recolor)

    def _recolor(self):
        self.body_txt.tag_configure("hit", background=P["hit"], foreground=P["hit_fg"])
        self.body_txt.tag_configure("cur", background=P["hit_cur"], foreground=P["hit_fg"])
        self.body_txt.tag_configure("gutter", foreground=P["fg_subtle"])
        self.body_txt.tag_configure("foldmark", foreground=P["accent"])
        self.body_txt.tag_configure("summary", foreground=P["fg_subtle"])
        self.body_txt.tag_raise("foldmark", "gutter")
        self.body_txt.tag_raise("hide")
        self.test_tree.tag_configure("pass", foreground=P["ok"])
        self.test_tree.tag_configure("fail", foreground=P["err"])
        self._paint_badge()

    def _paint_badge(self, role=...):
        if role is not ...:
            self._badge = role
        if self._badge:
            self.status_lbl.configure(bg=P[self._badge], fg=P["badge_fg"])
        else:
            self.status_lbl.configure(bg=P["bg"], fg=P["fg"])

    def clear(self, msg=""):
        self.result = None
        self.status_lbl.configure(text="")
        self._paint_badge(None)
        self.meta_lbl.configure(text=msg)
        for t in (self.body_txt, self.req_txt, self.con_txt):
            set_text(t, "")
        self.hdr_tree.delete(*self.hdr_tree.get_children())
        self.test_tree.delete(*self.test_tree.get_children())
        self.nb.tab(2, text="Tests")

    def show(self, res: core.Result):
        self.clear()
        self.result = res
        r = res.response
        if r is not None:
            self.status_lbl.configure(text=f"{r.code} {r.reason}")
            self._paint_badge("badge_ok" if r.code < 300 else "badge_warn" if r.code < 400 else "badge_err")
            self.meta_lbl.configure(text=f"{r.elapsed_ms:.0f} ms   ·   {core.human_size(r.size)}   ·   "
                                         f"{r.content_type or 'no content-type'}")
            for k, v in r.headers:
                self.hdr_tree.insert("", "end", values=(k, v))
            self.nb.tab(1, text=f"Headers ({len(r.headers)})")
        else:
            self.status_lbl.configure(text="Skipped" if res.skipped else "Error")
            self._paint_badge("badge_skip" if res.skipped else "badge_err")
            self.meta_lbl.configure(text=res.error or "")
        self._render_body()
        for n, ok, m in res.tests:
            self.test_tree.insert("", "end", values=("PASS" if ok else "FAIL", n, m), tags=("pass" if ok else "fail",))
        if res.tests:
            p = sum(1 for t in res.tests if t[1])
            self.nb.tab(2, text=f"Tests ({p}/{len(res.tests)})")
        prep = res.request
        if prep:
            lines = [f"{prep['method']} {prep['url']}", ""]
            lines += [f"{k}: {self._mask(k, v)}" for k, v in prep["headers"]]
            if prep.get("auth"):
                lines += ["", f"# auth: {prep['auth']} (from {prep.get('auth_from')})"]
            if prep.get("body") is not None:
                lines += ["", prep.get("body_text") or ""]
            set_text(self.req_txt, "\n".join(lines))
        set_text(self.con_txt, "\n".join(res.console))
        if r is None and res.error:
            self.nb.select(4)
        elif res.tests and not all(t[1] for t in res.tests) and r is not None and r.code < 400:
            self.nb.select(2)
        else:
            self.nb.select(0)

    @staticmethod
    def _mask(k, v):
        if k.lower() == "authorization" and len(v) > 24:
            return v[:18] + "…" + v[-4:]
        return v

    def _render_body(self):
        res = self.result
        if not res:
            return
        self._hits, self._hit_i, self._last_find = [], -1, ""
        self._plain, self._folds = "", []
        if res.response is None:
            set_text(self.body_txt, res.error or ("Request skipped" if res.skipped else ""))
            self._fold_buttons()
            return
        if self.pretty_var.get():
            text, kind = core.pretty_body_kind(res.response)
        else:
            text, kind = res.response.text, None
        if len(text) > 4_000_000:
            text = text[:4_000_000] + "\n\n… truncated in viewer (use Save Body… for the full response)"
        self._plain = text
        folds = core.fold_regions(text, kind)
        if 0 < len(folds) <= self.MAX_FOLDS:
            self._render_folded(text, folds)
        else:
            set_text(self.body_txt, text)
            if folds and self.app:
                self.app.status(f"Response has {len(folds):,} blocks; folding is off for bodies this large")
        self._fold_buttons()

    # ---- folding: each line gets a 2-character gutter. A foldable line's gutter holds both arrows,
    # "▾▸", and one of them is always hidden. Collapsing hides the block's lines and shows a summary
    # (e.g. "… 3 items ],") at the end of the opening line. Everything is done with one elided tag.
    MAX_FOLDS = 50_000

    def _render_folded(self, text, folds):
        t = self.body_txt
        self._folds = folds
        self._collapsed = [False] * len(folds)
        self._fold_at = {f[0]: k for k, f in enumerate(folds)}
        self._opens = [f[0] for f in folds]
        args = []
        for i, line in enumerate(text.split("\n")):
            nl = "\n" if i else ""
            k = self._fold_at.get(i)
            if k is None:
                args += [nl, (), "  ", ("gutter",), line, ()]
            else:
                args += [nl, (), "▾", ("gutter", "foldmark"), "▸", ("gutter", "foldmark"), " ", ("gutter",),
                         line, (), " " + folds[k][2], ("summary",)]
        t.delete("1.0", "end")
        t.insert("1.0", *args)
        t.edit_reset()
        self._apply_hide(range(len(folds)))

    def _apply_hide(self, ks):
        rng = []
        for k in ks:
            o, c, summ, _ = self._folds[k]
            L = o + 1
            if self._collapsed[k]:
                rng += [f"{L}.0", f"{L}.1", f"{L}.end", f"{c + 1}.end"]
            else:
                rng += [f"{L}.1", f"{L}.2", f"{L}.end - {len(summ) + 1}c", f"{L}.end"]
        if rng:
            self.body_txt.tag_add("hide", *rng)

    def _inside(self, k):
        """Indexes of fold k and every fold nested in it."""
        o, c = self._folds[k][0], self._folds[k][1]
        return range(k, bisect.bisect_right(self._opens, c))

    def toggle_fold(self, k, collapse=None):
        self._collapsed[k] = (not self._collapsed[k]) if collapse is None else collapse
        o, c = self._folds[k][0], self._folds[k][1]
        self.body_txt.tag_remove("hide", f"{o + 1}.0", f"{c + 1}.end")
        # re-hide: this block and its children per their state, plus any collapsed block around it
        outer = [j for j in range(k) if self._collapsed[j] and self._folds[j][1] >= c]
        self._apply_hide(list(self._inside(k)) + outer)

    def fold_all(self, collapse):
        """Collapse every block except the outermost one (so a list shows one line per item), or expand all."""
        if not self._folds:
            return
        self._collapsed = [collapse and f[3] > 0 for f in self._folds]
        self.body_txt.tag_remove("hide", "1.0", "end")
        self._apply_hide(range(len(self._folds)))

    def _on_fold_click(self, e):
        line = int(self.body_txt.index(f"@{e.x},{e.y}").split(".")[0]) - 1
        k = self._fold_at.get(line)
        if k is not None:
            self.toggle_fold(k)
        return "break"

    def _reveal(self, index):
        """Expand any collapsed blocks that hide this text index (outermost first)."""
        line = int(index.split(".")[0]) - 1
        for k in range(bisect.bisect_left(self._opens, line)):
            o, c = self._folds[k][0], self._folds[k][1]
            if self._collapsed[k] and o < line <= c:
                self.toggle_fold(k, False)

    def _fold_buttons(self):
        st = "normal" if self._folds else "disabled"
        self.expand_btn.configure(state=st)
        self.collapse_btn.configure(state=st)

    def _clean_text(self, a, b):
        """Text between two indexes without the fold gutter and summaries; collapsed lines are included."""
        t = self.body_txt
        if not self._folds:
            return t.get(a, b)
        skip = {"gutter", "summary"}
        active = set(t.tag_names(a)) & skip
        out = []
        for key, val, _ in t.dump(a, b, text=True, tag=True):
            if key == "tagon" and val in skip:
                active.add(val)
            elif key == "tagoff":
                active.discard(val)
            elif key == "text" and not active:
                out.append(val)
        return "".join(out)

    def _copy_selection(self, e=None):
        t = self.body_txt
        if not self._folds or not t.tag_ranges("sel"):
            return None
        self.clipboard_clear()
        self.clipboard_append(self._clean_text("sel.first", "sel.last"))
        return "break"

    def find_next(self):
        q = self.find_var.get()
        t = self.body_txt
        if not q:
            return
        if q != self._last_find:
            t.tag_remove("hit", "1.0", "end")
            self._hits, start = [], "1.0"
            while True:
                # elide=True also searches inside collapsed blocks; the hit's blocks are expanded below
                pos = t.search(q, start, stopindex="end", nocase=True, elide=True)
                if not pos:
                    break
                end = f"{pos}+{len(q)}c"
                start = end
                if {"gutter", "summary"} & set(t.tag_names(pos)):
                    continue
                t.tag_add("hit", pos, end)
                self._hits.append((pos, end))
            self._hit_i, self._last_find = -1, q
            if self.app:
                self.app.status(f"{len(self._hits)} match(es) for '{q}'")
        if not self._hits:
            return
        self._hit_i = (self._hit_i + 1) % len(self._hits)
        t.tag_remove("cur", "1.0", "end")
        a, b = self._hits[self._hit_i]
        if self._folds:
            self._reveal(a)
        t.tag_add("cur", a, b)
        t.see(a)

    def copy_body(self):
        if self.result and self.result.response is not None:
            self.clipboard_clear()
            self.clipboard_append(self._plain or get_text(self.body_txt))
            if self.app:
                self.app.status("Response body copied to clipboard")

    def save_body(self):
        if not self.result or self.result.response is None:
            return
        ct = self.result.response.content_type
        ext = ".json" if "json" in ct else ".xml" if "xml" in ct else ".txt"
        p = filedialog.asksaveasfilename(parent=self, defaultextension=ext,
                                         initialfile=_safe_name(self.result.name) + ext)
        if p:
            with open(p, "wb") as fh:
                fh.write(self.result.response.body)
            if self.app:
                self.app.status(f"Saved {p}")


# =============================================================================== request editor
class RequestEditor(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.item = None
        self.collection = None
        self._syncing = False

        self.crumb = ttk.Label(self, text="", style="Muted.TLabel")
        self.crumb.pack(fill="x", padx=8, pady=(6, 0))
        row = ttk.Frame(self)
        row.pack(fill="x", padx=6, pady=4)
        self.method_var = tk.StringVar(value="GET")
        self.method_cb = ttk.Combobox(row, textvariable=self.method_var, values=core.METHODS, width=9,
                                      font=("Segoe UI Semibold", 10))
        self.method_cb.pack(side="left")
        self.url_var = tk.StringVar()
        self.url_entry = ttk.Entry(row, textvariable=self.url_var, font=("Consolas", 11))
        self.url_entry.pack(side="left", fill="x", expand=True, padx=4, ipady=3)
        self.send_btn = ttk.Button(row, text="Send  ▶", style="Accent.TButton", command=app.send)
        self.send_btn.pack(side="left", padx=(2, 2), ipady=2)
        ttk.Button(row, text="Save", command=app.save_current).pack(side="left", ipady=2)
        self.code_btn = ttk.Button(row, text="</> cURL", command=app.copy_curl)
        self.code_btn.pack(side="left", padx=2, ipady=2)
        self.url_var.trace_add("write", lambda *a: self._url_changed())

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=6, pady=(0, 4))
        pf = ttk.Frame(self.nb)
        self.params = KVEditor(pf, on_change=self._params_changed, title="Query Params")
        self.params.pack(fill="both", expand=True)
        self.path_vars = KVEditor(pf, columns=("key", "value", "description"), height=3, fixed_keys=True,
                                  title="Path Variables", on_change=self._path_vars_changed,
                                  hint="From :name in the URL - double-click a value to edit")
        self._pv_cache = {}              # name -> entry, so values survive while the URL is being retyped
        self.nb.add(pf, text="Params")
        hf = ttk.Frame(self.nb)
        self.headers = KVEditor(hf)
        self.headers.pack(fill="both", expand=True)
        mb = ttk.Menubutton(self.headers.extra_bar, text="Presets")
        m = tk.Menu(mb, tearoff=0)
        for k, v in (("Accept", "application/json"), ("Content-Type", "application/json"),
                     ("Accept", "application/xml"), ("Content-Type", "application/xml"),
                     ("X-COUPA-API-KEY", "{{coupa_api_key}}")):
            m.add_command(label=f"{k}: {v}", command=lambda k=k, v=v: self.headers.set_or_add(k, v))
        mb["menu"] = m
        mb.pack(side="left")
        self.nb.add(hf, text="Headers")
        self._build_body_tab()
        self.auth = AuthPanel(self.nb, allow_inherit=True, on_get_token=app.get_token_dialog)
        self.nb.add(self.auth, text="Auth")
        self._build_scripts_tab()
        df, self.desc_txt = make_text(self.nb, wrap="word", font=UI)
        self.nb.add(df, text="Docs")

    # ---- body tab
    def _build_body_tab(self):
        f = ttk.Frame(self.nb)
        top = ttk.Frame(f)
        top.pack(fill="x", pady=3)
        self.body_mode = tk.StringVar(value="none")
        for val, lbl in (("none", "none"), ("raw", "raw"), ("urlencoded", "x-www-form-urlencoded"),
                         ("formdata", "form-data")):
            ttk.Radiobutton(top, text=lbl, value=val, variable=self.body_mode,
                            command=self._body_mode_changed).pack(side="left", padx=(0, 10))
        self.raw_lang = tk.StringVar(value="json")
        self.lang_cb = ttk.Combobox(top, textvariable=self.raw_lang, values=["json", "xml", "text", "html"],
                                    width=7, state="readonly")
        self.lang_cb.pack(side="left")
        self.beautify_btn = ttk.Button(top, text="Beautify", command=self._beautify)
        self.beautify_btn.pack(side="left", padx=6)
        self.body_stack = ttk.Frame(f)
        self.body_stack.pack(fill="both", expand=True)
        self.none_lbl = ttk.Label(self.body_stack, text="This request does not have a body.", style="Subtle.TLabel")
        self.raw_frame, self.raw_txt = make_text(self.body_stack, wrap="none")
        self.urlenc = KVEditor(self.body_stack)
        self.formdata = KVEditor(self.body_stack, columns=("on", "key", "ftype", "value", "description"),
                                 hint="Click Type to switch text/file")
        self.nb.add(f, text="Body")
        self._other_body = {}
        self._body_mode_changed()

    def _body_mode_changed(self):
        for w in (self.none_lbl, self.raw_frame, self.urlenc, self.formdata):
            w.pack_forget()
        m = self.body_mode.get()
        {"none": self.none_lbl, "raw": self.raw_frame, "urlencoded": self.urlenc,
         "formdata": self.formdata}.get(m, self.none_lbl).pack(fill="both", expand=True, pady=2)
        state = "readonly" if m == "raw" else "disabled"
        self.lang_cb.configure(state=state)
        self.beautify_btn.configure(state="normal" if m == "raw" else "disabled")

    def _beautify(self):
        s = get_text(self.raw_txt)
        try:
            if self.raw_lang.get() == "json":
                set_text(self.raw_txt, json.dumps(json.loads(s), indent=2, ensure_ascii=False))
            elif self.raw_lang.get() == "xml":
                out = core.pretty_xml(s.strip())
                if not s.lstrip().startswith("<?xml"):          # don't add a declaration that wasn't there
                    out = out.split("\n", 1)[1] if out.startswith("<?xml") and "\n" in out else out
                set_text(self.raw_txt, out)
        except Exception as e:
            messagebox.showwarning("Beautify", f"Body is not valid {self.raw_lang.get().upper()}:\n{e}\n\n"
                                   "(Tip: {{variables}} outside of quotes make JSON invalid.)", parent=self)

    # ---- scripts tab
    def _build_scripts_tab(self):
        f = ttk.Frame(self.nb)
        top = ttk.Frame(f)
        top.pack(fill="x", pady=(3, 2))
        self.js_lbl = ttk.Label(top, text="", style="Warn.TLabel")
        self.js_lbl.pack(side="left")
        self.js_btn = ttk.Button(top, text="View imported JavaScript", command=self._show_js)
        ttk.Button(top, text="Scripting help", command=self.app.show_script_help).pack(side="right")
        inner = ttk.Notebook(f)
        inner.pack(fill="both", expand=True)
        pf, self.pre_txt = make_text(inner, wrap="none")
        tf, self.test_txt = make_text(inner, wrap="none")
        inner.add(pf, text="Pre-request (Python)")
        inner.add(tf, text="Tests (Python)")
        self.scripts_nb = inner
        self.nb.add(f, text="Scripts")

    def _show_js(self):
        if not self.item:
            return
        blocks = [f"// ---- {listen} ----\n{src}" for listen, src in core.js_scripts(self.item)]
        self.app.show_text_window("Imported Postman JavaScript (not executed)",
                                  "\n\n".join(blocks) + "\n\n// Port these to Python in the Scripts tab. "
                                  "See Help > Scripting help for the pm API.")

    # ---- params <-> url sync
    def _url_changed(self):
        if self._syncing:
            return
        raw = self.url_var.get()
        qs = raw.split("#", 1)[0].partition("?")[2]
        parsed = core.parse_query(qs) if qs else []
        old = self.params.get_items()
        typed = {e["key"] for e in parsed}
        disabled = [e for e in old if not core.is_on(e) and e.get("key") not in typed]
        desc = {e["key"]: e.get("description") for e in old if e.get("description")}
        for e in parsed:
            if e["key"] in desc:
                e["description"] = desc[e["key"]]
        self._syncing = True
        try:
            self.params.set_items(parsed + disabled)
        finally:
            self._syncing = False
        self._sync_path_vars(raw)

    def _path_vars_changed(self):
        for e in self.path_vars.get_items():
            self._pv_cache[e["key"]] = e
        self._update_tab_counts()

    def _sync_path_vars(self, raw):
        """Show one Path Variables row per :name in the URL, keeping values already entered."""
        cur = self.path_vars.get_items()
        for e in cur:
            self._pv_cache[e["key"]] = e
        names = core.path_var_names(raw)
        if names != [e["key"] for e in cur]:
            self.path_vars.set_items(core.merge_path_vars(raw, list(self._pv_cache.values())))
        if names and not self.path_vars.winfo_manager():
            self.path_vars.pack(side="bottom", fill="x", pady=(8, 0), before=self.params)
        elif not names and self.path_vars.winfo_manager():
            self.path_vars.pack_forget()
        self._update_tab_counts()

    def _update_tab_counts(self):
        if not self.item:
            return
        n = len(self.params.get_items()) + len(self.path_vars.get_items())
        self.nb.tab(0, text=f"Params ({n})" if n else "Params")

    def _params_changed(self):
        if self._syncing:
            return
        raw = self.url_var.get()
        base = raw.split("?", 1)[0]
        q = core.build_query(self.params.get_items())
        self._syncing = True
        try:
            self.url_var.set(base + ("?" + q if q else ""))
        finally:
            self._syncing = False

    # ---- load / collect
    def load(self, item, collection, parents):
        self.item, self.collection = item, collection
        r = item.get("request") or {}
        names = [collection["info"]["name"]] + [p.get("name", "") for p in parents] if collection else []
        self.crumb.configure(text="  /  ".join(names + [item.get("name", "")]))
        self._syncing = True
        try:
            self.method_var.set((r.get("method") or "GET").upper())
            self.url_var.set(core.url_raw(r.get("url")))
            self.params.set_items(core.url_query_entries(r.get("url")))
            self._pv_cache = {}
            self.path_vars.set_items(core.url_path_vars(r.get("url")))
        finally:
            self._syncing = False
        self._sync_path_vars(self.url_var.get())
        self.headers.set_items(r.get("header"))
        body = r.get("body") or {}
        mode = body.get("mode") or "none"
        self._other_body = {}
        if mode not in ("none", "raw", "urlencoded", "formdata"):
            self._other_body = copy.deepcopy(body)        # graphql / file: kept untouched
            mode = "none"
        self.body_mode.set(mode)
        set_text(self.raw_txt, body.get("raw") or "")
        self.raw_lang.set((((body.get("options") or {}).get("raw") or {}).get("language")) or "json")
        self.urlenc.set_items(body.get("urlencoded"))
        self.formdata.set_items(body.get("formdata"))
        self._body_mode_changed()
        if self._other_body:
            self.none_lbl.configure(text=f"Body mode '{self._other_body.get('mode')}' (from Postman) is kept "
                                         "and sent as-is; it can't be edited here.")
        else:
            self.none_lbl.configure(text="This request does not have a body.")
        auth, owner = core.effective_auth({"request": {}}, parents, collection)
        note = (f"Inherits '{auth['type']}' auth from '{owner}'." if auth
                else "No parent folder/collection defines auth, so none is sent.")
        self.auth.set_auth(r.get("auth"), inherit_note=note)
        set_text(self.pre_txt, core.get_script(item, "prerequest"))
        set_text(self.test_txt, core.get_script(item, "test"))
        js = core.js_scripts(item)
        if js:
            self.js_lbl.configure(text=f"⚠ {len(js)} Postman JavaScript script(s) imported - kept in the file, "
                                       "not executed (pm.request.headers.add lines are applied).")
            self.js_btn.pack(side="left", padx=6)
        else:
            self.js_lbl.configure(text="Scripts are Python. Use the `pm` object (pm.environment, pm.response, pm.test…).")
            self.js_btn.pack_forget()
        set_text(self.desc_txt, r.get("description") if isinstance(r.get("description"), str)
                 else core.describe(r))
        tabs = [(1, "Params", len(self.params.get_items()) + len(self.path_vars.get_items())),
                (2, "Headers", len(r.get("header") or []))]
        for idx, name, n in tabs:
            self.nb.tab(idx - 1, text=f"{name} ({n})" if n else name)

    def collect(self):
        """Write editor state back into self.item. Returns True if anything changed."""
        if not self.item:
            return False
        before = json.dumps(self.item, sort_keys=True, default=str)
        r = dict(self.item.get("request") or {})
        r["method"] = (self.method_var.get() or "GET").upper().strip()
        r["url"] = core.url_to_obj(self.url_var.get().strip(), self.params.get_items() or None,
                                   self.path_vars.get_items())
        r["header"] = self.headers.get_items()
        mode = self.body_mode.get()
        if mode == "none":
            if self._other_body:
                r["body"] = self._other_body
            else:
                r.pop("body", None)
        elif mode == "raw":
            r["body"] = {"mode": "raw", "raw": get_text(self.raw_txt),
                         "options": {"raw": {"language": self.raw_lang.get()}}}
        elif mode == "urlencoded":
            r["body"] = {"mode": "urlencoded", "urlencoded": self.urlenc.get_items()}
        elif mode == "formdata":
            r["body"] = {"mode": "formdata", "formdata": self.formdata.get_items()}
        a = self.auth.get_auth()
        if a is None:
            r.pop("auth", None)
        else:
            r["auth"] = a
        d = get_text(self.desc_txt).strip()
        if d:
            r["description"] = d
        else:
            r.pop("description", None)
        self.item["request"] = r
        core.set_python_script(self.item, "prerequest", get_text(self.pre_txt))
        core.set_python_script(self.item, "test", get_text(self.test_txt))
        return before != json.dumps(self.item, sort_keys=True, default=str)


# =============================================================================== dialogs
class EnvironmentManager(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("Manage Environments")
        fit_window(self, 1040, 560)
        self.transient(app.root)
        self.current = None            # env dict or "globals"
        pw = ttk.PanedWindow(self, orient="horizontal")
        pw.pack(fill="both", expand=True, padx=8, pady=8)
        left = ttk.Frame(pw)
        self.lb = tk.Listbox(left, exportselection=False, font=UI, activestyle="none", width=28,
                             relief="flat", highlightthickness=1)
        themed(lambda: self.lb.configure(bg=P["surface"], fg=P["fg"], selectbackground=P["select_bg"],
                                         selectforeground=P["select_fg"], highlightbackground=P["border"],
                                         highlightcolor=P["accent"]))
        self.lb.pack(fill="both", expand=True)
        self.lb.bind("<<ListboxSelect>>", lambda e: self._select())
        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=4)
        for txt, cmd in (("New", self.new), ("Duplicate", self.dup), ("Rename", self.rename),
                         ("Delete", self.delete)):
            ttk.Button(btns, text=txt, command=cmd, width=9).pack(side="left", padx=1)
        btns2 = ttk.Frame(left)
        btns2.pack(fill="x")
        ttk.Button(btns2, text="Import…", command=self.import_env).pack(side="left", padx=1)
        ttk.Button(btns2, text="Export…", command=self.export_env).pack(side="left", padx=1)
        ttk.Button(btns2, text="Set Active", command=self.set_active).pack(side="left", padx=1)
        pw.add(left, weight=1)
        right = ttk.Frame(pw)
        self.head = ttk.Label(right, text="", style="Heading2.TLabel")
        self.head.pack(fill="x")
        note = ttk.Label(right, style="Subtle.TLabel", wraplength=dp(self, 640), justify="left",
                  text="Click ☑ to enable/disable. Click Type to make a value 'secret': it is encrypted with your "
                       "Windows account, can't be viewed or exported, and is only sent to its allowed hosts. "
                       "client_id / client_secret / password / api_key variables are always protected.")
        note.pack(fill="x", pady=(0, 4))
        wrap_to_width(note)
        self.kv = KVEditor(right, columns=("on", "key", "value", "type"), style="enabled",
                           on_change=self._changed, height=16, secret_handler=self._edit_secret)
        self.kv.pack(fill="both", expand=True)
        pw.add(right, weight=3)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.reload(select=app.ws.active_env())

    def reload(self, select=None):
        self.lb.delete(0, "end")
        self.lb.insert("end", "🌐  Globals")
        for e in self.app.ws.environments:
            mark = "  ●" if e.get("id") == self.app.ws.active_env_id else ""
            self.lb.insert("end", "     " + e.get("name", "?") + mark)
        idx = 0
        if select is not None and select in self.app.ws.environments:
            idx = self.app.ws.environments.index(select) + 1
        self.lb.selection_set(idx)
        self._select()

    def _sel_env(self):
        s = self.lb.curselection()
        if not s or s[0] == 0:
            return None
        return self.app.ws.environments[s[0] - 1]

    def _select(self):
        self.kv._commit_edit()
        s = self.lb.curselection()
        if not s:
            return
        if s[0] == 0:
            self.current = "globals"
            self.head.configure(text="Globals (available in every environment)")
            self.kv.set_items(self.app.ws.globals)
        else:
            self.current = self.app.ws.environments[s[0] - 1]
            self.head.configure(text=self.current.get("name"))
            self.kv.set_items(self.current.get("values"))

    def _changed(self):
        items = self.kv.get_items()
        if self.current == "globals":
            self.app.ws.globals[:] = items
        elif self.current is not None:
            self.current["values"] = items
        plain = any(e.get("value") and (core.is_secret(e) or core.SENSITIVE_KEY_RE.search(e.get("key", "")))
                    for e in items)
        self.app.save_workspace()           # encrypts any plain-text secret before writing
        if plain:
            self.kv.set_items(self.app.ws.globals if self.current == "globals" else self.current["values"])

    def _host_source(self):
        if isinstance(self.current, dict):
            return self.kv.get_items()
        act = self.app.ws.active_env()
        return act.get("values") if act else []

    def _edit_secret(self, row, initial=""):
        hosts = row["_extra"].get(core.HOSTS_KEY) or core.default_secret_hosts(self._host_source())
        d = SecretDialog(self, row["key"], hosts, initial)
        if not d.result:
            return False
        value, hosts = d.result
        tmp = {}
        try:
            core.set_protected(tmp, value, hosts)
        except core.SecretError as e:
            messagebox.showerror("Protected value", str(e), parent=self)
            return False
        row["type"], row["value"] = "secret", ""
        row["_extra"] = {**row["_extra"], core.PROTECTED_KEY: tmp[core.PROTECTED_KEY],
                         core.HOSTS_KEY: tmp[core.HOSTS_KEY]}
        return True

    def new(self):
        name = simpledialog.askstring("New environment", "Name:", parent=self)
        if name:
            e = core.new_environment(name)
            self.app.ws.environments.append(e)
            self.app.save_workspace()
            self.app.refresh_env_combo()
            self.reload(select=e)

    def dup(self):
        e = self._sel_env()
        if e:
            c = copy.deepcopy(e)
            c["id"], c["name"] = core.new_id(), e["name"] + " Copy"
            self.app.ws.environments.append(c)
            self.app.save_workspace()
            self.app.refresh_env_combo()
            self.reload(select=c)

    def rename(self):
        e = self._sel_env()
        if e:
            name = simpledialog.askstring("Rename", "Name:", initialvalue=e["name"], parent=self)
            if name:
                e["name"] = name
                self.app.save_workspace()
                self.app.refresh_env_combo()
                self.reload(select=e)

    def delete(self):
        e = self._sel_env()
        if e and messagebox.askyesno("Delete", f"Delete environment '{e['name']}'?", parent=self):
            self.app.ws.environments.remove(e)
            if self.app.ws.active_env_id == e.get("id"):
                self.app.ws.active_env_id = None
            self.app.save_workspace()
            self.app.refresh_env_combo()
            self.reload()

    def set_active(self):
        e = self._sel_env()
        self.app.ws.active_env_id = e.get("id") if e else None
        self.app.save_workspace()
        self.app.refresh_env_combo()
        self.reload(select=e)

    def import_env(self):
        self.app.import_files(parent=self)
        self.reload()

    def export_env(self):
        self.kv._commit_edit()
        if self.current == "globals":
            p = filedialog.asksaveasfilename(parent=self, defaultextension=".json",
                                             initialfile="globals.postman_globals.json")
            if p:
                n = core.export_globals(self.app.ws.globals, p)
                if n:
                    messagebox.showinfo("Export", f"{n} protected value(s) were left blank in the export.",
                                        parent=self)
        elif self.current:
            self.app.export_environment(self.current, parent=self)

    def close(self):
        self.kv._commit_edit()
        self.app.env_manager = None
        self.destroy()


class NodeSettingsDialog(tk.Toplevel):
    """Settings for a collection or folder: auth, variables, scripts, description."""

    def __init__(self, app, node, is_collection):
        super().__init__(app.root)
        self.app, self.node, self.is_collection = app, node, is_collection
        name = node["info"]["name"] if is_collection else node.get("name")
        self.title(f"{'Collection' if is_collection else 'Folder'} settings - {name}")
        fit_window(self, 860, 560)
        self.transient(app.root)
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.auth = AuthPanel(nb, allow_inherit=not is_collection, on_get_token=app.get_token_dialog)
        self.auth.set_auth(node.get("auth"), inherit_note="Requests in this folder inherit the parent's auth.")
        nb.add(self.auth, text="Authorization")
        self.vars = None
        if is_collection:
            f = ttk.Frame(nb)
            ttk.Label(f, text="Collection variables travel with the collection on export. "
                              "Environment values override them.", style="Subtle.TLabel").pack(fill="x")
            self.vars = KVEditor(f, columns=("on", "key", "value", "description"))
            self.vars.pack(fill="both", expand=True)
            self.vars.set_items(node.get("variable"))
            nb.add(f, text="Variables")
        pf, self.pre = make_text(nb)
        set_text(self.pre, core.get_script(node, "prerequest"))
        nb.add(pf, text="Pre-request (Python)")
        tf, self.tests = make_text(nb)
        set_text(self.tests, core.get_script(node, "test"))
        nb.add(tf, text="Tests (Python)")
        df, self.desc = make_text(nb, wrap="word", font=UI)
        holder = node["info"] if is_collection else node
        set_text(self.desc, core.describe(holder))
        nb.add(df, text="Description")
        b = ttk.Frame(self)
        b.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(b, text="Save", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right", padx=4)

    def ok(self):
        a = self.auth.get_auth()
        if a is None:
            self.node.pop("auth", None)
        else:
            self.node["auth"] = a
        if self.vars is not None:
            self.node["variable"] = self.vars.get_items()
        core.set_python_script(self.node, "prerequest", get_text(self.pre))
        core.set_python_script(self.node, "test", get_text(self.tests))
        holder = self.node["info"] if self.is_collection else self.node
        d = get_text(self.desc).strip()
        if d:
            holder["description"] = d
        else:
            holder.pop("description", None)
        self.app.save_workspace()
        self.app.reload_editor()
        self.destroy()


# =============================================================================== runner window
class RunnerWindow(tk.Toplevel):
    def __init__(self, app, collection=None, folder=None):
        super().__init__(app.root)
        self.app = app
        self.title("Podman Runner")
        fit_window(self, 1280, 820, 900, 560)
        self.q = queue.Queue()
        self.runner = None
        self.results = []
        self.data_rows = []
        self.seq_map = {}

        pw = ttk.PanedWindow(self, orient="horizontal")
        pw.pack(fill="both", expand=True, padx=8, pady=8)
        left = ttk.Frame(pw)
        pw.add(left, weight=2)
        right = ttk.Frame(pw)
        pw.add(right, weight=5)

        ttk.Label(left, text="Collection", font=("Segoe UI Semibold", 9)).pack(anchor="w")
        self.coll_cb = ttk.Combobox(left, state="readonly",
                                    values=[c["info"]["name"] for c in app.ws.collections])
        self.coll_cb.pack(fill="x")
        self.coll_cb.bind("<<ComboboxSelected>>", lambda e: self._load_sequence())
        ttk.Label(left, text="Requests in run order (click ☑ to include)", style="Subtle.TLabel").pack(
            anchor="w", pady=(8, 0))
        sf = ttk.Frame(left)
        sf.pack(fill="both", expand=True)
        self.seq = ttk.Treeview(sf, columns=("on", "m", "n"), show="headings", height=6)
        for c, t, w in (("on", "", 30), ("m", "Method", 60), ("n", "Request", 240)):
            self.seq.heading(c, text=t)
            self.seq.column(c, width=dp(self, w), stretch=c == "n", anchor="center" if c != "n" else "w")
        sb = ttk.Scrollbar(sf, orient="vertical", command=self.seq.yview)
        self.seq.configure(yscrollcommand=sb.set)
        self.seq.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.seq.bind("<Button-1>", self._toggle_seq)
        sel = ttk.Frame(left)
        sel.pack(fill="x", pady=2)
        ttk.Button(sel, text="Select all", command=lambda: self._select_all(True)).pack(side="left")
        ttk.Button(sel, text="Select none", command=lambda: self._select_all(False)).pack(side="left", padx=3)

        opts = ttk.LabelFrame(left, text="Run settings", padding=6)
        opts.pack(fill="x", pady=6)
        opts.columnconfigure(1, weight=1)
        ttk.Label(opts, text="Environment").grid(row=0, column=0, sticky="w")
        self.env_names = ["No Environment"] + [e["name"] for e in app.ws.environments]
        self.env_cb = ttk.Combobox(opts, state="readonly", values=self.env_names)
        self.env_cb.grid(row=0, column=1, sticky="ew", pady=2)
        act = app.ws.active_env()
        self.env_cb.current(app.ws.environments.index(act) + 1 if act else 0)
        ttk.Label(opts, text="Iterations").grid(row=1, column=0, sticky="w")
        self.iter_var = tk.StringVar(value="1")
        ttk.Spinbox(opts, from_=1, to=10000, textvariable=self.iter_var, width=8).grid(row=1, column=1, sticky="w")
        ttk.Label(opts, text="Delay (ms)").grid(row=2, column=0, sticky="w")
        self.delay_var = tk.StringVar(value="0")
        ttk.Spinbox(opts, from_=0, to=600000, increment=100, textvariable=self.delay_var, width=8).grid(
            row=2, column=1, sticky="w")
        ttk.Label(opts, text="Data file").grid(row=3, column=0, sticky="w")
        df = ttk.Frame(opts)
        df.grid(row=3, column=1, sticky="ew")
        ttk.Button(df, text="Select…", command=self._pick_data).pack(side="left")
        ttk.Button(df, text="Clear", command=self._clear_data).pack(side="left", padx=2)
        self.data_lbl = ttk.Label(opts, text="No data file (CSV or JSON rows -> {{column}} variables)",
                                  style="Subtle.TLabel", wraplength=dp(self, 330))
        self.data_lbl.grid(row=6, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self.persist_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Keep variable values set by scripts", variable=self.persist_var).grid(
            row=4, column=0, columnspan=2, sticky="w")
        self.bail_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Stop run on first failure", variable=self.bail_var).grid(
            row=5, column=0, columnspan=2, sticky="w")
        rb = ttk.Frame(left)
        rb.pack(fill="x")
        self.run_btn = ttk.Button(rb, text="▶  Run", style="Accent.TButton", command=self.start)
        self.run_btn.pack(side="left", fill="x", expand=True, ipady=3)
        self.stop_btn = ttk.Button(rb, text="■ Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=4, ipady=3)

        top = ttk.Frame(right)
        top.pack(fill="x")
        ttk.Button(top, text="Export CSV…", command=self.export_csv).pack(side="right")
        ttk.Button(top, text="Export JSON report…", command=self.export_json).pack(side="right", padx=4)
        self.summary_lbl = ttk.Label(top, text="Configure the run on the left and press Run.",
                                     font=("Segoe UI Semibold", 10))
        self.summary_lbl.pack(side="left")
        self.progress = ttk.Progressbar(right, mode="determinate")
        self.progress.pack(fill="x", pady=4)
        rp = ttk.PanedWindow(right, orient="vertical")
        rp.pack(fill="both", expand=True)
        tf = ttk.Frame(rp)
        cols = (("i", "#", 40), ("it", "Iter", 40), ("n", "Request", 230), ("m", "Method", 60),
                ("u", "URL", 300), ("s", "Status", 90), ("t", "Time", 70), ("r", "Tests", 80))
        self.res_tree = ttk.Treeview(tf, columns=[c[0] for c in cols], show="headings")
        for c, t, w in cols:
            self.res_tree.heading(c, text=t)
            self.res_tree.column(c, width=dp(self, w), stretch=c in ("n", "u"), anchor="w" if c in ("n", "u") else "center")
        themed(lambda: (self.res_tree.tag_configure("pass", foreground=P["ok"]),
                        self.res_tree.tag_configure("fail", foreground=P["err"]),
                        self.res_tree.tag_configure("skip", foreground=P["fg_subtle"])))
        ys = ttk.Scrollbar(tf, orient="vertical", command=self.res_tree.yview)
        self.res_tree.configure(yscrollcommand=ys.set)
        self.res_tree.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        self.res_tree.bind("<<TreeviewSelect>>", self._show_result)
        rp.add(tf, weight=2)
        self.detail = ResponseView(rp, app)
        rp.add(self.detail, weight=3)

        idx = app.ws.collections.index(collection) if collection in app.ws.collections else 0
        if app.ws.collections:
            self.coll_cb.current(idx)
            self._load_sequence(only_folder=folder)
        self.protocol("WM_DELETE_WINDOW", self.close)

    # ---- sequence
    def _collection(self):
        i = self.coll_cb.current()
        return self.app.ws.collections[i] if i >= 0 else None

    def _load_sequence(self, only_folder=None):
        self.seq.delete(*self.seq.get_children())
        self.seq_map = {}
        c = self._collection()
        if not c:
            return
        for n, (item, parents) in enumerate(core.flatten(c["item"])):
            on = only_folder is None or only_folder in parents
            label = " / ".join([p.get("name", "") for p in parents] + [item.get("name", "")])
            m = (item["request"].get("method") or "GET").upper()
            iid = str(n)
            self.seq.insert("", "end", iid=iid, values=("☑" if on else "☐", m, label))
            self.seq_map[iid] = [on, item, parents]

    def _toggle_seq(self, e):
        if self.seq.identify_column(e.x) != "#1":
            return
        iid = self.seq.identify_row(e.y)
        if iid:
            s = self.seq_map[iid]
            s[0] = not s[0]
            self.seq.set(iid, "on", "☑" if s[0] else "☐")

    def _select_all(self, on):
        for iid, s in self.seq_map.items():
            s[0] = on
            self.seq.set(iid, "on", "☑" if on else "☐")

    def _pick_data(self):
        p = filedialog.askopenfilename(parent=self, filetypes=[("CSV / JSON", "*.csv *.json"), ("All", "*.*")])
        if not p:
            return
        try:
            self.data_rows = core.load_data_file(p)
        except Exception as e:
            messagebox.showerror("Data file", str(e), parent=self)
            return
        cols = sorted({k for r in self.data_rows for k in r})
        self.data_lbl.configure(text=f"{os.path.basename(p)}: {len(self.data_rows)} rows ({', '.join(cols)[:60]})")
        self.iter_var.set(str(len(self.data_rows) or 1))

    def _clear_data(self):
        self.data_rows = []
        self.data_lbl.configure(text="none (CSV or JSON)")

    # ---- run
    def start(self):
        c = self._collection()
        if not c:
            return
        self.app.commit_editor()
        seq = [(s[1], tuple(s[2])) for iid, s in sorted(self.seq_map.items(), key=lambda kv: int(kv[0])) if s[0]]
        if not seq:
            messagebox.showinfo("Runner", "Select at least one request.", parent=self)
            return
        ei = self.env_cb.current()
        env = self.app.ws.environments[ei - 1] if ei > 0 else None
        if env is not None and not self.persist_var.get():
            env = copy.deepcopy(env)
        coll = c if self.persist_var.get() else copy.deepcopy(c)
        if coll is not c:      # deep copy: rebuild sequence against the copy
            seq = core.flatten(coll["item"])
            wanted = [s[0] for iid, s in sorted(self.seq_map.items(), key=lambda kv: int(kv[0]))]
            seq = [x for x, on in zip(seq, wanted) if on]
        glob = self.app.ws.globals if self.persist_var.get() else copy.deepcopy(self.app.ws.globals)
        try:
            iters = int(self.iter_var.get() or 1)
            delay = int(self.delay_var.get() or 0)
        except ValueError:
            messagebox.showerror("Runner", "Iterations and delay must be numbers.", parent=self)
            return
        self.results = []
        self.res_tree.delete(*self.res_tree.get_children())
        self.detail.clear()
        self.runner = core.Runner(coll, seq, env, glob, iterations=iters, delay_ms=delay,
                                  data_rows=self.data_rows, bail=self.bail_var.get(),
                                  settings=dict(self.app.ws.settings),
                                  on_event=lambda k, p: self.q.put((k, p)))
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.summary_lbl.configure(text="Running…")
        threading.Thread(target=self.runner.run, daemon=True).start()
        self.after(50, self._poll)

    def stop(self):
        if self.runner:
            self.runner.stop()
            self.summary_lbl.configure(text="Stopping after the current request…")

    def _poll(self):
        done = False
        try:
            while True:
                kind, p = self.q.get_nowait()
                if kind == "start":
                    self.progress.configure(maximum=max(1, p["total"]), value=0)
                elif kind == "result":
                    self._add_result(p)
                elif kind == "log":
                    self.app.status("Runner: " + p)
                elif kind == "done":
                    done = True
                    self._finish(p)
        except queue.Empty:
            pass
        if not done and self.winfo_exists():
            self.after(80, self._poll)

    def _add_result(self, r: core.Result):
        self.results.append(r)
        n = len(self.results)
        if r.response is not None:
            status, t = f"{r.response.code} {r.response.reason}"[:18], f"{r.response.elapsed_ms:.0f} ms"
        else:
            status, t = ("skipped" if r.skipped else "ERROR"), ""
        tp = sum(1 for x in r.tests if x[1])
        tag = "skip" if r.skipped else ("pass" if r.passed else "fail")
        self.res_tree.insert("", "end", iid=str(n - 1),
                             values=(n, r.iteration + 1, r.name, r.method, r.url, status, t,
                                     f"{tp}/{len(r.tests)}" if r.tests else "-"), tags=(tag,))
        self.res_tree.see(str(n - 1))
        mx = float(self.progress.cget("maximum"))
        if n > mx:
            self.progress.configure(maximum=n)
        self.progress.configure(value=n)
        s = self.runner.summary() if self.runner else {}
        self.summary_lbl.configure(text=self._summary_text(s))

    @staticmethod
    def _summary_text(s):
        return (f"Requests: {s.get('requests', 0)}   Errors: {s.get('failed_requests', 0)}   "
                f"Tests passed: {s.get('tests_passed', 0)}   failed: {s.get('tests_failed', 0)}   "
                f"Avg: {s.get('avg_ms', 0):.0f} ms")

    def _finish(self, s):
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.summary_lbl.configure(text=("⏹ Stopped.  " if s.get("stopped") else "✔ Done.  ")
                                   + self._summary_text(s) + f"   Duration: {s['duration_s']:.1f}s")
        self.progress.configure(value=float(self.progress.cget("maximum")))
        if self.persist_var.get():
            self.app.save_workspace()
            self.app.reload_editor()
            if self.app.env_manager:
                self.app.env_manager._select()

    def _show_result(self, e):
        s = self.res_tree.selection()
        if s:
            self.detail.show(self.results[int(s[0])])

    def export_json(self):
        if not self.results:
            return
        p = filedialog.asksaveasfilename(parent=self, defaultextension=".json", initialfile="run-report.json")
        if p:
            rep = {"collection": self.coll_cb.get(), "environment": self.env_cb.get(),
                   "run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "summary": self.runner.summary() if self.runner else {},
                   "results": [r.to_dict() for r in self.results]}
            with open(p, "w", encoding="utf-8") as fh:
                json.dump(rep, fh, indent=2, ensure_ascii=False)
            self.app.status(f"Saved {p}")

    def export_csv(self):
        if not self.results:
            return
        import csv
        p = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", initialfile="run-report.csv")
        if p:
            with open(p, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["iteration", "request", "method", "url", "status", "time_ms", "tests_passed",
                            "tests_failed", "error"])
                for r in self.results:
                    w.writerow([r.iteration + 1, r.name, r.method, r.url,
                                r.response.code if r.response is not None else "",
                                f"{r.response.elapsed_ms:.0f}" if r.response is not None else "",
                                sum(1 for t in r.tests if t[1]), sum(1 for t in r.tests if not t[1]),
                                r.error or ""])
            self.app.status(f"Saved {p}")

    def close(self):
        if self.runner:
            self.runner.stop()
        self.destroy()


# =============================================================================== main app
SCRIPT_HELP = """PODMAN SCRIPTING  (pre-request and test scripts are plain Python)

Objects available in every script
  pm.environment.get(key) / .set(key, value) / .unset(key) / .has(key)
  pm.collectionVariables.get / .set          pm.globals.get / .set
  pm.variables.get(key)        -> resolved value (local > data > environment > collection > global)
  pm.variables.set(key, value) -> local, for this request only
  pm.iterationData.get(key)    -> current row of the Runner data file
  pm.info["requestName"], pm.info["iteration"]
  pm.request.method / .url / .headers.get(name) / pm.request.addHeader(name, value)   (pre-request)
  pm.sendRequest(method, url, headers=None, body=None)  -> Response (synchronous)
  json, re, time, datetime are imported; print() goes to the Console tab.

Response (tests)
  pm.response.code         200
  pm.response.status       "OK"
  pm.response.json()       parsed JSON           pm.response.text     body as str
  pm.response.headers.get("Content-Type")        pm.response.responseTime   (ms)

Tests
  pm.test("Status is 200", pm.response.code == 200)

  def has_id():
      assert "id" in pm.response.json(), "no id in body"
  pm.test("Body has id", has_id)

  @pm.test("Invoice is approved")
  def _():
      assert pm.response.json()["status"] == "approved"

Runner flow control
  pm.execution.setNextRequest("Request name")   # jump (loops allowed - great for Coupa paging)
  pm.execution.setNextRequest(None)             # stop this iteration
  pm.execution.skipRequest()                    # in a pre-request script: don't send

Order: collection -> folder -> request pre-request scripts, send, then collection -> folder -> request tests.

Examples
  # save an id for the next request
  pm.environment.set("invoice_id", pm.response.json()[0]["id"])

  # Coupa paging: keep fetching while full pages come back
  rows = pm.response.json()
  if len(rows) == 50:
      pm.environment.set("offset", str(int(pm.environment.get("offset")) + 50))
      pm.execution.setNextRequest(pm.info["requestName"])

Imported Postman JavaScript is kept in the file (so re-exporting to Postman keeps it) but is not run.
"""


class RequestTab:
    """One open request: the item, its collection, and its last response."""

    def __init__(self, item, coll):
        self.item = item
        self.coll = coll
        self.result = None
        self.sending = False


class TabBar(tk.Frame):
    """Postman-style strip of open request tabs (scrolls horizontally when full)."""
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.right = tk.Frame(self)
        self.right.pack(side="right", fill="y")
        self.buttons = []
        for text, cmd in ((" + ", lambda e: self.app.new_request_here()), (" ▾ ", self._more_menu)):
            lbl = tk.Label(self.right, text=text, font=("Segoe UI", 11), cursor="hand2")
            lbl.pack(side="left", fill="y")
            lbl.bind("<Button-1>", cmd)
            lbl.bind("<Enter>", lambda e, w=lbl: w.configure(bg=P["hover"]))
            lbl.bind("<Leave>", lambda e, w=lbl: w.configure(bg=P["surface_alt"]))
            self.buttons.append(lbl)
        self.canvas = tk.Canvas(self, height=32, highlightthickness=0, bd=0, xscrollincrement=40)
        self.canvas.pack(side="left", fill="x", expand=True)
        self.inner = tk.Frame(self.canvas)
        self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner)
        for w in (self.canvas, self.inner):
            w.bind("<MouseWheel>", self._wheel)
        self.tab_widgets = {}
        self._last = ([], None)
        themed(self._recolor)

    def _recolor(self):
        bg = P["surface_alt"]
        for w in (self, self.right, self.canvas, self.inner):
            w.configure(bg=bg)
        for b in self.buttons:
            b.configure(bg=bg, fg=P["fg_strong"])
        self.render(*self._last)

    def _on_inner(self, e=None):
        self.canvas.configure(scrollregion=(0, 0, self.inner.winfo_reqwidth(), self.inner.winfo_reqheight()),
                              height=max(28, self.inner.winfo_reqheight()))

    def _wheel(self, e):
        self.canvas.xview_scroll(-1 if e.delta > 0 else 1, "units")

    def render(self, tabs, active):
        self._last = (tabs, active)
        for w in self.inner.winfo_children():
            w.destroy()
        self.tab_widgets = {}
        if not tabs:
            tk.Label(self.inner, text="   No open requests - click one in the sidebar", bg=P["surface_alt"],
                     fg=P["fg_subtle"], font=UI, pady=7).pack(side="left")
            return
        for t in tabs:
            is_act = t is active
            bg = P["surface"] if is_act else P["surface_alt"]
            f = tk.Frame(self.inner, bg=bg)
            f.pack(side="left", fill="y", padx=(0, 1))
            bar = tk.Frame(f, bg=P["accent"] if is_act else bg, height=2)
            bar.pack(fill="x", side="top")
            body = tk.Frame(f, bg=bg)
            body.pack(fill="both", expand=True, padx=(8, 2), pady=(3, 4))
            m = ((t.item.get("request") or {}).get("method") or "GET").upper()
            name = t.item.get("name", "") or "(unnamed)"
            short = name if len(name) <= 28 else name[:27] + "…"
            ml = tk.Label(body, text=m, fg=method_color(m), bg=bg, font=("Segoe UI Semibold", 8))
            nl = tk.Label(body, text=short + ("  ⟳" if t.sending else ""), bg=bg,
                          fg=P["fg"] if is_act else P["fg_muted"], font=UI)
            x = tk.Label(body, text="✕", bg=bg, fg=P["fg_faint"], font=("Segoe UI", 8), cursor="hand2", padx=5)
            ml.pack(side="left")
            nl.pack(side="left", padx=(4, 0))
            x.pack(side="left", padx=(4, 0))
            for w in (f, bar, body, ml, nl):
                w.bind("<Button-1>", lambda e, t=t: self.after_idle(self.app.activate_tab, t))
                w.bind("<Button-2>", lambda e, t=t: self.after_idle(self.app.close_tab, t))
                w.bind("<Button-3>", lambda e, t=t: self._tab_menu(e, t))
                w.bind("<MouseWheel>", self._wheel)
            x.bind("<Button-1>", lambda e, t=t: self.after_idle(self.app.close_tab, t))
            x.bind("<Enter>", lambda e, w=x: w.configure(fg=P["err"]))
            x.bind("<Leave>", lambda e, w=x: w.configure(fg=P["fg_faint"]))
            self.tab_widgets[id(t)] = f
        self.after_idle(lambda: self._ensure_visible(active))

    def _ensure_visible(self, tab):
        w = self.tab_widgets.get(id(tab))
        if w is None or not w.winfo_exists():
            return
        self.update_idletasks()
        total = max(1, self.inner.winfo_reqwidth())
        view = self.canvas.winfo_width()
        left = self.canvas.canvasx(0)
        x, ww = w.winfo_x(), w.winfo_width()
        if x < left:
            self.canvas.xview_moveto(x / total)
        elif x + ww > left + view:
            self.canvas.xview_moveto((x + ww - view) / total)

    def _tab_menu(self, e, t):
        a = self.app
        m = tk.Menu(self, tearoff=0)
        m.add_command(label="Close  (Ctrl+W)", command=lambda: a.close_tab(t))
        m.add_command(label="Close Other Tabs", command=lambda: a.close_tabs([x for x in a.tabs if x is not t]))
        m.add_command(label="Close Tabs to the Right",
                      command=lambda: a.close_tabs(a.tabs[a.tabs.index(t) + 1:] if t in a.tabs else []))
        m.add_command(label="Close All Tabs", command=lambda: a.close_tabs(list(a.tabs)))
        m.add_separator()
        m.add_command(label="Show in Sidebar", command=lambda: a._select_obj(t.item))
        m.tk_popup(e.x_root, e.y_root)

    def _more_menu(self, e):
        a = self.app
        m = tk.Menu(self, tearoff=0)
        if not a.tabs:
            m.add_command(label="No open tabs", state="disabled")
        for t in a.tabs:
            meth = ((t.item.get("request") or {}).get("method") or "GET").upper()
            m.add_command(label=("● " if t is a.active_tab else "    ") + f"{meth:<7} {t.item.get('name', '')}"
                          + f"   -  {t.coll['info'].get('name', '')}",
                          command=lambda t=t: a.activate_tab(t))
        if a.tabs:
            m.add_separator()
            m.add_command(label="Close All Tabs", command=lambda: a.close_tabs(list(a.tabs)))
        m.tk_popup(e.x_root, e.y_root)


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.ws = core.Workspace().load()
        self.q = queue.Queue()
        self.node_map = {}
        self.tabs: list = []         # open RequestTab objects, in tab-strip order
        self.active_tab = None
        self.env_manager = None
        self._last_prep = None
        if self.ws.is_new and not self.ws.collections:
            self._add_coupa_starter(silent=True)
        self._style()
        self._icons = set_app_icons(root)
        want = 26 * root.winfo_fpixels("1i") / 96          # ~26 px at 100% display scaling
        self._logo_img = _logo_image(root, min(pm_logo.ICO_SIZES, key=lambda s: abs(s - want)))
        root.title(f"{core.APP_NAME}")
        fit_window(root, 1400, 860, 800, 500)
        self._menu()
        self._layout()
        self.refresh_tree()
        self.refresh_env_combo()
        self._bind_keys()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(60, self._poll)
        root.after(3000, self._check_system_theme)
        if not self._restore_tabs():
            first = core.flatten(self.ws.collections[0]["item"]) if self.ws.collections else []
            if first:
                self.open_request(first[0][0], self.ws.collections[0])
            else:
                self._show_empty()
                self.render_tabs()

    @property
    def current(self):
        """(item, collection) of the active tab, or None."""
        t = self.active_tab
        return (t.item, t.coll) if t else None

    # ---------------------------------------------------------------- setup
    def _style(self):
        theme.install(self.root)
        self.theme_var = tk.StringVar(value=self.ws.settings.get("theme", "light"))
        theme.apply(self.root, self.theme_var.get())

    def set_theme(self, name=None):
        name = name or self.theme_var.get()
        self.theme_var.set(name)
        theme.apply(self.root, name)
        self.ws.settings["theme"] = name
        self.ws.save()
        self.render_tabs()
        label = theme.THEMES[theme.resolve(name)][0]
        self.status(f"Theme: {label}" + ("  (matching Windows)" if name == theme.SYSTEM else ""))

    def _check_system_theme(self):
        """When 'Match Windows' is chosen, follow light/dark changes in Windows settings."""
        if self.theme_var.get() == theme.SYSTEM:
            want = theme.resolve(theme.SYSTEM)
            if P["dark"] != theme.THEMES[want][2]["dark"]:
                theme.apply(self.root, theme.SYSTEM)
                self.render_tabs()
        self.root.after(3000, self._check_system_theme)

    def _menu(self):
        m = tk.Menu(self.root)
        f = tk.Menu(m, tearoff=0)
        f.add_command(label="New Collection", command=self.new_collection)
        f.add_command(label="New Request", accelerator="Ctrl+N", command=self.new_request_here)
        f.add_command(label="Save Request", accelerator="Ctrl+S", command=self.save_current)
        f.add_separator()
        f.add_command(label="Import… (collections, environments, .postman)", accelerator="Ctrl+O",
                      command=self.import_files)
        f.add_command(label="Export Selected Collection…", command=lambda: self.export_collection(None, False))
        f.add_command(label="Export Selected Collection for Postman (no Python scripts)…",
                      command=lambda: self.export_collection(None, True))
        f.add_command(label="Export Active Environment…", command=lambda: self.export_environment(self.ws.active_env()))
        f.add_command(label="Export Everything as .postman bundle…", command=self.export_bundle)
        f.add_separator()
        f.add_command(label="Open Workspace Folder", command=self.open_ws_folder)
        f.add_command(label="Exit", command=self.on_close)
        m.add_cascade(label="File", menu=f)
        e = tk.Menu(m, tearoff=0)
        e.add_command(label="Manage Environments…", accelerator="Ctrl+E", command=self.open_env_manager)
        m.add_cascade(label="Environments", menu=e)
        r = tk.Menu(m, tearoff=0)
        r.add_command(label="Open Runner…", accelerator="Ctrl+R", command=lambda: self.open_runner())
        m.add_cascade(label="Runner", menu=r)
        fl = tk.Menu(m, tearoff=0)
        fl.add_command(label="Open Orchestrator…", command=self.open_flows)
        m.add_cascade(label="Orchestrator", menu=fl)
        st = tk.Menu(m, tearoff=0)
        self.verify_var = tk.BooleanVar(value=self.ws.settings.get("verify_ssl", True))
        st.add_checkbutton(label="Verify SSL certificates", variable=self.verify_var, command=self._settings_changed)
        st.add_command(label="Request timeout…", command=self._set_timeout)
        st.add_command(label="Clear cached OAuth tokens", command=lambda: (self._clear_tokens(),
                                                                         self.status("OAuth token cache cleared")))
        st.add_separator()
        tm = tk.Menu(st, tearoff=0)
        for key, (label, _base, _pal) in theme.THEMES.items():
            tm.add_radiobutton(label=label, value=key, variable=self.theme_var, command=self.set_theme)
        tm.add_separator()
        tm.add_radiobutton(label="Match Windows (light/dark)", value=theme.SYSTEM, variable=self.theme_var,
                           command=self.set_theme)
        st.add_cascade(label="Theme", menu=tm)
        m.add_cascade(label="Settings", menu=st)
        c = tk.Menu(m, tearoff=0)
        c.add_command(label="Add Coupa starter collection + environments", command=self._add_coupa_starter)
        m.add_cascade(label="Coupa", menu=c)
        h = tk.Menu(m, tearoff=0)
        h.add_command(label="Scripting help", command=self.show_script_help)
        h.add_command(label="About", command=lambda: messagebox.showinfo(
            "About", f"{core.APP_NAME} {core.APP_VERSION}\nA Postman-style API client in pure Python.\n\n"
                     f"Workspace: {self.ws.path}\nPython {sys.version.split()[0]}"))
        m.add_cascade(label="Help", menu=h)
        self.root.config(menu=m)

    def _layout(self):
        tb = ttk.Frame(self.root, padding=(8, 6))
        tb.pack(fill="x")
        ttk.Label(tb, text=" Podman", image=self._logo_img, compound="left",
                  style="Title.TLabel").pack(side="left")
        ttk.Button(tb, text="+ New", command=self.new_request_here).pack(side="left", padx=(16, 2))
        ttk.Button(tb, text="Import", command=self.import_files).pack(side="left", padx=2)
        ttk.Button(tb, text="Export", command=lambda: self.export_collection(None, False)).pack(side="left", padx=2)
        ttk.Button(tb, text="▶ Runner", command=lambda: self.open_runner()).pack(side="left", padx=2)
        ttk.Button(tb, text="⇢ Orchestrator", command=self.open_flows).pack(side="left", padx=2)
        ttk.Button(tb, text="⚙", width=3, command=self.open_env_manager).pack(side="right")
        self.env_cb = ttk.Combobox(tb, state="readonly", width=26)
        self.env_cb.pack(side="right", padx=4)
        self.env_cb.bind("<<ComboboxSelected>>", self._env_selected)
        ttk.Label(tb, text="Environment").pack(side="right")

        main = ttk.PanedWindow(self.root, orient="horizontal")
        main.pack(fill="both", expand=True, padx=6)
        left = ttk.Frame(main)
        main.add(left, weight=1)
        self.filter_var = tk.StringVar()
        fe = ttk.Entry(left, textvariable=self.filter_var)
        fe.pack(fill="x", pady=(0, 4))
        self.filter_var.trace_add("write", lambda *a: self.refresh_tree())
        self._placeholder(fe, self.filter_var, "Filter requests…")
        tf = ttk.Frame(left)
        tf.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(tf, show="tree", style="Side.Treeview", selectmode="browse")
        ys = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        self.tree.tag_configure("coll", font=("Segoe UI Semibold", 9))
        def tree_tags():
            self.tree.tag_configure("folder", foreground=P["fg_strong"])
            for m in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
                self.tree.tag_configure("m_" + m, foreground=method_color(m))
        themed(tree_tags)
        self.tree.bind("<<TreeviewSelect>>", self._tree_select)
        self.tree.bind("<Button-3>", self._tree_menu)
        self.tree.bind("<F2>", lambda e: self.rename_selected())
        self.tree.bind("<Delete>", lambda e: self.delete_selected())

        right_outer = ttk.Frame(main)
        main.add(right_outer, weight=4)
        self.tabbar = TabBar(right_outer, self)
        self.tabbar.pack(fill="x")
        right = ttk.PanedWindow(right_outer, orient="vertical")
        right.pack(fill="both", expand=True)
        self.editor = RequestEditor(right, self)
        right.add(self.editor, weight=3)
        self.resp = ResponseView(right, self)
        right.add(self.resp, weight=4)
        sb = ttk.Frame(self.root, padding=(8, 2))
        sb.pack(fill="x", side="bottom")
        self.status_lbl = ttk.Label(sb, text="Ready", style="Muted.TLabel")
        self.status_lbl.pack(side="left")
        ttk.Label(sb, text=f"Workspace: {self.ws.path}", style="Faint.TLabel").pack(side="right")
        self.root.after(100, lambda: main.sashpos(0, dp(self.root, 300)))

    def _placeholder(self, entry, var, text):
        def on_focus_in(e):
            if self._ph_showing:
                self._ph_showing = False
                entry.configure(style="TEntry")
                self._ph_active = True
                var.set("")
                self._ph_active = False
        def on_focus_out(e):
            if not var.get():
                self._ph_showing = True
                self._ph_active = True
                entry.configure(style="Placeholder.TEntry")
                var.set(text)
                self._ph_active = False
        self._ph_showing = False
        self._ph_text = text
        self._ph_entry = entry
        on_focus_out(None)
        entry.bind("<FocusIn>", on_focus_in)
        entry.bind("<FocusOut>", on_focus_out)

    def _filter_text(self):
        if getattr(self, "_ph_showing", False):
            return ""
        return self.filter_var.get().strip().lower()

    def _bind_keys(self):
        r = self.root
        r.bind_all("<Control-Return>", lambda e: self.send())
        r.bind_all("<Control-s>", lambda e: self.save_current())
        r.bind_all("<Control-n>", lambda e: self.new_request_here())
        r.bind_all("<Control-o>", lambda e: self.import_files())
        r.bind_all("<Control-e>", lambda e: self.open_env_manager())
        r.bind_all("<Control-r>", lambda e: self.open_runner())
        r.bind_all("<Control-l>", lambda e: (self.editor.url_entry.focus_set(),
                                             self.editor.url_entry.select_range(0, "end")))
        r.bind_all("<Control-w>", lambda e: (self.active_tab and self.close_tab(self.active_tab), "break")[1])
        r.bind_all("<Control-Tab>", lambda e: (self.cycle_tab(1), "break")[1])
        r.bind_all("<Control-Shift-Tab>", lambda e: (self.cycle_tab(-1), "break")[1])

    # ---------------------------------------------------------------- helpers
    def status(self, msg):
        self.status_lbl.configure(text=msg)

    def save_workspace(self):
        self._remember_tabs()
        try:
            self.ws.save()
        except Exception as e:
            messagebox.showerror("Save failed", f"Could not save workspace:\n{e}")

    def _settings_changed(self):
        self.ws.settings["verify_ssl"] = bool(self.verify_var.get())
        self.save_workspace()
        self.status("SSL verification " + ("on" if self.verify_var.get() else "OFF"))

    def _set_timeout(self):
        v = simpledialog.askfloat("Timeout", "Request timeout in seconds:", minvalue=1, maxvalue=3600,
                                  initialvalue=self.ws.settings.get("timeout", 30))
        if v:
            self.ws.settings["timeout"] = v
            self.save_workspace()

    def open_ws_folder(self):
        d = os.path.dirname(self.ws.path)
        os.makedirs(d, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(d)
        else:
            import subprocess
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", d])

    def show_text_window(self, title, text):
        w = tk.Toplevel(self.root)
        w.title(title)
        fit_window(w, 820, 600)
        f, t = make_text(w, wrap="none", readonly=True)
        f.pack(fill="both", expand=True, padx=8, pady=8)
        set_text(t, text)

    def show_script_help(self):
        self.show_text_window("Podman scripting help", SCRIPT_HELP)

    # ---------------------------------------------------------------- environments
    def refresh_env_combo(self):
        names = ["No Environment"] + [e.get("name", "?") for e in self.ws.environments]
        self.env_cb.configure(values=names)
        act = self.ws.active_env()
        self.env_cb.current(self.ws.environments.index(act) + 1 if act else 0)

    def _env_selected(self, e=None):
        i = self.env_cb.current()
        self.ws.active_env_id = self.ws.environments[i - 1]["id"] if i > 0 else None
        self.save_workspace()
        self.reload_editor()
        if self.env_manager:
            self.env_manager.reload(select=self.ws.active_env())
        self.status(f"Environment: {self.env_cb.get()}")

    def open_env_manager(self):
        if self.env_manager and self.env_manager.winfo_exists():
            self.env_manager.lift()
            return
        self.env_manager = EnvironmentManager(self)

    # ---------------------------------------------------------------- tree
    def refresh_tree(self):
        if not hasattr(self, "tree"):
            return
        open_ids = {id(self.node_map[i][1]) for i in self.node_map
                    if self.tree.exists(i) and self.tree.item(i, "open")}
        sel_obj = None
        s = self.tree.selection()
        if s and s[0] in self.node_map:
            sel_obj = self.node_map[s[0]][1]
        first_time = not self.node_map
        self.tree.delete(*self.tree.get_children())
        self.node_map = {}
        flt = self._filter_text()

        def matches(node):
            if not flt:
                return True
            if is_req(node):
                return flt in node.get("name", "").lower() or flt in core.url_raw(
                    node["request"].get("url")).lower()
            return any(matches(c) for c in node.get("item", []))

        def is_req(n):
            return core.is_request(n)

        def add(parent_iid, items, coll):
            for it in items:
                if not matches(it):
                    continue
                if is_req(it):
                    m = (it["request"].get("method") or "GET").upper()
                    iid = self.tree.insert(parent_iid, "end", text=f"{m:<7} {it.get('name', '')}",
                                           tags=("m_" + m,))
                    self.node_map[iid] = ("request", it, coll)
                elif core.is_folder(it):
                    iid = self.tree.insert(parent_iid, "end", text="📁 " + it.get("name", ""), tags=("folder",),
                                           open=bool(flt) or id(it) in open_ids)
                    self.node_map[iid] = ("folder", it, coll)
                    add(iid, it["item"], coll)
                if sel_obj is it:
                    self.tree.selection_set(iid)
                    self.tree.see(iid)

        for c in self.ws.collections:
            if flt and not matches(c):
                continue
            iid = self.tree.insert("", "end", text="🗂 " + c["info"].get("name", ""), tags=("coll",),
                                   open=bool(flt) or first_time or id(c) in open_ids)
            self.node_map[iid] = ("collection", c, c)
            if sel_obj is c:
                self.tree.selection_set(iid)
            add(iid, c["item"], c)
        win = self.flow_window()
        if win is not None:
            win.requests_changed()

    def _sel(self):
        s = self.tree.selection()
        return self.node_map.get(s[0]) if s else None

    def _tree_select(self, e=None):
        n = self._sel()
        if n and n[0] == "request" and (not self.current or self.current[0] is not n[1]):
            self.open_request(n[1], n[2])

    def _tree_menu(self, e):
        iid = self.tree.identify_row(e.y)
        if not iid:
            m = tk.Menu(self.root, tearoff=0)
            m.add_command(label="New Collection", command=self.new_collection)
            m.add_command(label="Import…", command=self.import_files)
            m.tk_popup(e.x_root, e.y_root)
            return
        self.tree.selection_set(iid)
        kind, node, coll = self.node_map[iid]
        m = tk.Menu(self.root, tearoff=0)
        if kind in ("collection", "folder"):
            m.add_command(label="Add Request", command=lambda: self.add_request(node, coll))
            m.add_command(label="Add Folder", command=lambda: self.add_folder(node))
            m.add_command(label="Settings (auth, variables, scripts)…",
                          command=lambda: NodeSettingsDialog(self, node, kind == "collection"))
            m.add_command(label="Run…", command=lambda: self.open_runner(coll, None if kind == "collection" else node))
            m.add_separator()
        if kind == "request":
            m.add_command(label="Copy as cURL", command=self.copy_curl)
        m.add_command(label="Rename  (F2)", command=self.rename_selected)
        m.add_command(label="Duplicate", command=self.duplicate_selected)
        if kind != "collection":
            m.add_command(label="Move Up", command=lambda: self.move_selected(-1))
            m.add_command(label="Move Down", command=lambda: self.move_selected(1))
        if kind == "collection":
            m.add_command(label="Export…", command=lambda: self.export_collection(node, False))
            m.add_command(label="Export for Postman (no Python scripts)…",
                          command=lambda: self.export_collection(node, True))
        m.add_separator()
        m.add_command(label="Delete", command=self.delete_selected)
        m.tk_popup(e.x_root, e.y_root)

    # ---------------------------------------------------------------- editing
    def editor_enable(self, on: bool):
        state = "normal" if on else "disabled"
        self.editor.send_btn.configure(state=state)
        self.editor.url_entry.configure(state=state)
        if not on:
            self.editor.crumb.configure(text="Select a request on the left, or create one with + New.")

    def commit_editor(self):
        if self.current and self.editor.item is not None:
            if self.editor.collect():
                self.save_workspace()
                self.refresh_tree()
                self.render_tabs()

    # ---------------------------------------------------------------- tabs
    def render_tabs(self):
        self.tabbar.render(self.tabs, self.active_tab)

    def open_request(self, item, coll):
        """Open a request in its own tab (or switch to its tab if it is already open)."""
        tab = next((t for t in self.tabs if t.item is item), None)
        if tab is None:
            tab = RequestTab(item, coll)
            self.tabs.append(tab)
        self.activate_tab(tab)

    def activate_tab(self, tab):
        if tab not in self.tabs:
            return
        if tab is self.active_tab:
            self.render_tabs()
            return
        self.commit_editor()
        self.active_tab = tab
        parents = core.find_path(tab.coll["item"], tab.item) or []
        self.editor_enable(True)
        self.editor.load(tab.item, tab.coll, parents)
        if tab.result is not None:
            self.resp.show(tab.result)
        else:
            self.resp.clear("Sending…" if tab.sending else "Press Send (Ctrl+Enter) to see the response.")
        self._update_send_btn()
        self.root.title(f"{core.APP_NAME} - {tab.item.get('name')}")
        self.render_tabs()
        self._select_obj(tab.item)
        self._remember_tabs()

    def close_tab(self, tab):
        self.close_tabs([tab])

    def close_tabs(self, doomed):
        doomed = [t for t in doomed if t in self.tabs]
        if not doomed:
            return
        active_gone = self.active_tab in doomed
        if active_gone:
            self.commit_editor()
        idx = self.tabs.index(self.active_tab) if self.active_tab in self.tabs else 0
        self.tabs = [t for t in self.tabs if t not in doomed]
        if active_gone:
            self.active_tab = None
            self.editor.item = None
            if self.tabs:
                self.activate_tab(self.tabs[min(idx, len(self.tabs) - 1)])
            else:
                self._show_empty()
        self.render_tabs()
        self._remember_tabs()

    def cycle_tab(self, step):
        if len(self.tabs) > 1 and self.active_tab in self.tabs:
            i = self.tabs.index(self.active_tab)
            self.activate_tab(self.tabs[(i + step) % len(self.tabs)])

    def _show_empty(self):
        self.editor.load(core.new_request("", "GET", ""), None, [])
        self.editor.item = None
        self.editor_enable(False)
        self.resp.clear()
        self.root.title(core.APP_NAME)

    def _update_send_btn(self):
        t = self.active_tab
        if t and t.sending:
            self.editor.send_btn.configure(text="Sending…", state="disabled")
        else:
            self.editor.send_btn.configure(text="Send  ▶", state="normal" if t else "disabled")

    @staticmethod
    def _item_path(coll, item):
        def walk(items, path):
            for i, it in enumerate(items):
                if it is item:
                    return path + [i]
                if core.is_folder(it):
                    r = walk(it["item"], path + [i])
                    if r is not None:
                        return r
            return None
        return walk(coll["item"], [])

    def _remember_tabs(self):
        """Store open tabs in workspace settings so they come back next launch."""
        if not hasattr(self, "tabbar"):
            return
        out, active = [], 0
        for t in self.tabs:
            p = self._item_path(t.coll, t.item)
            if p is None:
                continue
            if t is self.active_tab:
                active = len(out)
            out.append({"collection": t.coll["info"].get("_postman_id"), "path": p})
        self.ws.settings["open_tabs"] = out
        self.ws.settings["active_tab"] = active

    def _restore_tabs(self):
        for s in self.ws.settings.get("open_tabs") or []:
            coll = next((c for c in self.ws.collections
                         if c["info"].get("_postman_id") == s.get("collection")), None)
            if not coll:
                continue
            node, ok = {"item": coll["item"]}, True
            for i in s.get("path") or []:
                items = node.get("item") or []
                if not isinstance(i, int) or not 0 <= i < len(items):
                    ok = False
                    break
                node = items[i]
            if ok and core.is_request(node) and not any(t.item is node for t in self.tabs):
                self.tabs.append(RequestTab(node, coll))
        if not self.tabs:
            return False
        a = self.ws.settings.get("active_tab", 0)
        a = a if isinstance(a, int) and 0 <= a < len(self.tabs) else 0
        self.activate_tab(self.tabs[a])
        return True

    def reload_editor(self):
        if self.current:
            item, coll = self.current
            self.editor.collect()
            self.editor.load(item, coll, core.find_path(coll["item"], item) or [])
        self.render_tabs()

    def save_current(self):
        if not self.current:
            return
        self.editor.collect()
        self.save_workspace()
        self.refresh_tree()
        self.status(f"Saved '{self.current[0].get('name')}'")

    def new_collection(self):
        name = simpledialog.askstring("New collection", "Collection name:", parent=self.root)
        if name:
            c = core.new_collection(name)
            self.ws.collections.append(c)
            self.save_workspace()
            self.refresh_tree()

    def new_request_here(self):
        n = self._sel()
        if not self.ws.collections:
            self.ws.collections.append(core.new_collection("My Collection"))
        if n is None:
            self.add_request(self.ws.collections[0], self.ws.collections[0])
        elif n[0] == "request":
            container_owner = None
            coll = n[2]
            path = core.find_path(coll["item"], n[1]) or []
            container_owner = path[-1] if path else coll
            self.add_request(container_owner, coll)
        else:
            self.add_request(n[1], n[2])

    def add_request(self, parent, coll):
        name = simpledialog.askstring("New request", "Request name:", parent=self.root)
        if not name:
            return
        it = core.new_request(name, "GET", "{{URL}}/" if "Coupa" in coll["info"]["name"] else "")
        if "Coupa" in coll["info"]["name"]:
            it["request"]["header"] = [{"key": "Accept", "value": "application/json"}]
        parent["item"].append(it)
        self.save_workspace()
        self.refresh_tree()
        self.open_request(it, coll)
        self._select_obj(it)
        self.editor.url_entry.focus_set()

    def add_folder(self, parent):
        name = simpledialog.askstring("New folder", "Folder name:", parent=self.root)
        if name:
            parent["item"].append(core.new_folder(name))
            self.save_workspace()
            self.refresh_tree()

    def _select_obj(self, obj):
        for iid, (_, n, _) in self.node_map.items():
            if n is obj:
                self.tree.selection_set(iid)
                self.tree.see(iid)
                return

    def rename_selected(self):
        n = self._sel()
        if not n:
            return
        kind, node, coll = n
        holder = node["info"] if kind == "collection" else node
        name = simpledialog.askstring("Rename", "New name:", initialvalue=holder.get("name"), parent=self.root)
        if name:
            self.commit_editor()
            holder["name"] = name
            self.save_workspace()
            self.refresh_tree()
            self.reload_editor()

    def duplicate_selected(self):
        n = self._sel()
        if not n:
            return
        self.commit_editor()
        kind, node, coll = n
        dup = copy.deepcopy(node)
        if kind == "collection":
            dup["info"]["_postman_id"] = core.new_id()
            dup["info"]["name"] += " Copy"
            self.ws.collections.append(dup)
        else:
            dup["name"] = node.get("name", "") + " Copy"
            cont = core.find_container(coll["item"], node)
            cont.insert(cont.index(node) + 1, dup)
        self.save_workspace()
        self.refresh_tree()

    def move_selected(self, d):
        n = self._sel()
        if not n or n[0] == "collection":
            return
        cont = core.find_container(n[2]["item"], n[1])
        i = next(k for k, x in enumerate(cont) if x is n[1])
        j = i + d
        if 0 <= j < len(cont):
            cont[i], cont[j] = cont[j], cont[i]
            self.save_workspace()
            self.refresh_tree()

    def delete_selected(self):
        n = self._sel()
        if not n:
            return
        kind, node, coll = n
        name = node["info"]["name"] if kind == "collection" else node.get("name")
        if not messagebox.askyesno("Delete", f"Delete {kind} '{name}'?\n(Export it first if you want a backup.)"):
            return
        if kind == "collection":
            self.ws.collections.remove(node)
        else:
            cont = core.find_container(coll["item"], node)
            cont[:] = [x for x in cont if x is not node]
        self.close_tabs([t for t in self.tabs
                         if t.item is node or core.find_path([node], t.item) is not None
                         or (kind == "collection" and t.coll is node)])
        self.save_workspace()
        self.refresh_tree()

    # ---------------------------------------------------------------- sending
    def _ctx(self, coll):
        return core.RunContext(coll, self.ws.active_env(), self.ws.globals, settings=dict(self.ws.settings))

    def send(self):
        tab = self.active_tab
        if not tab or tab.sending:
            return
        self.commit_editor()
        item, coll = tab.item, tab.coll
        parents = core.find_path(coll["item"], item) or []
        ctx = self._ctx(coll)
        tab.sending, tab.result = True, None
        self._update_send_btn()
        self.render_tabs()
        self.resp.clear(f"Sending {item['request'].get('method', 'GET')} …")
        self.status("Sending…")

        def work():
            try:
                res = core.execute_item(item, parents, ctx)
            except Exception as e:      # should not happen, execute_item catches
                res = core.Result(item.get("name"))
                res.error = f"Internal error: {e}"
            self.q.put(("sent", tab, res))
        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "sent":
                    _, tab, res = msg
                    tab.sending, tab.result = False, res
                    self._last_prep = res.request
                    if tab is self.active_tab:
                        self.resp.show(res)
                    self._update_send_btn()
                    self.render_tabs()
                    self.save_workspace()          # scripts may have changed variables
                    if self.env_manager:
                        self.env_manager._select()
                    who = "" if tab is self.active_tab else f"'{tab.item.get('name')}': "
                    if res.response is not None:
                        failed = sum(1 for t in res.tests if not t[1])
                        self.status(who + f"{res.response.code} {res.response.reason} in "
                                    f"{res.response.elapsed_ms:.0f} ms"
                                    + (f" - {failed} test(s) failed" if failed else ""))
                    else:
                        self.status(who + (res.error or "Done"))
                elif msg[0] == "token":
                    _, ok, payload = msg
                    if ok:
                        tok, exp = payload
                        self.show_text_window("OAuth 2.0 access token",
                                              f"Token (valid for {int(exp - time.time())} s, cached and used "
                                              f"automatically):\n\n{tok}")
                        self.status("Access token received")
                    else:
                        messagebox.showerror("OAuth 2.0", payload)
        except queue.Empty:
            pass
        self.root.after(60, self._poll)

    def get_token_dialog(self, params: dict):
        coll = self.current[1] if self.current else (self.ws.collections[0] if self.ws.collections else None)
        ctx = self._ctx(coll)
        self.status("Requesting access token…")

        def work():
            try:
                r = core.fetch_token_for(dict(params), ctx, force=True)   # enforces protected-value hosts
                self.q.put(("token", True, r))
            except Exception as e:
                self.q.put(("token", False, str(e)))
        threading.Thread(target=work, daemon=True).start()

    def copy_curl(self):
        if not self.current:
            return
        self.commit_editor()
        item, coll = self.current
        ctx = self._ctx(coll)
        ctx.settings["_no_token_fetch"] = True
        try:
            prep = core.prepare_request(item, core.find_path(coll["item"], item) or [], ctx)
            prep.pop("_send", None)          # real values never leave the request builder
        except Exception as e:
            messagebox.showerror("cURL", f"Could not build the request:\n{e}")
            return
        s = core.to_curl(prep)
        self.root.clipboard_clear()
        self.root.clipboard_append(s)
        self.show_text_window("cURL (copied to clipboard)", s)

    # ---------------------------------------------------------------- import / export
    def import_files(self, parent=None):
        paths = filedialog.askopenfilenames(parent=parent or self.root, title="Import Postman / Podman files",
                                            filetypes=POSTMAN_TYPES)
        if not paths:
            return
        self.commit_editor()
        report, errors = [], []
        for p in paths:
            try:
                objs, warns = core.load_postman_file(p)
                errors.extend(f"{os.path.basename(p)}: {w}" for w in warns)
                for kind, obj in objs:
                    how = self.ws.add_import(kind, obj)
                    name = obj["info"]["name"] if kind == "collection" else obj.get("name", "Globals")
                    report.append(f"{kind.title()} '{name}' {how}")
            except Exception as e:
                errors.append(f"{os.path.basename(p)}: {e}")
        self.save_workspace()
        self.refresh_tree()
        self.refresh_env_combo()
        if self.env_manager:
            self.env_manager.reload()
        msg = "\n".join(report) or "Nothing imported."
        if errors:
            msg += "\n\nProblems:\n" + "\n".join(errors)
        (messagebox.showwarning if errors else messagebox.showinfo)("Import", msg, parent=parent or self.root)

    def _selected_collection(self):
        n = self._sel()
        if n:
            return n[2]
        if self.current:
            return self.current[1]
        return self.ws.collections[0] if self.ws.collections else None

    def export_collection(self, coll=None, for_postman=False):
        self.commit_editor()
        coll = coll or self._selected_collection()
        if not coll:
            messagebox.showinfo("Export", "No collection to export.")
            return
        name = _safe_name(coll["info"]["name"])
        p = filedialog.asksaveasfilename(title="Export collection (Postman v2.1)", defaultextension=".json",
                                         initialfile=f"{name}.postman_collection.json",
                                         filetypes=[("Postman collection", "*.json *.postman_collection"),
                                                    ("All", "*.*")])
        if p:
            core.export_collection(coll, p, strip_python=for_postman)
            self.status(f"Exported collection to {p}")

    def export_environment(self, env, parent=None):
        if not env:
            messagebox.showinfo("Export", "Select an environment first.", parent=parent or self.root)
            return
        p = filedialog.asksaveasfilename(parent=parent or self.root, title="Export environment",
                                         defaultextension=".json",
                                         initialfile=f"{_safe_name(env['name'])}.postman_environment.json",
                                         filetypes=[("Postman environment", "*.json *.postman_environment"),
                                                    ("All", "*.*")])
        if p:
            n = core.export_environment(env, p)
            self.status(f"Exported environment to {p}")
            if n:
                messagebox.showinfo("Export", f"{n} protected value(s) (client id/secret etc.) were left blank in "
                                    "the exported file. Whoever imports it enters their own.",
                                    parent=parent or self.root)

    def export_bundle(self):
        self.commit_editor()
        p = filedialog.asksaveasfilename(title="Export everything", defaultextension=".postman",
                                         initialfile="podman-workspace.postman",
                                         filetypes=[("Podman bundle", "*.postman"), ("JSON", "*.json")])
        if p:
            core.export_bundle(self.ws, p)
            self.status(f"Exported {len(self.ws.collections)} collection(s) and "
                        f"{len(self.ws.environments)} environment(s) to {p}")

    def _add_coupa_starter(self, silent=False):
        import pm_coupa
        c = pm_coupa.build_coupa_collection()
        self.ws.add_import("collection", c)
        for e in pm_coupa.build_coupa_environments():
            if not self.ws.find_env(e["id"]):
                self.ws.add_import("environment", e)
        if not self.ws.active_env_id and self.ws.environments:
            self.ws.active_env_id = self.ws.environments[0]["id"]
        self.ws.save()
        if not silent:
            self.refresh_tree()
            self.refresh_env_combo()
            messagebox.showinfo("Coupa", "Added the 'Coupa Core API' collection and the Coupa Sandbox / Production "
                                         "environments.\n\nOpen Environments (Ctrl+E) and fill in URL, token_url, "
                                         "client_id, client_secret and scope.")

    def _clear_tokens(self):
        """Forget cached tokens, including Coupa-style access_token / token_life_time in environments."""
        core.clear_token_cache()
        for e in self.ws.environments:
            for v in e.get("values") or []:
                if v.get("key") == "token_life_time":
                    v["value"] = ""
        self.save_workspace()

    def runner_windows(self):
        return [w for w in self.root.winfo_children() if isinstance(w, RunnerWindow)]

    def open_runner(self, coll=None, folder=None):
        self.commit_editor()
        if not self.ws.collections:
            messagebox.showinfo("Runner", "Create or import a collection first.")
            return
        if coll is None:
            coll = self._selected_collection()
        RunnerWindow(self, coll, folder)

    def flow_window(self):
        return next((w for w in self.root.winfo_children() if type(w).__name__ == "FlowWindow"), None)

    def open_flows(self):
        """Open the Orchestrator, or bring it to the front."""
        import pm_flow_gui
        self.commit_editor()
        win = self.flow_window()
        if win is None:
            try:
                pm_flow_gui.FlowWindow(self)
            except ValueError as e:             # flows.json is damaged: say so and leave it alone
                win = self.flow_window()
                if win is not None:
                    win.destroy()
                messagebox.showerror("Orchestrator", str(e))
            return
        win.deiconify()
        win.lift()
        win.focus_set()

    def on_close(self):
        win = self.flow_window()
        if win is not None:
            win.close()
            if win.winfo_exists():              # a flow is running and the user chose to keep it
                return
        try:
            self.commit_editor()
            self.ws.save()
        finally:
            self.root.destroy()


def launch():
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            # its own taskbar button and icon, instead of being grouped under python.exe
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Podman.ApiClient")
        except Exception:
            pass
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


def _logo_image(master, size):
    """The Podman logo as a PhotoImage: from assets/ if present, otherwise drawn now."""
    path = pm_logo.asset(f"podman-{size}.png")
    if os.path.exists(path):
        return tk.PhotoImage(master=master, file=path)
    import base64
    return tk.PhotoImage(master=master, data=base64.b64encode(pm_logo.png_bytes(size)).decode())


def set_app_icons(root):
    """Window, taskbar and Alt+Tab icons (every later Toplevel inherits them). Returns the images used."""
    if sys.platform.startswith("win"):
        ico = pm_logo.asset("podman.ico")
        if os.path.exists(ico):
            try:
                root.iconbitmap(default=ico)
            except tk.TclError:
                pass
    imgs = []
    for s in (64, 48, 32, 16):
        try:
            imgs.append(_logo_image(root, s))
        except tk.TclError:
            pass
    if imgs:
        root.iconphoto(True, *imgs)
    return imgs


if __name__ == "__main__":
    launch()
