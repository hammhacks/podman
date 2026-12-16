"""Podman themes: one palette per theme, applied live to ttk styles and to the plain-Tk widgets
(Text, Listbox, Canvas, tab strip, menus) that ttk themes don't reach.

Widgets that paint colors themselves register a small "restyler" with `themed(fn)`; it runs once
immediately and again on every theme change.
"""
from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk
from tkinter.font import Font

UI = ("Segoe UI", 9)
UI_BOLD = ("Segoe UI Semibold", 9)
MONO = ("Consolas", 10)

LIGHT = {
    "dark": False,
    "bg": "#f4f4f5", "surface": "#ffffff", "surface_alt": "#e4e4e7", "hover": "#d4d4d8", "border": "#d4d4d8",
    "fg": "#18181b", "fg_strong": "#3f3f46", "fg_muted": "#52525b", "fg_subtle": "#71717a", "fg_faint": "#a1a1aa",
    "accent": "#2563eb", "accent_hover": "#1d4ed8", "accent_disabled": "#93c5fd", "accent_fg": "#ffffff",
    "select_bg": "#dbeafe", "select_fg": "#111827",
    "ok": "#15803d", "warn": "#b45309", "err": "#b91c1c",
    "badge_ok": "#15803d", "badge_warn": "#b45309", "badge_err": "#b91c1c", "badge_skip": "#71717a",
    "badge_fg": "#ffffff",
    "hit": "#fde68a", "hit_cur": "#f59e0b", "hit_fg": "#18181b",
    "m_GET": "#15803d", "m_POST": "#b45309", "m_PUT": "#1d4ed8", "m_PATCH": "#7c3aed", "m_DELETE": "#b91c1c",
    "m_HEAD": "#525252", "m_OPTIONS": "#525252",
}

DARK = {
    "dark": True,
    "bg": "#1e1f22", "surface": "#2b2d31", "surface_alt": "#17181b", "hover": "#3a3c42", "border": "#43454b",
    "fg": "#e8e8ec", "fg_strong": "#d4d4d8", "fg_muted": "#b4b4bc", "fg_subtle": "#9a9aa4", "fg_faint": "#6e6e78",
    "accent": "#4f8cff", "accent_hover": "#3b7bf0", "accent_disabled": "#2c4a80", "accent_fg": "#ffffff",
    "select_bg": "#2f4a7a", "select_fg": "#ffffff",
    "ok": "#4ade80", "warn": "#fbbf24", "err": "#f87171",
    "badge_ok": "#15803d", "badge_warn": "#a16207", "badge_err": "#b91c1c", "badge_skip": "#52525b",
    "badge_fg": "#ffffff",
    "hit": "#6b5a1e", "hit_cur": "#b7791f", "hit_fg": "#ffffff",
    "m_GET": "#4ade80", "m_POST": "#fbbf24", "m_PUT": "#60a5fa", "m_PATCH": "#c084fc", "m_DELETE": "#f87171",
    "m_HEAD": "#a1a1aa", "m_OPTIONS": "#a1a1aa",
}

CONTRAST = {
    "dark": True,
    "bg": "#000000", "surface": "#000000", "surface_alt": "#000000", "hover": "#333333", "border": "#ffffff",
    "fg": "#ffffff", "fg_strong": "#ffffff", "fg_muted": "#ffffff", "fg_subtle": "#f0f0f0", "fg_faint": "#c8c8c8",
    "accent": "#ffff00", "accent_hover": "#ffd700", "accent_disabled": "#7a7a00", "accent_fg": "#000000",
    "select_bg": "#1aebff", "select_fg": "#000000",
    "ok": "#3ff23f", "warn": "#ffff00", "err": "#ff7070",
    "badge_ok": "#3ff23f", "badge_warn": "#ffff00", "badge_err": "#ff7070", "badge_skip": "#c8c8c8",
    "badge_fg": "#000000",
    "hit": "#ffff00", "hit_cur": "#ff8c00", "hit_fg": "#000000",
    "m_GET": "#3ff23f", "m_POST": "#ffff00", "m_PUT": "#1aebff", "m_PATCH": "#ff8cff", "m_DELETE": "#ff7070",
    "m_HEAD": "#ffffff", "m_OPTIONS": "#ffffff",
}

