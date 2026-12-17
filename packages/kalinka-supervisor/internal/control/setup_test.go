package control

import (
	"bytes"
	"context"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"testing"
	"time"

	"kalinka/supervisor/internal/machine"
	"kalinka/supervisor/internal/protocol"
	"kalinka/supervisor/internal/rfkill"
	"kalinka/supervisor/internal/wifi"
	"kalinka/supervisor/internal/wifi/wifitest"
)

func TestNetworkStatusReportsOnlyTheConnectedSSID(t *testing.T) {
	wlan := wifitest.Link{Name: "wlan0", Flags: wifitest.Up, Physical: true, Wireless: true, Addresses: []string{"192.168.1.20/24"}}
	wired := wifitest.Link{Name: "eth0", Flags: wifitest.Up, Physical: true, Addresses: []string{"192.168.1.30/24"}}
	for _, tc := range []struct {
		name, routes string
		links        []wifitest.Link
		hotspot      bool
		lookupErr    error
		wantQueries  int
		want         map[string]any
	}{
		{"Wi-Fi", wifitest.WlanDefault, []wifitest.Link{wired, wlan}, false, nil, 1,
			map[string]any{"connected": true, "address": "192.168.1.20", "interface": "wlan0", "kind": "wifi", "ssid": "Home Wi-Fi"}},
		{"Ethernet", wifitest.EthDefault, []wifitest.Link{wired, wlan}, false, nil, 0,
			map[string]any{"connected": true, "address": "192.168.1.30", "interface": "eth0", "kind": "wired"}},
		{"SSID lookup failed", wifitest.WlanDefault, []wifitest.Link{wlan}, false, context.DeadlineExceeded, 1,
			map[string]any{"connected": true, "address": "192.168.1.20", "interface": "wlan0", "kind": "wifi"}},
		{"hotspot is not an upstream connection", wifitest.WlanDefault, []wifitest.Link{
			{Name: "wlan0", Flags: wifitest.Up, Physical: true, Wireless: true, Addresses: []string{wifi.APAddress + "/24"}},
		}, true, nil, 0, map[string]any{"connected": false, "address": "", "kind": "none"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			box := wifitest.Stage(t, tc.routes, tc.links...)
			queries := 0
			run := func(context.Context, time.Duration, string, ...string) (string, error) {
				queries++
				return "Connected to aa:bb:cc:dd:ee:ff\n\tSSID: Home Wi-Fi\n", tc.lookupErr
			}
			got := networkStatusOn(context.Background(), tc.hotspot, box.Host, run)
			if !reflect.DeepEqual(got, tc.want) || queries != tc.wantQueries {
				t.Fatalf("status %#v (%d lookups); want %#v (%d lookups)", got, queries, tc.want, tc.wantQueries)
			}
		})
	}
}

type radioSetup struct {
	setupFake
	enable func(context.Context) error
}

func (s radioSetup) EnableWiFi(ctx context.Context) error { return s.enable(ctx) }

func TestEnableWiFiRequiresAnExplicitTrustedRequest(t *testing.T) {
	for _, tc := range []struct {
		name, method, body, origin string
		result                     error
		want, calls                int
	}{
		{"status only", "GET", "", "", nil, 200, 0},
		{"open setup", "POST", `{"v":1,"op":"open"}`, "", nil, 202, 0},
		{"enable over Ethernet", "POST", `{"v":1,"op":"enable_wifi"}`, "", nil, 202, 1},
		{"external origin", "POST", `{"v":1,"op":"enable_wifi"}`, "http://evil.example", nil, 403, 0},
		{"busy", "POST", `{"v":1,"op":"enable_wifi"}`, "", protocol.Busy, 409, 1},
		{"hard blocked", "POST", `{"v":1,"op":"enable_wifi"}`, "", rfkill.ErrHardBlocked, 409, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := machine.New(context.Background(), &wifi.DryRun{IP: "192.0.2.10"}, machine.Config{})
			defer m.Close()
			calls := 0
			s := radioSetup{setupFake{m}, func(context.Context) error { calls++; return tc.result }}
			h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, NetworkSetup: s})
			w := serve(h, tc.method, "/v1/setup", tc.body, func(r *http.Request) {
				r.Header.Set("X-Kalinka-Setup-Client", "supervisor-dashboard")
				if tc.origin != "" {
					r.Header.Set("Origin", tc.origin)
				}
			})
			if w.Code != tc.want || calls != tc.calls {
				t.Fatalf("HTTP %d, calls %d: %s", w.Code, calls, w.Body.String())
			}
			if tc.result == rfkill.ErrHardBlocked && !strings.Contains(w.Body.String(), "radio_hard_blocked") {
				t.Fatal("lost hardware block reason")
			}
		})
	}
}

