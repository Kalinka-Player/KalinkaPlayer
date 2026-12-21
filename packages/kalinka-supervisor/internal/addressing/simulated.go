package addressing

import (
	"context"
	"log/slog"
	"net/netip"
	"slices"
	"sync"
)

// NewSimulated changes a pretend box with one Ethernet and one Wi-Fi
// connection and never the network. Having moved to no new address, it
// accepts a confirmation from wherever it arrives.
func NewSimulated(state string) *Changes {
	lease := func(address, gateway string) Config {
		return Config{Address: netip.MustParsePrefix(address), Gateway: netip.MustParseAddr(gateway), DNS: []netip.Addr{netip.MustParseAddr(gateway)}}
	}
	network := &simulated{leases: map[string]Config{
		"eth0":  lease("192.168.1.23/24", "192.168.1.1"),
		"wlan0": lease("192.168.1.24/24", "192.168.1.1"),
	}}
	network.interfaces = []Interface{
		{Name: "eth0", Kind: Wired, Connected: true, Cable: true, Connection: &Connection{Name: "Wired connection 1", Saved: IPv4{Method: Auto}, Current: network.leases["eth0"]}},
		{Name: "wlan0", Kind: WiFi, Connected: true, Connection: &Connection{Name: "Kalinka setup 1a2b3c4d", SSID: "Home", Saved: IPv4{Method: Auto}, Current: network.leases["wlan0"]}},
	}
	changes := New(network, state, nil)
	changes.anywhere = true
	return changes
}

type simulated struct {
	mu         sync.Mutex
	interfaces []Interface
	leases     map[string]Config
}

func (s *simulated) Interfaces(context.Context) ([]Interface, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	result := make([]Interface, len(s.interfaces))
	for i, iface := range s.interfaces {
		connection := *iface.Connection
		result[i] = iface
		result[i].Connection = &connection
	}
	return result, nil
}

func (s *simulated) connection(iface string) *Connection {
	for _, candidate := range s.interfaces {
		if candidate.Name == iface {
			return candidate.Connection
		}
	}
	return nil
}

// running is what an interface holds with ipv4 applied.
func (s *simulated) running(iface string, ipv4 IPv4) Config {
	if ipv4.Method == Auto {
		return s.leases[iface]
	}
	return ipv4.Config
}

func (s *simulated) Try(_ context.Context, iface string, ipv4 IPv4, _ netip.Prefix) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	slog.Info("Simulated IPv4 change", "interface", iface, "method", ipv4.Method, "address", ipv4.Address)
	s.connection(iface).Current = s.running(iface, ipv4)
	return iface, nil
}

func (s *simulated) Keep(_ context.Context, profile string, ipv4 IPv4) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.connection(profile).Saved = ipv4
	return nil
}

func (s *simulated) Restore(_ context.Context, iface string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	connection := s.connection(iface)
	connection.Current = s.running(iface, connection.Saved)
	return nil
}

func (s *simulated) Save(_ context.Context, iface string, ipv4 IPv4) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.connection(iface).Saved = ipv4
	return nil
}

// NewSimulatedSaved is a pretend list of saved Wi-Fi networks, which forgets
// only in memory.
func NewSimulatedSaved() Saved {
	return &simulatedSaved{networks: []SavedNetwork{{SSID: "Home", InUse: true}, {SSID: "Home 5G"}, {SSID: "Cafe"}}}
}

type simulatedSaved struct {
	mu       sync.Mutex
	networks []SavedNetwork
}

func (s *simulatedSaved) SavedNetworks(context.Context) ([]SavedNetwork, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.networks), nil
}

func (s *simulatedSaved) Forget(_ context.Context, ssid string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	i := slices.IndexFunc(s.networks, func(n SavedNetwork) bool { return n.SSID == ssid })
	switch {
	case i < 0:
		return ErrUnknownNetwork
	case s.networks[i].InUse:
		return ErrInUse
	}
	s.networks = slices.Delete(s.networks, i, i+1)
	return nil
}

func (s *simulated) Leased(_ context.Context, iface string) (netip.Addr, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if lease := s.leases[iface]; s.connection(iface).Current.Address == lease.Address {
		return lease.Address.Addr(), nil
	}
	return netip.Addr{}, nil
}
