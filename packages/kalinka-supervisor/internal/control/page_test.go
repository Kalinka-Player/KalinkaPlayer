package control

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"testing"

	"kalinka/supervisor/internal/wifi"
)

func dashboardOrigin(r *http.Request) {
	r.Header.Set("Origin", "http://kalinka.local:8001")
	r.Header.Set("Content-Type", "application/x-www-form-urlencoded")
}

func TestBackupNavigationFollowsAvailability(t *testing.T) {
	h, _, _ := backupBox(t)
	withBackup := serve(h, http.MethodGet, "/", "").Body.String()
	withoutBackup := serve(newTestHandler(t, &fakeCoordinator{}, true), http.MethodGet, "/", "").Body.String()
	for _, element := range []string{`href="#backups"`, `id="backup-open-create"`, `id="backup-open-restore"`} {
		if !strings.Contains(withBackup, element) || strings.Contains(withoutBackup, element) {
			t.Errorf("backup availability mismatch for %s", element)
		}
	}
}

func TestDashboardRejectsLegacySSHSetup(t *testing.T) {
	for _, offered := range []bool{false, true} {
		saving := &fakePowerSaving{offered: offered}
		h := powerSavingHandler(t, saving)
		for _, path := range []string{"/", "/?ssh=enabled", "/app.js", "/info"} {
			w := serve(h, http.MethodGet, path, "")
			if w.Code != http.StatusOK {
				t.Fatalf("GET %s returned %d", path, w.Code)
			}
			for _, marker := range []string{"enable_ssh", "ssh-form", "ssh-password", "SSH is enabled"} {
				if strings.Contains(w.Body.String(), marker) {
					t.Errorf("%s still includes %q", path, marker)
				}
			}
		}
		const password = "test-old-form-password"
		form := url.Values{
			"action": {"enable_ssh"}, "server_id": {testID},
			"password": {password}, "password_confirm": {password},
		}
		w := serve(h, http.MethodPost, "/", form.Encode(), dashboardOrigin)
		want := http.StatusMethodNotAllowed
		if offered {
			want = http.StatusBadRequest
		}
		if w.Code != want || strings.Contains(w.Body.String(), password) || len(saving.sets) != 0 {
			t.Errorf("old SSH form with Wi-Fi offered=%v returned %d, Wi-Fi changes %v", offered, w.Code, saving.sets)
		}
		if w := serve(h, http.MethodPost, "/v1/actions/enable_ssh", `{}`); w.Code != http.StatusNotFound {
			t.Errorf("SSH action returned %d", w.Code)
		}
	}
}

// fakePowerSaving is a box's Wi-Fi power-saving switch; err is what Set fails with.
type fakePowerSaving struct {
	offered, enabled bool
	err              error
	sets             []bool
}

func (f *fakePowerSaving) Offered() bool { return f.offered }
func (f *fakePowerSaving) Enabled() bool { return f.enabled }
func (f *fakePowerSaving) Set(_ context.Context, on bool) error {
	f.sets = append(f.sets, on)
	if f.err == nil || errors.Is(f.err, wifi.ErrNotApplied) {
		f.enabled = on
	}
	return f.err
}

func powerSavingForm(state string) url.Values {
	return url.Values{"action": {"set_wifi_powersave"}, "server_id": {testID}, "powersave": {state}}
}

func powerSavingHandler(t *testing.T, saving *fakePowerSaving) *handler {
	t.Helper()
	h := newTestHandler(t, &fakeCoordinator{}, true).(*handler)
	h.cfg.WiFiPowerSaving = saving
	return h
}

func TestWiFiPowerSavingFormSwitchesWithoutExtendingTheAPI(t *testing.T) {
	saving := &fakePowerSaving{offered: true}
	h := powerSavingHandler(t, saving)
	page := serve(h, http.MethodGet, "/", "").Body.String()
	if !strings.Contains(page, "Wi-Fi power saving is off") || !strings.Contains(page, `name="powersave" value="on"`) || !strings.Contains(page, `name="server_id" value="`+testID+`"`) {
		t.Fatal("the page does not offer to turn power saving on")
	}
	w := serve(h, http.MethodPost, "/", powerSavingForm("on").Encode(), dashboardOrigin)
	if w.Code != http.StatusSeeOther || w.Header().Get("Location") != "/?powersave=applied#wifi-powersave" || !slices.Equal(saving.sets, []bool{true}) {
		t.Fatalf("turning on = %d to %q after %v", w.Code, w.Header().Get("Location"), saving.sets)
	}
	result := serve(h, http.MethodGet, "/?powersave=applied", "").Body.String()
	for _, want := range []string{"Wi-Fi power saving is on", "Wi-Fi power saving is now on", `name="powersave" value="off"`, `role="status"`} {
		if !strings.Contains(result, want) {
			t.Errorf("the page after turning on lacks %q", want)
		}
	}
	if w := serve(h, http.MethodPost, "/", powerSavingForm("off").Encode(), dashboardOrigin); w.Code != http.StatusSeeOther || !slices.Equal(saving.sets, []bool{true, false}) {
		t.Fatalf("turning off = %d after %v", w.Code, saving.sets)
	}
	if strings.Contains(serve(h, http.MethodGet, "/info", "").Body.String(), "set_wifi_powersave") {
		t.Fatal("dashboard control leaked into protocol actions")
	}
	if w := serve(h, http.MethodPost, "/v1/actions/set_wifi_powersave", `{}`); w.Code != http.StatusNotFound {
		t.Fatal("added a power-saving API endpoint")
	}
	h.cfg.Simulated = true
	if !strings.Contains(serve(h, http.MethodGet, "/", "").Body.String(), "Preview mode: the choice is simulated") {
		t.Fatal("simulation claims to change the box")
	}
}