type setupFake struct{ m *machine.Machine }

func (f setupFake) Snapshot() map[string]any {
	return map[string]any{"available": true, "setup": f.m.Snapshot()}
}
func (f setupFake) Problems() map[string]string            { return nil }
func (f setupFake) DisableWiFi(ctx context.Context) error  { return f.m.DisableWiFi(ctx) }
func (f setupFake) EnableWiFi(ctx context.Context) error   { return f.m.EnableWiFi(ctx) }
func (f setupFake) Open() error                            { return f.m.Open() }
func (f setupFake) Command(owner string, raw []byte) error { return f.m.Command(owner, raw) }

type problemSetup struct {
	setupFake
	problems map[string]string
}

func (s problemSetup) Problems() map[string]string { return s.problems }

func TestStatusNamesTheRadioThatFailed(t *testing.T) {
	m := machine.New(context.Background(), &wifi.DryRun{}, machine.Config{})
	defer m.Close()
	coord := &fakeCoordinator{status: Status{Core: "active", Reinstall: Outcome{State: "idle"}, PluginRemoval: Outcome{State: "idle"}}}
	for _, tc := range []struct {
		name  string
		setup NetworkSetup
		want  string
	}{
		{"nearby setup off", nil, `"radio_problems":{}`},
		{"every radio works", setupFake{m}, `"radio_problems":{}`},
		{"Bluetooth switched off", problemSetup{setupFake{m}, map[string]string{"bluetooth": "radio_blocked"}}, `"radio_problems":{"bluetooth":"radio_blocked"}`},
		{"no Bluetooth adapter", problemSetup{setupFake{m}, map[string]string{"bluetooth": "no_adapter"}}, `"radio_problems":{"bluetooth":"no_adapter"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := NewHandler(coord, HandlerConfig{CorePort: func() int { return 8000 }, Setup: func() string { return "running" }, NetworkSetup: tc.setup})
			if got := serve(h, http.MethodGet, "/v1/status", "").Body.String(); !strings.Contains(got, tc.want) {
				t.Fatalf("status = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestThePageWordsEveryRadioProblem(t *testing.T) {
	b, err := web.ReadFile("web/app.js")
	if err != nil {
		t.Fatal(err)
	}
	table := regexp.MustCompile(`(?s)\nconst RADIO_PROBLEMS = \{\n(.*?)\n\};`).FindSubmatch(b)
	if table == nil {
		t.Fatal("app.js has no RADIO_PROBLEMS table")
	}
	words := map[string]string{}
	for _, entry := range regexp.MustCompile(`(?m)^\s*(\w+): "([^"]+)",$`).FindAllSubmatch(table[1], -1) {
		words[string(entry[1])] = string(entry[2])
	}
	for _, code := range []string{"radio_blocked", "radio_hard_blocked", "no_adapter", "unavailable"} {
		if words[code] == "" {
			t.Errorf("the page has no words for %s: %q", code, words)
		}
	}
	if words["no_adapter"] != "has no adapter" {
		t.Errorf("the page reads Bluetooth %s", words["no_adapter"])
	}
}

