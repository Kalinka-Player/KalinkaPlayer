package control

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestOSJobsOrderedBeforeKalinka(t *testing.T) {
	for _, name := range []string{OSCheckUnit, OSUpdateUnit, OSCleanupUnit} {
		unit, err := os.ReadFile("../../systemd/" + name)
		if err != nil {
			t.Fatal(err)
		}
		var before []string
		for line := range strings.Lines(string(unit)) {
			if units, ok := strings.CutPrefix(line, "Before="); ok {
				before = append(before, strings.Fields(units)...)
			}
		}
		for _, other := range UpgradeUnits {
			switch other {
			case OSCheckUnit, OSUpdateUnit, OSCleanupUnit:
				continue
			}
			if !slices.Contains(before, other) {
				t.Errorf("%s missing ordering for %s", name, other)
			}
		}
	}
}

func TestOSUpdateUnit(t *testing.T) {
	bus, calls := systemdWith(succeed)
	if err := bus.CheckOS(t.Context()); err != nil {
		t.Fatal(err)
	}
	if err := bus.UpdateOS(t.Context()); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(methods(*calls), []string{managerIface + ".StartUnit[kalinka-os-check.service replace]", managerIface + ".StartUnit[kalinka-os-update.service replace]"}) {
		t.Fatalf("calls = %v", *calls)
	}
	u := NewOSUpdates("/var/lib/kalinka-supervisor", false)
	for _, tc := range []struct {
		name, flag, timeout string
		record              Record
	}{
		{OSCheckUnit, "--check", "20min", u.Check},
		{OSUpdateUnit, "--install", "infinity", u.Record},
	} {
		unit, err := os.ReadFile("../../systemd/" + tc.name)
		if err != nil {
			t.Fatal(err)
		}
		for _, line := range []string{
			loggedExecStart("/usr/lib/kalinka-supervisor/os-update.sh "+tc.flag, tc.record.LogFile),
			`ExecStopPost=/bin/sh -c 'echo "$SERVICE_RESULT" > ` + tc.record.ResultFile + `'`,
			"TimeoutStartSec=" + tc.timeout,
			"Type=oneshot",
		} {
			if !strings.Contains(string(unit), "\n"+line+"\n") {
				t.Errorf("%s lacks %q", tc.name, line)
			}
		}
	}
}

func writeOSFile(t *testing.T, path, contents string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(contents), 0600); err != nil {
		t.Fatal(err)
	}
}

const samplePlan = "bash 5.1 5.2 arm64 security\nlibtest - 1.0 all regular\n"

