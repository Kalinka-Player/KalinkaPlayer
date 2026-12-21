package wifi

import (
	"context"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// gatewayWait leaves room for a router slow to answer a client it has just let in.
const gatewayWait = 10 * time.Second

// GatewayAnswers reports whether gateway resolves to a machine on iface's own
// network, as any IPv4 router does whatever its firewall drops. It is true
// where the kernel's neighbour table cannot be read.
func GatewayAnswers(ctx context.Context, root, iface string, gateway netip.Addr) bool {
	ctx, cancel := context.WithTimeout(ctx, gatewayWait)
	defer cancel()
	for {
		askFor(ctx, iface, gateway)
		if err := Pause(ctx, 500*time.Millisecond); err != nil {
			return false
		}
		table, err := os.ReadFile(filepath.Join(root, "proc/net/arp"))
		if err != nil || resolved(string(table), iface, gateway) {
			return true
		}
	}
}

// askFor sends gateway a datagram out of iface, which has the kernel resolve
// it; whether that arrives is read from the neighbour table.
func askFor(ctx context.Context, iface string, gateway netip.Addr) {
	dialer := net.Dialer{Control: func(_, _ string, c syscall.RawConn) error {
		var bound error
		if err := c.Control(func(fd uintptr) {
			bound = syscall.SetsockoptString(int(fd), syscall.SOL_SOCKET, syscall.SO_BINDTODEVICE, iface)
		}); err != nil {
			return err
		}
		return bound
	}}
	const discard = 9
	conn, err := dialer.DialContext(ctx, "udp4", netip.AddrPortFrom(gateway, discard).String())
	if err != nil {
		return
	}
	defer conn.Close()
	_, _ = conn.Write([]byte{0})
}

// resolved reports whether table, in /proc/net/arp's format, has a hardware
// address for ip on iface.
func resolved(table, iface string, ip netip.Addr) bool {
	const complete = 0x2
	for _, line := range strings.Split(table, "\n") {
		f := strings.Fields(line)
		if len(f) != 6 || f[0] != ip.String() || f[5] != iface {
			continue
		}
		flags, err := strconv.ParseUint(f[2], 0, 32)
		return err == nil && flags&complete != 0
	}
	return false
}