NATIVE = dict(LIGHT, bg="#f0f0f0", surface_alt="#e3e3e3", hover="#d0d0d0", border="#c8c8c8")

# ------------------------------------------------------------------------------------------ display scaling
# Fonts follow Windows' display scale by themselves; sizes given in pixels have to go through dp().
def dp(widget, n) -> int:
    """n pixels at 100 % display scale, as pixels on this display."""
    return round(n * widget.winfo_fpixels("1i") / 96)


def fit_window(win, w, h, min_w=0, min_h=0):
    """Size a window for the display scale, never larger than the screen, and center it."""
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    max_w, max_h = int(sw * .95), sh - dp(win, 48 + 32 + 24)        # taskbar, title bar, menu
    w, h = min(dp(win, w), max_w), min(dp(win, h), max_h)
    win.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(0, (max_h - h) // 2)}")
    if min_w:
        win.minsize(min(dp(win, min_w), w), min(dp(win, min_h), h))


def wrap_to_width(label):
    """Let a long label re-wrap as its window is resized."""
    label.bind("<Configure>", lambda e: label.configure(wraplength=max(50, e.width - 4)))


# key -> (menu label, ttk base theme, palette)
THEMES = {
    "light": ("Light", "clam", LIGHT),
    "dark": ("Dark", "clam", DARK),
    "contrast": ("High contrast", "clam", CONTRAST),
    "native": ("Windows native", "vista", NATIVE),
}
SYSTEM = "system"          # follow Windows light/dark app mode

P: dict = dict(LIGHT)      # the active palette (updated in place)
_restylers: list = []


def method_color(m: str) -> str:
    return P.get("m_" + (m or "").upper(), P["fg_muted"])


def themed(fn):
    """Register fn to re-apply colors on theme change, and run it now. Returns fn."""
    fn()
    _restylers.append(fn)
    return fn


def run_restylers():
    for fn in list(_restylers):
        try:
            if fn() is False:
                _restylers.remove(fn)
        except tk.TclError:          # its widget was destroyed
            _restylers.remove(fn)


def windows_prefers_dark() -> bool:
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
        return v == 0
    except OSError:
        return False


def resolve(name: str) -> str:
    if name == SYSTEM:
        return "dark" if windows_prefers_dark() else "light"
    return name if name in THEMES else "light"


# ------------------------------------------------------------------------------------------ ttk
def _style_clam(s: ttk.Style):
    bg, sf, alt, hv, bd = P["bg"], P["surface"], P["surface_alt"], P["hover"], P["border"]
    fg, faint = P["fg"], P["fg_faint"]
    s.configure(".", background=bg, foreground=fg, font=UI, bordercolor=bd, lightcolor=bg, darkcolor=bg,
                troughcolor=alt, fieldbackground=sf, selectbackground=P["select_bg"],
                selectforeground=P["select_fg"], insertcolor=fg, arrowcolor=P["fg_muted"], focuscolor=P["accent"])
    s.map(".", foreground=[("disabled", faint)])
    s.configure("TButton", background=alt, foreground=fg, bordercolor=bd, lightcolor=alt, darkcolor=alt)
    s.map("TButton", background=[("disabled", bg), ("pressed", hv), ("active", hv)],
          lightcolor=[("pressed", hv), ("active", hv)], darkcolor=[("pressed", hv), ("active", hv)],
          foreground=[("disabled", faint)])
    s.configure("Accent.TButton", background=P["accent"], foreground=P["accent_fg"], bordercolor=P["accent"],
                lightcolor=P["accent"], darkcolor=P["accent"], font=UI_BOLD)
    s.map("Accent.TButton",
          background=[("disabled", P["accent_disabled"]), ("pressed", P["accent_hover"]), ("active", P["accent_hover"])],
          lightcolor=[("active", P["accent_hover"])], darkcolor=[("active", P["accent_hover"])],
          foreground=[("disabled", P["accent_fg"])])
    for name in ("TEntry", "TSpinbox", "TCombobox"):
        s.configure(name, fieldbackground=sf, foreground=fg, insertcolor=fg, bordercolor=bd, lightcolor=sf,
                    darkcolor=sf, background=alt, arrowcolor=P["fg_muted"])
        s.map(name, fieldbackground=[("disabled", bg), ("readonly", sf)], foreground=[("disabled", faint)],
              bordercolor=[("focus", P["accent"])], lightcolor=[("focus", P["accent"])],
              background=[("active", hv), ("pressed", hv)])
    s.map("TCombobox", selectbackground=[("readonly", "focus", P["select_bg"]), ("readonly", sf)],
          selectforeground=[("readonly", "focus", P["select_fg"]), ("readonly", fg)])
    s.configure("Placeholder.TEntry", foreground=faint)
    s.configure("TNotebook", background=bg, bordercolor=bd, lightcolor=bg, darkcolor=bg)
    s.configure("TNotebook.Tab", background=alt, foreground=P["fg_muted"], bordercolor=bd, lightcolor=alt,
                darkcolor=alt, padding=(10, 4))
    s.map("TNotebook.Tab", background=[("selected", sf), ("active", hv)],
          foreground=[("selected", fg)], lightcolor=[("selected", sf)], darkcolor=[("selected", sf)])
    s.configure("Treeview", background=sf, fieldbackground=sf, foreground=fg, bordercolor=bd, lightcolor=sf,
                darkcolor=sf)
    s.map("Treeview", background=[("selected", P["select_bg"])], foreground=[("selected", P["select_fg"])])
    s.configure("Treeview.Heading", background=alt, foreground=fg, bordercolor=bd, lightcolor=alt, darkcolor=alt,
                font=UI_BOLD)
    s.map("Treeview.Heading", background=[("active", hv)])
    for name in ("TScrollbar", "Vertical.TScrollbar", "Horizontal.TScrollbar"):
        s.configure(name, background=alt, troughcolor=bg, bordercolor=bg, lightcolor=alt, darkcolor=alt,
                    arrowcolor=P["fg_muted"], gripcount=0)
        s.map(name, background=[("active", hv), ("pressed", hv)])
    for name in ("TCheckbutton", "TRadiobutton"):
        s.configure(name, background=bg, foreground=fg, indicatorbackground=sf, indicatorforeground=fg,
                    upperbordercolor=bd, lowerbordercolor=bd)
        s.map(name, background=[("active", bg)], indicatorbackground=[("pressed", hv), ("disabled", bg)])
    s.configure("TLabelframe", background=bg, bordercolor=bd, lightcolor=bg, darkcolor=bg)
    s.configure("TLabelframe.Label", background=bg, foreground=fg)
    s.configure("TPanedwindow", background=bg)
    s.configure("Sash", background=bg, bordercolor=bg, lightcolor=bg, darkcolor=bg, sashthickness=6)
    s.configure("TProgressbar", background=P["accent"], troughcolor=alt, bordercolor=bd,
                lightcolor=P["accent"], darkcolor=P["accent"])
    s.configure("TMenubutton", background=alt, foreground=fg, bordercolor=bd, lightcolor=alt, darkcolor=alt,
                arrowcolor=P["fg_muted"])
    s.map("TMenubutton", background=[("active", hv)])


def _style_common(s: ttk.Style):
    s.configure(".", font=UI)
    rows = Font(root=s.master, font=UI).metrics("linespace") + dp(s.master, 6)     # follows the display scale
    s.configure("Treeview", rowheight=rows)
    s.configure("Side.Treeview", rowheight=rows)
    s.configure("Treeview.Heading", font=UI_BOLD)
    s.configure("TNotebook.Tab", padding=(10, 4))
    s.configure("Muted.TLabel", foreground=P["fg_muted"])
    s.configure("Subtle.TLabel", foreground=P["fg_subtle"])
    s.configure("Faint.TLabel", foreground=P["fg_faint"])
    s.configure("Warn.TLabel", foreground=P["warn"])
    s.configure("Title.TLabel", foreground=P["accent"], font=("Segoe UI Semibold", 13))
    s.configure("Heading.TLabel", font=("Segoe UI Semibold", 10))
    s.configure("Heading2.TLabel", font=("Segoe UI Semibold", 11))
    s.configure("Placeholder.TEntry", foreground=P["fg_faint"])
    s.configure("Accent.TButton", font=UI_BOLD)


# ------------------------------------------------------------------------------------------ apply
def set_titlebar(win):
    """Dark or light Windows title bar to match the palette (Windows 10 2004+ / 11)."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        val = ctypes.c_int(1 if P["dark"] else 0)
        for attr in (20, 19):          # DWMWA_USE_IMMERSIVE_DARK_MODE (new id, then pre-20H1 id)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                break
    except Exception:
        pass


def _walk(w):
    yield w
    for c in w.winfo_children():
        yield from _walk(c)


def _restyle_plain_widgets(root):
    for w in _walk(root):
        try:
            if isinstance(w, tk.Menu):
                w.configure(bg=P["surface"], fg=P["fg"], activebackground=P["select_bg"],
                            activeforeground=P["select_fg"], disabledforeground=P["fg_faint"],
                            selectcolor=P["fg"])
            elif isinstance(w, (tk.Toplevel, tk.Tk)):
                w.configure(bg=P["bg"])
                set_titlebar(w)
            elif isinstance(w, ttk.Combobox):
                pd = w.tk.call("ttk::combobox::PopdownWindow", w)
                w.tk.call(f"{pd}.f.l", "configure", "-background", P["surface"], "-foreground", P["fg"],
                          "-selectbackground", P["select_bg"], "-selectforeground", P["select_fg"])
        except tk.TclError:
            pass


def apply(root: tk.Tk, name: str) -> str:
    """Apply theme `name` (a THEMES key or 'system') everywhere. Returns the resolved key."""
    key = resolve(name)
    label, base, pal = THEMES[key]
    P.clear()
    P.update(pal)
    s = ttk.Style(root)
    if base not in s.theme_names():
        base = "clam"
    s.theme_use(base)
    if base == "clam":
        _style_clam(s)
    _style_common(s)
    for pattern, value in (("*Menu.background", P["surface"]), ("*Menu.foreground", P["fg"]),
                           ("*Menu.activeBackground", P["select_bg"]), ("*Menu.activeForeground", P["select_fg"]),
                           ("*Menu.disabledForeground", P["fg_faint"]),
                           ("*TCombobox*Listbox.background", P["surface"]),
                           ("*TCombobox*Listbox.foreground", P["fg"]),
                           ("*TCombobox*Listbox.selectBackground", P["select_bg"]),
                           ("*TCombobox*Listbox.selectForeground", P["select_fg"]),
                           ("*Toplevel.background", P["bg"])):
        root.option_add(pattern, value)
    root.configure(bg=P["bg"])
    run_restylers()
    _restyle_plain_widgets(root)
    return key


def install(root: tk.Tk):
    """Give every window that opens later the right title bar color."""
    root.bind_class("Toplevel", "<Map>", lambda e: set_titlebar(e.widget), add="+")
    root.bind("<Map>", lambda e: set_titlebar(root) if e.widget is root else None, add="+")
