package control

import (
	"context"
	"errors"
	"math"
	"mime"
	"net"
	"net/http"
	"net/netip"
	"time"

	"kalinka/supervisor/internal/addressing"
)

// Addressing changes the IPv4 settings of the box's connections; addressing.Changes is the production one.
type Addressing interface {
	Report(context.Context) (addressing.Report, error)
	Begin(ctx context.Context, iface string, s addressing.IPv4) (addressing.Change, error)
	// Apply carries out the change Begin admitted, once its client has the answer.
	Apply()
	// Confirm keeps a fixed address once a client reached the box at it, and returns the change as it settled.
	Confirm(ctx context.Context, token string, reached netip.Addr) (addressing.Change, error)
}

const (
	// addressingTimeout covers reading the interfaces and recording a change before the answer.
	addressingTimeout = 15 * time.Second
	// confirmTimeout covers saving the profile, or restoring the saved one when saving fails.
	confirmTimeout = 40 * time.Second
)

type ipv4Body struct {
	identity
	Interface *string  `json:"interface"`
	Method    *string  `json:"method"`
	Address   *string  `json:"address"`
	Prefix    *int     `json:"prefix"`
	Gateway   *string  `json:"gateway"`
	DNS       []string `json:"dns"`
}

// settings parses the body's IPv4 settings, with addressing's error for the part that is wrong.
func (b ipv4Body) settings() (addressing.IPv4, error) {
	s := addressing.IPv4{Method: *b.Method}
	if b.Address != nil || b.Prefix != nil {
		if b.Address == nil || b.Prefix == nil {
			return s, addressing.ErrAddress
		}
		a, err := netip.ParseAddr(*b.Address)
		if err != nil {
			return s, addressing.ErrAddress
		}
		s.Address = netip.PrefixFrom(a, *b.Prefix)
	}
	if b.Gateway != nil {
		var err error
		if s.Gateway, err = netip.ParseAddr(*b.Gateway); err != nil {
			return s, addressing.ErrGateway
		}
	}
	for _, server := range b.DNS {
		a, err := netip.ParseAddr(server)
		if err != nil {
			return s, addressing.ErrDNS
		}
		s.DNS = append(s.DNS, a)
	}
	return s, s.Validate()
}

type confirmBody struct {
	identity
	Token *string `json:"token"`
}

func addressingCode(err error) string {
	switch {
	case errors.Is(err, addressing.ErrMethod):
		return "invalid_request"
	case errors.Is(err, addressing.ErrAddress):
		return "invalid_address"
	case errors.Is(err, addressing.ErrGateway):
		return "invalid_gateway"
	case errors.Is(err, addressing.ErrDNS):
		return "invalid_dns"
	case errors.Is(err, addressing.ErrNoConnection):
		return "no_connection"
	case errors.Is(err, addressing.ErrBusy):
		return CodeNetworkChange
	case errors.Is(err, addressing.ErrNotConfirmable):
		return "no_change"
	case errors.Is(err, addressing.ErrWrongAddress):
		return "wrong_address"
	}
	return "network_unavailable"
}

func (h *handler) network(w http.ResponseWriter, r *http.Request) string {
	report, err := h.cfg.Addressing.Report(r.Context())
	if err != nil {
		return fail(w, "network_unavailable")
	}
	reply(w, http.StatusOK, report, false)
	return ""
}

func (h *handler) setIPv4(w http.ResponseWriter, r *http.Request) string {
	if media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil || media != "application/json" {
		return fail(w, "unsupported_media_type")
	}
	var body ipv4Body
	if !decode(w, r, &body) || body.Interface == nil || body.Method == nil {
		return fail(w, "invalid_request")
	}
	if !h.identified(body.identity) {
		return fail(w, "wrong_server")
	}
	settings, err := body.settings()
	if err != nil {
		return fail(w, addressingCode(err))
	}
	// Not the request's context: a client hanging up must not abandon an admitted change midway.
	admitting, stop := context.WithTimeout(context.Background(), addressingTimeout)
	defer stop()
	release, err := h.coord.Hold(admitting, Request{Action: SetIPv4})
	if err != nil {
		return refusal(w, err)
	}
	defer release()
	change, err := h.cfg.Addressing.Begin(admitting, *body.Interface, settings)
	if err != nil {
		return fail(w, addressingCode(err))
	}
	within := addressing.Window
	var address, token any
	if settings.Method == addressing.Manual {
		address = settings.Address.Addr().String()
	} else {
		within += addressing.LeaseWait
	}
	saved := change.State == addressing.Kept
	if saved {
		within = 0
	} else {
		token = change.Token
	}
	// The change can take the address this answer leaves by, so it goes out first.
	reply(w, http.StatusAccepted, map[string]any{
		"action": SetIPv4, "interface": change.Interface, "method": settings.Method, "address": address,
		"state": change.State, "token": token, "confirm_within": int(math.Ceil(within.Seconds())),
	}, true)
	if !saved {
		h.cfg.Addressing.Apply()
	}
	return accepted
}

func (h *handler) confirmIPv4(w http.ResponseWriter, r *http.Request) string {
	if media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil || media != "application/json" {
		return fail(w, "unsupported_media_type")
	}
	var body confirmBody
	if !decode(w, r, &body) || body.Token == nil {
		return fail(w, "invalid_request")
	}
	if !h.identified(body.identity) {
		return fail(w, "wrong_server")
	}
	ctx, stop := context.WithTimeout(context.Background(), confirmTimeout)
	defer stop()
	change, err := h.cfg.Addressing.Confirm(ctx, *body.Token, localAddress(r))
	if err != nil {
		return fail(w, addressingCode(err))
	}
	if change.State != addressing.Kept {
		return fail(w, "not_kept")
	}
	reply(w, http.StatusAccepted, map[string]any{
		"action": "confirm_ipv4", "interface": change.Interface, "address": change.Target().String(),
	}, false)
	return accepted
}

// localAddress is the box's own address the request arrived at.
func localAddress(r *http.Request) netip.Addr {
	local, _ := r.Context().Value(http.LocalAddrContextKey).(net.Addr)
	if local == nil {
		return netip.Addr{}
	}
	at, err := netip.ParseAddrPort(local.String())
	if err != nil {
		return netip.Addr{}
	}
	return at.Addr().Unmap()
}
