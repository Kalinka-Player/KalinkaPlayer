package control

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"kalinka/supervisor/internal/coreconf"
	"kalinka/supervisor/internal/protocol"
	"kalinka/supervisor/internal/wifi"
)

type fakeHost struct {
	name      string
	supported bool
	err       error
	set       []string
}

func (h *fakeHost) Name() string    { return h.name }
func (h *fakeHost) Supported() bool { return h.supported }
func (h *fakeHost) Set(_ context.Context, name string) error {
	h.set = append(h.set, name)
	return h.err
}

type fakeServerName struct {
	name     string
	answers  bool
	err      error
	renamed  []string
	finished []bool
}

func (n *fakeServerName) Name(context.Context) (string, bool) { return n.name, n.answers }
func (n *fakeServerName) SetName(ctx context.Context, name string) error {
	n.renamed = append(n.renamed, name)
	n.finished = append(n.finished, ctx.Err() == nil)
	return n.err
}

func setupStatusOf(t *testing.T, h http.Handler) map[string]any {
	t.Helper()
	w := serve(h, http.MethodGet, "/v1/setup", "")
	var status map[string]any
	if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &status) != nil {
		t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
	}
	return status
}

func TestSetupStatusSaysWhatTheBoxIsCalled(t *testing.T) {
	for _, tc := range []struct {
		name   string
		host   *fakeHost
		server *fakeServerName
		want   map[string]any
		absent []string
	}{
		{"both names", &fakeHost{name: "livingroom", supported: true}, &fakeServerName{name: "Living Room", answers: true},
			map[string]any{"host_name": "livingroom", "host_name_editable": true, "server_name": "Living Room"}, nil},
		{"no hostnamed", &fakeHost{name: "kalinka"}, &fakeServerName{answers: false},
			map[string]any{"host_name": "kalinka", "host_name_editable": false}, []string{"server_name"}},
		{"unreadable host name", &fakeHost{supported: true}, &fakeServerName{name: "Kitchen", answers: true},
			map[string]any{"server_name": "Kitchen"}, []string{"host_name", "host_name_editable"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, HostName: tc.host, ServerName: tc.server})
			status := setupStatusOf(t, h)
			for key, want := range tc.want {
				if status[key] != want {
					t.Errorf("%s = %#v; want %#v", key, status[key], want)
				}
			}
			for _, key := range tc.absent {
				if _, ok := status[key]; ok {
					t.Errorf("%s reported: %#v", key, status[key])
				}
			}
		})
	}
}

func rename(h http.Handler, body string, edits ...func(*http.Request)) *httptest.ResponseRecorder {
	return serve(h, http.MethodPost, "/v1/setup", body, append([]func(*http.Request){func(r *http.Request) {
		r.Header.Set("X-Kalinka-Setup-Client", "0123456789abcdef")
	}}, edits...)...)
}

func TestSetHostName(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		host       *fakeHost
		want       int
		set        []string
	}{
		{"renamed", `{"v":1,"op":"set_host_name","name":"livingroom"}`, &fakeHost{supported: true}, 200, []string{"livingroom"}},
		{"not a host name", `{"v":1,"op":"set_host_name","name":"living room"}`, &fakeHost{supported: true}, 400, nil},
		{"no name", `{"v":1,"op":"set_host_name"}`, &fakeHost{supported: true}, 400, nil},
		{"no hostnamed", `{"v":1,"op":"set_host_name","name":"livingroom"}`, &fakeHost{}, 503, nil},
		{"hostnamed refused", `{"v":1,"op":"set_host_name","name":"livingroom"}`, &fakeHost{supported: true, err: errors.New("refused")}, 503, []string{"livingroom"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, HostName: tc.host})
			w := rename(h, tc.body)
			if w.Code != tc.want || strings.Join(tc.host.set, ",") != strings.Join(tc.set, ",") {
				t.Fatalf("HTTP %d, set %v: %s", w.Code, tc.host.set, w.Body.String())
			}
		})
	}
	h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }})
	if w := rename(h, `{"v":1,"op":"set_host_name","name":"livingroom"}`); w.Code != 503 {
		t.Fatalf("a box without renaming answered HTTP %d", w.Code)
	}
}

func TestSetServerName(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		want int
	}{
		{"renamed", nil, 200},
		{"refused", protocol.Invalid, 400},
		{"no Core", protocol.Unavailable, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := &fakeServerName{err: tc.err}
			h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, ServerName: server})
			w := rename(h, `{"v":1,"op":"set_server_name","name":"Living Room"}`)
			if w.Code != tc.want || len(server.renamed) != 1 || server.renamed[0] != "Living Room" {
				t.Fatalf("HTTP %d, renamed %v: %s", w.Code, server.renamed, w.Body.String())
			}
		})
	}
}

func TestARenameOutlivesItsClient(t *testing.T) {
	server := &fakeServerName{}
	h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, ServerName: server})
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	rename(h, `{"v":1,"op":"set_server_name","name":"Living Room"}`, func(r *http.Request) {
		*r = *r.WithContext(ctx)
	})
	if len(server.finished) != 1 || !server.finished[0] {
		t.Fatalf("a client that went away cancelled the rename: %v", server.finished)
	}
}