func TestHTTPAndBLEShareSetupOwnership(t *testing.T) {
	m := machine.New(context.Background(), &wifi.DryRun{Delay: time.Hour}, machine.Config{Test: true})
	defer m.Close()
	_, _ = m.Tick(context.Background())
	h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, NetworkSetup: setupFake{m}})
	send := func(raw string, edits ...func(*http.Request)) *httptest.ResponseRecorder {
		return serve(h, http.MethodPost, "/v1/setup", raw, append([]func(*http.Request){func(r *http.Request) { r.Header.Set("X-Kalinka-Setup-Client", "0123456789abcdef") }}, edits...)...)
	}
	var logs bytes.Buffer
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(old)
	command := `{"v":1,"op":"join","ssid":"Home","password":"never-log-this","country":"GB"}`
	w := send(command)
	if w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	for _, frame := range protocol.Frame([]byte(`{"v":1,"op":"scan","country":"GB"}`)) {
		if err := m.Write("ble-phone", frame); err != protocol.Busy {
			t.Fatal("BLE took HTTP ownership", err)
		}
	}
	if w := send(command, func(r *http.Request) { r.Header.Set("X-Kalinka-Setup-Client", "another-client-1234") }); w.Code != 409 {
		t.Fatal("second HTTP client admitted", w.Code)
	}
	m.Close()
	if strings.Contains(logs.String()+w.Body.String(), "never-log-this") {
		t.Fatal("credential leaked")
	}
}
func TestSetupRequestBoundaries(t *testing.T) {
	m := machine.New(context.Background(), &wifi.DryRun{}, machine.Config{Test: true})
	defer m.Close()
	_, _ = m.Tick(context.Background())
	h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, NetworkSetup: setupFake{m}})
	for _, tc := range []struct {
		name string
		edit func(*http.Request)
		body string
		want int
	}{
		{"external origin", func(r *http.Request) { r.Header.Set("Origin", "http://evil.example") }, `{"v":1,"op":"open"}`, 403},
		{"form post", func(r *http.Request) { r.Header.Set("Content-Type", "text/plain") }, `{"v":1,"op":"open"}`, 415},
		{"no owner", func(r *http.Request) { r.Header.Del("X-Kalinka-Setup-Client") }, `{"v":1,"op":"open"}`, 400},
		{"oversize", func(*http.Request) {}, strings.Repeat("x", 513), 400},
		{"invalid credentials", func(*http.Request) {}, `{"v":1,"op":"join","ssid":"home","password":"short","country":"GB"}`, 400},
		{"open online", func(*http.Request) {}, `{"v":1,"op":"open"}`, 202},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := serve(h, http.MethodPost, "/v1/setup", tc.body, func(r *http.Request) { r.Header.Set("X-Kalinka-Setup-Client", "0123456789abcdef"); tc.edit(r) })
			if w.Code != tc.want {
				t.Fatal(w.Code, w.Body.String())
			}
		})
	}
}
func TestCaptiveActivationServesStandardAppWithoutCore(t *testing.T) {
	dir := t.TempDir()
	_ = os.WriteFile(filepath.Join(dir, "index.html"), []byte("standard Kalinka Flutter bundle"), 0644)
	h := NewSetupHandler(HandlerConfig{CorePort: func() int { return 8000 }}, dir)
	for _, path := range []string{"/generate_204", "/hotspot-detect.html", "/connecttest.txt", "/ncsi.txt"} {
		w := serve(h, http.MethodGet, path, "", func(r *http.Request) { r.Host = "connectivitycheck.example" })
		if w.Code != 302 || w.Header().Get("Location") != "http://192.168.4.1/activate" {
			t.Fatal("probe did not open activation", path, w.Code)
		}
	}
	w := serve(h, http.MethodGet, "/activate", "", func(r *http.Request) { r.Host = "192.168.4.1" })
	if !strings.Contains(w.Body.String(), "/?setup=network") {
		t.Fatal("activation does not open app")
	}
	w = serve(h, http.MethodGet, "/?setup=network", "", func(r *http.Request) { r.Host = "192.168.4.1" })
	if w.Code != 200 || w.Body.String() != "standard Kalinka Flutter bundle" {
		t.Fatal("did not reuse app bundle", w.Code, w.Body.String())
	}
	w = serve(h, http.MethodPost, "/v1/actions/reboot", `{}`, func(r *http.Request) { r.Host = "192.168.4.1" })
	if w.Code == 202 {
		t.Fatal("captive listener exposes machine control")
	}
}

