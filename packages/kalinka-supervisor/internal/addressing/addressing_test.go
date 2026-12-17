package addressing

import (
	"encoding/json"
	"errors"
	"net/netip"
	"testing"
)

func manual(address, gateway string, dns ...string) IPv4 {
	s := IPv4{Method: Manual}
	if address != "" {
		s.Address = netip.MustParsePrefix(address)
	}
	if gateway != "" {
		s.Gateway = netip.MustParseAddr(gateway)
	}
	for _, server := range dns {
		s.DNS = append(s.DNS, netip.MustParseAddr(server))
	}
	return s
}

func TestValidate(t *testing.T) {
	for _, tc := range []struct {
		name string
		s    IPv4
		want error
	}{
		{"automatic", IPv4{Method: Auto}, nil},
		{"automatic with an address", IPv4{Method: Auto, Config: manual("192.168.1.20/24", "").Config}, ErrMethod},
		{"automatic with a name server", IPv4{Method: Auto, Config: Config{DNS: []netip.Addr{netip.MustParseAddr("1.1.1.1")}}}, ErrMethod},
		{"no method", IPv4{}, ErrMethod},
		{"another method", IPv4{Method: "shared"}, ErrMethod},
		{"a home network", manual("192.168.1.20/24", "192.168.1.1", "192.168.1.1", "1.1.1.1"), nil},
		{"no gateway or name servers", manual("10.0.0.5/8", ""), nil},
		{"a /30", manual("192.168.1.1/30", "192.168.1.2"), nil},
		{"no address", manual("", "192.168.1.1"), ErrAddress},
		{"an IPv6 address", manual("fd00::20/64", ""), ErrAddress},
		{"a /31", manual("192.168.1.0/31", ""), ErrAddress},
		{"a /7", manual("10.0.0.5/7", ""), ErrAddress},
		{"the network's own address", manual("192.168.1.0/24", ""), ErrAddress},
		{"the broadcast address", manual("192.168.1.255/24", ""), ErrAddress},
		{"loopback", manual("127.0.0.2/8", ""), ErrAddress},
		{"link-local", manual("169.254.10.10/16", ""), ErrAddress},
		{"multicast", manual("224.0.0.5/24", ""), ErrAddress},
		{"reserved", manual("240.0.0.5/24", ""), ErrAddress},
		{"this network", manual("0.1.2.3/8", ""), ErrAddress},
		{"a gateway elsewhere", manual("192.168.1.20/24", "192.168.2.1"), ErrGateway},
		{"the address as its own gateway", manual("192.168.1.20/24", "192.168.1.20"), ErrGateway},
		{"the broadcast address as gateway", manual("192.168.1.20/24", "192.168.1.255"), ErrGateway},
		{"four name servers", manual("192.168.1.20/24", "", "1.1.1.1", "8.8.8.8", "9.9.9.9", "1.0.0.1"), ErrDNS},
		{"a name server twice", manual("192.168.1.20/24", "", "1.1.1.1", "1.1.1.1"), ErrDNS},
		{"a multicast name server", manual("192.168.1.20/24", "", "224.0.0.251"), ErrDNS},
		{"an IPv6 name server", manual("192.168.1.20/24", "", "2606:4700::1111"), ErrDNS},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := tc.s.Validate(); !errors.Is(err, tc.want) {
				t.Fatalf("Validate() = %v; want %v", err, tc.want)
			}
		})
	}
}

func TestJSONShape(t *testing.T) {
	for _, tc := range []struct {
		v    any
		want string
	}{
		{manual("192.168.1.20/24", "192.168.1.1", "192.168.1.1"), `{"method":"manual","address":"192.168.1.20","prefix":24,"gateway":"192.168.1.1","dns":["192.168.1.1"]}`},
		{IPv4{Method: Auto}, `{"method":"auto","address":null,"prefix":null,"gateway":null,"dns":[]}`},
		{Config{}, `{"address":null,"prefix":null,"gateway":null,"dns":[]}`},
		{Change{Interface: "eth0", State: Reverted, Reason: NotConfirmed, Token: "secret", Settings: manual("192.168.1.20/24", "")},
			`{"state":"reverted","interface":"eth0","method":"manual","address":"192.168.1.20","remaining_seconds":null,"reason":"not_confirmed"}`},
		{Change{Interface: "wlan0", State: Kept, Settings: IPv4{Method: Auto}, Leased: netip.MustParseAddr("192.168.1.57")},
			`{"state":"kept","interface":"wlan0","method":"auto","address":"192.168.1.57","remaining_seconds":null,"reason":null}`},
		{Change{Interface: "eth0", State: Reverting, Reason: Interrupted},
			`{"state":"reverting","interface":"eth0","method":null,"address":null,"remaining_seconds":null,"reason":"interrupted"}`},
	} {
		b, err := json.Marshal(tc.v)
		if err != nil || string(b) != tc.want {
			t.Errorf("json = %s, %v; want %s", b, err, tc.want)
		}
	}
}