func TestOSUpdatesHTTP(t *testing.T) {
	sd := &fakeSystemd{units: map[string]UnitState{}}
	c, _ := newController(sd, nil)
	u := c.osUpdates
	dir := filepath.Dir(u.ResultFile)
	u.rebootFile = filepath.Join(dir, "reboot-required")
	u.updatedFile = filepath.Join(dir, "updated")
	u.Check.LogFile = filepath.Join(dir, "os-check.log")
	u.LogFile = filepath.Join(dir, "os-update.log")
	h := newBoxHandler(t, c, testBox{renderer: true, noCore: true}).(*handler)
	h.cfg.OSUpdates = u
	info := serve(h, http.MethodGet, "/info", "").Body.String()
	if !strings.Contains(info, `"check_os_updates","update_os","set_os_updates"`) {
		t.Fatal(info)
	}
	const id = `"renderer_id":"` + rendererID + `"`
	post := func(action Action, fields string, want int) {
		t.Helper()
		w := serve(h, http.MethodPost, "/v1/actions/"+string(action), "{"+fields+"}")
		if w.Code != want {
			t.Fatalf("%s = %d %s", action, w.Code, w.Body)
		}
	}
	for _, extra := range []string{`"release":"forky"`, `"force":true`, `"package":"bash"`, `"enabled":true`, `"automatic":true`} {
		post(UpdateOS, id+`,"plan_id":"example",`+extra, 400)
	}
	post(UpdateOS, id, 400)
	post(UpdateOS, `"renderer_id":"another","plan_id":"example"`, 409)
	post(SetOSUpdates, id, 400)
	post(SetOSUpdates, id+`,"enabled":"false"`, 400)
	post(SetOSUpdates, id+`,"enabled":null`, 400)
	post(SetOSUpdates, `"enabled":true`, 409)
	if len(sd.calls) != 0 || u.automatic() {
		t.Fatal("a refused request reached systemd or enabled updates")
	}

	status := func(state string, busy, nightly, reboot bool) {
		t.Helper()
		w := serve(h, http.MethodGet, "/v1/status", "")
		var s struct {
			Upgrading bool
			Update    struct {
				State     string
				Finished  *time.Time `json:"finished_at"`
				Automatic bool
				Reboot    bool `json:"reboot_required"`
			} `json:"os_update"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &s); err != nil || s.Upgrading != busy ||
			s.Update.State != state || s.Update.Automatic != nightly || s.Update.Reboot != reboot ||
			(s.Update.Finished != nil) != (state == "failed" || state == "succeeded") {
			t.Fatalf("wanted %s, busy %t, automatic %t, reboot %t, got %s", state, busy, nightly, reboot, w.Body)
		}
	}
	status("idle", false, false, false)
	post(SetOSUpdates, id+`,"enabled":true`, 202)
	if !NewOSUpdates(dir, false).automatic() {
		t.Fatal("nightly choice did not persist")
	}
	status("idle", false, true, false)
	post(UpdateOS, id+`,"plan_id":"example"`, 409)
	post(CheckOS, id, 202)
	writeOSFile(t, u.Check.LogFile, "Checking packages")
	if w := serve(h, http.MethodGet, "/v1/os-check/log", ""); w.Code != 200 || w.Body.String() != "Checking packages" {
		t.Fatal(w.Body)
	}
	writeOSFile(t, u.Check.ResultFile, "success")
	for _, invalid := range []string{"", "bad plan"} {
		writeOSFile(t, u.planFile, invalid)
		post(UpdateOS, id+`,"plan_id":"example"`, 409)
	}
	writeOSFile(t, u.planFile, samplePlan)
	const link = "https://metadata.ftp-master.debian.org/changelogs/bash"
	writeOSFile(t, u.linksFile, "bash "+link+"\nbad https://example.org/changelogs/bash\nwrong javascript:bad\n")
	var result struct {
		Check struct {
			PlanID     string `json:"plan_id"`
			Packages   []osPackage
			Changelogs map[string]string
		} `json:"os_check"`
	}
	body := serve(h, http.MethodGet, "/v1/status", "").Body
	if err := json.Unmarshal(body.Bytes(), &result); err != nil || len(result.Check.Packages) != 2 || !result.Check.Packages[0].Security || result.Check.Packages[1].Security || len(result.Check.Changelogs) != 1 || result.Check.Changelogs["bash"] != link {
		t.Fatal(body)
	}
	if result.Check.PlanID == "" {
		t.Fatal("missing update plan identifier")
	}
	reviewed := id + `,"plan_id":"` + result.Check.PlanID + `"`
	writeOSFile(t, u.planFile, strings.Replace(samplePlan, "5.2", "5.3", 1))
	post(UpdateOS, reviewed, 409)
	if _, err := os.Stat(u.requestFile); !os.IsNotExist(err) {
		t.Fatal("queued an update for a changed plan")
	}
	writeOSFile(t, u.planFile, samplePlan)
	post(UpdateOS, reviewed, 202)
	if mode, _ := os.ReadFile(u.requestFile); string(mode) != "manual\n" {
		t.Fatal(string(mode))
	}
	if !slices.Equal(sd.calls, []string{"check OS", "update OS"}) {
		t.Fatalf("systemd calls = %v", sd.calls)
	}
	sd.units[OSUpdateUnit] = UnitState{Active: "inactive", Queued: true}
	status("running", true, true, false)
	post(Reboot, id, 409)
	post(UpdateOS, id+`,"plan_id":"example"`, 409)
	if err := os.WriteFile(u.LogFile, []byte("partial\n"+strings.Repeat("line\n", 16000)+"Installing packages\n"), 0600); err != nil {
		t.Fatal(err)
	}
	w := serve(h, http.MethodGet, "/v1/os-update/log", "")
	if w.Code != 200 || w.Body.Len() > 64<<10 || !strings.HasSuffix(w.Body.String(), "Installing packages\n") || !strings.HasPrefix(w.Header().Get("Content-Type"), "text/plain") {
		t.Errorf("log = %d, %d bytes", w.Code, w.Body.Len())
	}
	delete(sd.units, OSUpdateUnit)
	if err := os.WriteFile(u.ResultFile, []byte("exit-code\n"), 0600); err != nil {
		t.Fatal(err)
	}
	status("failed", false, true, false)
	post(SetOSUpdates, id+`,"enabled":false`, 202)
	if err := os.WriteFile(u.ResultFile, []byte("success\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(u.rebootFile, nil, 0600); err != nil {
		t.Fatal(err)
	}
	status("succeeded", false, false, true)
}

func TestOSSecurityChangelog(t *testing.T) {
	u := NewOSUpdates(t.TempDir(), true)
	const link = "https://metadata.ftp-master.debian.org/changelogs/main/s/samba/samba_4.22.11%2bdfsg-0%2bdeb13u3_changelog"
	writeOSFile(t, u.linksFile, "samba "+link+"\n")
	packages := []osPackage{{Name: "libldb2", Candidate: "2:4.22.11+dfsg-0+deb13u3", Security: true}}
	if got := u.changelogs(packages)["samba"]; got != "https://tracker.debian.org/pkg/samba/news/#:~:text=2%3A4.22.11%2Bdfsg-0%2Bdeb13u3" {
		t.Fatal(got)
	}
	packages[0].Security = false
	if got := u.changelogs(packages)["samba"]; got != link {
		t.Fatal(got)
	}
}

func TestDailyOSUpdate(t *testing.T) {
	sd := &fakeSystemd{units: map[string]UnitState{}}
	c, clk := newController(sd, nil)
	u := c.osUpdates
	u.updatedFile = filepath.Join(t.TempDir(), "updated")
	u.localtime = "/usr/share/zoneinfo/Asia/Tokyo"
	clk.now = time.Date(2026, 6, 3, 21, 30, 0, 0, time.UTC)
	next := func(now time.Time) Action { return c.scheduledAction(t.Context(), now) }
	if next(clk.now.Add(-time.Hour)) != "" || next(clk.now.Add(time.Hour)) != CheckOS {
		t.Fatal("check should run at or after 06:00 local")
	}
	record := func(path, result string) {
		t.Helper()
		writeOSFile(t, path, result)
		if err := os.Chtimes(path, clk.now, clk.now); err != nil {
			t.Fatal(err)
		}
	}
	sd.units[ReinstallUnit] = UnitState{Active: "activating"}
	c.tryOSUpdate(t.Context())
	delete(sd.units, ReinstallUnit)
	c.network = fakeNetwork(true)
	c.tryOSUpdate(t.Context())
	c.network = nil
	release, err := c.Hold(t.Context(), Request{Action: RestartCore})
	if err != nil {
		t.Fatal(err)
	}
	c.tryOSUpdate(t.Context())
	release()
	c.tryOSUpdate(t.Context())
	if !slices.Equal(sd.calls, []string{"check OS"}) {
		t.Fatal(sd.calls)
	}
	record(u.Check.ResultFile, "success")
	writeOSFile(t, u.planFile, samplePlan)
	if next(clk.now) != "" || next(clk.now.Add(24*time.Hour)) != CheckOS {
		t.Fatal("expected one check a day without installation")
	}
	if err := u.setAutomatic(true); err != nil {
		t.Fatal(err)
	}
	if next(clk.now) != UpdateOS || next(clk.now.Add(time.Hour)) != "" {
		t.Fatal("incorrect local install window")
	}
	u.localtime = "/usr/share/zoneinfo/UTC"
	if next(clk.now) != "" {
		t.Fatal("schedule ignored a time zone change")
	}
	u.localtime = "/usr/share/zoneinfo/Asia/Tokyo"
	record(u.Check.ResultFile, "exit-code")
	if next(clk.now) != "" {
		t.Fatal("failed check triggered another action")
	}
	record(u.Check.ResultFile, "success")
	writeOSFile(t, u.planFile, "")
	if next(clk.now) != "" {
		t.Fatal("empty plan triggered an install")
	}
	writeOSFile(t, u.planFile, samplePlan)
	sd.units["kalinka-plugins.service"] = UnitState{Active: "activating"}
	c.tryOSUpdate(t.Context())
	delete(sd.units, "kalinka-plugins.service")
	const core = "kalinka-upgrade.service"
	sd.units[core] = UnitState{Queued: true, Active: "inactive"}
	c.tryOSUpdate(t.Context())
	delete(sd.units, core)
	c.tryOSUpdate(t.Context())
	if !slices.Equal(sd.calls, []string{"check OS", "update OS"}) {
		t.Fatal(sd.calls)
	}
	if mode, _ := os.ReadFile(u.requestFile); string(mode) != "automatic\n" {
		t.Fatal(string(mode))
	}
	record(u.ResultFile, "exit-code")
	writeOSFile(t, u.updatedFile, "automatic\n")
	if next(clk.now) != "" {
		t.Fatal("failed install triggered a restart or retry")
	}
	record(u.ResultFile, "success")
	writeOSFile(t, u.updatedFile, "manual\n")
	if next(clk.now) != "" || !u.rebootRequired() {
		t.Fatal("manual install should await a restart request")
	}
	writeOSFile(t, u.updatedFile, "automatic\n")
	if !u.autoRestart() || next(clk.now) != Reboot {
		t.Fatal("no restart after automatic install")
	}
	if err := u.setAutomatic(false); err != nil {
		t.Fatal(err)
	}
	if u.autoRestart() || next(clk.now) != "" {
		t.Fatal("disabling automatic updates should cancel restart")
	}
	if err := u.setAutomatic(true); err != nil {
		t.Fatal(err)
	}
	if u.autoRestart() {
		t.Fatal("re-enabled pending restart")
	}
	writeOSFile(t, u.updatedFile, "automatic\n")
	sd.units[core] = UnitState{Active: "activating"}
	c.tryOSUpdate(t.Context())
	if len(sd.calls) != 2 {
		t.Fatal("interrupted an upgrade")
	}
	delete(sd.units, core)
	c.tryOSUpdate(t.Context())
	if !slices.Equal(sd.calls, []string{"check OS", "update OS", "check reboot.target", "shutdown reboot.target"}) {
		t.Fatal(sd.calls)
	}
}
