package wifi

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/godbus/dbus/v5"
	"kalinka/supervisor/internal/addressing"
	"kalinka/supervisor/internal/dbusx"
	"kalinka/supervisor/internal/protocol"
	"kalinka/supervisor/internal/rfkill"
)

const (
	nm           = "org.freedesktop.NetworkManager"
	nmRoot       = dbus.ObjectPath("/org/freedesktop/NetworkManager")
	nmSettings   = dbus.ObjectPath("/org/freedesktop/NetworkManager/Settings")
	nmDevice     = nm + ".Device"
	nmWireless   = nmDevice + ".Wireless"
	nmConnection = nm + ".Settings.Connection"
	// activeConnectionActivated is NM_ACTIVE_CONNECTION_STATE_ACTIVATED; deactivating and deactivated follow it.
	activeConnectionActivated = 2
)

type settings map[string]map[string]dbus.Variant

func v(x any) dbus.Variant { return dbus.MakeVariant(x) }
func value[T any](props map[string]dbus.Variant, key string) T {
	r, _ := props[key].Value().(T)
	return r
}

// NetworkManager stages a new profile and never edits a pre-existing profile.
type NetworkManager struct {
	Interface, Journal string
	Runtime            string
	StartAPProcess     func(context.Context, string, ...string) (APProcess, error)
	apDNS              APProcess
	Bus                dbusx.Bus
	device             dbus.ObjectPath
	Timeout, Poll      time.Duration
	// Settle bounds a rollback's wait for the previous network. A failed join
	// may first wait out Timeout, and the app gives it 100 seconds in all.
	Settle     time.Duration
	AddressFor func(context.Context, string) (string, error)
	Run        Runner
	// GatewayAnswers reports whether a fixed address's gateway is on the network joined.
	GatewayAnswers func(ctx context.Context, root, iface string, gateway netip.Addr) bool
	// RegulatoryConf keeps the joined network's country across restarts; empty leaves the host's country alone.
	RegulatoryConf string
	// Root prefixes /sys, so tests can stage the kernel's radio switches.
	Root string
	countryHook
}

func NewNetworkManager(iface, state string) *NetworkManager {
	return &NetworkManager{Interface: iface, Runtime: "/run/kalinka-supervisor", Journal: filepath.Join(state, "networkmanager-rollback.json"), RegulatoryConf: "/etc/modprobe.d/kalinka-regdom.conf", Root: "/", Run: Run, Timeout: 75 * time.Second, Poll: 500 * time.Millisecond, Settle: 15 * time.Second, AddressFor: LANAddress, GatewayAnswers: GatewayAnswers}
}

// EnableRadio switches Wi-Fi on in NetworkManager, then clears a kernel soft
// block set outside it. NetworkManager comes first: it keeps its switch across
// restarts and would block the radio again.
func (n *NetworkManager) EnableRadio(ctx context.Context) error {
	name, err := rfkill.WiFiName(n.Root, n.Interface)
	if err != nil {
		return err
	}
	if err := rfkill.CheckHardware(n.Root, "wlan", name); err != nil {
		return err
	}
	// The bus's own errors, so the log says why NetworkManager refused.
	body, err := n.Bus.Call(ctx, nmRoot, "org.freedesktop.DBus.Properties.Get", nm, "WirelessEnabled")
	var enabled dbus.Variant
	if err == nil {
		err = dbus.Store(body, &enabled)
	}
	if err != nil {
		return err
	}
	on, ok := enabled.Value().(bool)
	if !ok {
		return protocol.Unavailable
	}
	if !on {
		if _, err = n.Bus.Call(ctx, nmRoot, "org.freedesktop.DBus.Properties.Set", nm, "WirelessEnabled", v(true)); err != nil {
			// Only NetworkManager's own error refuses; the bus's mean it did not answer.
			if strings.HasPrefix(dbusx.ErrorName(err), nm+".") {
				return fmt.Errorf("NetworkManager: %w: %w", rfkill.ErrSoftBlocked, err)
			}
			return err
		}
		slog.Info("Switched Wi-Fi on in NetworkManager")
	}
	if _, _, err = rfkill.Unblock(n.Root, "wlan", name); err != nil {
		return fmt.Errorf("clear the kernel's Wi-Fi block: %w", err)
	}
	return nil
}

