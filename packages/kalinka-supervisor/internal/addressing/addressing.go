// Package addressing gives the box's Ethernet and Wi-Fi connections a fixed
// IPv4 address, or hands them back to DHCP, and keeps the list of Wi-Fi
// networks the box has saved. A change runs on the live connection only until
// a client reaches the box at its new address; only then is it saved, and
// anything else puts the saved settings back. Ethernet with nothing up has
// nothing to lose, so its change is saved at once.
package addressing

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"net/netip"
	"slices"
)

const (
	// Auto takes the address, gateway and name servers from DHCP.
	Auto = "auto"
	// Manual fixes them.
	Manual = "manual"
)

// MaxDNS is as many name servers as the system's resolver reads.
const MaxDNS = 3

var (
	ErrMethod  = errors.New("method is neither auto nor manual, or auto with fixed parts")
	ErrAddress = errors.New("not a host address on a network of /8 to /30")
	ErrGateway = errors.New("gateway is not another host on the address's network")
	ErrDNS     = errors.New("name servers are not up to three distinct host addresses")
)

var (
	thisNetwork = netip.MustParsePrefix("0.0.0.0/8")
	reserved    = netip.MustParsePrefix("240.0.0.0/4")
)

// Config is an IPv4 address with its network's gateway and name servers; a
// zero Address or Gateway is none.
type Config struct {
	Address netip.Prefix
	Gateway netip.Addr
	DNS     []netip.Addr
}

// IPv4 is how a connection gets its Config: from DHCP with Method Auto, as
// given with Method Manual.
type IPv4 struct {
	Method string
	Config
}

// Validate refuses what a client may not ask for: an automatic address with
// fixed parts, or a fixed one that is no host on its own network, a gateway
// off that network, or name servers that are no hosts.
func (s IPv4) Validate() error {
	switch s.Method {
	case Auto:
		if s.Address.IsValid() || s.Gateway.IsValid() || len(s.DNS) > 0 {
			return ErrMethod
		}
		return nil
	case Manual:
	default:
		return ErrMethod
	}
	network := s.Address.Masked()
	if !s.Address.IsValid() || s.Address.Bits() < 8 || s.Address.Bits() > 30 || !hostOn(network, s.Address.Addr()) {
		return ErrAddress
	}
	if s.Gateway.IsValid() && (s.Gateway == s.Address.Addr() || !hostOn(network, s.Gateway)) {
		return ErrGateway
	}
	if len(s.DNS) > MaxDNS {
		return ErrDNS
	}
	for i, server := range s.DNS {
		if !host(server) || slices.Contains(s.DNS[:i], server) {
			return ErrDNS
		}
	}
	return nil
}

// host reports whether a can be a machine's own IPv4 address anywhere.
func host(a netip.Addr) bool {
	return a.Is4() && a.IsGlobalUnicast() && !thisNetwork.Contains(a) && !reserved.Contains(a)
}

// hostOn reports whether a is a host on network: inside it, and neither its
// network nor its broadcast address.
func hostOn(network netip.Prefix, a netip.Addr) bool {
	if !host(a) || !network.Contains(a) {
		return false
	}
	hostBits := uint32(1)<<(32-network.Bits()) - 1
	part := binary.BigEndian.Uint32(a.AsSlice()) & hostBits
	return part != 0 && part != hostBits
}

type configJSON struct {
	Address *string  `json:"address"`
	Prefix  *int     `json:"prefix"`
	Gateway *string  `json:"gateway"`
	DNS     []string `json:"dns"`
}

func (c Config) wire() configJSON {
	out := configJSON{DNS: []string{}}
	if c.Address.IsValid() {
		address, bits := c.Address.Addr().String(), c.Address.Bits()
		out.Address, out.Prefix = &address, &bits
	}
	if c.Gateway.IsValid() {
		gateway := c.Gateway.String()
		out.Gateway = &gateway
	}
	for _, server := range c.DNS {
		out.DNS = append(out.DNS, server.String())
	}
	return out
}

// MarshalJSON writes the control API's shape, with null for an absent part.
func (c Config) MarshalJSON() ([]byte, error) { return json.Marshal(c.wire()) }

// MarshalJSON writes Config's shape with the method first.
func (s IPv4) MarshalJSON() ([]byte, error) {
	return json.Marshal(struct {
		Method string `json:"method"`
		configJSON
	}{s.Method, s.Config.wire()})
}

// Request is IPv4 settings as a client sends them, not yet checked.
type Request struct {
	Method  *string  `json:"method"`
	Address *string  `json:"address"`
	Prefix  *int     `json:"prefix"`
	Gateway *string  `json:"gateway"`
	DNS     []string `json:"dns"`
}

// Settings parses and validates r, with the error for the part that is wrong.
func (r Request) Settings() (IPv4, error) {
	var s IPv4
	if r.Method == nil {
		return s, ErrMethod
	}
	s.Method = *r.Method
	if r.Address != nil || r.Prefix != nil {
		if r.Address == nil || r.Prefix == nil {
			return s, ErrAddress
		}
		a, err := netip.ParseAddr(*r.Address)
		if err != nil {
			return s, ErrAddress
		}
		s.Address = netip.PrefixFrom(a, *r.Prefix)
	}
	if r.Gateway != nil {
		var err error
		if s.Gateway, err = netip.ParseAddr(*r.Gateway); err != nil {
			return s, ErrGateway
		}
	}
	for _, server := range r.DNS {
		a, err := netip.ParseAddr(server)
		if err != nil {
			return s, ErrDNS
		}
		s.DNS = append(s.DNS, a)
	}
	return s, s.Validate()
}

// Interface is one of the box's Ethernet or Wi-Fi interfaces, and the
// connection a change may act on: the one it has up, or for Ethernet with
// nothing up, the profile it would come up with. Connection is nil when there
// is none, or when what is up gets its address some other way.
type Interface struct {
	Name      string `json:"interface"`
	Kind      string `json:"kind"`
	Connected bool   `json:"connected"`
	// Cable is set for Ethernet with a cable in, even while it has no address.
	Cable      bool        `json:"cable,omitempty"`
	Connection *Connection `json:"connection"`
}

const (
	Wired = "wired"
	WiFi  = "wifi"
)

// Connection is the profile an interface runs on: the settings it is saved
// with, and the address the interface holds now, which differ while a change
// waits to be confirmed.
type Connection struct {
	Name    string `json:"name"`
	SSID    string `json:"ssid,omitempty"`
	Saved   IPv4   `json:"ipv4"`
	Current Config `json:"current"`
}
