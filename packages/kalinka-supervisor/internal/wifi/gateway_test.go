package wifi

import (
	"net/netip"
	"testing"
)

func TestResolvedReadsTheNeighbourTable(t *testing.T) {
	const table = `IP address       HW type     Flags       HW address            Mask     Device
192.168.1.1      0x1         0x2         aa:bb:cc:dd:ee:ff     *        wlan0
192.168.1.2      0x1         0x0         00:00:00:00:00:00     *        wlan0
192.168.1.3      0x1         0x2         aa:bb:cc:dd:ee:00     *        eth0
192.168.1.4      0x1         0x6         aa:bb:cc:dd:ee:01     *        wlan0
`
	for ip, want := range map[string]bool{
		"192.168.1.1": true, "192.168.1.2": false, "192.168.1.3": false, "192.168.1.4": true, "192.168.1.9": false,
	} {
		if got := resolved(table, "wlan0", netip.MustParseAddr(ip)); got != want {
			t.Errorf("resolved(%s) = %v, want %v", ip, got, want)
		}
	}
}
