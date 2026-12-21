"""Release constraints for pip, including the stdlib-only bootstrap helper."""

import os
from pathlib import Path


def constraints_path() -> str:
    root = Path(os.environ.get("KALINKA_PREFIX", "/"))
    return str(root / "opt/kalinka/constraints.txt")
