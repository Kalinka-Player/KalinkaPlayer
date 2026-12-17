package control

import (
	"context"
	"errors"
	"mime"
	"net/http"

	"kalinka/supervisor/internal/addressing"
)

// SavedNetworks is the Wi-Fi networks the box can join again without a password.
type SavedNetworks interface {
	SavedNetworks(context.Context) ([]addressing.SavedNetwork, error)
	Forget(ctx context.Context, ssid string) error
}

type forgetBody struct {
	identity
	SSID *string `json:"ssid"`
}

func (h *handler) savedNetworks(w http.ResponseWriter, r *http.Request) string {
	networks, err := h.cfg.SavedNetworks.SavedNetworks(r.Context())
	if err != nil {
		return fail(w, "network_unavailable")
	}
	reply(w, http.StatusOK, map[string]any{"networks": networks}, false)
	return ""
}

func (h *handler) forgetNetwork(w http.ResponseWriter, r *http.Request) string {
	if media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil || media != "application/json" {
		return fail(w, "unsupported_media_type")
	}
	var body forgetBody
	if !decode(w, r, &body) || body.SSID == nil {
		return fail(w, "invalid_request")
	}
	if !h.identified(body.identity) {
		return fail(w, "wrong_server")
	}
	// Not the request's context: a client hanging up must not leave a network half forgotten.
	forgetting, stop := context.WithTimeout(context.Background(), addressingTimeout)
	defer stop()
	release, err := h.coord.Hold(forgetting, Request{Action: ForgetNetwork})
	if err != nil {
		return refusal(w, err)
	}
	defer release()
	switch err := h.cfg.SavedNetworks.Forget(forgetting, *body.SSID); {
	case errors.Is(err, addressing.ErrInUse):
		return fail(w, "network_in_use")
	case errors.Is(err, addressing.ErrUnknownNetwork):
		return fail(w, "unknown_network")
	case err != nil:
		return fail(w, "network_unavailable")
	}
	reply(w, http.StatusAccepted, map[string]any{"action": ForgetNetwork, "ssid": *body.SSID}, false)
	return accepted
}
