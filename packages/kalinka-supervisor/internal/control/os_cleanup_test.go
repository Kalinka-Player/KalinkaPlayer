package control

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

const (
	installBoot = "00000000-0000-0000-0000-000000000001"
	nextBoot    = "00000000-0000-0000-0000-000000000002"
)

func TestCleanupUnit(t *testing.T) {
	bus, calls := systemdWith(succeed)
	if err := bus.CleanupOS(t.Context()); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(methods(*calls), []string{managerIface + ".StartUnit[kalinka-os-cleanup.service replace]"}) {
		t.Fatal(*calls)
	}
	rec := NewOSUpdates("/var/lib/kalinka-supervisor", false).Cleanup
	unit, err := os.ReadFile("../../systemd/" + OSCleanupUnit)
	if err != nil {
		t.Fatal(err)
	}
	for _, line := range []string{loggedExecStart("/usr/lib/kalinka-supervisor/os-cleanup.sh", rec.LogFile),
		`ExecStopPost=/bin/sh -c 'echo "$SERVICE_RESULT" > ` + rec.ResultFile + `'`,
		"TimeoutStartSec=infinity", "Type=oneshot"} {
		if !strings.Contains(string(unit), "\n"+line+"\n") {
			t.Error(line)
		}
	}
}

func TestCleanupHTTP(t *testing.T) {
	sd := &fakeSystemd{units: map[string]UnitState{RendererUnit: {Active: "active"}}}
	c, _ := newController(sd, nil)
	withPlugin(c, "kalinka-renderer")
	u := NewOSUpdates(t.TempDir(), true)
	c.osUpdates = u
	h := newBoxHandler(t, c, testBox{renderer: true, noCore: true}).(*handler)
	h.cfg.OSUpdates = u
	const id = `"renderer_id":"` + rendererID + `"`
	post := func(a Action, body string, want int) {
		t.Helper()
		w := serve(h, http.MethodPost, "/v1/actions/"+string(a), "{"+body+"}")
		if w.Code != want {
			t.Fatalf("%s got %d %s", a, w.Code, w.Body)
		}
	}
	post(SetCleanup, id, 400)
	post(SetCleanup, id+`,"enabled":true`, 202)
	if !u.Cleanup.enabled() || u.automatic() || u.cleanupPending() {
		t.Fatal("cleanup toggle affected installation or triggered cleanup")
	}
	post(PreviewCleanup, `"renderer_id":"wrong"`, 409)
	post(CleanupOS, id, 400)
	post(CleanupOS, id+`,"plan_id":"automatic"`, 409)
	post(CleanupOS, id+`,"automatic":true`, 400)
	post(CleanupOS, id+`,"package":"bash"`, 400)
	if len(sd.calls) > 0 {
		t.Fatal(sd.calls)
	}
	post(PreviewCleanup, id, 202)
	mode, _ := os.ReadFile(u.Cleanup.requestFile)
	if string(mode) != "preview\n" {
		t.Fatal(string(mode))
	}
	writeOSFile(t, u.Cleanup.LogFile, "Preview complete")
	if w := serve(h, http.MethodGet, "/v1/os-cleanup/log", ""); w.Code != 200 || w.Body.String() != "Preview complete" {
		t.Fatal(w.Body)
	}
	writeOSFile(t, u.Cleanup.ResultFile, "success")
	writeOSFile(t, u.Cleanup.planFile, "example 1.0 arm64\n")
	var s struct {
		Cleanup struct {
			Automatic bool
			PlanID    string `json:"plan_id"`
			Packages  []string
		} `json:"os_cleanup"`
	}
	body := serve(h, http.MethodGet, "/v1/status", "").Body
	if e := json.Unmarshal(body.Bytes(), &s); e != nil || !s.Cleanup.Automatic || len(s.Cleanup.PlanID) != 64 || !slices.Equal(s.Cleanup.Packages, []string{"example 1.0 (arm64)"}) {
		t.Fatal(body)
	}
	confirm := id + `,"plan_id":"` + s.Cleanup.PlanID + `"`
	post(CleanupOS, confirm, 202)
	mode, _ = os.ReadFile(u.Cleanup.requestFile)
	if strings.TrimSpace(string(mode)) != s.Cleanup.PlanID {
		t.Fatal(string(mode))
	}
	sd.units[OSCleanupUnit] = UnitState{Active: "activating"}
	post(Reboot, id, 409)
	delete(sd.units, OSCleanupUnit)
	writeOSFile(t, u.Cleanup.planFile, "changed 1.1 arm64\n")
	post(CleanupOS, confirm, 409)
	writeOSFile(t, u.updatedFile, "manual\n")
	post(PreviewCleanup, id, 409)
	post(CleanupOS, confirm, 409)
	if !slices.Equal(sd.calls, []string{"cleanup OS", "cleanup OS"}) {
		t.Fatal(sd.calls)
	}
}