func TestWiFiPowerSavingFormSaysWhenOnlyTheNextConnectionFollows(t *testing.T) {
	h := powerSavingHandler(t, &fakePowerSaving{offered: true, err: wifi.ErrNotApplied})
	w := serve(h, http.MethodPost, "/", powerSavingForm("on").Encode(), dashboardOrigin)
	if w.Code != http.StatusSeeOther || w.Header().Get("Location") != "/?powersave=saved#wifi-powersave" {
		t.Fatalf("saved only = %d to %q", w.Code, w.Header().Get("Location"))
	}
	result := serve(h, http.MethodGet, "/?powersave=saved", "").Body.String()
	if !strings.Contains(result, "Wi-Fi power saving will be on from the next time this streamer connects") || strings.Contains(result, "is now on") {
		t.Fatal("the page claims the running connection changed")
	}
}

func TestWiFiPowerSavingFormRejectsWhatItCannotDo(t *testing.T) {
	for _, tc := range []struct {
		name    string
		saving  *fakePowerSaving
		form    func(url.Values)
		request func(*http.Request)
		want    int
	}{
		{name: "no wireless interface", saving: &fakePowerSaving{}, want: 405},
		{name: "unknown action", form: func(f url.Values) { f.Set("action", "reboot") }, want: 400},
		{name: "missing origin", request: func(r *http.Request) { r.Header.Del("Origin") }, want: 403},
		{name: "null origin", request: func(r *http.Request) { r.Header.Set("Origin", "null") }, want: 403},
		{name: "Core origin", request: func(r *http.Request) { r.Header.Set("Origin", "http://kalinka.local:8000") }, want: 403},
		{name: "remote peer", request: func(r *http.Request) { r.RemoteAddr = "8.8.8.8:4321" }, want: 403},
		{name: "public hostname", request: func(r *http.Request) { r.Host = "evil.example" }, want: 403},
		{name: "oversized", form: func(f url.Values) { f.Set("powersave", strings.Repeat("x", maxBody)) }, want: 400},
		{name: "unknown state", form: func(f url.Values) { f.Set("powersave", "maybe") }, want: 400},
		{name: "missing state", form: func(f url.Values) { f.Del("powersave") }, want: 400},
		{name: "extra field", form: func(f url.Values) { f.Set("password", "x") }, want: 400},
		{name: "duplicate field", form: func(f url.Values) { f.Add("powersave", "off") }, want: 400},
		{name: "wrong identity", form: func(f url.Values) { f.Set("server_id", "another") }, want: 409},
		{name: "hostile origin", request: func(r *http.Request) { r.Header.Set("Origin", "http://evil.example") }, want: 403},
		{name: "JSON body", request: func(r *http.Request) { r.Header.Set("Content-Type", "application/json") }, want: 415},
	} {
		t.Run(tc.name, func(t *testing.T) {
			saving := tc.saving
			if saving == nil {
				saving = &fakePowerSaving{offered: true}
			}
			h := powerSavingHandler(t, saving)
			f := powerSavingForm("on")
			if tc.form != nil {
				tc.form(f)
			}
			edits := []func(*http.Request){dashboardOrigin}
			if tc.request != nil {
				edits = append(edits, tc.request)
			}
			w := serve(h, http.MethodPost, "/", f.Encode(), edits...)
			if w.Code != tc.want || len(saving.sets) != 0 || callsItABox(w.Body.String()) {
				t.Fatalf("status = %d, want %d; switched %v", w.Code, tc.want, saving.sets)
			}
			// A hostile origin is refused in JSON before any form is read; the rest come back as the page.
			if strings.HasPrefix(w.Header().Get("Content-Type"), "text/html") && !strings.Contains(w.Body.String(), `role="alert"`) {
				t.Fatalf("the page explains nothing: %s", w.Body)
			}
		})
	}
	if page := serve(powerSavingHandler(t, &fakePowerSaving{}), http.MethodGet, "/", "").Body.String(); strings.Contains(page, "wifi-powersave") {
		t.Fatal("a wired-only box shows the switch")
	}
}

func TestWiFiPowerSavingFormReportsAFailureWithoutItsCause(t *testing.T) {
	h := powerSavingHandler(t, &fakePowerSaving{offered: true, err: errors.New("disk full")})
	w := serve(h, http.MethodPost, "/", powerSavingForm("on").Encode(), dashboardOrigin)
	if w.Code != http.StatusServiceUnavailable || !strings.Contains(w.Body.String(), "could not be saved") || strings.Contains(w.Body.String(), "disk full") || callsItABox(w.Body.String()) {
		t.Fatalf("failure = %d: %s", w.Code, w.Body)
	}
}

func TestDashboardSectionsAndSwitches(t *testing.T) {
	h := powerSavingHandler(t, &fakePowerSaving{offered: true})
	page := serve(h, http.MethodGet, "/", "").Body.String()
	for _, view := range []string{"overview", "services", "network", "audio", "timezone", "software", "plugins", "system"} {
		if !strings.Contains(page, `href="#`+view+`"`) || !strings.Contains(page, `data-views="`+view+`"`) {
			t.Errorf("unreachable dashboard section %q", view)
		}
	}
	for _, part := range []string{`class="back-home" href="#overview"`, `role="switch" id="wifi-enable"`, `role="switch" aria-checked="false"`} {
		if !strings.Contains(page, part) {
			t.Errorf("dashboard missing %q", part)
		}
	}
}
