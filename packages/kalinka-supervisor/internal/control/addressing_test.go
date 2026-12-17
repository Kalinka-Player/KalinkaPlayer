package control

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"net/netip"
	"slices"
	"testing"

	"kalinka/supervisor/internal/addressing"
)

type fakeAddressing struct {
	report     addressing.Report
	begun      []addressing.IPv4
	beginErr   error
	applied    int
	reached    netip.Addr
	confirmed  addressing.Change
	confirmErr error
	// saves makes Begin save the settings at once, as it does for Ethernet with nothing up.
	saves bool
}

func (f *fakeAddressing) Report(context.Context) (addressing.Report, error) { return f.report, nil }

func (f *fakeAddressing) Begin(_ context.Context, iface string, s addressing.IPv4) (addressing.Change, error) {
	f.begun = append(f.begun, s)
	if f.beginErr != nil {
		return addressing.Change{}, f.beginErr
	}
	if f.saves {
		return addressing.Change{Interface: iface, Settings: s, State: addressing.Kept}, nil
	}
	return addressing.Change{Interface: iface, Settings: s, Token: "0123456789abcdef", State: addressing.Applying}, nil
}

func (f *fakeAddressing) Apply() { f.applied++ }

func (f *fakeAddressing) Confirm(_ context.Context, token string, reached netip.Addr) (addressing.Change, error) {
	f.reached = reached
	return f.confirmed, f.confirmErr
}

func addressed(f *fakeAddressing) testBox {
	return testBox{server: true, cards: pi(), addressing: f}
}

// at makes a request arrive at the box's own address.
func at(address string) func(*http.Request) {
	return func(r *http.Request) {
		local := net.TCPAddrFromAddrPort(netip.MustParseAddrPort(address))
		r.Host = local.String()
		r.Header.Set("Origin", "http://"+local.String())
		*r = *r.WithContext(context.WithValue(r.Context(), http.LocalAddrContextKey, net.Addr(local)))
	}
}

func TestAddressingIsOfferedWhereNetworkManagerRuns(t *testing.T) {
	without := newBoxHandler(t, &fakeCoordinator{}, testBox{server: true, cards: pi()})
	with := newBoxHandler(t, &fakeCoordinator{}, addressed(&fakeAddressing{}))
	for _, tc := range []struct {
		h       http.Handler
		offered bool
	}{{without, false}, {with, true}} {
		var info struct{ Actions []Action }
		_ = json.Unmarshal(serve(tc.h, http.MethodGet, "/info", "").Body.Bytes(), &info)
		if slices.Contains(info.Actions, SetIPv4) != tc.offered {
			t.Errorf("actions = %v; set_ipv4 offered should be %v", info.Actions, tc.offered)
		}
	}
	for _, path := range []string{"/v1/network", "/v1/actions/set_ipv4", "/v1/actions/confirm_ipv4"} {
		method := http.MethodPost
		if path == "/v1/network" {
			method = http.MethodGet
		}
		if status, code := detail(t, serve(without, method, path, `{"server_id":"`+testID+`"}`)); status != 404 || code != "not_found" {
			t.Errorf("%s without NetworkManager = %d %s", path, status, code)
		}
	}
}

func TestNetworkReportsInterfacesAndTheChange(t *testing.T) {
	f := &fakeAddressing{report: addressing.Report{
		Interfaces: []addressing.Interface{{Name: "eth0", Kind: addressing.Wired}},
		Change:     &addressing.Change{Interface: "eth0", State: addressing.Confirming, Token: "secret"},
	}}
	w := serve(newBoxHandler(t, &fakeCoordinator{}, addressed(f)), http.MethodGet, "/v1/network", "")
	var report struct {
		Interfaces []map[string]any
		Change     map[string]any
	}
	if err := json.Unmarshal(w.Body.Bytes(), &report); err != nil || w.Code != http.StatusOK {
		t.Fatalf("GET /v1/network = %d %s", w.Code, w.Body)
	}
	if report.Interfaces[0]["interface"] != "eth0" || report.Change["state"] != "confirming" {
		t.Fatalf("report = %+v", report)
	}
	if _, leaked := report.Change["token"]; leaked {
		t.Fatal("the report hands out the confirmation token")
	}
}

