package control

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"reflect"
	"slices"
	"testing"

	"kalinka/supervisor/internal/addressing"
)

type fakeSaved struct {
	networks  []addressing.SavedNetwork
	listErr   error
	forgotten []string
	forgetErr error
}

func (f *fakeSaved) SavedNetworks(context.Context) ([]addressing.SavedNetwork, error) {
	return f.networks, f.listErr
}

func (f *fakeSaved) Forget(_ context.Context, ssid string) error {
	f.forgotten = append(f.forgotten, ssid)
	return f.forgetErr
}

func remembering(f *fakeSaved) testBox {
	return testBox{server: true, cards: pi(), saved: f}
}

func TestSavedNetworksAreListed(t *testing.T) {
	f := &fakeSaved{networks: []addressing.SavedNetwork{{SSID: "Home", InUse: true}, {SSID: "Cafe"}}}
	w := serve(newBoxHandler(t, &fakeCoordinator{}, remembering(f)), http.MethodGet, "/v1/saved_networks", "")
	var body struct{ Networks []addressing.SavedNetwork }
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != http.StatusOK || !reflect.DeepEqual(body.Networks, f.networks) {
		t.Fatalf("saved_networks = %d %s", w.Code, w.Body)
	}
	f.listErr = errors.New("no reply")
	if status, code := detail(t, serve(newBoxHandler(t, &fakeCoordinator{}, remembering(f)), http.MethodGet, "/v1/saved_networks", "")); status != 503 || code != "network_unavailable" {
		t.Fatalf("without NetworkManager = %d %s", status, code)
	}

	without := newBoxHandler(t, &fakeCoordinator{}, testBox{server: true, cards: pi()})
	var info struct{ Actions []Action }
	_ = json.Unmarshal(serve(without, http.MethodGet, "/info", "").Body.Bytes(), &info)
	if slices.Contains(info.Actions, ForgetNetwork) {
		t.Fatalf("actions = %v without saved networks", info.Actions)
	}
	if status, _ := detail(t, serve(without, http.MethodGet, "/v1/saved_networks", "")); status != 404 {
		t.Fatalf("saved_networks without NetworkManager = %d", status)
	}
}

func TestForgetNetwork(t *testing.T) {
	f := &fakeSaved{}
	coord := &fakeCoordinator{}
	w := serve(newBoxHandler(t, coord, remembering(f)), http.MethodPost, "/v1/actions/forget_network", `{"server_id":"`+testID+`","ssid":"Cafe"}`)
	if w.Code != http.StatusAccepted || !slices.Equal(f.forgotten, []string{"Cafe"}) {
		t.Fatalf("forget_network = %d %s, forgot %v", w.Code, w.Body, f.forgotten)
	}
	if len(coord.held) != 1 || coord.held[0].Action != ForgetNetwork || coord.released != 1 {
		t.Fatalf("held %v, released %d", coord.held, coord.released)
	}

	id := `"server_id":"` + testID + `",`
	for _, tc := range []struct {
		name   string
		body   string
		coord  *fakeCoordinator
		err    error
		status int
		code   string
	}{
		{"no network", `"server_id":"` + testID + `"`, nil, nil, 400, "invalid_request"},
		{"someone else's streamer", `"server_id":"another","ssid":"Cafe"`, nil, nil, 409, "wrong_server"},
		{"the network in use", id + `"ssid":"Home"`, nil, addressing.ErrInUse, 409, "network_in_use"},
		{"a network never saved", id + `"ssid":"Elsewhere"`, nil, addressing.ErrUnknownNetwork, 404, "unknown_network"},
		{"no NetworkManager", id + `"ssid":"Cafe"`, nil, errors.New("no reply"), 503, "network_unavailable"},
		{"a network change", id + `"ssid":"Cafe"`, &fakeCoordinator{refuse: refuse(CodeNetworkChange)}, nil, 409, CodeNetworkChange},
	} {
		t.Run(tc.name, func(t *testing.T) {
			coord := tc.coord
			if coord == nil {
				coord = &fakeCoordinator{}
			}
			f := &fakeSaved{forgetErr: tc.err}
			w := serve(newBoxHandler(t, coord, remembering(f)), http.MethodPost, "/v1/actions/forget_network", "{"+tc.body+"}")
			if status, code := detail(t, w); status != tc.status || code != tc.code {
				t.Fatalf("forget_network = %d %s; want %d %s", status, code, tc.status, tc.code)
			}
		})
	}
}
