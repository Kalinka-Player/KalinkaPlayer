"""The tools import each other by name, as run.py arranges it."""

import sys
from pathlib import Path

_RELEASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(_RELEASE), str(_RELEASE.parent / "harness"), str(_RELEASE.parent / "system")]