func TestSetIPv4(t *testing.T) {
	const fixed = `"interface":"eth0","method":"manual","address":"192.168.1.20","prefix":24,"gateway":"192.168.1.1","dns":["192.168.1.1","1.1.1.1"]`
	f := &fakeAddressing{}
	coord := &fakeCoordinator{}
	w := serve(newBoxHandler(t, coord, addressed(f)), http.MethodPost, "/v1/actions/set_ipv4", `{"server_id":"`+testID+`",`+fixed+`}`)
	var body map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != http.StatusAccepted {
		t.Fatalf("set_ipv4 = %d %s", w.Code, w.Body)
	}
	want := map[string]any{"action": "set_ipv4", "interface": "eth0", "method": "manual", "address": "192.168.1.20", "token": "0123456789abcdef", "confirm_within": float64(120)}
	for key, value := range want {
		if body[key] != value {
			t.Errorf("%s = %v; want %v", key, body[key], value)
		}
	}
	if w.Header().Get("Connection") != "close" {
		t.Error("the answer keeps a connection the change may cut")
	}
	if f.applied != 1 || len(coord.held) != 1 || coord.held[0].Action != SetIPv4 || coord.released != 1 {
		t.Fatalf("applied %d, held %v, released %d", f.applied, coord.held, coord.released)
	}
	got := f.begun[0]
	if got.Address != netip.MustParsePrefix("192.168.1.20/24") || got.Gateway != netip.MustParseAddr("192.168.1.1") || len(got.DNS) != 2 {
		t.Fatalf("began %+v", got)
	}

	w = serve(newBoxHandler(t, &fakeCoordinator{}, addressed(f)), http.MethodPost, "/v1/actions/set_ipv4", `{"server_id":"`+testID+`","interface":"wlan0","method":"auto"}`)
	_ = json.Unmarshal(w.Body.Bytes(), &body)
	if w.Code != http.StatusAccepted || body["address"] != nil || body["confirm_within"] != float64(180) || body["state"] != "applying" {
		t.Fatalf("automatic = %d %s", w.Code, w.Body)
	}
}

func TestSetIPv4OnAnUnpluggedEthernetIsSavedAtOnce(t *testing.T) {
	f := &fakeAddressing{saves: true}
	w := serve(newBoxHandler(t, &fakeCoordinator{}, addressed(f)), http.MethodPost, "/v1/actions/set_ipv4",
		`{"server_id":"`+testID+`","interface":"eth1","method":"manual","address":"192.168.1.20","prefix":24}`)
	var body map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != http.StatusAccepted {
		t.Fatalf("set_ipv4 = %d %s", w.Code, w.Body)
	}
	if body["state"] != "kept" || body["token"] != nil || body["confirm_within"] != float64(0) || body["address"] != "192.168.1.20" {
		t.Fatalf("answer = %v", body)
	}
	if f.applied != 0 {
		t.Fatal("a saved change was applied")
	}
}