func stageWebBuild(t *testing.T, files map[string]string) string {
	dir := t.TempDir()
	for name, content := range files {
		path := filepath.Join(dir, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(content), 0644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

func TestActivationPageComesFromTheWebBuildWhenItHasOne(t *testing.T) {
	const page = `<!DOCTYPE html><link rel="stylesheet" href="activate.css"><h1>Set up your Kalinka streamer</h1>`
	for _, tc := range []struct {
		name  string
		files map[string]string
		body  string
	}{
		{"web build with the page", map[string]string{"index.html": "app", "activate.html": page}, page},
		{"web build that predates it", map[string]string{"index.html": "app"}, activationFallback},
		{"no web build", nil, activationFallback},
		{"a directory in its place", map[string]string{"activate.html/index.html": page}, activationFallback},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := NewSetupHandler(HandlerConfig{CorePort: func() int { return 8000 }}, stageWebBuild(t, tc.files))
			w := serve(h, http.MethodGet, "/activate", "", func(r *http.Request) { r.Host = wifi.APAddress })
			if w.Code != http.StatusOK || w.Body.String() != tc.body {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
			}
			if got := w.Header().Get("Content-Type"); got != "text/html; charset=utf-8" {
				t.Errorf("Content-Type %q", got)
			}
			if got := w.Header().Get("Content-Security-Policy"); got != pagePolicy {
				t.Errorf("CSP %q; want %q", got, pagePolicy)
			}
			if got := w.Header().Get("Cache-Control"); got != "no-store" {
				t.Errorf("Cache-Control %q", got)
			}
		})
	}
}

func TestActivationPageIsOnlyServedUnderItsPolicy(t *testing.T) {
	h := NewSetupHandler(HandlerConfig{CorePort: func() int { return 8000 }}, stageWebBuild(t, map[string]string{"index.html": "app", "activate.html": "page"}))
	for _, p := range []string{"/activate.html", "//activate.html", "/assets/../activate.html", "/activate.html/"} {
		w := serve(h, http.MethodGet, p, "", func(r *http.Request) { r.Host = wifi.APAddress })
		if w.Code != http.StatusFound || w.Header().Get("Location") != "/activate" {
			t.Fatalf("%s = HTTP %d, Location %q: %s", p, w.Code, w.Header().Get("Location"), w.Body.String())
		}
	}
}

func TestActivationPageLoadsItsStylesheetAndIconFromTheHotspot(t *testing.T) {
	const icon = "assets/assets/images/kalinka_icon.svg"
	dir := stageWebBuild(t, map[string]string{
		"index.html":    "app",
		"activate.html": `<link rel="stylesheet" href="activate.css"><img src="` + icon + `">`,
		"activate.css":  `main { text-align: center }`,
		icon:            `<svg xmlns="http://www.w3.org/2000/svg"/>`,
	})
	h := NewSetupHandler(HandlerConfig{CorePort: func() int { return 8000 }}, dir)
	for file, kind := range map[string]string{"activate.css": "text/css", icon: "image/svg+xml"} {
		w := serve(h, http.MethodGet, "/"+file, "", func(r *http.Request) { r.Host = wifi.APAddress })
		if w.Code != http.StatusOK || !strings.HasPrefix(w.Header().Get("Content-Type"), kind) {
			t.Fatalf("%s = HTTP %d, %q: %s", file, w.Code, w.Header().Get("Content-Type"), w.Body.String())
		}
	}
}

type switchSetup struct {
	setupFake
	calls int
}

func (s *switchSetup) DisableWiFi(context.Context) error {
	s.calls++
	return nil
}

func TestDisableWiFiRequiresWiredDashboard(t *testing.T) {
	const wired = "192.168.1.30"
	const wireless = "192.168.1.40"
	const dashboard = "http://kalinka.local:8001"
	const player = "http://kalinka.local:8000"
	serverID := filepath.Join(t.TempDir(), "server_id")
	if err := os.WriteFile(serverID, []byte("srv-1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, addr, origin, routes, body string
		activation                       bool
		status                           int
	}{
		{"wired", wired, dashboard, wifitest.EthDefault, "", false, 202},
		{"the player naming the server", wired, player, wifitest.EthDefault, `,"server_id":"srv-1"`, false, 202},
		{"the player naming another server", wired, player, wifitest.EthDefault, `,"server_id":"srv-2"`, false, 403},
		{"the player over Wi-Fi", wireless, player, wifitest.EthDefault + wifitest.WlanDefault, `,"server_id":"srv-1"`, false, 409},
		{"wireless", wireless, dashboard, wifitest.EthDefault + wifitest.WlanDefault, "", false, 409},
		{"no route", wired, dashboard, wifitest.WlanDefault, "", false, 409},
		{"no socket", "", dashboard, wifitest.EthDefault, "", false, 409},
		{"no origin", wired, "", wifitest.EthDefault, "", false, 403},
		{"the player without an identity", wired, player, wifitest.EthDefault, "", false, 403},
		{"activation listener", wired, dashboard, wifitest.EthDefault, "", true, 403},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := machine.New(context.Background(), &wifi.DryRun{}, machine.Config{})
			defer m.Close()
			setup := &switchSetup{setupFake: setupFake{m}}
			h := NewHandler(&fakeCoordinator{}, HandlerConfig{CorePort: func() int { return 8000 }, NetworkSetup: setup, ServerIDFile: serverID}).(*handler)
			if tc.activation {
				h.coord = nil
			}
			h.lan = wifitest.Stage(t, tc.routes,
				wifitest.Link{Name: "eth0", Flags: wifitest.Up, Physical: true, Addresses: []string{wired + "/24"}},
				wifitest.Link{Name: "wlan0", Flags: wifitest.Up, Physical: true, Wireless: true, Addresses: []string{wireless + "/24"}},
			).Host
			edit := func(r *http.Request) {
				if tc.addr != "" {
					*r = *r.WithContext(context.WithValue(r.Context(), http.LocalAddrContextKey, &net.TCPAddr{IP: net.ParseIP(tc.addr)}))
				}
				r.Header.Set("X-Forwarded-Host", wired)
				r.Header.Set("X-Kalinka-Setup-Client", "supervisor-dashboard")
				r.Header.Set("Origin", tc.origin)
			}
			if tc.origin == dashboard {
				res := serve(h, "GET", "/v1/setup", "", edit)
				if res.Code != 200 || strings.Contains(res.Body.String(), `"wifi_can_disable":true`) != (tc.status == 202) {
					t.Fatalf("unexpected availability: %d %s", res.Code, res.Body.String())
				}
			}
			res := serve(h, "POST", "/v1/setup", `{"v":1,"op":"disable_wifi"`+tc.body+`}`, edit)
			wantCalls := 0
			if tc.status == 202 {
				wantCalls = 1
			}
			if res.Code != tc.status || setup.calls != wantCalls {
				t.Fatalf("HTTP %d, calls %d: %s", res.Code, setup.calls, res.Body.String())
			}
		})
	}
}
