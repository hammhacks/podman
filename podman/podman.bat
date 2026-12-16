@echo off
rem Put this folder on your PATH and type "podman" from any terminal.
rem   podman            -> opens the app
rem   podman help       -> command line: list, send, run, job ...
python "%~dp0podman.py" %*
