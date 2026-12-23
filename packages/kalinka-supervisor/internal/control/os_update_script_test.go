package control

import (
	"cmp"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const osPackageTools = `#!/bin/bash
set -eu
printf '%s %s\n' "${0##*/}" "$*" >> "$TEST_DIR/calls"
if [[ ${0##*/} == dpkg ]]; then
    [[ $* == --audit ]]
    if [[ $FAIL == audit ]]; then echo "kalinka-server unpacked but not configured"; fi
    exit 0
fi
case "$1" in
    --error-on=any)
        [[ $2 == update ]]
        echo 'Get:1 https://user:test-password@packages.example/token trixie'
        [[ $FAIL != update ]] ;;
    indextargets)
        echo "$SOURCES"
        if [[ $FAIL == switched && -f $TEST_DIR/install ]]; then echo "forky forky yes Debian"; fi ;;
    check) [[ $FAIL != check ]] ;;
    --print-uris)
        echo "'https://metadata.ftp-master.debian.org/changelogs/python3' python3.changelog"
        exit 1 ;;
    -y)
        [[ " $* " == *" --no-remove "* && " $* " == *" upgrade "* && $DEBIAN_FRONTEND == noninteractive ]]
        if [[ ${!#} == -s ]]; then
            if [[ $FAIL == changed && -e $TEST_DIR/checked ]]; then
                echo "${PLAN/3.13.1-2/3.13.1-3}"
            else
                echo "$PLAN"
            fi
            [[ $FAIL != simulate ]]
        else
            [[ $* == *"DPkg::Pre-Install-Pkgs::=$TEST_DIR/os-update.sh --verify"* ]]
            [[ $* == *"DPkg::Tools::Options::$TEST_DIR/os-update.sh::Version=3"* ]]
            touch "$TEST_DIR/install"
            printf 'VERSION 3\nAcquire::Secret=test-password\n\n%s\n' "$REAL" | "$TEST_DIR/os-update.sh" --verify
            echo unpack >> "$TEST_DIR/calls"
            [[ $FAIL != install ]]
        fi ;;
    *) exit 1 ;;
esac
`

func TestOSUpdateScript(t *testing.T) {
	script, err := os.ReadFile("../../os-update.sh")
	if err != nil {
		t.Fatal(err)
	}
	const sources = "trixie trixie yes Debian\ntrixie-updates trixie-updates yes Debian\ntrixie-security trixie-security yes Debian\ntrixie trixie yes Raspberry Pi Foundation"
	const plan = "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\nInst python3 [3.13.1-1] (3.13.1-2 Debian-Security:13/stable-security [arm64])"
	const action = "python3 3.13.1-1 arm64 none < 3.13.1-2 arm64 none "
	const real = action + "/tmp/python3.deb\n" + action + "**CONFIGURE**"
	for _, tc := range []struct {
		name, sources, plan, real, fail, reason string
		ok, unpack                              bool
	}{
		{name: "security patch", ok: true, unpack: true},
		{name: "DietPi", sources: sources + "\ntrixie-backports trixie-backports yes Debian Backports\ntrixie trixie yes DietPi\nall all yes DietPi", ok: true, unpack: true},
		{name: "unrelated all suite", sources: sources + "\nall all yes Debian", reason: "outside"},
		{name: "no base index", sources: "all all yes DietPi", reason: "Missing"},
		{name: "new kernel dependency", plan: "0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\nInst linux-image-6.12 (1 Debian:13/stable [arm64])", real: "linux-image-6.12 - - none < 1 arm64 none /tmp/kernel.deb", ok: true, unpack: true},
		{name: "current", plan: "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.", ok: true, reason: "0 packages available"},
		{name: "changed since check", fail: "changed", reason: "Available packages have changed"},
		{name: "refresh failed", fail: "update"},
		{name: "incomplete installation", fail: "audit", reason: "incomplete packages"},
		{name: "dependencies broken", fail: "check"},
		{name: "failed simulation", fail: "simulate"},
		{name: "unknown plan", plan: "no summary", reason: "complete APT plan"},
		{name: "truncated plan", plan: "1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.", reason: "complete APT plan"},
		{name: "mixed releases", sources: sources + "\nforky forky yes Debian", reason: "outside"},
		{name: "rolling source", sources: "stable trixie yes Debian", reason: "outside"},
		{name: "source changed", sources: "trixie forky yes Debian", reason: "Cannot verify"},
		{name: "unknown origin", sources: "trixie trixie yes Elsewhere", reason: "Unknown origin"},
		{name: "untrusted", sources: "trixie trixie no Debian", reason: "Cannot verify"},
		{name: "no indexes", sources: "\n", reason: "No package indexes"},
		{name: "major release", plan: "Inst base-files [13.6] (14.0 Debian:14/stable [arm64])", reason: "major version"},
		{name: "backport", plan: strings.Replace(plan, "stable-security", "stable-backports", 1), reason: "backport"},
		{name: "remove server", plan: "Remv kalinka-server [4]", reason: "remove kalinka-server"},
		{name: "remove library", plan: "Remv libasound2t64:arm64 [1]", reason: "remove libasound2"},
		{name: "purge renderer", plan: "Purg kalinka-renderer:arm64 [2]", reason: "remove kalinka-renderer"},
		{name: "plugin change", plan: "Inst kalinka-plugin-qobuz [1] (2 repo [all])", reason: "change kalinka-plugin"},
		{name: "supervisor change", plan: "Conf kalinka-supervisor (1 repo [arm64])", reason: "change kalinka-supervisor"},
		{name: "python minor", plan: strings.Replace(plan, "3.13.1-2", "3.14.0-1", 1), reason: "Python version"},
		{name: "different real version", real: strings.ReplaceAll(real, "3.13.1-2", "3.13.2-1"), reason: "changed its plan"},
		{name: "different architecture", real: strings.ReplaceAll(real, "arm64", "amd64"), reason: "changed its plan"},
		{name: "unexpected package", real: real + "\nkalinka-server 1 all none < 2 all none /tmp/server.deb", reason: "changed its plan"},
		{name: "missing unpack", real: action + "**CONFIGURE**", reason: "changed the set"},
		{name: "source changed after simulation", fail: "switched", real: real, reason: "outside"},
		{name: "real removal", real: real + "\nkalinka-server 1 all none > - - none **REMOVE**", reason: "removal"},
		{name: "downgrade", real: strings.ReplaceAll(real, " < ", " > "), reason: "downgrade"},
		{name: "install failed", fail: "install", unpack: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			write := func(name, content string) {
				t.Helper()
				if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0700); err != nil {
					t.Fatal(err)
				}
			}
			write("os-release", "VERSION_ID=13\nVERSION_CODENAME=trixie\n")
			staged := strings.NewReplacer(". /etc/os-release", `. "$TEST_DIR/os-release"`, "/run/kalinka-os-updated", `"$TEST_DIR/updated"`).Replace(string(script))
			write("os-update.sh", staged)
			write("os-cleanup-enabled", "")
			write("apt-get", osPackageTools)
			write("dpkg", osPackageTools)
			cmd := exec.Command("/bin/bash", "-ec", `
                "$TEST_DIR/os-update.sh" --check
                [[ ! -e $TEST_DIR/install && ! -e $TEST_DIR/updated ]]
                touch "$TEST_DIR/checked"
                if [[ -s $TEST_DIR/os-update-plan ]]; then
                    grep -q '^python3 https://metadata.ftp-master.debian.org/' "$TEST_DIR/os-update-changelogs"
                    echo manual > "$TEST_DIR/os-update-request"
                    "$TEST_DIR/os-update.sh" --install
                    [[ ! -s $TEST_DIR/os-update-plan ]]
                fi`)
			cmd.Env = []string{"PATH=" + dir + ":/usr/bin:/bin", "TEST_DIR=" + dir, "STATE_DIRECTORY=" + dir, "TMPDIR=" + dir, "FAIL=" + tc.fail,
				"SOURCES=" + cmp.Or(tc.sources, sources), "PLAN=" + cmp.Or(tc.plan, plan), "REAL=" + cmp.Or(tc.real, real)}
			output, err := cmd.CombinedOutput()
			calls, _ := os.ReadFile(filepath.Join(dir, "calls"))
			pending, _ := os.ReadFile(filepath.Join(dir, "os-cleanup-pending"))
			if (len(strings.TrimSpace(string(pending))) == 36) != (tc.ok && tc.unpack) {
				t.Error("unexpected post-reboot cleanup state")
			}
			mode, _ := os.ReadFile(filepath.Join(dir, "updated"))
			if (string(mode) == "manual\n") != (tc.ok && tc.unpack) {
				t.Errorf("unexpected restart marker %q", mode)
			}
			unpacked := strings.Contains(string(calls), "\nunpack\n")
			if (err == nil) != tc.ok || unpacked != tc.unpack || !strings.Contains(string(output), tc.reason) || strings.Contains(string(output), "test-password") {
				t.Fatalf("exit %v, unpack %t\n%s\n%s", err, unpacked, calls, output)
			}
			if !tc.ok && tc.real == "" && !tc.unpack && strings.Contains(string(calls), "Pre-Install-Pkgs") {
				t.Fatal("attempted installation after a failed preflight")
			}
		})
	}
}
