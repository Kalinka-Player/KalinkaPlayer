"""onnxruntime's telemetry to Microsoft stays off in everything Kalinka runs."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
OPT_OUT = 'os.environ["ORT_DISABLE_TELEMETRY"] = "1"'
ORT_IMPORT = re.compile(r"^\s*(?:import onnxruntime|from onnxruntime\b)", re.MULTILINE)


def test_import_forces_onnxruntime_telemetry_off():
    env = {**os.environ, "ORT_DISABLE_TELEMETRY": "0"}
    probe = "import os, kalinka_server; print(os.environ['ORT_DISABLE_TELEMETRY'])"
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "1"


def test_worker_processes_inherit_it():
    probe = (
        "import kalinka_server, subprocess, sys; "
        "subprocess.run([sys.executable, '-c', "
        "'import os; print(os.environ[\"ORT_DISABLE_TELEMETRY\"])'], check=True)"
    )
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "1"


def test_every_onnxruntime_import_comes_after_the_opt_out():
    # Plugins, benchmarks and tools load onnxruntime without the server too.
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("needs the repository checkout")
    tracked = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "*.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    late = []
    for name in tracked:
        text = (REPO / name).read_text(encoding="utf-8", errors="replace")
        found = ORT_IMPORT.search(text)
        if found and not 0 <= text.find(OPT_OUT) < found.start():
            late.append(name)
    assert not late, f"set {OPT_OUT} before onnxruntime is imported in: {late}"
