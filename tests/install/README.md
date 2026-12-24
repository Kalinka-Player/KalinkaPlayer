# Install test

`make install-test` runs `scripts/install-release.sh` from this checkout on throwaway systems, one container each, the way [option D of the installation guide](../../docs/installation.md#d-install-with-one-command) has its reader run it: on Debian 13 against the latest published `kalinka-v*` release, on a system whose Python is too old for the server, which the script has to refuse, and on Debian 12, whose BlueZ is too old for the Bluetooth plugin.

| System | What it runs |
|---|---|
| `debian`: a fresh `debian:trixie`, which installs recommends, with the `ca-certificates`, `curl` and `python3` the guide asks for | Installs the release before the latest, asked for by its version, then runs the script again with none, which upgrades it in place to the latest and keeps the server's id. The Supervisor wrapper fetches the checkout installer from a file URL. It must refuse a held plugin without touching Core, then repair the same release with the venv deleted. The test checks identity, release pins and startup with pip indexes disabled. An offline bootstrap that skips a wheel fails the test. |
| `dietpi`: the same image with DietPi's apt settings (no recommends, no suggests), its base system's `curl` and CA certificates, and what the guide asks for | Installs the latest with `KALINKA_RENDERER=0 KALINKA_WEB=0` and an `apt-get` that fails its first install of the downloaded packages, so the `dpkg -i` + `apt-get -f install` fallback has to leave a working install. Then runs the script again piped into `bash`, as `curl … \| bash` does, with the renderer installer out of reach: that only warns, and the browser player comes this time. Last, removing `python3-venv` takes Core with it. With the identity file still present, the installer must refuse a fresh installation and keep the existing identity. |
| `old-python`: a fresh `ubuntu:22.04`, whose Python is 3.10, with what the guide asks for | Runs the script, which has to exit non-zero before it looks any release up, naming the system, its Python and the systems it installs on. |
| `bookworm`: a fresh `debian:bookworm`, whose Python 3.11 runs the server but whose BlueZ is older than the Bluetooth plugin needs, with what the guide asks for | Installs the latest: the script has to leave the Bluetooth plugin out with one note quoting what apt says of its BlueZ, install everything else in one apt run with no `dpkg -i` fallback, and the renderer installer, which has no Debian 12 package, has to say so without running apt and hand back to the server install. |

After each run that installs, the script has to have succeeded and named the release it installed. The release's packages, but for one it left out, have to be installed at its version with nothing left half-configured, the browser player and the renderer installed or not as the switches say, and `fpcalc` there for AcoustID: the script asks for it by name, since it takes no recommends. Where a run installed the server, the server is then started as `kalinka.service` starts it and has to answer `/server/version` with the release's version.

It is opt-in because it is slow and needs the outside world: podman or docker, and network access to GitHub's releases, the Debian and Ubuntu mirrors, and PyPI and piwheels for the server's first start. Without podman or docker the target says so and runs nothing. `INSTALL_TEST_BASE`, `INSTALL_TEST_OLD_PYTHON_BASE` and `INSTALL_TEST_BOOKWORM_BASE` name other images for the Debian 13 systems, for `old-python` and for `bookworm`. Each image is pulled once, when the first system on it comes up, from the mirror and else Docker Hub, and one that cannot be had fails only the systems on it. Without a token GitHub's API allows an address 60 calls an hour, and a system makes up to ten, so a few runs in a row use the hour up: each system that installs a release first asks how many calls are left and, if too few, says so and waits for the limit to reset. Set `GITHUB_TOKEN` to raise the limit; it is passed into the containers, as are `KALINKA_REPO` and `KALINKA_WEB_REPO` to test against a fork's releases.

```
make install-test
```

Each system's whole output lands in `tmp/install-test/<system>.log` (`INSTALL_TEST_LOGS` puts it elsewhere). A failure ends with `FAIL <step>: <what>`, and one where the server does not answer carries the tail of its output.

No systemd runs in the containers. `policy-rc.d` keeps maintainer scripts from starting anything, and `/usr/bin/systemctl` is `systemctl-recorder`, diverted so that the systemd package bluez brings in installs its own beside it; the recorder notes what the packages asked for, and the cases check that the server's and the renderer's postinst asked for their service to be restarted. On the first start during repair, the recorder runs Core with the temporary service override and reports its PID so the installer can check the real HTTP endpoint. A separate offline restart uses the normal installed unit. The test harness applies the directories systemd would make, `ExecStartPre` as root, `ExecStart` as its user, but without the unit's sandboxing.

| File | Runs |
|---|---|
| `run.sh` | On the host: each system's image, one container per system, and the logs. It refuses a system it does not know, or one named twice, before it starts any. |
| `system.sh` | In the container: sets the system up, then hands over to `cases.py` |
| `cases.py` | In the container: each system's steps and checks |
| `apt-get-failing-once` | In the container, as `/usr/local/sbin/apt-get` for the step that forces the fallback |
| `systemctl-recorder` | In the container, as `/usr/bin/systemctl` |

`scripts/tests/test_install_test.py` checks the target, `run.sh`, the stand-ins and the helpers in `cases.py` without a container, with the other installer tests. It also fails when `run.sh`, `system.sh` and `cases.py` do not name the same systems.
