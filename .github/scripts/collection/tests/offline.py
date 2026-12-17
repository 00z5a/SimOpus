"""Enable the step-by-step scheduler only in test processes."""

import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from perfctl import site  # noqa: E402

site.BACKENDS += ("manual",)
runpy.run_module(sys.argv.pop(1), run_name="__main__", alter_sys=True)
