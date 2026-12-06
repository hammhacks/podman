#!/usr/bin/env python3
"""Podman - a Postman-style API client in pure Python (built for the Coupa API).

    python podman.py                       open the app
    python podman.py run <collection> ...  run a collection headless (see: python podman.py run -h)
    python podman.py import <file> ...     import Postman/.postman files into your workspace
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("run", "runner"):
        from pm_cli import cli_run
        return cli_run(argv[1:])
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
    if argv and argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    from pm_gui import launch
    launch()
    return 0


if __name__ == "__main__":
    sys.exit(main())
