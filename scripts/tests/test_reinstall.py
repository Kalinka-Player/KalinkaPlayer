"""Exercise the self-contained installer without running host package/service commands."""

import hashlib
import io
import json
import subprocess
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

INSTALLER = Path(__file__).parents[1] / "install-release.sh"


def repair_module():
    code = (
        INSTALLER.read_text()
        .split("<<'REPAIR_PY'\n", 1)[1]
        .split("\nREPAIR_PY\n", 1)[0]
    )
    module = types.ModuleType("repair")
    exec(compile(code, str(INSTALLER), "exec"), module.__dict__)
    return module


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.r = repair_module()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.r.CONFIG = self.root / "config"
        self.deb = self.root / "server.deb"
        self.deb.write_bytes(b"staged")
        self.name = "kalinka-server"
        self.plan = {
            self.name: ["1", "all", "2", "all", hashlib.sha256(b"staged").hexdigest()]
        }
        self.actions = (
            "VERSION 3\nAPT::Secret=hidden\n\n"
            f"kalinka-server 1 all none < 2 all none {self.deb}\n"
            "kalinka-server 1 all none < 2 all none **CONFIGURE**\n"
        )

    def test_hook_checks_every_action_before_the_stop(self):
        self.r.verify_actions(io.StringIO(self.actions), self.plan)
        for bad in (
            self.actions.replace("VERSION 3", "VERSION 2"),
            self.actions.replace("1 all", "0 all"),
            self.actions.replace("2 all", "3 all"),
            self.actions.replace("2 all", "2 amd64"),
            self.actions.replace(str(self.deb), "**ERROR**"),
            self.actions.replace(str(self.deb), "**REMOVE**"),
            self.actions.splitlines(keepends=True)[0],
            self.actions.rsplit("kalinka-server", 1)[0],
            self.actions + "foo 1 all none < 2 all none **CONFIGURE**\n",
            self.actions + self.actions.splitlines(keepends=True)[-1],
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.r.verify_actions(io.StringIO(bad), self.plan)
        self.deb.write_bytes(b"modified")
        with self.assertRaises(SystemExit):
            self.r.verify_actions(io.StringIO(self.actions), self.plan)

    def test_a_release_behind_a_page_of_newer_ones_is_found(self):
        newer = [{"tag_name": f"kalinka-image-v1.0.{n}"} for n in range(100)]
        old = [{"tag_name": "kalinka-transcoder-v0.1.0", "assets": []}]
        with patch.object(
            self.r, "fetch", side_effect=[json.dumps(newer), json.dumps(old)]
        ):
            self.assertEqual(self.r.release("r", "kalinka-transcoder-v"), ("0.1.0", {}))
        with patch.object(
            self.r, "fetch", side_effect=[json.dumps(newer), json.dumps([])]
        ), self.assertRaises(SystemExit):
            self.r.release("r", "kalinka-transcoder-v")

    def test_equal_version_reinstall_and_new_dependency(self):
        dependency = self.root / "lib.deb"
        dependency.write_bytes(b"library")
        self.plan[self.name][0] = "2"
        self.plan["lib"] = ["-", "-", "1", "amd64", self.r.digest(dependency)]
        actions = self.actions.replace("1 all none <", "2 all none =")
        actions += f"lib - - none < 1 amd64 none {dependency}\nlib - - none < 1 amd64 none **CONFIGURE**\n"
        self.r.verify_actions(io.StringIO(actions), self.plan)

    def test_resolver_rejects_removal_interpreter_and_unplanned_packages(self):
        base = "Inst kalinka-server [1] (2 local-deb [all])\nConf kalinka-server (2 local-deb [all])\n"
        expected = {self.name: ["2", "all"]}
        self.assertEqual(self.r.parse_plan(base, expected, set()), expected)
        for line in (
            "Remv kalinka-plugin-localfiles [1]",
            "Inst python3.19-minimal (3.19.0 Debian [amd64])",
            "Inst python3 [3.11] (3.12 Debian [amd64])",
            "Inst kalinka-supervisor [1] (2 Debian [amd64])",
            "Inst held [1] (2 Debian [amd64])",
            "Conf unrelated (1 Debian [all])",
            "Inst broken",
            "Inst lib [2] (1 Debian [amd64])",
            "Inst kalinka-server [1] (2 local-deb [all])",
        ):
            with self.subTest(line=line), self.assertRaises(SystemExit):
                self.r.parse_plan(base + line + "\n", expected, {"held"})
        with self.assertRaises(SystemExit):
            self.r.parse_plan("", expected, set())

    def test_selected_membership_is_independent_of_the_running_server(self):
        installed = {
            "kalinka-server",
            "kalinka-plugin-localfiles",
            "kalinka-plugin-custom",
            "kalinka-supervisor",
            "kalinka-renderer",
            "kalinka-transcoder",
        }
        expected = {
            "kalinka-server",
            "kalinka-plugin-sdk",
            "kalinka-plugin-localfiles",
            "kalinka-renderer",
            "kalinka-transcoder",
        }
        self.assertEqual(self.r.members(installed, {}, set()), expected)
        prior = {"kalinka-plugin-jamendo": [], "kalinka-plugin-upnp": []}
        self.assertEqual(
            self.r.members(installed, prior, {"kalinka-plugin-upnp"}),
            expected | {"kalinka-plugin-jamendo"},
        )

    def test_inventory_distinguishes_holds_removals_and_interrupted_packages(self):
        report = (
            "kalinka-server\tii \t5.26.1\tall\n"
            "kalinka-web\thi \t0.33.1\tall\n"
            "kalinka-plugin-upnp\trc \t5.26.0\tall"
        )
        with patch.object(self.r, "output", return_value=report):
            installed, held, removed = self.r.inventory()
            self.assertEqual(installed[self.r.SERVER], ["5.26.1", "all"])
            self.assertEqual(held, {"kalinka-web"})
            self.assertEqual(removed, {"kalinka-plugin-upnp"})
        for status in ("iU ", "iF ", "iiR"):
            with self.subTest(status=status), patch.object(
                self.r, "output", return_value=report.replace("ii ", status)
            ), self.assertRaisesRegex(SystemExit, "dpkg --audit"):
                self.r.inventory()

    def test_skipping_index_refresh_requires_current_indexes(self):
        index = self.root / "debian_InRelease"
        index.write_text("Valid-Until: Fri, 01 Jan 2021 00:00:00 UTC\n")
        for indexes in ([], [index]):
            with self.subTest(indexes=indexes), patch.dict(
                self.r.os.environ, {"NO_APT_UPDATE": "1"}
            ), patch.object(self.r, "output", return_value=""), patch.object(
                self.r.Path, "glob", return_value=indexes
            ), patch.object(
                self.r, "run"
            ) as run, self.assertRaisesRegex(
                SystemExit, "Refresh before repair"
            ):
                try:
                    self.r.apt_plan(self.root, {}, {}, {}, set())
                finally:
                    run.assert_not_called()

    def test_no_space_or_inodes(self):
        for blocks, inodes in [(0, 100000), (1000000, 0)]:
            limits = types.SimpleNamespace(
                f_frsize=4096, f_bavail=blocks, f_files=100000, f_favail=inodes
            )
            with patch.object(
                self.r.os, "statvfs", return_value=limits
            ), self.assertRaises(SystemExit):
                self.r.space(self.root, 100, 100)

    def test_renderer_must_overlap_the_staged_server(self):
        core = b"MIN_PROTOCOL_VERSION = 2\nPROTOCOL_VERSION = 3\n"
        header = b"constexpr uint32_t kMinRendererProtocolVersion = 3;\nconstexpr uint32_t kMaxRendererProtocolVersion = 4;\n"
        self.r.check_protocol(core, header)
        for bad in (b"", header.replace(b"= 3;", b"= 4;")):
            with self.assertRaises(SystemExit):
                self.r.check_protocol(core, bad)

    def test_sdk_repack_allows_new_zip_timestamps_but_rejects_changed_files(self):
        path = self.root / "sdk.whl"

        def repack(year, payload):
            with zipfile.ZipFile(path, "w") as wheel:
                entry = zipfile.ZipInfo("sdk/__init__.py", (year, 1, 1, 0, 0, 0))
                wheel.writestr(entry, payload)
            return self.r.sdk_contents(path)

        before = repack(2025, "original")
        archive = self.r.digest(path)
        self.assertEqual(before, repack(2026, "original"))
        self.assertNotEqual(archive, self.r.digest(path))
        self.assertNotEqual(before, repack(2026, "modified"))

    def test_wrong_python_version_leaves_start_guard_in_place(self):
        env = self.root / "venv"
        (env / "bin").mkdir(parents=True)
        (env / "bin/kalinka-server").touch()
        info = env / "lib/python3.13/site-packages/kalinka_server-1.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text("Name: kalinka-server\nVersion: 1\n")
        guard = self.root / "repair.conf"
        guard.write_text("guard")
        with patch.multiple(self.r, VENV=env, DROP_IN=guard), patch.object(
            self.r, "run"
        ) as run:
            with self.assertRaisesRegex(SystemExit, "wrong installed Python version"):
                self.r.install_runtime(
                    self.root, {}, {"packages": {self.name: ["2", "all", ""]}}
                )
            self.assertFalse(any(c.args[0] == "systemctl" for c in run.call_args_list))
            self.assertEqual(guard.read_text(), "guard")

    def test_failed_first_start_restores_guard_and_excludes_side_loaded_wheels(self):
        env = self.root / "venv"
        env.mkdir()
        guard = self.root / "repair.conf"
        guard.write_text("guard")

        condition = []

        def run(*cmd):
            if cmd[:2] == ("systemctl", "start"):
                root = self.root / "startup"
                line = next(
                    line
                    for line in guard.read_text().splitlines()
                    if line.startswith("ExecCondition=+")
                )
                condition.extend(line.removeprefix("ExecCondition=+").split())
                self.assertEqual(subprocess.call(condition), 0)
                self.assertIn(f"KALINKA_INSTALL_DIR={root}", guard.read_text())
                self.assertEqual((root / "venv").resolve(), env)
                self.assertFalse((root / "wheels").exists())
                raise OSError("cannot start")

        with patch.multiple(
            self.r, VENV=env, DROP_IN=guard, STATE=self.root, run=run
        ), patch.object(self.r, "check_environment"):
            with self.assertRaisesRegex(OSError, "cannot start"):
                self.r.install_runtime(
                    self.root, {}, {"packages": {self.name: ["1", "all", ""]}}
                )
        self.assertFalse(guard.exists())
        self.assertNotEqual(subprocess.call(condition), 0)

    def test_core_stops_if_the_running_player_cannot_be_confirmed(self):
        record = {"packages": {self.name: ["1", "all", ""]}, "identity": "original"}
        for identity, error in (("changed", SystemExit), ("original", OSError)):
            stage = self.root / identity
            stage.mkdir()
            override = stage / "override.conf"
            with self.subTest(identity=identity), patch.multiple(
                self.r,
                VENV=stage / "venv",
                DROP_IN=override,
                STATE=stage,
                server_id=lambda: identity,
            ), patch.object(self.r, "run") as run, patch.object(
                self.r, "check_environment"
            ), patch.object(
                self.r, "wait_ready"
            ) as ready, patch.object(
                self.r, "save", side_effect=OSError("disk full")
            ) as save:
                with self.assertRaises(error):
                    self.r.install_runtime(stage, {}, record)
                ready.assert_called_once_with("1", "original")
                if identity == "original":
                    save.assert_called_once_with("inventory.json", record)
                else:
                    save.assert_not_called()
                run.assert_any_call("systemctl", "stop", "kalinka.service")
                self.assertFalse(override.exists())

    def test_selection_rejects_unknown_duplicate_incomplete_and_invalid_assets(self):
        def asset(name):
            return {
                "name": name,
                "browser_download_url": "https://example.test/" + name,
                "digest": "sha256:" + "1" * 64,
            }

        server = asset("kalinka-server_5.26.1_all.deb")
        sdk = asset("kalinka-plugin-sdk_3.28.0_all.deb")
        plugin = asset("kalinka-plugin-localfiles_5.26.1_all.deb")
        wanted = {self.r.SERVER, self.r.SDK, "kalinka-plugin-localfiles"}
        for assets in [
            [server, sdk],
            [server, plugin],
            [server, sdk, plugin, plugin],
            [server, sdk, plugin, asset("extra_1.0.0_all.deb")],
            [server, sdk, plugin, asset("kalinka-plugin-sdk_3.29.0_all.deb")],
            [server, sdk, asset("kalinka-plugin-localfiles_5.26.0_all.deb")],
            [server, sdk, dict(plugin, digest=None)],
        ]:
            data = {"tag_name": "kalinka-v5.26.1", "assets": assets}
            with self.subTest(assets=assets), patch.object(
                self.r, "fetch", return_value=json.dumps([data])
            ), self.assertRaises(SystemExit):
                self.r.select("r", "web", "", wanted, "debian-13", "amd64")
        for state in ("draft", "prerelease"):
            with patch.object(
                self.r, "fetch", return_value=json.dumps(dict(data, **{state: True}))
            ), self.assertRaises(SystemExit):
                self.r.release("r", "kalinka-v", "kalinka-v5.26.1")

    def test_installed_or_unfinished_version_is_a_floor(self):
        for old, retained, reason in [
            ("5.27.0", None, "downgrade"),
            ("5.25.0", "5.27.0", "downgrade"),
            ("5.26.1", "5.26.1", "published bytes changed"),
        ]:
            with self.subTest(old=old, retained=retained), patch.multiple(
                self.r,
                STATE=self.root,
                CORE=self.root,
                server_id=lambda: "id",
                fingerprint=lambda: "status",
                inventory=lambda: ({self.name: [old, "all"]}, set(), set()),
                output=lambda *args: "amd64",
                select=lambda *args: {
                    self.name: ("package.deb", "url", ["5.26.1", "all", "a" * 64])
                },
            ), patch.object(self.r.subprocess, "call", return_value=1), patch.object(
                self.r, "run"
            ) as run:
                if retained:
                    self.r.save(
                        "attempt.json",
                        {
                            "identity": "id",
                            "packages": {self.name: [retained, "all", "b" * 64]},
                        },
                    )
                with self.assertRaisesRegex(SystemExit, reason):
                    self.r.repair(self.root, "r", "app", "", "debian-13")
                run.assert_not_called()

    def test_explicit_removal_even_if_dpkg_no_longer_knows_the_package(self):
        history = self.root / "history.log"
        history.write_text(
            "Start-Date: 2026-12-19  10:00:00\n"
            "Commandline: apt-get -o DPkg::Lock::Timeout=300 remove -y kalinka-plugin-upnp\n"
            "Remove: kalinka-plugin-upnp:all (5.26.1), kalinka-plugin-localfiles:all (5.26.1)\n\n"
        )
        self.assertEqual(
            self.r.explicit_removals(self.root, 0), {"kalinka-plugin-upnp"}
        )

    def test_missing_core_cannot_fall_back_to_an_old_repair_after_upgrade(self):
        previous = {self.name: ["5.25.1", "all", "a" * 64]}
        with patch.multiple(
            self.r,
            STATE=self.root,
            CORE=self.root,
            server_id=lambda: "id",
            fingerprint=lambda: "status",
            inventory=lambda: ({}, set(), set()),
            output=lambda *args: "amd64",
            select=lambda *args: {self.name: ("file.deb", "url", previous[self.name])},
        ), patch.object(self.r, "fetch") as fetch, patch.object(
            self.r, "apt_plan"
        ) as apt, patch.object(
            self.r.subprocess, "call", return_value=1
        ) as compare:
            self.r.save("inventory.json", {"identity": "id", "packages": previous})
            self.r.version_floor({self.name: "5.26.1"}, advance=True)
            for tag in ("", "kalinka-v5.25.1"):
                with self.subTest(tag=tag), self.assertRaisesRegex(
                    SystemExit, "downgrade"
                ):
                    self.r.repair(self.root, "r", "web", tag, "debian-13")
            compare.assert_called_with(
                ["dpkg", "--compare-versions", "5.25.1", "gt", "5.26.1"]
            )
            fetch.assert_not_called()
            apt.assert_not_called()
            self.assertEqual(self.r.read_record("versions.json")[self.name], "5.26.1")

    def test_pins_required_for_new_releases_and_optional_for_older_ones(self):
        targets = {self.name: ["5.26.1", "all", "sha"]}
        self.assertEqual(self.r.constraints(self.root, targets), [])
        targets[self.name][0] = "5.27.0"
        with self.assertRaisesRegex(SystemExit, "missing release constraints"):
            self.r.constraints(self.root, targets)
        pins = self.root / "unpack/opt/kalinka/constraints.txt"
        pins.parent.mkdir(parents=True)
        pins.touch()
        with self.assertRaisesRegex(SystemExit, "empty release constraints"):
            self.r.constraints(self.root, targets)
        pins.write_text("smbprotocol==1.17.0\n")
        self.assertEqual(self.r.constraints(self.root, targets), ["--constraint", pins])

    def test_core_files_reject_links_fifos_and_oversize_data(self):
        data = self.root / "data"
        data.write_bytes(b"abcd")
        self.assertEqual(self.r.read_player_file(data, 4), b"abcd")
        with self.assertRaisesRegex(SystemExit, "too large"):
            self.r.read_player_file(data, 3)
        self.r.CONFIG.symlink_to(data)
        with self.assertRaises(OSError):
            self.r.core_endpoint()
        self.r.CONFIG.unlink()
        self.r.os.mkfifo(self.r.CONFIG)
        with self.assertRaisesRegex(SystemExit, "regular file"):
            self.r.core_endpoint()

    def test_core_probe_uses_local_ipv4_and_configured_port(self):
        config = self.root / "config"
        with patch.object(self.r, "CONFIG", config):
            self.assertEqual(self.r.core_endpoint(), "http://127.0.0.1:8000")
            config.write_text(
                json.dumps(
                    {
                        "base_config.server.interface": "eth0",
                        "base_config.server.port": 8012,
                    }
                )
            )
            with patch.object(
                self.r.fcntl, "ioctl", return_value=bytes(20) + bytes([192, 168, 1, 7])
            ):
                self.assertEqual(self.r.core_endpoint(), "http://192.168.1.7:8012")
            config.write_text(
                '{"base_config.server.port": 8000, "base_config.server.port": 8012}'
            )
            with self.assertRaisesRegex(SystemExit, "duplicate field"):
                self.r.core_endpoint()
            config.write_text('{"base_config.server.port": 99999}')
            with self.assertRaisesRegex(SystemExit, "invalid Core port"):
                self.r.core_endpoint()

    def test_ready_requires_stable_process_and_repeated_correct_version(self):
        with patch.object(self.r, "CONFIG", self.root / "config"), patch.object(
            self.r, "main_pid", return_value="123"
        ), patch.object(self.r, "run") as run, patch.object(
            self.r.time, "monotonic", side_effect=range(50)
        ), patch.object(
            self.r.time, "sleep"
        ), patch.object(
            self.r.subprocess,
            "check_output",
            side_effect=[subprocess.TimeoutExpired("curl", 1)]
            + [b'{"server_version":"5.27.0"}', b'{"server_id":"original"}'] * 5,
        ) as probe:
            self.r.wait_ready("5.27.0", "original")
            self.assertGreaterEqual(probe.call_count, 5)
            self.assertEqual(
                probe.call_args.args[0][-1], "http://127.0.0.1:8000/renderer/sessions"
            )
            self.assertIn("--noproxy", probe.call_args.args[0])
            run.assert_called_once_with(
                "systemctl", "is-active", "--quiet", "kalinka.service"
            )

    def test_exited_restarted_wrong_version_and_timeout_never_confirm(self):
        for pids, result, reason in (
            (["12", "0"], b"{}", "exited"),
            (["12", "13"], b"{}", "restarted"),
            (["12"] * 8, b'{"server_version":"5.26.1"}', "unexpected Core version"),
            (["12"] * 8, b"invalid", "never became ready"),
        ):
            with self.subTest(reason=reason), patch.object(
                self.r, "CONFIG", self.root / "config"
            ), patch.object(self.r, "output", side_effect=pids), patch.object(
                self.r.subprocess, "check_output", return_value=result
            ), patch.object(
                self.r.time, "monotonic", side_effect=range(20)
            ), patch.object(
                self.r.time, "sleep"
            ), self.assertRaisesRegex(
                SystemExit, reason
            ):
                self.r.wait_ready("5.27.0", "original", timeout=4)

    def test_bad_archive_or_control_fields_never_reaches_apt(self):
        for sha, fields, message in [
            ("1" * 64, [], "checksum mismatch"),
            (self.r.digest(self.deb), ["wrong", "1", "all"], "control fields"),
        ]:
            with self.subTest(message=message), patch.multiple(
                self.r,
                STATE=self.root,
                CORE=self.root,
                server_id=lambda: "id",
                fingerprint=lambda: "status",
                inventory=lambda: ({self.name: ["1", "all"]}, set(), set()),
                output=lambda *args: "amd64",
                fetch=lambda *args: None,
                deb_info=lambda p: fields,
                select=lambda *args: {
                    self.name: (self.deb.name, "url", ["1", "all", sha])
                },
            ), patch.object(self.r, "apt_plan") as plan, self.assertRaisesRegex(
                SystemExit, message
            ):
                try:
                    self.r.repair(self.root, "r", "app", "", "debian-13")
                finally:
                    plan.assert_not_called()

    def test_missing_wheel_fails_before_any_pip_or_service_call(self):
        with patch.object(self.r, "run") as run, self.assertRaisesRegex(
            SystemExit, "missing or duplicate"
        ):
            self.r.stage_wheels(
                self.root,
                {self.name: self.deb},
                {self.name: ["1", "all", ""]},
                "repo",
                {},
            )
        run.assert_called_once()
        self.assertEqual(run.call_args.args[:2], ("dpkg-deb", "-x"))

    def test_refused_simulation_cannot_fall_back_to_dpkg(self):
        error = subprocess.CalledProcessError(
            100, ["apt-get"], output="incompatible dependencies"
        )
        with patch.dict(self.r.os.environ, {"NO_APT_UPDATE": "0"}), patch.object(
            self.r, "run"
        ) as run, patch.object(
            self.r, "output", side_effect=["", error]
        ), self.assertRaisesRegex(
            SystemExit, "refused"
        ):
            self.r.apt_plan(self.root, {self.name: self.deb}, {}, {}, set())
        self.assertEqual(
            [call.args for call in run.call_args_list],
            [(*self.r.APT, "update", "--error-on=any"), (*self.r.APT, "check")],
        )

    def test_a_bad_external_plugin_does_not_cost_a_good_one_its_dependencies(self):
        good, bad = Path("good.whl"), Path("unsupported.whl")
        with patch.object(
            self.r.subprocess, "call", side_effect=lambda cmd: int(bad in cmd)
        ), patch.object(self.r, "run") as run:
            self.r.download_wheels(
                ["pip", "download"], self.root / "wheels", [good, bad]
            )
        run.assert_called_once_with("pip", "download", good)

    def test_changed_core_address_aborts_before_stopping_the_old_core(self):
        plan = {
            "actions": self.plan,
            "status": "status",
            "identity": "original",
            "endpoint": self.r.core_endpoint(),
        }
        self.r.CONFIG.write_text('{"base_config.server.port": 8090}')
        with patch.object(
            self.r.sys, "stdin", io.StringIO(self.actions)
        ), patch.multiple(
            self.r, fingerprint=lambda: "status", server_id=lambda: "original"
        ), patch.object(
            self.r, "run"
        ) as run, self.assertRaisesRegex(
            SystemExit, "Core address changed"
        ):
            self.r.prepare_runtime(self.root, plan)
        run.assert_not_called()

    def test_package_change_while_staging_does_not_stop_core(self):
        plan = {"actions": self.plan, "status": "previous"}
        with patch.object(self.r.sys, "stdin", io.StringIO(self.actions)), patch.object(
            self.r, "fingerprint", return_value="changed"
        ), patch.object(self.r, "run") as run, self.assertRaisesRegex(
            SystemExit, "state changed"
        ):
            self.r.prepare_runtime(self.root, plan)
        run.assert_not_called()