func TestRenamingKeepsTheSetupBoundaries(t *testing.T) {
	host := &fakeHost{supported: true}
	h := NewHandler(nil, HandlerConfig{CorePort: func() int { return 8000 }, HostName: host})
	for name, edit := range map[string]func(*http.Request){
		"external origin": func(r *http.Request) { r.Header.Set("Origin", "http://evil.example") },
		"form post":       func(r *http.Request) { r.Header.Set("Content-Type", "text/plain") },
		"no owner":        func(r *http.Request) { r.Header.Del("X-Kalinka-Setup-Client") },
	} {
		if w := rename(h, `{"v":1,"op":"set_host_name","name":"livingroom"}`, edit); w.Code < 400 {
			t.Errorf("%s: HTTP %d", name, w.Code)
		}
	}
	if len(host.set) != 0 {
		t.Fatalf("renamed across a boundary: %v", host.set)
	}
}

func TestTheHotspotCanRenameTheBox(t *testing.T) {
	host := &fakeHost{name: "kalinka", supported: true}
	server := &fakeServerName{name: "My Kalinka Service", answers: true}
	h := NewSetupHandler(HandlerConfig{CorePort: func() int { return 8000 }, HostName: host, ServerName: server}, t.TempDir())
	onHotspot := func(r *http.Request) { r.Host = wifi.APAddress; r.RemoteAddr = "192.168.4.20:50000" }
	w := serve(h, http.MethodGet, "/v1/setup", "", onHotspot)
	if !strings.Contains(w.Body.String(), `"host_name":"kalinka"`) || !strings.Contains(w.Body.String(), `"server_name":"My Kalinka Service"`) {
		t.Fatalf("the hotspot does not say the names: %s", w.Body.String())
	}
	for _, body := range []string{`{"v":1,"op":"set_host_name","name":"livingroom"}`, `{"v":1,"op":"set_server_name","name":"Living Room"}`} {
		if w := rename(h, body, onHotspot); w.Code != 200 {
			t.Fatalf("%s: HTTP %d %s", body, w.Code, w.Body.String())
		}
	}
	if len(host.set) != 1 || len(server.renamed) != 1 {
		t.Fatalf("set %v, renamed %v", host.set, server.renamed)
	}
}

// core serves handler as this box's Core, whose identity is box-1.
func core(t *testing.T, handler http.HandlerFunc) *CoreAPI {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	_, port, _ := net.SplitHostPort(server.Listener.Addr().String())
	n, _ := strconv.Atoi(port)
	api := NewCoreAPI(func() coreconf.Config {
		return coreconf.Config{Interface: coreconf.AllInterfaces, Port: n}
	}, func() string { return "box-1" })
	t.Cleanup(api.client.CloseIdleConnections)
	return api
}

func TestCoreServerNameReadsOnlyThisBoxsCore(t *testing.T) {
	long := strings.Repeat("Living Room ", 200)
	for _, tc := range []struct {
		name, body string
		status     int
		want       string
		ok         bool
	}{
		{"this box", `{"server_id":"box-1","name":"Kitchen"}`, 200, "Kitchen", true},
		{"a long name", `{"server_id":"box-1","name":"` + long + `"}`, 200, long, true},
		{"another box", `{"server_id":"box-2","name":"Kitchen"}`, 200, "", false},
		{"older Core", `{"detail":"Not Found"}`, 404, "", false},
		{"malformed", `{"server_id":"box-1","name":`, 200, "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			names := NewCoreServerName(core(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != "/server/name" {
					t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
				}
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			if got, ok := names.Name(context.Background()); got != tc.want || ok != tc.ok {
				t.Fatalf("Name = %q, %v", got, ok)
			}
		})
	}
}

func TestCoreServerNameSavesThroughCoresSettings(t *testing.T) {
	for _, tc := range []struct {
		name, identity string
		status         int
		want           error
		saved          bool
	}{
		{"saved", "box-1", 200, nil, true},
		{"refused", "box-1", 422, protocol.Invalid, true},
		{"failed", "box-1", 500, protocol.Unavailable, true},
		{"not this box's Core", "box-2", 200, protocol.Unavailable, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var saved map[string]any
			names := NewCoreServerName(core(t, func(w http.ResponseWriter, r *http.Request) {
				switch {
				case r.Method == http.MethodGet && r.URL.Path == "/server/name":
					_, _ = w.Write([]byte(`{"server_id":"` + tc.identity + `","name":"My Kalinka Service"}`))
				case r.Method == http.MethodPut && r.URL.Path == "/server/config":
					body, _ := io.ReadAll(r.Body)
					if json.Unmarshal(body, &saved) != nil || r.Header.Get("Content-Type") != "application/json" {
						t.Errorf("unreadable save: %s", body)
					}
					w.WriteHeader(tc.status)
				default:
					t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
				}
			}))
			if err := names.SetName(context.Background(), "Living Room"); err != tc.want {
				t.Fatalf("SetName = %v", err)
			}
			if !tc.saved {
				if saved != nil {
					t.Fatalf("saved to a Core that is not this box's: %v", saved)
				}
				return
			}
			changes, _ := saved["changes"].(map[string]any)
			if len(saved) != 1 || len(changes) != 1 || changes[serverNamePath] != "Living Room" {
				t.Fatalf("saved %v", saved)
			}
		})
	}
}

func TestCoreServerNameRefusesWhatCannotBeAName(t *testing.T) {
	asked := false
	names := NewCoreServerName(core(t, func(w http.ResponseWriter, r *http.Request) { asked = true }))
	for _, name := range []string{"", "   ", "Living\nRoom", "\xff"} {
		if err := names.SetName(context.Background(), name); err != protocol.Invalid {
			t.Errorf("SetName(%q) = %v", name, err)
		}
	}
	if asked {
		t.Fatal("Core was asked about a name refused here")
	}
}
