// Package wifi implements transactional networking without credential-bearing argv.
package wifi

import (
	"bytes"
	"cmp"
	"context"
	"crypto/rand"
	"fmt"
	"log/slog"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"

	"kalinka/supervisor/internal/addressing"
	"kalinka/supervisor/internal/protocol"
)

// RollbackTimeout leaves cancellation and polling headroom within the app's 75-second reset wait.
const RollbackTimeout = 55 * time.Second

// Backend owns recovery before setup and rollback before returning a join error.
type Backend interface {
	Address(context.Context) (string, error)
	Scan(context.Context, string) ([]protocol.Network, error)
	Join(context.Context, protocol.Command, func(byte)) (string, error)
	Recover(context.Context) error
	Close() error
	// OnCountrySet has the backend call set with each Wi-Fi country the radio accepts from it; call it before any scan or join.
	OnCountrySet(set func(country string))
}

var interfacePattern = regexp.MustCompile(`^[a-zA-Z0-9_.-]{1,15}$`)

func UUID() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		panic("random source unavailable")
	}
	b[6] = (b[6] & 15) | 64
	b[8] = (b[8] & 63) | 128
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[:4], b[4:6], b[6:8], b[8:10], b[10:])
}
func Pause(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

// Host is the box an address is looked up on. Root prefixes /proc and /sys,
// and Interfaces and Addrs stand in for the kernel's, so tests can stage a box.
type Host struct {
	Root       string
	Exclude    string
	Interfaces func() ([]net.Interface, error)
	Addrs      func(*net.Interface) ([]net.Addr, error)
}

// LANAddress is Host.Address on the running box.
func LANAddress(ctx context.Context, device string) (string, error) {
	return Host{Root: "/", Interfaces: net.Interfaces, Addrs: (*net.Interface).Addrs}.Address(ctx, device)
}

// Address returns the first global IPv4 address on a physical interface that
// is up with a link, or "": on device when one is named, otherwise on an
// interface carrying an IPv4 default route. A cable to an amplifier carries
// none, so it alone does not count the box online. When no such interface
// carries one (a LAN without a gateway, a VPN or another routing table holding
// it, an unreadable route table), Wi-Fi counts instead, being what setup repairs.
func (h Host) Address(_ context.Context, device string) (string, error) {
	interfaces, err := h.Interfaces()
	if err != nil {
		return "", protocol.Unavailable
	}
	var links []net.Interface
	for _, iface := range interfaces {
		if iface.Name != h.Exclude && (device == "" || iface.Name == device) && h.physicalLink(iface) {
			links = append(links, iface)
		}
	}
	if device == "" {
		links = h.phoneFacing(links)
	}
	for i := range links {
		addresses, err := h.Addrs(&links[i])
		if err != nil {
			continue
		}
		for _, address := range addresses {
			ip, _, err := net.ParseCIDR(address.String())
			if err == nil && ip.To4() != nil && ip.IsGlobalUnicast() {
				return ip.String(), nil
			}
		}
	}
	return "", nil
}

// WiredAddress requires a real, connected Ethernet interface with a default route.
func (h Host) WiredAddress(ip net.IP) bool {
	if ip == nil || ip.IsLoopback() {
		return false
	}
	interfaces, err := h.Interfaces()
	if err != nil {
		return false
	}
	routed := h.defaultRouted()
	for _, iface := range interfaces {
		if !routed[iface.Name] || !h.physicalLink(iface) || h.sysfs(iface.Name, "phy80211") || h.sysfs(iface.Name, "wireless") {
			continue
		}
		addrs, err := h.Addrs(&iface)
		if err != nil {
			continue
		}
		for _, addr := range addrs {
			if n, ok := addr.(*net.IPNet); ok && n.IP.Equal(ip) {
				return true
			}
		}
	}
	return false
}

func (h Host) physicalLink(iface net.Interface) bool {
	if iface.Flags&net.FlagUp == 0 || iface.Flags&net.FlagRunning == 0 || iface.Flags&net.FlagLoopback != 0 {
		return false
	}
	return h.sysfs(iface.Name, "device")
}
func (h Host) sysfs(iface, entry string) bool {
	_, err := os.Stat(filepath.Join(h.Root, "sys/class/net", iface, entry))
	return err == nil
}

// phoneFacing keeps the links carrying an IPv4 default route, or the wireless
// ones when none does.
func (h Host) phoneFacing(links []net.Interface) []net.Interface {
	routed := h.defaultRouted()
	var picked, wireless []net.Interface
	for _, link := range links {
		if routed[link.Name] {
			picked = append(picked, link)
		} else if h.sysfs(link.Name, "phy80211") {
			wireless = append(wireless, link)
		}
	}
	if len(picked) == 0 {
		return wireless
	}
	return picked
}

// defaultRouted names the interfaces that /proc/net/route gives an IPv4 default route.
// Its Flags column is no filter: the kernel sets RTF_UP on every route it lists there.
func (h Host) defaultRouted() map[string]bool {
	routed := map[string]bool{}
	table, err := os.ReadFile(filepath.Join(h.Root, "proc/net/route"))
	if err != nil {
		return routed
	}
	for _, line := range strings.Split(string(table), "\n") {
		if f := strings.Fields(line); len(f) >= 8 && f[1] == "00000000" && f[7] == "00000000" {
			routed[f[0]] = true
		}
	}
	return routed
}
func strongest(networks []protocol.Network) []protocol.Network {
	found := map[string]protocol.Network{}
	for _, n := range networks {
		if !protocol.ValidSSID(n.SSID) {
			continue
		}
		key := n.SSID + "\x00" + n.Security
		if old, ok := found[key]; !ok || n.Signal > old.Signal {
			found[key] = n
		}
	}
	result := make([]protocol.Network, 0, len(found))
	for _, n := range found {
		result = append(result, n)
	}
	sort.Slice(result, func(i, j int) bool {
		if result[i].Signal != result[j].Signal {
			return result[i].Signal > result[j].Signal
		}
		return result[i].SSID < result[j].SSID
	})
	return result[:min(len(result), 30)]
}

// Runner is injectable for recorder tests. Inputs must never contain credentials.
type Runner func(context.Context, time.Duration, string, ...string) (string, error)
type limitedBuffer struct{ bytes.Buffer }

func (b *limitedBuffer) Write(p []byte) (int, error) {
	if b.Len()+len(p) > 1024*1024 {
		return 0, protocol.Unavailable
	}
	return b.Buffer.Write(p)
}
func Run(parent context.Context, timeout time.Duration, name string, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(parent, timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error {
		if cmd.Process == nil {
			return nil
		}
		return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	}
	cmd.WaitDelay = time.Second
	var out limitedBuffer
	cmd.Stdout = &out
	if cmd.Run() != nil {
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		return "", protocol.Unavailable
	}
	return out.String(), nil
}

// DryRun exercises the same BLE service without changing host networking.
// Its radio accepts every country a scan or join names.
type DryRun struct {
	Result, IP string
	Delay      time.Duration
	countryHook
}

func (d *DryRun) Address(ctx context.Context) (string, error) {
	if d.IP != "" {
		return d.IP, nil
	}
	return LANAddress(ctx, "")
}
func (d *DryRun) Recover(context.Context) error { return nil }
func (d *DryRun) Close() error                  { return nil }
func (d *DryRun) Scan(ctx context.Context, country string) ([]protocol.Network, error) {
	if country != "" {
		d.countrySet(country)
	}
	if err := Pause(ctx, d.Delay); err != nil {
		return nil, err
	}
	return []protocol.Network{{SSID: "Test network", Signal: -42, Security: "wpa2"}, {SSID: "Test mixed WPA2-WPA3", Signal: -61, Security: "wpa2"}, {SSID: "Test WPA3 only", Signal: -68, Security: "unsupported"}, {SSID: "Test open network", Signal: -74, Security: "open"}}, nil
}
func (d *DryRun) Join(ctx context.Context, c protocol.Command, progress func(byte)) (string, error) {
	slog.Info("Simulated Wi-Fi join", "ssid", c.SSID, "country", c.Country, "method", cmp.Or(c.IPv4.Method, addressing.Auto), "address", c.IPv4.Address)
	d.countrySet(c.Country)
	for _, s := range []byte{protocol.Authenticating, protocol.GettingAddress, protocol.Saving} {
		progress(s)
		if err := Pause(ctx, d.Delay); err != nil {
			return "", err
		}
	}
	if d.Result != "" && d.Result != "joined" {
		return "", protocol.Error(d.Result)
	}
	address, err := d.Address(ctx)
	if err != nil {
		return "", err
	}
	if address == "" {
		address = "192.0.2.1"
	}
	return address, nil
}

// EnableRadio in test mode never changes the host.
func (d *DryRun) EnableRadio(context.Context) error { return nil }
