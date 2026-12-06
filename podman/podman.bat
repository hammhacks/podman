@echo off
rem Put this folder on your PATH and type "podman" from any terminal.
rem   podman            -> opens the app
rem   podman run ...    -> headless runner
python "%~dp0podman.py" %*