func TestSetIPv4Refuses(t *testing.T) {
	id := `"server_id":"` + testID + `",`
	for _, tc := range []struct {
		name     string
		body     string
		coord    *fakeCoordinator
		beginErr error
		status   int
		code     string
	}{
		{"no interface", id + `"method":"auto"`, nil, nil, 400, "invalid_request"},
		{"no method", id + `"interface":"eth0"`, nil, nil, 400, "invalid_request"},
		{"another method", id + `"interface":"eth0","method":"shared"`, nil, nil, 400, "invalid_request"},
		{"an unknown field", id + `"interface":"eth0","method":"auto","netmask":"255.255.255.0"`, nil, nil, 400, "invalid_request"},
		{"someone else's streamer", `"server_id":"another","interface":"eth0","method":"auto"`, nil, nil, 409, "wrong_server"},
		{"an address without a prefix", id + `"interface":"eth0","method":"manual","address":"192.168.1.20"`, nil, nil, 422, "invalid_address"},
		{"a prefix without an address", id + `"interface":"eth0","method":"manual","prefix":24`, nil, nil, 422, "invalid_address"},
		{"a name for an address", id + `"interface":"eth0","method":"manual","address":"kalinka","prefix":24`, nil, nil, 422, "invalid_address"},
		{"a broadcast address", id + `"interface":"eth0","method":"manual","address":"192.168.1.255","prefix":24`, nil, nil, 422, "invalid_address"},
		{"a gateway elsewhere", id + `"interface":"eth0","method":"manual","address":"192.168.1.20","prefix":24,"gateway":"10.0.0.1"`, nil, nil, 422, "invalid_gateway"},
		{"a name server by name", id + `"interface":"eth0","method":"manual","address":"192.168.1.20","prefix":24,"dns":["dns.google"]`, nil, nil, 422, "invalid_dns"},
		{"an automatic address with a gateway", id + `"interface":"eth0","method":"auto","gateway":"192.168.1.1"`, nil, nil, 400, "invalid_request"},
		{"a busy streamer", id + `"interface":"eth0","method":"auto"`, &fakeCoordinator{refuse: refuse(CodeBusy)}, nil, 409, "busy"},
		{"an interface that is down", id + `"interface":"eth1","method":"auto"`, nil, addressing.ErrNoConnection, 409, "no_connection"},
		{"a change already open", id + `"interface":"eth0","method":"auto"`, nil, addressing.ErrBusy, 409, CodeNetworkChange},
		{"a record that cannot be written", id + `"interface":"eth0","method":"auto"`, nil, addressing.ErrJournalUnwritten, 503, "network_unavailable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			coord := tc.coord
			if coord == nil {
				coord = &fakeCoordinator{}
			}
			f := &fakeAddressing{beginErr: tc.beginErr}
			w := serve(newBoxHandler(t, coord, addressed(f)), http.MethodPost, "/v1/actions/set_ipv4", "{"+tc.body+"}")
			if status, code := detail(t, w); status != tc.status || code != tc.code {
				t.Fatalf("set_ipv4 = %d %s; want %d %s", status, code, tc.status, tc.code)
			}
			if f.applied != 0 {
				t.Fatal("a refused change was applied")
			}
			if len(coord.held) != coord.released && coord.refuse == nil {
				t.Fatalf("held %d, released %d", len(coord.held), coord.released)
			}
		})
	}
	w := serve(newBoxHandler(t, &fakeCoordinator{}, addressed(&fakeAddressing{})), http.MethodPost, "/v1/actions/set_ipv4", `{}`,
		func(r *http.Request) { r.Header.Set("Content-Type", "text/plain") })
	if status, code := detail(t, w); status != 415 || code != "unsupported_media_type" {
		t.Fatalf("a text body = %d %s", status, code)
	}
}

func TestConfirmIPv4(t *testing.T) {
	body := `{"server_id":"` + testID + `","token":"0123456789abcdef"}`
	f := &fakeAddressing{confirmed: addressing.Change{Interface: "eth0", State: addressing.Kept, Settings: manual("192.168.1.20/24")}}
	w := serve(newBoxHandler(t, &fakeCoordinator{}, addressed(f)), http.MethodPost, "/v1/actions/confirm_ipv4", body, at("192.168.1.20:8001"))
	var answer map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil || w.Code != http.StatusAccepted || answer["address"] != "192.168.1.20" {
		t.Fatalf("confirm_ipv4 = %d %s", w.Code, w.Body)
	}
	if f.reached != netip.MustParseAddr("192.168.1.20") {
		t.Fatalf("reached = %v", f.reached)
	}

	for _, tc := range []struct {
		name string
		f    *fakeAddressing
		body string
		code string
	}{
		{"no token", &fakeAddressing{}, `{"server_id":"` + testID + `"}`, "invalid_request"},
		{"nothing to confirm", &fakeAddressing{confirmErr: addressing.ErrNotConfirmable}, body, "no_change"},
		{"the old address", &fakeAddressing{confirmErr: addressing.ErrWrongAddress}, body, "wrong_address"},
		{"not saved", &fakeAddressing{confirmed: addressing.Change{State: addressing.Reverted, Reason: addressing.NotSaved}}, body, "not_kept"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := serve(newBoxHandler(t, &fakeCoordinator{}, addressed(tc.f)), http.MethodPost, "/v1/actions/confirm_ipv4", tc.body, at("192.168.1.20:8001"))
			if _, code := detail(t, w); code != tc.code {
				t.Fatalf("confirm_ipv4 = %d %s; want %s", w.Code, w.Body, tc.code)
			}
		})
	}
}

func manual(address string) addressing.IPv4 {
	return addressing.IPv4{Method: addressing.Manual, Config: addressing.Config{Address: netip.MustParsePrefix(address)}}
}