func TestAutomaticCleanup(t *testing.T) {
	sd := &fakeSystemd{units: map[string]UnitState{CoreUnit: {Active: "active"}, RendererUnit: {Active: "active"}}}
	c, clk := newController(sd, nil)
	ready := true
	c.coreReady = func(context.Context) bool { return ready }
	clk.now = time.Date(2026, 12, 23, 1, 0, 0, 0, time.UTC)
	u := c.osUpdates
	dir := filepath.Dir(u.ResultFile)
	u.localtime = "/usr/share/zoneinfo/UTC"
	u.rebootFile = filepath.Join(dir, "required")
	u.updatedFile = filepath.Join(dir, "updated")
	u.Cleanup.bootFile = filepath.Join(dir, "boot")
	writeOSFile(t, u.ResultFile, "success")
	writeOSFile(t, u.Cleanup.bootFile, installBoot)
	if err := u.Cleanup.setEnabled(true); err != nil {
		t.Fatal(err)
	}
	c.tryOSUpdate(t.Context())
	writeOSFile(t, u.Cleanup.pendingFile, installBoot)
	c.tryOSUpdate(t.Context())
	if !u.cleanupPending() || code(perform(c, PreviewCleanup)) != CodeRestartFirst {
		t.Fatal("accepted cleanup before reboot")
	}
	writeOSFile(t, u.Cleanup.bootFile, nextBoot)
	writeOSFile(t, u.ResultFile, "exit-code")
	c.tryOSUpdate(t.Context())
	writeOSFile(t, u.ResultFile, "success")
	writeOSFile(t, u.rebootFile, "")
	c.tryOSUpdate(t.Context())
	if err := os.Remove(u.rebootFile); err != nil {
		t.Fatal(err)
	}
	sd.units[CoreUnit] = UnitState{Active: "activating"}
	c.tryOSUpdate(t.Context())
	sd.units[CoreUnit] = UnitState{Active: "active"}
	sd.units[RendererUnit] = UnitState{Active: "failed"}
	c.tryOSUpdate(t.Context())
	sd.units[RendererUnit] = UnitState{Active: "active"}
	sd.units["kalinka-upgrade.service"] = UnitState{Active: "activating"}
	c.tryOSUpdate(t.Context())
	delete(sd.units, "kalinka-upgrade.service")
	clk.now = clk.now.Add(3 * time.Hour)
	c.tryOSUpdate(t.Context())
	clk.now = clk.now.Add(-3 * time.Hour)
	ready = false
	c.tryOSUpdate(t.Context())
	if len(sd.calls) != 0 {
		t.Fatal(sd.calls)
	}
	ready = true
	c.tryOSUpdate(t.Context())
	mode, _ := os.ReadFile(u.Cleanup.requestFile)
	if string(mode) != "automatic\n" || !slices.Equal(sd.calls, []string{"cleanup OS"}) {
		t.Fatal(string(mode), sd.calls)
	}
	if err := u.Cleanup.setEnabled(false); err != nil {
		t.Fatal(err)
	}
	if err := u.Cleanup.setEnabled(true); err != nil {
		t.Fatal(err)
	}
	if u.cleanupPending() {
		t.Fatal("disabling cleanup must cancel pending work")
	}
}
