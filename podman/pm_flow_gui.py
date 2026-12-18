"""The Orchestrator window: drag saved requests and logic blocks onto a canvas, connect them, run them."""
from __future__ import annotations

import copy
import json
import os
import queue
import re
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import pm_core as core
import pm_export
import pm_flow as flow
from pm_gui import ResponseView, _safe_name, get_text, make_text, set_text
from pm_theme import P, fit_window, method_color, themed

NODE_W, NODE_H, PORT_R = 190, 58, 7            # canvas units at 100 % zoom
BLOCKS = (("condition", "◆  If / else"), ("foreach", "↻  For each"), ("set", "=  Set variables"), ("delay", "◷  Wait"))
PORT_LABELS = {"next": "", "ok": "ok", "fail": "fail", "yes": "yes", "no": "no", "each": "each", "done": "done"}
PORT_COLORS = {"ok": "ok", "yes": "ok", "each": "accent", "fail": "err", "no": "warn"}
HELP = """1. Drag a request from the left onto the canvas. Double-click adds it after the selected step.
2. Drag from a circle on the right edge of one step to the next step to connect them.
3. Click a step to set it up here.

A request has two ways out: "ok", and "fail" for errors and failed tests. With nothing connected to "fail", a failure stops the flow.

Delete removes the selected step or arrow. Ctrl+Z undoes. Drag empty space to move around. Ctrl+wheel zooms."""


