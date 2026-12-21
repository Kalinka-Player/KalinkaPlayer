"""Every package a plugin offers to install has a wheel for each box, and
installing it leaves what the server installed alone.

install_pending installs them with --only-binary=:all:, so a pin with no
wheel for a box's Python and architecture fails there instead of compiling.
These resolve every plugin's optional pip_spec on PyPI for each Python and
architecture a box runs it on, and skip when PyPI cannot be reached. An
architecture a spec leaves out must really have no wheel, or the plugin
calls a feature unavailable that one install would bring.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from kalinka_plugin_localfiles.optional_packages import (
    OPTIONAL_PACKAGES as LOCALFILES_OPTIONAL_PACKAGES,
)
from kalinka_plugin_sdk import OptionalPackageSpec
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

PACKAGES = Path(__file__).resolve().parents[2]
CONSTRAINTS = PACKAGES.parent / "constraints.txt"
PYPI = "https://pypi.org/simple"
# Each Python with the glibc of the system that ships it: Debian 12, Ubuntu
# 24.04, Debian 13 under Raspberry Pi OS, DietPi and the images, and Fedora 43
# for the RPM.
GLIBC_MINOR = {"3.11": 36, "3.12": 39, "3.13": 41, "3.14": 42}
ARCHITECTURES = ("aarch64", "x86_64")


def bundled_projects():
    for path in PACKAGES.glob("*/pyproject.toml"):
        yield tomllib.loads(path.read_text())["project"]


def optional_packages() -> list[tuple[str, OptionalPackageSpec]]:
    """Read every bundled plugin, independent of other plugins installed locally."""
    offers: list[tuple[str, OptionalPackageSpec]] = []
    for project in bundled_projects():
        plugins = project.get("entry-points", {}).get("kalinka.plugins", {})
        for name, target in plugins.items():
            plugin = EntryPoint(name, target, "kalinka.plugins").load()
            offers += getattr(plugin, "OPTIONAL_PACKAGES", {}).items()
    return offers


def optional_package_specs(arch: str | None = None) -> list[str]:
    """Every pip_spec offered, or offered on ``arch``."""
    return [
        spec.pip_spec
        for _key, spec in optional_packages()
        if arch is None or spec.has_wheels_for(arch)
    ]


def wheel_platforms(arch: str, glibc_minor: int) -> list[str]:
    """Every manylinux tag a glibc this new runs, since pip given one tag
    matches only that tag, and the plain Linux tag."""
    legacy = ("manylinux1", "manylinux2010", "manylinux2014")
    return (
        [f"{tag}_{arch}" for tag in legacy]
        + [f"manylinux_2_{minor}_{arch}" for minor in range(5, glibc_minor + 1)]
        + [f"linux_{arch}"]
    )


def resolve(
    specs: list[str],
    python: str,
    arch: str,
    *pip_args: str,
) -> subprocess.CompletedProcess:
    platforms = wheel_platforms(arch, GLIBC_MINOR[python])
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--dry-run",
            "--ignore-installed",
            "--only-binary=:all:",
            "--isolated",
            "--no-input",
            "--quiet",
            "--index-url",
            PYPI,
            "--implementation",
            "cp",
            "--python-version",
            python,
            "--abi",
            "cp" + python.replace(".", ""),
            *(arg for platform in platforms for arg in ("--platform", platform)),
            *pip_args,
            *specs,
        ],
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def pypi():
    try:
        socket.create_connection(("pypi.org", 443), timeout=5).close()
    except OSError as e:
        pytest.skip(f"PyPI cannot be reached: {e}")


def test_every_plugins_optional_packages_are_checked():
    specs = optional_package_specs()

    assert {
        spec.pip_spec for spec in LOCALFILES_OPTIONAL_PACKAGES.values()
    } <= set(specs)


def test_a_package_two_plugins_offer_is_offered_on_the_same_terms():
    """The registry and install_pending keep the first plugin's spec for a
    shared key, so a second spec would never be what gets installed."""
    terms: dict[str, set[tuple]] = {}
    for key, spec in optional_packages():
        terms.setdefault(key, set()).add(
            (spec.pip_spec, spec.import_name or key, spec.architectures)
        )

    assert {key: found for key, found in terms.items() if len(found) > 1} == {}


def runtime_requirements():
    for project in bundled_projects():
        yield from project.get("dependencies", [])
        for extra, requirements in project.get("optional-dependencies", {}).items():
            if extra not in {"dev", "test"}:
                yield from requirements

    requirements = (PACKAGES.parent / "requirements.txt").read_text()
    for line in requirements.partition("# Build dependencies")[0].splitlines():
        spec = line.partition("#")[0].strip()
        if spec and spec != "-c constraints.txt":
            yield spec


def test_optional_installs_respect_server_and_plugin_requirements():
    """An optional install must not downgrade a library shipped with a plugin."""
    offered = {
        canonicalize_name(requirement.name): requirement.specifier
        for requirement in map(Requirement, optional_package_specs())
    }

    for required in map(Requirement, runtime_requirements()):
        name = canonicalize_name(required.name)
        if name in offered:
            assert offered[name] == required.specifier, required


def test_runtime_dependencies_have_an_upper_bound():
    """A new major release must require a deliberate change to the manifest."""
    specs = [*optional_package_specs(), *runtime_requirements()]

    unbounded = {
        spec
        for spec in specs
        if not any(
            bound.operator in {"==", "~=", "<", "<="}
            for bound in Requirement(spec).specifier
        )
    }
    assert not unbounded, sorted(unbounded)


def release_pins(python):
    """Evaluate markers for the target. pip can evaluate them for the test host."""
    pins = {}
    for line in CONSTRAINTS.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        req = Requirement(line)
        if req.marker and not req.marker.evaluate({"python_version": python}):
            continue
        [pin] = req.specifier
        assert pin.operator == "==" and "*" not in pin.version, line
        name = canonicalize_name(req.name)
        assert name not in pins, line
        pins[name] = pin.version
    return pins


def bundle_requirements(arch):
    return [
        spec for spec in (*runtime_requirements(), *optional_package_specs(arch))
        if canonicalize_name(Requirement(spec).name) != "kalinka-plugin-sdk"
    ]


@pytest.mark.parametrize("arch", ARCHITECTURES)
def test_every_module_accepts_the_release_pins(arch):
    for python in GLIBC_MINOR:
        pins = release_pins(python)
        for req in map(Requirement, bundle_requirements(arch)):
            assert pins[canonicalize_name(req.name)] in req.specifier, req


@pytest.mark.network
@pytest.mark.parametrize("arch", ARCHITECTURES)
@pytest.mark.parametrize("python", GLIBC_MINOR)
def test_every_module_installs_from_wheels(pypi, tmp_path, python, arch):
    pins = release_pins(python)
    constraints = CONSTRAINTS
    if python != f"{sys.version_info.major}.{sys.version_info.minor}":
        constraints = tmp_path / "target.txt"
        constraints.write_text("".join(f"{k}=={v}\n" for k, v in pins.items()))
    report = tmp_path / "report.json"
    result = resolve(
        bundle_requirements(arch), python, arch,
        "--constraint", str(constraints), "--report", str(report),
    )
    assert result.returncode == 0, result.stderr
    for item in json.loads(report.read_text())["install"]:
        metadata = item["metadata"]
        # Also catch new transitive dependencies before a device resolves them.
        assert pins[canonicalize_name(metadata["name"])] == metadata["version"]


def test_pip_takes_the_check_as_written():
    """Offline, with no index: pip gets as far as looking the package up, so
    a run against PyPI fails only on what PyPI lacks."""
    result = resolve(["numpy==2.0.0"], "3.13", "aarch64", "--no-index")

    assert "No matching distribution found for numpy==2.0.0" in result.stderr


@pytest.mark.network
def test_tokenizer_wheel_can_encode_search_queries(pypi, tmp_path):
    """The 1.0 wheel installs successfully but removed these Tokenizer methods."""
    spec = LOCALFILES_OPTIONAL_PACKAGES["tokenizers"].pip_spec
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--isolated",
            "--quiet",
            "--only-binary=:all:",
            "--constraint",
            str(CONSTRAINTS),
            "--no-deps",
            "--target",
            str(tmp_path),
            spec,
        ],
        check=True,
    )
    # Keep the developer's site-packages and PYTHONPATH out of the check.
    subprocess.run(
        [sys.executable, "-I", "-S", "-", str(tmp_path)],
        check=True,
        text=True,
        input="""
