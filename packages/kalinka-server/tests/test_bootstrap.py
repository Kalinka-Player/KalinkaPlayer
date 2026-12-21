"""What bootstrap does with the wheels it is handed.

The wheel directory is not the bundle's alone: a plugin installed from outside
it — kalinka-plugin-qobuz has its own repo and release train, and nothing on
the device upgrades it — drops a wheel here too. An SDK major then leaves that
wheel pinned to an SDK the bundle no longer ships, and resolving the directory
in one pip transaction turns one unusable plugin into a server that never
starts. That is a real failure, seen on 4.3.0.
"""

import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

BOOTSTRAP = (
    Path(__file__).resolve().parents[1] / "scripts" / "bootstrap.sh"
)

BUNDLE = [
    "kalinka_plugin_dummydevice-4.3.0-py3-none-any.whl",
    "kalinka_plugin_localfiles-4.3.0-py3-none-any.whl",
    "kalinka_plugin_sdk-2.0.0-py3-none-any.whl",
    "kalinka_server-4.3.0-py3-none-any.whl",
]
STRAY = "kalinka_plugin_qobuz-2.3.0-py3-none-any.whl"


@pytest.fixture
def install_dir(tmp_path):
    """A fake /opt/kalinka whose pip records every call it is given."""
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (tmp_path / "wheels").mkdir()
    (tmp_path / "constraints.txt").symlink_to(BOOTSTRAP.parents[3] / "constraints.txt")

    pip = venv_bin / "pip"
    # Fails whenever asked for more than one wheel at once (pip's
    # ResolutionImpossible), and refuses the stray wheel on its own.
    pip.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$PIP_LOG"\n'
        "wheels=(); for a in \"$@\"; do case \"$a\" in *.whl) wheels+=(\"$a\");; esac; done\n"
        f'[ "${{#wheels[@]}}" -gt 1 ] && exit 1\n'
        f'case "${{wheels[0]:-}}" in *{STRAY}) exit 1;; esac\n'
        "exit 0\n"
    )
    pip.chmod(0o755)
    # A symlink outside the test venv loses access to its packaging module.
    python = venv_bin / "python"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    return tmp_path


