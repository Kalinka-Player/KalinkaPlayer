"""Shared on-demand pip install utilities for subprocess workers."""

from __future__ import annotations

import importlib
import importlib.util
import logging
from pathlib import Path
import subprocess
import sys
import time

from kalinka_plugin_sdk import paths

from .optional_packages import OPTIONAL_PACKAGES

logger = logging.getLogger(__name__.split(".")[-1])

# Global state — each process gets its own copy after fork.
_install_failed: set[str] = set()


def ensure_package(import_name: str) -> bool:
    """Install a declared optional package if its module is missing."""
    spec = OPTIONAL_PACKAGES.get(import_name)
    if spec is None:
        logger.error("No optional package declared for %s", import_name)
        return False
    probe = spec.import_name or import_name
    if importlib.util.find_spec(probe) is not None:
        return True
    if import_name in _install_failed:
        return False
    pip_spec = spec.pip_spec
    constraints = Path(paths.prefix()) / "opt/kalinka/constraints.txt"
    logger.info("Installing missing dependency '%s' via pip …", pip_spec)
    t0 = time.monotonic()
    try:
        subprocess.run(
            # Wheels only, as install_pending: a box may have no compiler.
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-input",
                "--only-binary=:all:",
                "--constraint",
                str(constraints),
                pip_spec,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        logger.error(
            "pip install %s failed (%.1fs) — will not retry this session:\n%s",
            pip_spec,
            time.monotonic() - t0,
            e.stderr.strip(),
        )
        _install_failed.add(import_name)
        return False
    importlib.invalidate_caches()
    available = importlib.util.find_spec(probe) is not None
    if not available:
        logger.error("'%s' still not importable after pip install", probe)
        _install_failed.add(import_name)
    else:
        logger.info(
            "pip install %s completed in %.1fs", pip_spec, time.monotonic() - t0
        )
    return available