import sys
sys.path.insert(0, sys.argv[1])
from tokenizers import Tokenizer, models, pre_tokenizers

tokenizer = Tokenizer(models.WordLevel({"jazz": 0, "<pad>": 1}))
tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
tokenizer.enable_truncation(max_length=2)
tokenizer.enable_padding(length=2, pad_id=1, pad_token="<pad>")
assert tokenizer.encode("jazz").ids == [0, 1]
assert tokenizer.encode("jazz").attention_mask == [1, 0]
assert tokenizer.encode("jazz jazz jazz").ids == [0, 0]
""",
    )


@pytest.mark.network
def test_an_architecture_a_package_leaves_out_has_no_wheel_for_it(pypi):
    """There a plugin calls the feature unavailable; once a wheel appears the
    package should be offered instead."""
    installable_anyway = [
        (key, arch)
        for key, spec in dict(optional_packages()).items()
        for arch in ARCHITECTURES
        if not spec.has_wheels_for(arch)
        and resolve([spec.pip_spec], "3.13", arch).returncode == 0
    ]

    assert installable_anyway == []


@pytest.mark.network
def test_a_pin_without_a_wheel_fails_the_check(pypi):
    """numpy 1.26.4 has no wheel for Python 3.13: every Pi that turned Smart
    Search on built it from source."""
    result = resolve(["numpy==1.26.4"], "3.13", "aarch64")

    assert result.returncode != 0
    assert "No matching distribution found for numpy==1.26.4" in result.stderr