// DisableRadio uses the same persistent NetworkManager switch as EnableRadio.
func (n *NetworkManager) DisableRadio(ctx context.Context) error {
	if _, err := rfkill.WiFiName(n.Root, n.Interface); err != nil {
		return err
	}
	_, err := n.Bus.Call(ctx, nmRoot, "org.freedesktop.DBus.Properties.Set", nm, "WirelessEnabled", v(false))
	return err
}

// applyCountry is best effort: a radio that refuses it still joins, and RegulatoryConf applies it at the next start.
func (n *NetworkManager) applyCountry(ctx context.Context, country string) {
	if n.RegulatoryConf == "" {
		return
	}
	if _, err := n.Run(ctx, 15*time.Second, "iw", "reg", "set", country); err != nil {
		slog.Warn("Could not apply the Wi-Fi country now", "country", country, "error", err)
		return
	}
	n.countrySet(country)
}
func (n *NetworkManager) call(ctx context.Context, path dbus.ObjectPath, method string, args ...any) ([]any, error) {
	body, err := n.Bus.Call(ctx, path, method, args...)
	if err != nil {
		return nil, protocol.Unavailable
	}
	return body, nil
}
func (n *NetworkManager) props(ctx context.Context, path dbus.ObjectPath, iface string) (map[string]dbus.Variant, error) {
	body, err := n.call(ctx, path, "org.freedesktop.DBus.Properties.GetAll", iface)
	var p map[string]dbus.Variant
	if err != nil || dbus.Store(body, &p) != nil {
		return nil, protocol.Unavailable
	}
	return p, nil
}
func (n *NetworkManager) Recover(ctx context.Context) error {
	if n.Bus == nil {
		bus, err := dbusx.System(nm)
		if err != nil {
			return protocol.Unavailable
		}
		n.Bus = bus
	}
	if n.Interface == "" {
		body, err := n.call(ctx, nmRoot, nm+".GetDevices")
		var paths []dbus.ObjectPath
		if err != nil || dbus.Store(body, &paths) != nil {
			return protocol.Unavailable
		}
		for _, p := range paths {
			props, err := n.props(ctx, p, nmDevice)
			if err == nil && value[uint32](props, "DeviceType") == 2 && value[bool](props, "Managed") {
				n.Interface = value[string](props, "Interface")
				break
			}
		}
	}
	if !interfacePattern.MatchString(n.Interface) {
		return protocol.Unavailable
	}
	body, err := n.call(ctx, nmRoot, nm+".GetDeviceByIpIface", n.Interface)
	if err != nil || dbus.Store(body, &n.device) != nil {
		return protocol.Unavailable
	}
	p, err := n.props(ctx, n.device, nmDevice)
	if err != nil || value[uint32](p, "DeviceType") != 2 || !value[bool](p, "Managed") {
		return protocol.Unavailable
	}
	if err := n.StopAP(ctx); err != nil {
		return err
	}
	return n.rollback(ctx)
}
func (n *NetworkManager) Address(ctx context.Context) (string, error) { return n.AddressFor(ctx, "") }
func (n *NetworkManager) deviceAddress(ctx context.Context) (string, error) {
	p, err := n.props(ctx, n.device, nmDevice)
	if err != nil {
		return "", err
	}
	path := value[dbus.ObjectPath](p, "Ip4Config")
	if value[uint32](p, "State") != 100 || path == "/" || path == "" {
		return "", nil
	}
	p, err = n.props(ctx, path, nm+".IP4Config")
	if err != nil {
		return "", err
	}
	for _, a := range value[[]map[string]dbus.Variant](p, "AddressData") {
		ip := net.ParseIP(value[string](a, "address"))
		if ip.To4() != nil && ip.IsGlobalUnicast() {
			return ip.String(), nil
		}
	}
	return "", nil
}
func (n *NetworkManager) Scan(ctx context.Context, country string) ([]protocol.Network, error) {
	if country != "" && !protocol.CountryPattern.MatchString(country) {
		return nil, protocol.Invalid
	}
	if country != "" {
		n.applyCountry(ctx, country)
	}
	p, err := n.props(ctx, n.device, nmWireless)
	if err != nil {
		return nil, err
	}
	previous := value[int64](p, "LastScan")
	if _, err = n.call(ctx, n.device, nmWireless+".RequestScan", map[string]dbus.Variant{}); err != nil {
		return nil, err
	} else {
		deadline := time.Now().Add(12 * time.Second)
		for time.Now().Before(deadline) {
			p, err = n.props(ctx, n.device, nmWireless)
			if err != nil {
				return nil, err
			}
			if value[int64](p, "LastScan") != previous {
				break
			}
			if err = Pause(ctx, n.Poll); err != nil {
				return nil, err
			}
		}
	}
	body, err := n.call(ctx, n.device, nmWireless+".GetAllAccessPoints")
	var paths []dbus.ObjectPath
	if err != nil || dbus.Store(body, &paths) != nil {
		return nil, protocol.Unavailable
	}
	var result []protocol.Network
	for _, path := range paths {
		p, err = n.props(ctx, path, nm+".AccessPoint")
		if err != nil {
			continue
		}
		security := "open"
		if value[uint32](p, "RsnFlags")&0x100 != 0 {
			security = "wpa2"
		} else if value[uint32](p, "Flags")&1 != 0 || value[uint32](p, "WpaFlags") != 0 || value[uint32](p, "RsnFlags") != 0 {
			security = "unsupported"
		}
		result = append(result, protocol.Network{SSID: string(value[[]byte](p, "Ssid")), Signal: int(value[byte](p, "Strength"))/2 - 100, Security: security})
	}
	return strongest(result), nil
}
func (n *NetworkManager) profile(ctx context.Context, id string) (dbus.ObjectPath, error) {
	body, err := n.call(ctx, nmSettings, nm+".Settings.ListConnections")
	var paths []dbus.ObjectPath
	if err != nil || dbus.Store(body, &paths) != nil {
		return "", protocol.Unavailable
	}
	for _, path := range paths {
		body, err = n.call(ctx, path, nmConnection+".GetSettings")
		var s settings
		if err != nil || dbus.Store(body, &s) != nil {
			return "", protocol.Unavailable
		}
		if value[string](s["connection"], "uuid") == id {
			return path, nil
		}
	}
	return "", nil
}

