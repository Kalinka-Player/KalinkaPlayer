package control

import (
	"context"
	"net/http"
	"reflect"
	"strings"
	"testing"

	"kalinka/supervisor/internal/soundcard"
)

func rendererRow(id, status, output string) string {
	return `{"renderer_id":"` + id + `","status":"` + status + `","output_device":` + output + `}`
}

func TestRendererOutput(t *testing.T) {
	const smsl = `{"card_id":"AUDIO","name":"SMSL USB AUDIO","present":false}`
	want := &OutputCard{ID: "AUDIO", Name: "SMSL USB AUDIO"}
	for _, tc := range []struct {
		name, renderer, rows string
		status               int
		want                 *OutputCard
	}{
		{"this box's renderer", "here", rendererRow("there", "connected", `{"card_id":"DAC","name":"Other","present":true}`) + "," + rendererRow("here", "connected", smsl), 200, want},
		{"only another box's", "here", rendererRow("there", "connected", smsl), 200, nil},
		{"offline", "here", rendererRow("here", "offline", smsl), 200, nil},
		{"names no card", "here", rendererRow("here", "connected", "null"), 200, nil},
		{"no renderer here", "", rendererRow("", "connected", smsl), 200, nil},
		{"Core failing", "here", rendererRow("here", "connected", smsl), 500, nil},
		{"malformed", "here", "{", 200, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			output := NewRendererOutput(core(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/renderer/list" {
					t.Errorf("asked for %s", r.URL.Path)
				}
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(`{"renderers":[` + tc.rows + `]}`))
			}), func() string { return tc.renderer })
			if got := output.Card(context.Background()); !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("got %+v, want %+v", got, tc.want)
			}
		})
	}
}

type fakeOutput struct{ card *OutputCard }

func (f fakeOutput) Card(context.Context) *OutputCard { return f.card }

// The card list on the box is newer than what the renderer last told Core.
func TestSoundcardReportSaysWhetherTheOutputIsThere(t *testing.T) {
	for _, plugged := range []bool{true, false} {
		cards := &fakeSoundcards{supported: true}
		if plugged {
			cards.usb = []soundcard.Active{{ID: "AUDIO", Name: "SMSL USB AUDIO", PCM: "hw:CARD=AUDIO,DEV=0"}}
		}
		h := newBoxHandler(t, &fakeCoordinator{}, testBox{server: true, cards: cards,
			output: fakeOutput{&OutputCard{ID: "AUDIO", Name: "SMSL USB AUDIO", Present: !plugged}}})
		body := serve(h, http.MethodGet, "/v1/soundcard", "").Body.String()
		want := `"output":{"card_id":"AUDIO","name":"SMSL USB AUDIO","present":false}`
		if plugged {
			want = strings.Replace(want, "false", "true", 1)
		}
		if !strings.Contains(body, want) {
			t.Fatalf("plugged %v: %s", plugged, body)
		}
	}
}

func TestAnOutputNamedByNumberIsReportedByItsID(t *testing.T) {
	h := newBoxHandler(t, &fakeCoordinator{}, testBox{server: true,
		cards:  &fakeSoundcards{supported: true, usb: []soundcard.Active{{ID: "AUDIO", Name: "SMSL USB AUDIO"}}},
		output: fakeOutput{&OutputCard{ID: "0", Name: "SMSL USB AUDIO", Present: true}}})
	body := serve(h, http.MethodGet, "/v1/soundcard", "").Body.String()
	if want := `"output":{"card_id":"AUDIO","name":"SMSL USB AUDIO","present":true}`; !strings.Contains(body, want) {
		t.Fatalf("report = %s", body)
	}
}
