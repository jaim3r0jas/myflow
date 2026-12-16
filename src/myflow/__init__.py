"""myflow, installed as a package (pipx, uv tool, Homebrew): the `myflow` command runs the bundled bin/myflow.

The package folder is myflow's install folder (FLOW): bin/, lib/, skills/, templates/ and HUB.md sit next to this
file, as they do in a clone. Scripts are started through bash, so a lost executable bit doesn't matter.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    # lib/*.py run on this interpreter (bin/myflow falls back to python3 when it is gone, e.g. a pane that inherited
    # it from before an upgrade)
    os.environ["MYFLOW_PYTHON"] = sys.executable
    script = HERE / "bin" / "myflow"
    os.execvp("bash", ["bash", str(script), *sys.argv[1:]])