type nmRecord struct {
	Candidate string `json:"candidate"`
	Previous  string `json:"previous"`
}

func (n *NetworkManager) rollback(ctx context.Context) error {
	b, err := os.ReadFile(n.Journal)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return protocol.Storage
	}
	var record nmRecord
	if json.Unmarshal(b, &record) != nil || record.Candidate == "" {
		return protocol.Storage
	}
	candidate, err := n.profile(ctx, record.Candidate)
	if err != nil {
		return err
	}
	if candidate != "" {
		if _, err = n.call(ctx, candidate, nmConnection+".Delete"); err != nil {
			return err
		}
	}
	if record.Previous != "" {
		previous, err := n.profile(ctx, record.Previous)
		if err != nil || previous == "" {
			return protocol.Unavailable
		}
		body, err := n.call(ctx, nmRoot, nm+".ActivateConnection", previous, n.device, dbus.ObjectPath("/"))
		if err != nil {
			return err
		}
		var active dbus.ObjectPath
		if dbus.Store(body, &active) == nil {
			n.settle(ctx, active)
		}
	}
	return removeDurable(n.Journal)
}

// settle waits, within Settle, until an activation has an IPv4 address or has
// failed, so the hotspot cannot take the radio from a network still coming back.
func (n *NetworkManager) settle(ctx context.Context, active dbus.ObjectPath) {
	ctx, cancel := context.WithTimeout(ctx, n.Settle)
	defer cancel()
	for {
		p, err := n.props(ctx, active, nm+".Connection.Active")
		// A failed activation leaves the bus.
		if err != nil {
			return
		}
		switch state := value[uint32](p, "State"); {
		case state > activeConnectionActivated:
			return
		case state == activeConnectionActivated:
			// Activated on IPv6 alone, it is still no network to the hotspot, which counts IPv4.
			if address, err := n.deviceAddress(ctx); err != nil || address != "" {
				return
			}
		}
		if Pause(ctx, n.Poll) != nil {
			return
		}
	}
}
func (n *NetworkManager) Join(ctx context.Context, c protocol.Command, progress func(byte)) (address string, result error) {
	if err := n.rollback(ctx); err != nil {
		return "", err
	}
	p, err := n.props(ctx, n.device, nmDevice)
	if err != nil {
		return "", err
	}
	var previous string
	if path := value[dbus.ObjectPath](p, "ActiveConnection"); path != "" && path != "/" {
		p, err = n.props(ctx, path, nm+".Connection.Active")
		if err != nil {
			return "", err
		}
		previous = value[string](p, "Uuid")
	}
	id := UUID()
	s := settings{
		"connection":               {"id": v("Kalinka setup " + id[:8]), "uuid": v(id), "type": v("802-11-wireless"), "interface-name": v(n.Interface), "autoconnect": v(false), "permissions": v([]string{})},
		"802-11-wireless":          {"ssid": v([]byte(c.SSID)), "mode": v("infrastructure"), "hidden": v(true)},
		"802-11-wireless-security": {"key-mgmt": v("wpa-psk"), "proto": v([]string{"rsn"}), "psk": v(c.Password.Reveal()), "psk-flags": v(uint32(0))},
		"ipv4":                     {"method": v("auto"), "dhcp-timeout": v(int32(30))}, "ipv6": {"method": v("auto"), "may-fail": v(true)}}
	if c.IPv4.Method == addressing.Manual {
		delete(s["ipv4"], "dhcp-timeout")
		addressing.SetIPv4(s, c.IPv4)
	}
	defer clear(s["802-11-wireless-security"])
	if err = writeJSON(n.Journal, nmRecord{id, previous}); err != nil {
		return "", err
	}
	defer func() {
		if result != nil {
			rollback, cancel := context.WithTimeout(context.Background(), RollbackTimeout)
			defer cancel()
			if n.rollback(rollback) != nil {
				result = protocol.Storage
			}
		}
	}()
	// Before the join, so the radio picks channels by the box's country, not the access point's.
	n.applyCountry(ctx, c.Country)
	body, err := n.call(ctx, nmSettings, nm+".Settings.AddConnection2", s, uint32(2), map[string]dbus.Variant{})
	var candidate dbus.ObjectPath
	var ignored map[string]dbus.Variant
	if err != nil || dbus.Store(body, &candidate, &ignored) != nil {
		return "", protocol.Unavailable
	}
	body, err = n.call(ctx, nmRoot, nm+".ActivateConnection", candidate, n.device, dbus.ObjectPath("/"))
	var active dbus.ObjectPath
	if err != nil || dbus.Store(body, &active) != nil {
		return "", protocol.Unavailable
	}
	progress(protocol.Authenticating)
	deadline := time.Now().Add(n.Timeout)
	associated := false
	var state uint32
	for time.Now().Before(deadline) {
		p, err = n.props(ctx, n.device, nmDevice)
		if err != nil {
			return "", err
		}
		var reason struct{ State, Reason uint32 }
		if p["StateReason"].Store(&reason) != nil {
			return "", protocol.Unavailable
		}
		state = reason.State
		if state == 120 {
			switch reason.Reason {
			case 7, 9, 10, 11:
				return "", protocol.WrongPassword
			case 5, 6, 15, 16, 17:
				return "", protocol.NoAddress
			default:
				return "", protocol.Timeout
			}
		}
		if value[dbus.ObjectPath](p, "ActiveConnection") == active {
			if state >= 70 && state <= 100 {
				associated = true
				progress(protocol.GettingAddress)
			}
			if state == 100 {
				address, err = n.deviceAddress(ctx)
				if err != nil {
					return "", err
				}
				if address != "" {
					break
				}
			}
		}
		if err = Pause(ctx, n.Poll); err != nil {
			return "", err
		}
	}
	if address == "" {
		if associated {
			return "", protocol.NoAddress
		}
		if state == 60 {
			return "", protocol.WrongPassword
		}
		return "", protocol.Timeout
	}
	// The phone that chose a wrong address could not reach the box to correct it.
	if gateway := c.IPv4.Gateway; gateway.IsValid() && !n.GatewayAnswers(ctx, n.Root, n.Interface, gateway) {
		if err = ctx.Err(); err != nil {
			return "", err
		}
		slog.Warn("The fixed address's gateway does not answer on this network", "address", c.IPv4.Address, "gateway", gateway)
		return "", protocol.NoAddress
	}
	progress(protocol.Saving)
	s["connection"]["autoconnect"] = v(true)
	if _, err = n.call(ctx, candidate, nmConnection+".Update2", s, uint32(1), map[string]dbus.Variant{}); err != nil {
		return "", protocol.Storage
	}
	// The network is joined and saved by now; a country that cannot be kept must not roll that back.
	if n.RegulatoryConf != "" {
		if err := AtomicWrite(n.RegulatoryConf, []byte("options cfg80211 ieee80211_regdom="+c.Country+"\n"), 0644); err != nil {
			slog.Warn("Could not keep the Wi-Fi country for the next start", "country", c.Country, "error", err)
		}
	}
	if err = removeDurable(n.Journal); err != nil {
		return "", err
	}
	return address, nil
}
func (n *NetworkManager) Close() error {
	if n.Bus != nil {
		return n.Bus.Close()
	}
	return nil
}
