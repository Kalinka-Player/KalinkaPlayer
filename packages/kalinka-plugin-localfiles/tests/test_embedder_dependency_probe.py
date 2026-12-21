from unittest.mock import Mock

import pytest

import kalinka_plugin_localfiles.embedder.embedder as embedder
import kalinka_plugin_localfiles.pip_utils as pip_utils
import kalinka_plugin_localfiles.searcher.searcher as searcher
from kalinka_plugin_localfiles.optional_packages import OPTIONAL_PACKAGES


def test_ensure_package_resolves_known_pip_spec(monkeypatch):
    """Embedder knows how to resolve onnxruntime from pip specs."""
    pip_utils._install_failed.clear()

    def fake_find_spec(name: str):
        return object() if name == "onnxruntime" else None

    monkeypatch.setattr(pip_utils.importlib.util, "find_spec", fake_find_spec)

    run_mock = Mock()
    monkeypatch.setattr(pip_utils.subprocess, "run", run_mock)

    assert embedder._ensure_package("onnxruntime") is True
    run_mock.assert_not_called()


@pytest.mark.parametrize(
    "worker, package",
    [(embedder, key) for key in OPTIONAL_PACKAGES] + [(searcher, "numpy")],
)
def test_workers_install_the_manifest_spec_from_wheels(monkeypatch, tmp_path, worker, package):
    monkeypatch.setenv("KALINKA_PREFIX", str(tmp_path))
    pip_utils._install_failed.clear()
    installed: set[str] = set()

    def fake_find_spec(name: str):
        return object() if name in installed else None

    def fake_run(cmd, **kwargs):
        installed.add(package)
        return Mock(returncode=0)

    monkeypatch.setattr(pip_utils.importlib.util, "find_spec", fake_find_spec)
    run_mock = Mock(side_effect=fake_run)
    monkeypatch.setattr(pip_utils.subprocess, "run", run_mock)

    assert worker._ensure_package(package) is True
    [cmd] = [call.args[0] for call in run_mock.call_args_list]
    assert "--only-binary=:all:" in cmd
    assert cmd[cmd.index("--constraint") + 1] == str(tmp_path / "opt/kalinka/constraints.txt")
    assert cmd[-1] == OPTIONAL_PACKAGES[package].pip_spec


def test_worker_will_not_install_an_undeclared_package(monkeypatch):
    monkeypatch.setattr(pip_utils.importlib.util, "find_spec", lambda name: None)
    run = Mock()
    monkeypatch.setattr(pip_utils.subprocess, "run", run)

    assert not embedder._ensure_package("undeclared")
    run.assert_not_called()


def test_worker_probes_the_import_name_from_the_manifest(monkeypatch):
    spec = Mock(import_name="some_module")
    monkeypatch.setitem(OPTIONAL_PACKAGES, "some-package", spec)
    find_spec = Mock(return_value=object())
    monkeypatch.setattr(pip_utils.importlib.util, "find_spec", find_spec)

    assert pip_utils.ensure_package("some-package")
    find_spec.assert_called_once_with("some_module")
