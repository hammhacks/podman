#!/usr/bin/env python3
"""Podman - a Postman-style API client in pure Python (built for the Coupa API).

    python podman.py                       open the app
    python podman.py list [text]           show collections, folders, environments and jobs, or find requests
    python podman.py send <request> ...    send one saved request (see: python podman.py send -h)
    python podman.py run <collection> ...  run a collection headless (see: python podman.py run -h)
    python podman.py flow <name> ...       run a flow built in the Orchestrator (see: python podman.py flow -h)
    python podman.py job <name>            run a saved job (see: python podman.py job -h)
    python podman.py import <file> ...     import Postman/.postman files into your workspace
    python podman.py shortcut [--desktop] [--start-menu]
                                           make a "Podman" shortcut with the Podman icon in this folder
                                           (and on the desktop / in the Start menu); double-click it to open
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def _pythonw():
    """pythonw.exe next to the running Python (opens the app with no console window)."""
    d = os.path.dirname(sys.executable)
    for name in ("pythonw.exe", "pyw.exe"):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return sys.executable


def _windows_folder(csidl, fallback):
    """Where Windows really keeps a user folder: OneDrive or company policy may have moved it."""
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0 and buf.value:
        return buf.value
    return fallback


def make_shortcuts(argv):
    if not sys.platform.startswith("win"):
        print("Shortcuts are only made on Windows.")
        return 1
    folders = [HERE]
    if "--desktop" in argv:
        folders.append(_windows_folder(0x10, os.path.join(os.path.expanduser("~"), "Desktop")))
    if "--start-menu" in argv:
        folders.append(_windows_folder(0x02, os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                                                          "Start Menu", "Programs")))
    ico = os.path.join(HERE, "assets", "podman.ico")
    if not os.path.exists(ico):
        import pm_logo
        pm_logo.write_assets()
    made = []
    for folder in folders:
        lnk = os.path.join(folder, "Podman.lnk")
        # values go in as environment variables, so paths with spaces or quotes need no escaping
        env = dict(os.environ, PM_LNK=lnk, PM_TARGET=_pythonw(), PM_ARGS=f'"{os.path.join(HERE, "podman.pyw")}"',
                   PM_DIR=HERE, PM_ICO=ico)
        ps = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:PM_LNK); "
              "$s.TargetPath = $env:PM_TARGET; $s.Arguments = $env:PM_ARGS; $s.WorkingDirectory = $env:PM_DIR; "
              "$s.IconLocation = $env:PM_ICO + ',0'; $s.Description = 'Podman API client'; $s.Save()")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                           capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(lnk):
            print(f"Could not create {lnk}: {r.stderr.strip()}")
            return 1
        made.append(lnk)
    for p in made:
        print("Created", p)
    print("Double-click Podman to open the app. To pin it, right-click the shortcut > Pin to Start, "
          "or open Podman and right-click its taskbar icon > Pin to taskbar.")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("run", "runner"):
        from pm_cli import cli_run
        return cli_run(argv[1:])
    if argv and argv[0] in ("list", "send", "flow", "job"):
        import pm_cli
        return {"list": pm_cli.cli_list, "send": pm_cli.cli_send, "flow": pm_cli.cli_flow,
                "job": pm_cli.cli_job}[argv[0]](argv[1:])
    if argv and argv[0] == "import":
        import pm_core as core
        ws = core.Workspace().load()
        for path in argv[1:]:
            objs, warns = core.load_postman_file(path)
            for kind, obj in objs:
                name = obj["info"]["name"] if kind == "collection" else obj.get("name", "Globals")
                print(f"{kind} '{name}': {ws.add_import(kind, obj)}")
            for w in warns:
                print("warning:", w)
        ws.save()
        return 0
    if argv and argv[0] in ("shortcut", "shortcuts"):
        return make_shortcuts(argv[1:])
    if argv and argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if argv:
        print(f"Unknown command '{argv[0]}'.\n\n{__doc__}", file=sys.stderr)
        return 2
    from pm_gui import launch
    launch()
    return 0


if __name__ == "__main__":
    sys.exit(main())
