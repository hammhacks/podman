# Double-click this file to open Podman without a console window.
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pm_gui import launch

launch()