def _run(install_dir, wheels, tmp_path):
    for name in wheels:
        (install_dir / "wheels" / name).write_text("")
    log = tmp_path / "pip.log"
    env = {
        **os.environ,
        "KALINKA_INSTALL_DIR": str(install_dir),
        "KALINKA_CACHE_DIR": str(tmp_path / "cache"),
        "KALINKA_STATE_DIR": str(tmp_path / "state"),
        "PIP_LOG": str(log),
    }
    result = subprocess.run(
        ["bash", str(BOOTSTRAP)], env=env, capture_output=True, text=True
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return result, calls


def test_missing_constraints_stop_bootstrap_before_pip(install_dir, tmp_path):
    (install_dir / "constraints.txt").unlink()
    result, calls = _run(install_dir, BUNDLE, tmp_path)
    assert result.returncode != 0
    assert "Missing runtime constraints" in result.stderr
    assert not calls


def test_a_stray_wheel_no_longer_costs_the_server_its_startup(
    install_dir, tmp_path
):
    result, calls = _run(install_dir, BUNDLE + [STRAY], tmp_path)

    assert result.returncode == 0, result.stderr
    # Every bundle wheel was still placed, one at a time.
    for name in BUNDLE:
        assert any(name in call and call.count(".whl") == 1 for call in calls)
    assert f"skipped {STRAY}" in result.stderr


def test_the_sdk_is_installed_before_what_depends_on_it(install_dir, tmp_path):
    """No index carries the SDK, so a plugin placed ahead of it has nowhere to
    resolve it from and would be skipped along with the stray one."""
    _result, calls = _run(install_dir, BUNDLE + [STRAY], tmp_path)

    singles = [c for c in calls if c.count(".whl") == 1]
    sdk = next(i for i, c in enumerate(singles) if "kalinka_plugin_sdk-" in c)
    assert sdk == 0, singles


def test_a_resolvable_set_is_installed_in_one_go(install_dir, tmp_path):
    """The fallback is for the broken case only — one wheel, one call."""
    result, calls = _run(install_dir, ["kalinka_server-4.3.0-py3-none-any.whl"], tmp_path)

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert "installing them singly" not in result.stderr


@pytest.mark.parametrize(
    "stale",
    [
        "kalinka_plugin_localfiles-4.2.9+localfiles.20261013-py3-none-any.whl",
        "kalinka_plugin_localfiles-4.3.0.dev3+gabc123-py3-none-any.whl",
    ],
    ids=["local-build", "dev-build"],
)
def test_a_leftover_older_wheel_cannot_replace_the_newer_one(
    install_dir, tmp_path, stale
):
    """Seen on 5.10.0: a hand-copied 5.9.1+local wheel sorted after the deb's
    5.10.0 and was installed over it on every boot."""
    result, calls = _run(install_dir, BUNDLE + [stale], tmp_path)

    assert result.returncode == 0, result.stderr
    assert not any(stale in call for call in calls), calls
    assert f"ignoring older {stale}" in result.stderr
    assert any("kalinka_plugin_localfiles-4.3.0-py3" in c for c in calls)


def test_a_newer_side_loaded_wheel_still_wins(install_dir, tmp_path):
    newer = "kalinka_plugin_localfiles-4.3.1.dev1+gabc123-py3-none-any.whl"
    result, calls = _run(install_dir, BUNDLE + [newer], tmp_path)

    assert result.returncode == 0, result.stderr
    assert not any("kalinka_plugin_localfiles-4.3.0-py3" in c for c in calls)
    assert any(newer in call for call in calls)


def _wheel(directory, name, version, requires=()):
    """A real, empty pure-Python wheel, without invoking a build tool."""
    filename = f"{name}-{version}-py3-none-any.whl"
    metadata_dir = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(directory / filename, "w") as wheel:
        wheel.writestr(
            f"{metadata_dir}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
            + "".join(f"Requires-Dist: {spec}\n" for spec in requires),
        )
        wheel.writestr(
            f"{metadata_dir}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        wheel.writestr(f"{metadata_dir}/RECORD", "")
    return filename


def _source_release(directory, name, version):
    """An sdist that records any attempt to run its build backend."""
    files = {
        "pyproject.toml": (
            '[build-system]\nrequires = []\nbuild-backend = "backend"\n'
            'backend-path = ["."]\n'
        ),
        "backend.py": (
            "import os\nfrom pathlib import Path\n"
            "def get_requires_for_build_wheel(config_settings=None):\n"
            "    Path(os.environ['KALINKA_TEST_BUILD_ATTEMPT']).touch()\n"
            "    raise RuntimeError('bootstrap attempted a source build')\n"
        ),
    }
    with tarfile.open(directory / f"{name}-{version}.tar.gz", "w:gz") as archive:
        for filename, content in files.items():
            data = content.encode()
            member = tarfile.TarInfo(f"{name}-{version}/{filename}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


def test_external_plugin_must_respect_even_an_absent_optional_library(
    tmp_path, monkeypatch
):
    """Use real pip, a local wheel index and the shipped release constraints."""
    from kalinka_server.plugin_management import operations

    (tmp_path / "opt/kalinka").mkdir(parents=True)
    (tmp_path / "opt/kalinka/constraints.txt").symlink_to(BOOTSTRAP.parents[3] / "constraints.txt")
    monkeypatch.setenv("KALINKA_PREFIX", str(tmp_path))
    monkeypatch.setattr(operations, "_pip_env", lambda: {
        "PIP_NO_INDEX": "1",
        "PIP_FIND_LINKS": str(tmp_path),
        "PIP_IGNORE_INSTALLED": "1",
        "PIP_CONFIG_FILE": os.devnull,
    })
    _wheel(tmp_path, "tokenizers", "0.23.3")
    _wheel(tmp_path, "tokenizers", "1.0.0")
    compatible = _wheel(tmp_path, "demo", "1.0", ["tokenizers>=0.15"])
    _wheel(tmp_path, "helper", "1.0", ["tokenizers>=1"])
    incompatible = _wheel(tmp_path, "demo", "2.0", ["helper"])

    report = operations._pip_report(tmp_path / compatible)
    versions = {i["metadata"]["name"]: i["metadata"]["version"] for i in report["install"]}
    assert versions == {"demo": "1.0", "tokenizers": "0.23.3"}
    with pytest.raises(operations.Failure, match="requirements"):
        operations._pip_report(tmp_path / incompatible)


@pytest.mark.parametrize("fallback", [False, True], ids=["batch", "fallback"])
def test_bootstrap_installs_available_wheels_without_building_sources(
    tmp_path, fallback
):
    """Real pip must skip a newer sdist, including when a broken plugin forces
    bootstrap to retry wheels singly. A source-only dependency stays absent."""
    install = tmp_path / "install"
    wheels = install / "wheels"
    wheels.mkdir(parents=True)
    (install / "constraints.txt").write_text(
        "bootstrap-dependency==1.0\ntokenizers==0.23.3\nunused-feature==1.0\n"
    )
    index = tmp_path / "index"
    index.mkdir()
    venv = install / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", str(venv)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    _wheel(wheels, "bootstrap_probe", "1.0", ["bootstrap_dependency>=1"])
    _wheel(index, "bootstrap_dependency", "1.0")
    _wheel(index, "bootstrap_dependency", "1.1")
    _wheel(index, "unused_feature", "1.0")
    _wheel(index, "tokenizers", "0.23.3")
    old = _wheel(index, "tokenizers", "1.0.0")
    subprocess.run(
        [str(venv / "bin" / "pip"), "install", "--no-index", str(index / old)],
        check=True, capture_output=True, timeout=30,
    )
    _source_release(index, "bootstrap_dependency", "2.0")
    if fallback:
        broken = _wheel(
            wheels, "bootstrap_broken_plugin", "1.0", ["bootstrap_source_only==1.0"]
        )
        _source_release(index, "bootstrap_source_only", "1.0")

    build_attempt = tmp_path / "build-attempt"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("PIP_")
    }
    env.update(
        {
            "KALINKA_INSTALL_DIR": str(install),
            "KALINKA_CACHE_DIR": str(tmp_path / "cache"),
            "KALINKA_STATE_DIR": str(tmp_path / "state"),
            "KALINKA_TEST_BUILD_ATTEMPT": str(build_attempt),
            "PIP_CONFIG_FILE": os.devnull,
            "PIP_NO_INDEX": "1",
            "PIP_FIND_LINKS": str(index),
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
    )
    result = subprocess.run(
        ["bash", str(BOOTSTRAP)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert not build_attempt.exists(), result.stderr
    installed = subprocess.run(
        [str(venv / "bin" / "pip"), "list", "--format=json"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    packages = {
        p["name"].replace("_", "-"): p["version"]
        for p in json.loads(installed.stdout)
    }
    assert packages["bootstrap-probe"] == "1.0"
    assert packages["bootstrap-dependency"] == "1.0"
    assert packages["tokenizers"] == "0.23.3"
    assert "unused-feature" not in packages
    assert "bootstrap-source-only" not in packages
    assert "bootstrap-broken-plugin" not in packages
    if fallback:
        assert f"skipped {broken}" in result.stderr
    else:
        assert "installing them singly" not in result.stderr