class FieldPicker(tk.Toplevel):
    """Choose fields from a response by double-clicking them, instead of typing paths."""

    def __init__(self, master, data, on_pick):
        super().__init__(master)
        self.title("Pick fields from the last response")
        fit_window(self, 560, 520)
        self.transient(master)
        self.on_pick = on_pick
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Double-click a field to save it as a variable.").pack(anchor="w")
        self.every = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, variable=self.every,
                        text="From every record: save a list of this field from all of them, not just this one"
                        ).pack(anchor="w", pady=(4, 0))
        f = ttk.Frame(self, padding=(8, 0, 8, 8))
        f.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(f, columns=("v",))
        self.tree.heading("#0", text="Field")
        self.tree.heading("v", text="Value")
        sb = ttk.Scrollbar(f, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.nodes = {}
        self._add("", "(everything)", "$", data, True)
        self.tree.bind("<Double-1>", self._pick)
        self.tree.bind("<<TreeviewOpen>>", self._opened)
        self.bind("<Escape>", lambda e: self.destroy())

    def _add(self, parent, label, path, value, open_=False):
        kids = isinstance(value, (dict, list)) and bool(value)
        shown = (f"{len(value)} item(s)" if isinstance(value, list) else "" if isinstance(value, dict)
                 else core.to_str(value)[:200])
        iid = self.tree.insert(parent, "end", text=label, values=(shown,), open=open_)
        self.nodes[iid] = [path, value, False]
        if kids and open_:
            self._fill(iid)
        elif kids:
            self.tree.insert(iid, "end", text="…")     # filled in when opened
        return iid

    def _fill(self, iid):
        path, value, _ = self.nodes[iid]
        self.nodes[iid][2] = True
        self.tree.delete(*self.tree.get_children(iid))
        base = "" if path == "$" else path
        if isinstance(value, dict):
            for k, v in value.items():
                self._add(iid, k, f"{base}.{k}" if base else k, v)
        elif isinstance(value, list):
            for i, v in enumerate(value[:100]):
                self._add(iid, f"[{i}]", f"{base}[{i}]", v)

    def _opened(self, e):
        iid = self.tree.focus()
        if iid in self.nodes and not self.nodes[iid][2]:
            self._fill(iid)

    def _pick(self, e):
        iid = self.tree.identify_row(e.y)
        if iid in self.nodes and "indicator" not in self.tree.identify_element(e.x, e.y):
            path = self.nodes[iid][0]
            if self.every.get():
                path = re.sub(r"\[\d+\]", "[*]", path)
            self.on_pick(path)
            return "break"


class FlowWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("Podman Orchestrator")
        self.flows = flow.load_flows()
        self.flow = None
        self.sel = None                        # ("node", id) or ("edge", (from id, port))
        self.zoom = 0.85
        self.px = self.winfo_fpixels("1i") / 96
        fit_window(self, 1440, 900, 900, 560)
        self.status = {}                       # node id -> (running|ok|fail, text)
        self.problems = {}
        self.responses = {}                    # node id -> last Response, for the field picker
        self.undo, self.redo = [], []
        self.drag = None
        self.runner, self.results, self.q = None, [], queue.Queue()
        self._save_job = None
        self._typing = False
        self._build()
        if not self.flows:
            self.flows.append(flow.new_flow("My flow"))
        self._first_samples()
        self._fill_palette()
        self._refresh_names()
        self.show_flow(self.flows[0])
        self.protocol("WM_DELETE_WINDOW", self.close)
        # The app's shortcuts apply to every window. Here they must not send or close the request behind this one.
        for key in ("Return", "n", "o", "r", "w", "l", "Tab", "Shift-Tab"):
            self.bind(f"<Control-{key}>", lambda e: "break")
        self.bind("<Control-s>", lambda e: (self.save(), "break")[1])

    # ================================================================ layout
    def _build(self):
        bar = ttk.Frame(self, padding=(8, 8, 8, 4))
        bar.pack(fill="x")
        ttk.Label(bar, text="Flow").pack(side="left")
        self.flow_cb = ttk.Combobox(bar, state="readonly", width=28)
        self.flow_cb.pack(side="left", padx=4)
        self.flow_cb.bind("<<ComboboxSelected>>", lambda e: self.show_flow(self.flows[self.flow_cb.current()]))
        ttk.Button(bar, text="+ New", command=self.new_flow, width=7).pack(side="left", padx=2)
        mb = ttk.Menubutton(bar, text="More")
        m = tk.Menu(mb, tearoff=0)
        for label, cmd in (("Rename…", self.rename_flow), ("Duplicate", self.duplicate_flow),
                           ("Delete…", self.delete_flow), (None, None), ("Import flow…", self.import_flow),
                           ("Export flow…", self.export_flow), ("Add sample flows", self.add_samples), (None, None), ("Undo\tCtrl+Z", self.do_undo),
                           ("Redo\tCtrl+Y", self.do_redo)):
            m.add_separator() if label is None else m.add_command(label=label, command=cmd)
        mb["menu"] = m
        mb.pack(side="left", padx=2)
        self.stop_btn = ttk.Button(bar, text="■ Stop", command=self.stop, state="disabled", width=8)
        self.stop_btn.pack(side="right")
        self.run_btn = ttk.Button(bar, text="▶  Run flow", style="Accent.TButton", command=self.start)
        self.run_btn.pack(side="right", padx=4)
        self.env_cb = ttk.Combobox(bar, state="readonly", width=28, postcommand=self._fill_envs)
        self.env_cb.pack(side="right", padx=(4, 8))
        ttk.Label(bar, text="Environment").pack(side="right")
        self._fill_envs()
        act = self.app.ws.active_env()
        self.env_cb.set(act["name"] if act else "No Environment")

        outer = ttk.PanedWindow(self, orient="vertical")
        outer.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        top = ttk.PanedWindow(outer, orient="horizontal")
        outer.add(top, weight=3)

        left = ttk.Frame(top, width=int(250 * self.px))
        top.add(left, weight=0)
        ttk.Label(left, text="Drag onto the canvas", style="Heading.TLabel").pack(anchor="w", pady=(0, 2))
        sf = ttk.Frame(left)
        sf.pack(fill="x", pady=(0, 4))
        self.search = tk.StringVar()
        ttk.Button(sf, text="⟳", width=3, command=self._fill_palette).pack(side="right")
        ttk.Entry(sf, textvariable=self.search).pack(side="left", fill="x", expand=True, padx=(0, 3))
        self.search.trace_add("write", lambda *a: self._fill_palette())
        pf = ttk.Frame(left)
        pf.pack(fill="both", expand=True)
        self.palette = ttk.Treeview(pf, show="tree", selectmode="browse")
        self.palette.column("#0", width=int(240 * self.px))
        sb = ttk.Scrollbar(pf, orient="vertical", command=self.palette.yview)
        self.palette.configure(yscrollcommand=sb.set)
        self.palette.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.palette.bind("<ButtonPress-1>", self._palette_press)
        self.palette.bind("<B1-Motion>", self._palette_motion)
        self.palette.bind("<ButtonRelease-1>", self._palette_release)
        self.palette.bind("<Double-1>", self._palette_double)

        cf = ttk.Frame(top)
        top.add(cf, weight=5)
        self.cv = tk.Canvas(cf, highlightthickness=1, takefocus=1)
        self.cv.pack(fill="both", expand=True)
        cv = self.cv
        cv.bind("<ButtonPress-1>", self._press)
        cv.bind("<B1-Motion>", self._motion)
        cv.bind("<ButtonRelease-1>", self._release)
        cv.bind("<Button-3>", self._context_menu)
        cv.bind("<MouseWheel>", self._wheel)
        cv.bind("<Delete>", lambda e: self.delete_selected())
        cv.bind("<BackSpace>", lambda e: self.delete_selected())
        cv.bind("<Control-d>", lambda e: self.duplicate_selected())
        cv.bind("<Escape>", lambda e: self._cancel_drag())
        for w in (cv, self.palette):
            w.bind("<Control-z>", lambda e: self.do_undo())
            w.bind("<Control-y>", lambda e: self.do_redo())

        right = ttk.Frame(top, width=int(300 * self.px))
        top.add(right, weight=0)
        right.pack_propagate(False)
        self.props = ttk.Frame(right, padding=(6, 0, 0, 0))
        self.props.pack(fill="both", expand=True)

        bottom = ttk.PanedWindow(outer, orient="horizontal")
        outer.add(bottom, weight=2)
        lf = ttk.Frame(bottom)
        bottom.add(lf, weight=2)
        head = ttk.Frame(lf)
        head.pack(fill="x", pady=2)
        ttk.Button(head, text="Export data…", command=self.export_data).pack(side="right")
        self.summary = ttk.Label(head, text="Press Run flow to see each step here.", style="Heading.TLabel")
        self.summary.pack(side="left", fill="x", expand=True)
        cols = (("n", "#", 40), ("s", "Step", 150), ("r", "Result", 260), ("t", "Time", 60))
        self.log = ttk.Treeview(lf, columns=[c[0] for c in cols], show="headings", height=5)
        for c, t, w in cols:
            self.log.heading(c, text=t)
            self.log.column(c, width=int(w * self.px), stretch=c in "sr", anchor="w")
        sb = ttk.Scrollbar(lf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.log.bind("<<TreeviewSelect>>", self._show_result)
        self.detail = ResponseView(bottom, self.app)
        bottom.add(self.detail, weight=3)
        themed(self._recolor)

        def first_size(e):
            if e.height > 200:                  # the window has its real size now: most of it goes to the canvas
                outer.unbind("<Configure>")
                self.after_idle(lambda: outer.sashpos(0, int(outer.winfo_height() * .64)))
        outer.bind("<Configure>", first_size)

    def _recolor(self):
        self.cv.configure(bg=P["surface"], highlightbackground=P["border"], highlightcolor=P["accent"])
        self.log.tag_configure("ok", foreground=P["ok"])
        self.log.tag_configure("fail", foreground=P["err"])
        self.log.tag_configure("warn", foreground=P["warn"])
        if self.flow:
            self.draw()

    def _fill_envs(self):
        self.env_cb.configure(values=["No Environment"] + [e["name"] for e in self.app.ws.environments])

    # ================================================================ palette
    def _request_signature(self):
        sig = []
        for c in self.app.ws.collections:
            sig.append((id(c), c["info"].get("name")))
            sig += [(id(it), it.get("name"), (it.get("request") or {}).get("method"), tuple(map(id, ps)))
                    for it, ps in core.flatten(c["item"])]
        return sig

    def requests_changed(self):
        """The main window's requests changed (import, rename, delete...): refresh the list if they differ."""
        if hasattr(self, "palette") and self._request_signature() != getattr(self, "_pal_sig", None):
            self._fill_palette()
            if self.flow is not None:
                self.draw()

    def _fill_palette(self):
        self._pal_sig = self._request_signature()
        t = self.palette
        opened = {t.item(i, "text") for i in t.get_children() if t.item(i, "open")}
        t.delete(*t.get_children())
        self.pal = {}
        want = self.search.get().strip().casefold()
        g = t.insert("", "end", text="Logic", open=True)
        for type_, label in BLOCKS:
            if want in label.casefold():
                self.pal[t.insert(g, "end", text=label)] = (type_, None)

        def walk(parent, coll, items, parents, shown):
            for it in items or []:
                name = it.get("name") or ""
                hit = shown or want in name.casefold()
                if core.is_folder(it):
                    iid = t.insert(parent, "end", text=name, open=bool(want))
                    walk(iid, coll, it["item"], parents + [it], hit)
                    if want and not t.get_children(iid):
                        t.delete(iid)
                elif core.is_request(it) and hit:
                    m = (it["request"].get("method") or "GET").upper()
                    self.pal[t.insert(parent, "end", text=f"{m}  {name}")] = ("request", (coll, parents, it))
        for c in self.app.ws.collections:
            name = c["info"]["name"]
            iid = t.insert("", "end", text=name, open=bool(want) or name in opened or len(self.app.ws.collections) == 1)
            walk(iid, c, c["item"], [], False if want else True)

    def _palette_press(self, e):
        iid = self.palette.identify_row(e.y)
        self.pal_drag = self.pal.get(iid)
        self.pal_start = (e.x_root, e.y_root)
        self.ghost = None
        self.pal_text = self.palette.item(iid, "text") if iid else ""

    def _palette_motion(self, e):
        if not getattr(self, "pal_drag", None):
            return
        if self.ghost is None:
            if abs(e.x_root - self.pal_start[0]) + abs(e.y_root - self.pal_start[1]) < 8:
                return "break"
            self.ghost = tk.Toplevel(self)
            self.ghost.overrideredirect(True)
            self.ghost.attributes("-topmost", True)
            tk.Label(self.ghost, text=self.pal_text, bg=P["accent"], fg=P["accent_fg"], padx=10, pady=5).pack()
        self.ghost.geometry(f"+{e.x_root + 10}+{e.y_root + 8}")
        return "break"

    def _palette_release(self, e):
        drag, self.pal_drag = getattr(self, "pal_drag", None), None
        ghost, self.ghost = getattr(self, "ghost", None), None
        if ghost is None:
            return
        ghost.destroy()
        x, y = e.x_root - self.cv.winfo_rootx(), e.y_root - self.cv.winfo_rooty()
        if drag and 0 <= x < self.cv.winfo_width() and 0 <= y < self.cv.winfo_height():
            lx, ly = self._to_flow(x, y)
            self.add_step(*drag, lx - NODE_W / 2, ly - NODE_H / 2)
        return "break"

    def _palette_double(self, e):
        got = self.pal.get(self.palette.identify_row(e.y))
        if not got:
            return
        after = self._node(self.sel[1]) if self.sel and self.sel[0] == "node" else None
        after = after or self.flow["nodes"][-1]
        port = next((p for p in flow.TYPES[after["type"]][1] if not flow.target(self.flow, after["id"], p)
                     and p != "fail"), None)
        x, y = after["x"] + NODE_W + 70, after["y"]
        while any(abs(n["x"] - x) < NODE_W and abs(n["y"] - y) < NODE_H + 10 for n in self.flow["nodes"]):
            y += NODE_H + 30
        self.add_step(*got, x, y, link=(after["id"], port) if port else None)
        return "break"

    def add_step(self, type_, source, x, y, link=None):
        self._snapshot()
        n = flow.new_node(type_, round(x), round(y))
        if type_ == "request":
            coll, parents, item = source
            had_id = "id" in item
            n["ref"] = flow.make_ref(coll, parents, item)
            if not had_id:
                self.app.save_workspace()
        start = next(s for s in self.flow["nodes"] if s["type"] == "start")
        if link is None and len(self.flow["nodes"]) == 1 and not flow.target(self.flow, start["id"], "next"):
            link = (start["id"], "next")        # the first step is always what Start runs
        self.flow["nodes"].append(n)
        if link:
            flow.connect(self.flow, *link, n["id"])
        self.select(("node", n["id"]))
        self.cv.focus_set()
        self._changed()
        return n

    # ================================================================ drawing
    def _k(self):
        return self.px * self.zoom

    def _to_flow(self, x, y):
        return self.cv.canvasx(x) / self._k(), self.cv.canvasy(y) / self._k()

    def _font(self, size, bold=False):
        return ("Segoe UI Semibold" if bold else "Segoe UI", -max(6, round(size * self._k())))

    def _node(self, nid):
        return next((n for n in self.flow["nodes"] if n["id"] == nid), None)

    @staticmethod
    def _port_xy(n, port):
        ports = flow.TYPES[n["type"]][1]
        return n["x"] + NODE_W, n["y"] + NODE_H * (ports.index(port) + 1) / (len(ports) + 1)

    def _subtitle(self, n):
        st = self.status.get(n["id"])
        if st and st[1]:
            return st[1]
        if n["id"] in self.problems:
            return self.problems[n["id"]]
        t = n["type"]
        if t == "request":
            return (n.get("ref") or {}).get("method", "")
        if t == "condition":
            return f"{n['left']} {n['op']} {n['right']}".strip() if n["left"] else "click to set up"
        if t == "foreach":
            return {"response": f"record in the response {n['path']}", "variable": f"record in {n['path']}",
                    "file": f"row in {os.path.basename(n['file']) or '…'}"}[n["source"]]
        if t == "set":
            return (n["values"].strip().splitlines() or ["click to set up"])[0]
        return f"{n['seconds']} seconds" if t == "delay" else "the flow begins here"

    def _clip(self, text, size, width, bold=False):
        text = " ".join(str(text).split())
        key = (text, size, width, bold, self._k())
        cache = self.__dict__.setdefault("_clips", {})
        if key not in cache:
            from tkinter.font import Font
            fkey = self._font(size, bold)
            fonts = self.__dict__.setdefault("_fonts", {})
            f = fonts.get(fkey) or fonts.setdefault(fkey, Font(root=self, font=fkey))
            out, w = text[:200], width * self._k()
            if f.measure(out) > w:
                while out and f.measure(out + "…") > w:
                    out = out[:-1]
                out += "…"
            if len(cache) > 2000:
                cache.clear()
            cache[key] = out
        return cache[key]

    def draw(self):
        cv, k = self.cv, self._k()
        cv.delete("all")
        for e in self.flow["edges"]:
            a, b = self._node(e["from"]), self._node(e["to"])
            chosen = self.sel == ("edge", (e["from"], e["port"]))
            self._curve(*self._port_xy(a, e["port"]), b["x"], b["y"] + NODE_H / 2,
                        P["accent"] if chosen else P[PORT_COLORS.get(e["port"], "fg_subtle")],
                        3 if chosen else 2, ("edge", f"e:{e['from']}:{e['port']}"))
        for n in self.flow["nodes"]:
            x, y = n["x"] * k, n["y"] * k
            w, h = NODE_W * k, NODE_H * k
            st = (self.status.get(n["id"]) or ("",))[0]
            bad = n["id"] in self.problems
            line = {"running": P["accent"], "ok": P["ok"], "fail": P["err"], "warn": P["warn"]}.get(st) or (P["err"] if bad else P["border"])
            chosen = self.sel == ("node", n["id"])
            if chosen:
                cv.create_rectangle(x - 4, y - 4, x + w + 4, y + h + 4, outline=P["accent"], width=2, dash=(4, 3))
            cv.create_rectangle(x, y, x + w, y + h, fill=P["bg"], outline=line, width=2 if (st or bad) else 1)
            if n["type"] == "request":
                color = method_color((n.get("ref") or {}).get("method"))
            else:
                color = P["ok"] if n["type"] == "start" else P["accent"]
            cv.create_rectangle(x, y, x + 5 * k, y + h, fill=color, outline="")
            mark = {"ok": "✔ ", "fail": "✘ ", "warn": "⚠ ", "running": "… "}.get(st, "")
            cv.create_text(x + 14 * k, y + 19 * k, anchor="w", fill=P["fg"], font=self._font(13, True),
                           text=self._clip(mark + flow.title(n, self.app.ws.collections), 13, NODE_W - 48, True))
            cv.create_text(x + 14 * k, y + 41 * k, anchor="w", font=self._font(11),
                           fill=P["err"] if st == "fail" or (bad and not st) else P["fg_muted"],
                           text=self._clip(self._subtitle(n), 11, NODE_W - 48))
            if n["type"] != "start":
                self._dot(n["x"], n["y"] + NODE_H / 2, P["fg_subtle"], False)
            for p in flow.TYPES[n["type"]][1]:
                px, py = self._port_xy(n, p)
                self._dot(px, py, P[PORT_COLORS.get(p, "fg_subtle")], flow.target(self.flow, n["id"], p) is not None)
                if PORT_LABELS[p]:
                    cv.create_text((px - 11) * k, py * k, anchor="e", text=PORT_LABELS[p], font=self._font(10),
                                   fill=P["fg_muted"])

    def _dot(self, x, y, color, filled):
        k, r = self._k(), PORT_R * self._k() * (1 if filled else .85)
        self.cv.create_oval(x * k - r, y * k - r, x * k + r, y * k + r, outline=color, width=2,
                            fill=color if filled else P["surface"])

    def _curve(self, x1, y1, x2, y2, color, width, tags=()):
        k = self._k()
        bend = abs(x2 - x1) / 2
        if x2 < x1:                             # arrows that go back (to a loop) curve underneath
            low = max(y1, y2) + NODE_H * 1.1
            pts = (x1, y1, x1 + 60, y1, x1 + 60, low, (x1 + x2) / 2, low, x2 - 60, low, x2 - 60, y2, x2 - 8, y2)
        else:
            pts = (x1, y1, x1 + bend, y1, x2 - bend, y2, x2 - 8, y2)
        self.cv.create_line(*[p * k for p in pts], smooth=True, fill=color, width=width * self.px, arrow="last",
                            arrowshape=(9 * k, 11 * k, 4 * k), tags=tags)

    # ================================================================ mouse
    def _hit(self, e):
        """What is under the mouse: ("port", id, port), ("node", id), ("edge", key) or None."""
        x, y = self._to_flow(e.x, e.y)
        for n in reversed(self.flow["nodes"]):
            for p in flow.TYPES[n["type"]][1]:
                px, py = self._port_xy(n, p)
                if (px - x) ** 2 + (py - y) ** 2 <= (PORT_R + 4) ** 2:
                    return ("port", n["id"], p)
        for n in reversed(self.flow["nodes"]):  # after every port, so an overlapping step can't cover one
            if n["x"] - 8 <= x <= n["x"] + NODE_W and n["y"] <= y <= n["y"] + NODE_H:
                return ("node", n["id"])
        cx, cy = self.cv.canvasx(e.x), self.cv.canvasy(e.y)
        for i in reversed(self.cv.find_overlapping(cx - 5, cy - 5, cx + 5, cy + 5)):
            for tag in self.cv.gettags(i):
                if tag.startswith("e:"):
                    return ("edge", tuple(tag.split(":")[1:]))
        return None

    def _press(self, e):
        self.cv.focus_set()
        hit, (x, y) = self._hit(e), self._to_flow(e.x, e.y)
        if hit and hit[0] == "port":
            self.drag = {"kind": "link", "from": hit[1], "port": hit[2]}
        elif hit and hit[0] == "node":
            n = self._node(hit[1])
            self.select(hit)
            self.drag = {"kind": "move", "node": n, "dx": n["x"] - x, "dy": n["y"] - y, "moved": False}
        else:
            self.select(hit)
            self.cv.scan_mark(e.x, e.y)
            self.drag = {"kind": "pan"}

    def _motion(self, e):
        d = self.drag
        if not d:
            return
        x, y = self._to_flow(e.x, e.y)
        if d["kind"] == "pan":
            self.cv.scan_dragto(e.x, e.y, gain=1)
        elif d["kind"] == "move":
            nx, ny = round((x + d["dx"]) / 10) * 10, round((y + d["dy"]) / 10) * 10
            if (nx, ny) != (d["node"]["x"], d["node"]["y"]):
                if not d["moved"]:
                    self._snapshot()
                    d["moved"] = True
                d["node"]["x"], d["node"]["y"] = nx, ny
                self.draw()
        else:
            self.cv.delete("rubber")
            self._curve(*self._port_xy(self._node(d["from"]), d["port"]), x, y, P["accent"], 2, ("rubber",))

    def _release(self, e):
        d, self.drag = self.drag, None
        if not d:
            return
        if d["kind"] == "move" and d["moved"]:
            self._changed()
        elif d["kind"] == "link":
            self.cv.delete("rubber")
            hit = self._hit(e)
            to = self._node(hit[1]) if hit and hit[0] in ("node", "port") else None
            if to is None or to["id"] == d["from"] or to["type"] == "start":
                return
            self._snapshot()
            flow.connect(self.flow, d["from"], d["port"], to["id"])
            self._changed()

    def _cancel_drag(self):
        self.drag = None
        self.cv.delete("rubber")

    def _wheel(self, e):
        if e.state & 0x4:                       # Ctrl: zoom around the mouse
            x, y = self._to_flow(e.x, e.y)
            self.zoom = min(2.0, max(0.4, self.zoom * (1.1 if e.delta > 0 else 1 / 1.1)))
            self.draw()
            nx, ny = self._to_flow(e.x, e.y)
            self._pan((x - nx) * self._k(), (y - ny) * self._k())
        elif e.state & 0x1:
            self._pan(-e.delta / 2, 0)
        else:
            self._pan(0, -e.delta / 2)

    def _pan(self, dx, dy):
        """Move the view by dx, dy pixels."""
        self.cv.scan_mark(0, 0)
        self.cv.scan_dragto(round(dx) * -1, round(dy) * -1, gain=1)

    def _context_menu(self, e):
        hit = self._hit(e)
        if hit and hit[0] == "port":
            hit = ("node", hit[1])
        self.select(hit)
        if not hit:
            return
        m = tk.Menu(self, tearoff=0)
        if hit[0] == "node":
            n = self._node(hit[1])
            if n["type"] == "request":
                m.add_command(label="Open request", command=lambda: self._open_request(n))
            if n["type"] != "start":
                m.add_command(label="Duplicate", command=self.duplicate_selected)
            m.add_command(label="Disconnect", command=lambda: self._disconnect(n["id"]))
        if hit[0] == "edge" or self._node(hit[1])["type"] != "start":
            m.add_command(label="Delete", command=self.delete_selected)
        m.tk_popup(e.x_root, e.y_root)

    # ================================================================ editing
    def select(self, what):
        if what != self.sel:
            self.sel = what
            self._typing = False
            self._show_props()
        self.draw()

    def _snapshot(self):
        self.undo.append(json.dumps(self.flow))
        del self.undo[:-100]
        self.redo.clear()

    def _restore(self, src, dst):
        if not src:
            return
        dst.append(json.dumps(self.flow))
        old = json.loads(src.pop())
        self.flow["nodes"], self.flow["edges"] = old["nodes"], old["edges"]
        self.sel = None
        self._show_props()
        self._changed()

    def do_undo(self):
        self._restore(self.undo, self.redo)

    def do_redo(self):
        self._restore(self.redo, self.undo)

    def _changed(self):
        """After any edit: forget results that no longer match, redraw, and save shortly."""
        self.problems = {}
        self.draw()
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(400, self.save)

    def save(self):
        if self._save_job:
            self.after_cancel(self._save_job)
            self._save_job = None
        try:
            flow.save_flows(self.flows)
        except OSError as e:
            messagebox.showerror("Orchestrator", f"The flows could not be saved:\n{e}", parent=self)

    def delete_selected(self):
        if not self.sel:
            return
        kind, key = self.sel
        if kind == "node" and self._node(key)["type"] == "start":
            return
        self._snapshot()
        if kind == "node":
            self.flow["nodes"] = [n for n in self.flow["nodes"] if n["id"] != key]
            self.flow["edges"] = [e for e in self.flow["edges"] if key not in (e["from"], e["to"])]
        else:
            self.flow["edges"] = [e for e in self.flow["edges"] if (e["from"], e["port"]) != key]
        self.select(None)
        self._changed()

    def _disconnect(self, nid):
        self._snapshot()
        self.flow["edges"] = [e for e in self.flow["edges"] if nid not in (e["from"], e["to"])]
        self._changed()

    def duplicate_selected(self):
        n = self._node(self.sel[1]) if self.sel and self.sel[0] == "node" else None
        if not n or n["type"] == "start":
            return
        self._snapshot()
        c = copy.deepcopy(n)
        c.update(id=core.new_id()[:8], x=n["x"] + 30, y=n["y"] + NODE_H + 20)
        self.flow["nodes"].append(c)
        self.select(("node", c["id"]))
        self._changed()

    # ================================================================ settings panel
    def _show_props(self):
        for w in self.props.winfo_children():
            w.destroy()
        n = self._node(self.sel[1]) if self.sel and self.sel[0] == "node" else None
        wrap = int(280 * self.px)
        self._wrap = wrap
        if n is None:
            ttk.Label(self.props, text="How to build a flow", style="Heading2.TLabel").pack(anchor="w", pady=(0, 6))
            ttk.Label(self.props, text=HELP, wraplength=wrap, justify="left").pack(anchor="w")
            return
        ttk.Label(self.props, text=flow.TYPES[n["type"]][0], style="Heading2.TLabel").pack(anchor="w", pady=(0, 6))
        if n["id"] in self.problems:
            ttk.Label(self.props, text=self.problems[n["id"]], style="Warn.TLabel", wraplength=wrap).pack(anchor="w")
        if n["type"] == "start":
            self._note("The flow begins here. Connect it to the first step.")
            return
        self._entry(n, "title", "Name (optional)")
        getattr(self, "_props_" + n["type"])(n)

    def _note(self, text):
        ttk.Label(self.props, text=text, style="Subtle.TLabel", wraplength=self._wrap, justify="left").pack(
            anchor="w", pady=(2, 4))

    def _set(self, n, key, value):
        if n.get(key) == value:
            return
        if not self._typing:                    # one undo step per visit to a step, not per letter
            self._snapshot()
            self._typing = True
        n[key] = value
        self._changed()

    def _entry(self, n, key, label):
        ttk.Label(self.props, text=label).pack(anchor="w", pady=(6, 0))
        v = tk.StringVar(value=n[key])
        e = ttk.Entry(self.props, textvariable=v)
        e.pack(fill="x")
        e.var = v
        v.trace_add("write", lambda *a: self._set(n, key, v.get()))
        return e

    def _lines(self, n, key, label, height):
        ttk.Label(self.props, text=label).pack(anchor="w", pady=(6, 0))
        f, t = make_text(self.props, height=height, wrap="char")
        f.pack(fill="x")
        set_text(t, n[key])
        t.bind("<KeyRelease>", lambda e: self._set(n, key, get_text(t)))
        t.bind("<FocusOut>", lambda e: self._set(n, key, get_text(t)))
        return t

    def _choice(self, n, key, label, options):
        """options: {stored value: shown text}"""
        ttk.Label(self.props, text=label).pack(anchor="w", pady=(6, 0))
        cb = ttk.Combobox(self.props, state="readonly", values=list(options.values()))
        cb.set(options[n[key]])
        cb.pack(fill="x")

        def chosen(e):
            self._set(n, key, list(options)[cb.current()])
            self._show_props()
        cb.bind("<<ComboboxSelected>>", chosen)

    def _props_request(self, n):
        try:
            coll, item, parents = flow.find_ref(n["ref"], self.app.ws.collections)
        except ValueError as e:
            ttk.Label(self.props, text=str(e), style="Warn.TLabel", wraplength=self._wrap).pack(anchor="w", pady=6)
            return
        self._note(f"{n['ref']['method']}  {core.url_raw(item['request'].get('url'))}")
        t = self._lines(n, "inputs", "Values to send (name = value)", 3)
        names = flow.request_variables(item)
        if names:
            self._note("This request uses: " + ", ".join(names[:12]) + ("…" if len(names) > 12 else ""))
        else:
            self._note("This request has no {{variables}}. Put one where a value should change.")
        t = self._lines(n, "extract", "Save from the response (name = field)", 3)

        def picked(path):
            keys = [k for k in re.split(r"[.\[\]]+", path.replace("$", "response")) if k and not k.isdigit()
                    and k != "*"] or ["value"]
            name = keys[-1]
            if "[*]" in path:                  # a list: "order-lines[*].id" -> order_lines_ids
                name = (keys[-2] + "_" if len(keys) > 1 and name in ("id", "name", "number") else "") + name + "s"
            name = "".join(c if c.isalnum() else "_" for c in name).strip("_") or "value"
            old = get_text(t).rstrip()
            set_text(t, (old + "\n" if old else "") + f"{name} = {path}")
            self._set(n, "extract", get_text(t))

        def pick():
            resp = self.responses.get(n["id"])
            if resp is None:
                messagebox.showinfo("Pick fields", "Run the flow once, then pick from this step's response.", parent=self)
                return
            try:
                FieldPicker(self, pm_export.parse(resp), picked)
            except ValueError as e:
                messagebox.showinfo("Pick fields", f"Can't pick fields: {e}.", parent=self)
        row = ttk.Frame(self.props)
        row.pack(fill="x", pady=(4, 0))
        ttk.Button(row, text="Pick fields…", command=pick).pack(side="left")
        ttk.Button(row, text="Open request", command=lambda: self._open_request(n)).pack(side="left", padx=4)
        self._note("One value: invoice_id = [0].id\nA list of all: line_ids = [*].order-lines[*].id")

    def _props_condition(self, n):
        self._entry(n, "left", "Value")
        self._choice(n, "op", "Comparison", {o: o for o in flow.OPS})
        if "empty" not in n["op"]:
            self._entry(n, "right", "Compare with")
        self._note("Example: {{item.status}} equals approved\n\nAlways available: {{last_status}} (such as 200) "
                   "and {{last_count}} (records in the last response).")

    def _props_foreach(self, n):
        self._choice(n, "source", "Go through", {"response": "Records in the last response",
                                                 "variable": "A list in a variable", "file": "Rows of a CSV or JSON file"})
        if n["source"] == "file":
            e = self._entry(n, "file", "File")

            def browse():
                p = filedialog.askopenfilename(parent=self, filetypes=[("CSV / JSON", "*.csv *.json"), ("All", "*.*")])
                if p:
                    e.var.set(os.path.abspath(p))
            ttk.Button(self.props, text="Browse…", command=browse).pack(anchor="w", pady=(4, 0))
        elif n["source"] == "variable":
            self._entry(n, "path", "Variable")
            self._note("Examples: line_ids (a list saved earlier), or item.order-lines for the lines of\nthe current order inside another For each")
        else:
            self._entry(n, "path", "List inside the response (blank for all of it)")
        self._entry(n, "var", "Call each one")
        self._choice(n, "on_error", "If a step fails", {"stop": "Stop the flow", "continue": "Continue with the next one"})
        v = n["var"] or "item"
        self._note(f"Connect 'each' to the steps to repeat. They end where the arrows end. Then 'done' runs once."
                   f"\n\nInside the loop use fields such as {{{{{v}.id}}}} or {{{{{v}.supplier.name}}}}, "
                   f"and {{{{{v}_number}}}} for the count.")

    def _props_set(self, n):
        self._lines(n, "values", "name = value, one per line", 6)
        self._note("Example:\noffset = 0\noffset += 50\nnote = Checked {{$today}}")

    def _props_delay(self, n):
        self._entry(n, "seconds", "Seconds")

    def _open_request(self, n):
        try:
            coll, item, _ = flow.find_ref(n["ref"], self.app.ws.collections)
        except ValueError as e:
            messagebox.showinfo("Orchestrator", str(e), parent=self)
            return
        self.app.open_request(item, coll)
        self.app.root.lift()

    # ================================================================ flows
    def _refresh_names(self):
        self.flow_cb.configure(values=[f["name"] for f in self.flows])

    def show_flow(self, f):
        if self.runner and f is not self.flow:
            messagebox.showinfo("Orchestrator", "Stop the running flow first.", parent=self)
            self.flow_cb.current(self.flows.index(self.flow))
            return
        self.flow = f
        self.flow_cb.current(self.flows.index(f))
        self.undo, self.redo = [], []
        self.status, self.problems, self.responses, self.sel = {}, {}, {}, None
        self.results = []
        self.log.delete(*self.log.get_children())
        self.detail.clear()
        self.summary.configure(text="Press Run flow to see each step here.")
        k = self._k()
        self._pan((min(n["x"] for n in f["nodes"]) - 40) * k - self.cv.canvasx(0),
                  (min(n["y"] for n in f["nodes"]) - 40) * k - self.cv.canvasy(0))
        self._show_props()
        self.draw()

    def _ask_name(self, text, initial=""):
        while True:
            name = simpledialog.askstring("Orchestrator", text, initialvalue=initial, parent=self)
            name = " ".join((name or "").split())
            if not name:
                return None
            if name.casefold() == initial.casefold() or not any(
                    f["name"].casefold() == name.casefold() for f in self.flows):
                return name
            messagebox.showinfo("Orchestrator", f"There is already a flow named '{name}'.", parent=self)

    def _free_name(self, name):
        taken, out, i = {f["name"].casefold() for f in self.flows}, name, 2
        while out.casefold() in taken:
            out, i = f"{name} ({i})", i + 1
        return out

    def _add_flow(self, f):
        if self.runner:
            messagebox.showinfo("Orchestrator", "Stop the running flow first.", parent=self)
            return
        self.flows.append(f)
        self._refresh_names()
        self.show_flow(f)
        self.save()

    def _first_samples(self):
        """Put the sample flows in the list the first time the Orchestrator opens. Only once: a sample
        you delete stays deleted (More > Add sample flows brings it back)."""
        ws = self.app.ws
        if ws.settings.get("sample_flows_added"):
            return
        import pm_samples
        try:
            pm_samples.install(ws, self.flows)
            ws.settings["sample_flows_added"] = True
            self.app.save_workspace()
            flow.save_flows(self.flows)
            self.app.refresh_tree()
        except Exception as e:             # samples are a convenience: never stop the window opening
            import sys
            print(f"Sample flows were not added: {e}", file=sys.stderr)

    def add_samples(self):
        if self.runner:
            messagebox.showinfo("Orchestrator", "Stop the running flow first.", parent=self)
            return
        import pm_samples
        self.app.commit_editor()
        added_coll, new = pm_samples.install(self.app.ws, self.flows)
        self.app.save_workspace()
        self.app.refresh_tree()
        if new:
            self._refresh_names()
            self.show_flow(new[0])
            self.save()
        names = "\n".join("•  " + f["name"] for f in new)
        messagebox.showinfo("Sample flows", (f"Added:\n{names}\n\n" if new else
                            "The sample flows are already here. To get a fresh copy of one, delete it and add "
                            "the samples again.\n\n") +
                            f"Their requests are in the '{pm_samples.COLLECTION_NAME}' collection. Choose your "
                            "Coupa Sandbox environment before you run them.\n\n'Update every PO line' "
                            "changes data: set the field it writes in 'Update Purchase Order Line' first.",
                            parent=self)

    def new_flow(self):
        name = self._ask_name("Name of the new flow:")
        if name:
            self._add_flow(flow.new_flow(name))

    def rename_flow(self):
        name = self._ask_name("New name:", self.flow["name"])
        if name:
            self.flow["name"] = name
            self._refresh_names()
            self.flow_cb.current(self.flows.index(self.flow))
            self.save()

    def duplicate_flow(self):
        f = copy.deepcopy(self.flow)
        f["id"], f["name"] = core.new_id(), self._free_name(f["name"] + " copy")
        self._add_flow(f)

    def delete_flow(self):
        if self.runner:
            messagebox.showinfo("Orchestrator", "Stop the running flow first.", parent=self)
            return
        if not messagebox.askyesno("Delete flow", f"Delete '{self.flow['name']}'? This can't be undone.", parent=self):
            return
        self.flows.remove(self.flow)
        if not self.flows:
            self.flows.append(flow.new_flow("My flow"))
        self._refresh_names()
        self.show_flow(self.flows[0])
        self.save()

    def import_flow(self):
        p = filedialog.askopenfilename(parent=self, filetypes=[("Podman flow", "*.json"), ("All", "*.*")])
        if not p:
            return
        try:
            f = flow.import_flow(p)
        except (ValueError, OSError) as e:
            messagebox.showerror("Import flow", f"Could not import it: {e}", parent=self)
            return
        f["id"], f["name"] = core.new_id(), self._free_name(f["name"])
        self._add_flow(f)
        self.check(quiet=True)

    def export_flow(self):
        p = filedialog.asksaveasfilename(parent=self, defaultextension=".json", filetypes=[("Podman flow", "*.json")],
                                         initialfile=_safe_name(self.flow["name"]) + ".flow.json")
        if p:
            flow.export_flow(self.flow, p)
            self.summary.configure(text=f"Exported to {os.path.basename(p)}")

    # ================================================================ running
    def check(self, quiet=False):
        found = flow.validate(self.flow, self.app.ws.collections)
        self.problems = dict(found)
        self.status = {}
        if found:
            self.sel = ("node", found[0][0])
            self._show_props()
            if not quiet:
                names = "\n".join(f"•  {flow.title(self._node(i), self.app.ws.collections)}: {m}" for i, m in found)
                messagebox.showinfo("Flow isn't ready", f"Nothing was sent. Fix this first:\n\n{names}", parent=self)
        self.draw()
        return not found

    def start(self):
        if self.runner:
            return
        self.app.commit_editor()
        if not self.check():
            return
        i = next((i for i, e in enumerate(self.app.ws.environments) if e["name"] == self.env_cb.get()), None)
        env = self.app.ws.environments[i] if i is not None else None
        self.results, self.status = [], {}
        self.log.delete(*self.log.get_children())
        self.detail.clear()
        self.q = queue.Queue()
        q = self.q
        self.runner = flow.FlowRunner(self.flow, self.app.ws.collections, env, self.app.ws.globals,
                                      dict(self.app.ws.settings), on_event=lambda k, p: q.put((k, p)))
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.summary.configure(text=f"Running against {self.env_cb.get()}…")
        threading.Thread(target=self.runner.run, daemon=True).start()
        self.after(50, self._poll)

    def stop(self):
        if self.runner:
            self.runner.stop()
            self.summary.configure(text="Stopping after the current request…")

    def _poll(self):
        if not self.winfo_exists():
            return
        done, changed = None, False
        try:
            for _ in range(200):                # keep the window responsive during fast loops
                kind, p = self.q.get_nowait()
                changed = True
                if kind == "step":
                    self.status[p["id"]] = (p["status"], p["text"])
                    self._log_step(p)
                elif kind == "result":
                    nid, res = p
                    self.results.append(res)
                    if res.response is not None:
                        self.responses[nid] = res.response
                    self._pending = len(self.results) - 1
                elif kind == "log":
                    self._log_row("", p, "", "warn")
                elif kind == "done":
                    done = p
        except queue.Empty:
            pass
        if changed:
            self.draw()
        if done:
            self._finish(done)
        else:
            self.after(60, self._poll)

    def _log_row(self, step, text, ms, tag, result=None):
        kids = self.log.get_children()
        iid = self.log.insert("", "end", values=(len(kids) + 1, step, " ".join(text.split())[:300], ms), tags=(tag,))
        if result is not None:
            self.log_results = getattr(self, "log_results", {}) if kids else {}
            self.log_results[iid] = result
        self.log.see(iid)

    def _log_step(self, p):
        if p["status"] == "running":
            return
        n = self.runner.nodes.get(p["id"])
        if n["type"] == "start":
            return
        result, ms = None, ""
        if n["type"] == "request" and getattr(self, "_pending", None) is not None:
            result, self._pending = self._pending, None
            r = self.results[result]
            ms = f"{r.response.elapsed_ms:.0f} ms" if r.response is not None else ""
        self._log_row(flow.title(n, self.app.ws.collections), p["text"], ms, p["status"], result)

    def _finish(self, s):
        r, self.runner = self.runner, None
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        head = "⏹ Stopped" if s["stopped"] else "✔ Finished" if s["ok"] else "✘ Failed" if s["error"] else "⚠ Finished"
        self.summary.configure(text=f"{head}   {s['requests']} request(s)"
                                    + (f", {s['failures']} failure(s)" if s["failures"] else "")
                                    + f", {s['duration_s']:.1f} s")
        self.app.save_workspace()               # scripts and tokens may have changed variables
        self.app.reload_editor()
        if self.app.env_manager:
            self.app.env_manager._select()
        self.draw()

    def _show_result(self, e):
        s = self.log.selection()
        i = getattr(self, "log_results", {}).get(s[0]) if s else None
        if i is not None:
            self.detail.show(self.results[i])

    def export_data(self):
        if not self.results:
            messagebox.showinfo("Export data", "Run the flow first.", parent=self)
            return
        p = filedialog.asksaveasfilename(parent=self, defaultextension=".xlsx",
                                         initialfile=_safe_name(self.flow["name"]) + ".xlsx",
                                         filetypes=[("Excel", "*.xlsx"), ("CSV", "*.csv")])
        if not p:
            return
        tables, notes = pm_export.collect(self.results)
        try:
            if p.lower().endswith(".csv"):
                wrote = pm_export.write_csv(p, tables)
            else:
                wrote, more = pm_export.write_xlsx(p, tables or {"No data": []})
                notes += more
        except (OSError, ValueError) as e:
            messagebox.showerror("Export data", str(e), parent=self)
            return
        self.summary.configure(text=f"Saved {os.path.basename(wrote)}")
        if notes:
            messagebox.showinfo("Export data", "\n".join(dict.fromkeys(notes)), parent=self)

    def close(self):
        if self.runner:
            if not messagebox.askyesno("Orchestrator", "A flow is still running. Stop it and close?", parent=self):
                return
            if self.runner:
                self.runner.stop()
        self.save()
        self.destroy()
