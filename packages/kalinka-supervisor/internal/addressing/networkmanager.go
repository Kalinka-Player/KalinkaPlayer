package addressing

import (
	"cmp"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net/netip"
	"regexp"
	"slices"
	"strings"

	"github.com/godbus/dbus/v5"
	"kalinka/supervisor/internal/dbusx"
)

const (
	nm            = "org.freedesktop.NetworkManager"
	nmRoot        = dbus.ObjectPath("/org/freedesktop/NetworkManager")
	nmSettings    = dbus.ObjectPath("/org/freedesktop/NetworkManager/Settings")
	nmDevice      = nm + ".Device"
	nmConnection  = nm + ".Settings.Connection"
	getAll        = "org.freedesktop.DBus.Properties.GetAll"
	notActive     = nm + ".Device.NotActive"
	unknownDevice = nm + ".UnknownDevice"
	// toDisk is NM_SETTINGS_UPDATE2_FLAG_TO_DISK.
	toDisk    = uint32(1)
	activated = uint32(100)
	// ready is NM_DEVICE_STATE_DISCONNECTED; Ethernet without a cable stays below it.
	ready    = uint32(30)
	ethernet = "802-3-ethernet"
)

var kinds = map[uint32]string{1: Wired, 2: WiFi}

var interfaceName = regexp.MustCompile(`^[a-zA-Z0-9_.-]{1,15}$`)

// legacy are the IP keys NetworkManager still sends beside the ones that
// replaced them, and prefers when both arrive; they cannot carry every
// attribute of their successors, so a profile sent back loses them.
var legacy = []string{"addresses", "routes", "dns"}

var errNotOurs = errors.New("the connection's IPv4 method is neither auto nor manual")

type settings map[string]map[string]dbus.Variant

func v(x any) dbus.Variant { return dbus.MakeVariant(x) }

func value[T any](props map[string]dbus.Variant, key string) T {
	r, _ := props[key].Value().(T)
	return r
}

// NetworkManager changes connections over NetworkManager's D-Bus API. A
// trial reapplies the running connection with new settings, which
// NetworkManager forgets the next time the connection comes up; only Keep
// writes the profile. Safe for concurrent use.
type NetworkManager struct {
	dial func() (dbusx.Bus, error)
}

func NewNetworkManager() *NetworkManager {
	return &NetworkManager{dial: func() (dbusx.Bus, error) { return dbusx.System(nm) }}
}

// session is one connection to NetworkManager for one call of Network.
type session struct{ dbusx.Bus }

func (n *NetworkManager) open() (session, error) {
	bus, err := n.dial()
	return session{bus}, err
}

func (s session) props(ctx context.Context, path dbus.ObjectPath, iface string) (map[string]dbus.Variant, error) {
	body, err := s.Call(ctx, path, getAll, iface)
	if err != nil {
		return nil, err
	}
	var p map[string]dbus.Variant
	return p, dbus.Store(body, &p)
}

func (s session) settings(ctx context.Context, profile dbus.ObjectPath) (settings, error) {
	body, err := s.Call(ctx, profile, nmConnection+".GetSettings")
	if err != nil {
		return nil, err
	}
	var out settings
	return out, dbus.Store(body, &out)
}

func (s session) device(ctx context.Context, iface string) (dbus.ObjectPath, error) {
	body, err := s.Call(ctx, nmRoot, nm+".GetDeviceByIpIface", iface)
	if err != nil {
		return "", err
	}
	var device dbus.ObjectPath
	return device, dbus.Store(body, &device)
}

func (n *NetworkManager) Interfaces(ctx context.Context) ([]Interface, error) {
	s, err := n.open()
	if err != nil {
		return nil, err
	}
	defer s.Close()
	body, err := s.Call(ctx, nmRoot, nm+".GetDevices")
	var devices []dbus.ObjectPath
	if err == nil {
		err = dbus.Store(body, &devices)
	}
	if err != nil {
		return nil, err
	}
	var result []Interface
	for _, device := range devices {
		p, err := s.props(ctx, device, nmDevice)
		if err != nil {
			// A device unplugged since GetDevices answers no more.
			continue
		}
		kind, name := kinds[value[uint32](p, "DeviceType")], value[string](p, "Interface")
		if kind == "" || !value[bool](p, "Managed") || !interfaceName.MatchString(name) {
			continue
		}
		iface := Interface{Name: name, Kind: kind, Connected: value[uint32](p, "State") == activated}
		iface.Cable = kind == Wired && value[uint32](p, "State") >= ready
		if iface.Connected {
			iface.Connection, err = s.connection(ctx, p)
		} else if kind == Wired {
			iface.Connection, err = s.waiting(ctx, name, p)
		}
		if err != nil {
			return nil, err
		}
		result = append(result, iface)
	}
	slices.SortFunc(result, func(a, b Interface) int {
		return cmp.Or(cmp.Compare(rank(a.Kind), rank(b.Kind)), cmp.Compare(a.Name, b.Name))
	})
	return result, nil
}

// rank puts Ethernet before Wi-Fi.
func rank(kind string) int {
	if kind == Wired {
		return 0
	}
	return 1
}

// connection is the profile up on a device, nil when none is, or when it
// gets its address some other way than DHCP or a fixed one, as the setup hotspot does.
func (s session) connection(ctx context.Context, device map[string]dbus.Variant) (*Connection, error) {
	active := value[dbus.ObjectPath](device, "ActiveConnection")
	if value[uint32](device, "State") != activated || active == "" || active == "/" {
		return nil, nil
	}
	a, err := s.props(ctx, active, nm+".Connection.Active")
	if err != nil {
		return nil, err
	}
	profile, err := s.settings(ctx, value[dbus.ObjectPath](a, "Connection"))
	if err != nil {
		return nil, err
	}
	saved, err := savedIPv4(profile["ipv4"])
	if err != nil {
		return nil, nil
	}
	current, err := s.current(ctx, value[dbus.ObjectPath](device, "Ip4Config"))
	if err != nil {
		return nil, err
	}
	return &Connection{
		Name:    value[string](profile["connection"], "id"),
		SSID:    string(value[[]byte](profile["802-11-wireless"], "ssid")),
		Saved:   saved,
		Current: current,
	}, nil
}

func savedIPv4(section map[string]dbus.Variant) (IPv4, error) {
	s := IPv4{Method: value[string](section, "method")}
	if s.Method != Auto && s.Method != Manual {
		return s, errNotOurs
	}
	s.Address = firstAddress(value[[]map[string]dbus.Variant](section, "address-data"))
	s.Gateway, _ = netip.ParseAddr(value[string](section, "gateway"))
	for _, server := range value[[]string](section, "dns-data") {
		// A DNS-over-TLS server carries its name after '#'.
		address, _, _ := strings.Cut(server, "#")
		if a, err := netip.ParseAddr(address); err == nil && a.Is4() {
			s.DNS = append(s.DNS, a)
		}
	}
	return s, nil
}

func firstAddress(data []map[string]dbus.Variant) netip.Prefix {
	for _, entry := range data {
		a, err := netip.ParseAddr(value[string](entry, "address"))
		if p := netip.PrefixFrom(a, int(value[uint32](entry, "prefix"))); err == nil && a.Is4() && p.IsValid() {
			return p
		}
	}
	return netip.Prefix{}
}

// current is the IPv4 configuration a device holds now, empty while it has none.
func (s session) current(ctx context.Context, config dbus.ObjectPath) (Config, error) {
	var c Config
	if config == "" || config == "/" {
		return c, nil
	}
	p, err := s.props(ctx, config, nm+".IP4Config")
	if err != nil {
		return c, err
	}
	c.Address = firstAddress(value[[]map[string]dbus.Variant](p, "AddressData"))
	c.Gateway, _ = netip.ParseAddr(value[string](p, "Gateway"))
	for _, server := range value[[]map[string]dbus.Variant](p, "NameserverData") {
		if a, err := netip.ParseAddr(value[string](server, "address")); err == nil {
			c.DNS = append(c.DNS, a)
		}
	}
	return c, nil
}

func (n *NetworkManager) Try(ctx context.Context, iface string, ipv4 IPv4, was netip.Prefix) (string, error) {
	s, err := n.open()
	if err != nil {
		return "", err
	}
	defer s.Close()
	device, err := s.device(ctx, iface)
	if err != nil {
		return "", err
	}
	body, err := s.Call(ctx, device, nmDevice+".GetAppliedConnection", uint32(0))
	if err != nil {
		return "", err
	}
	var applied settings
	var version uint64
	if err := dbus.Store(body, &applied, &version); err != nil {
		return "", err
	}
	if _, err := savedIPv4(applied["ipv4"]); err != nil {
		return "", err
	}
	SetIPv4(applied, ipv4)
	if was.IsValid() && was.Addr() != ipv4.Address.Addr() {
		section := applied["ipv4"]
		addresses := value[[]map[string]dbus.Variant](section, "address-data")
		section["address-data"] = v(append(addresses, addressEntry(was)))
	}
	// The version makes NetworkManager refuse the trial if the connection changed since it was read.
	if _, err := s.Call(ctx, device, nmDevice+".Reapply", applied, version, uint32(0)); err != nil {
		return "", err
	}
	return value[string](applied["connection"], "uuid"), nil
}

func (n *NetworkManager) Keep(ctx context.Context, profile string, ipv4 IPv4) error {
	s, err := n.open()
	if err != nil {
		return err
	}
	defer s.Close()
	body, err := s.Call(ctx, nmSettings, nm+".Settings.GetConnectionByUuid", profile)
	var path dbus.ObjectPath
	if err == nil {
		err = dbus.Store(body, &path)
	}
	if err != nil {
		return err
	}
	saved, err := s.settings(ctx, path)
	if err != nil {
		return err
	}
	SetIPv4(saved, ipv4)
	// Sent without secrets, which NetworkManager then keeps as they are.
	_, err = s.Call(ctx, path, nmConnection+".Update2", saved, toDisk, map[string]dbus.Variant{})
	return err
}

func (n *NetworkManager) Restore(ctx context.Context, iface string) error {
	s, err := n.open()
	if err != nil {
		return err
	}
	defer s.Close()
	device, err := s.device(ctx, iface)
	if dbusx.ErrorName(err) == unknownDevice {
		return nil
	}
	if err != nil {
		return err
	}
	// No settings: NetworkManager reapplies the saved profile.
	_, err = s.Call(ctx, device, nmDevice+".Reapply", settings{}, uint64(0), uint32(0))
	if dbusx.ErrorName(err) == notActive {
		return nil
	}
	return err
}

func (n *NetworkManager) Save(ctx context.Context, iface string, ipv4 IPv4) error {
	s, err := n.open()
	if err != nil {
		return err
	}
	defer s.Close()
	device, err := s.device(ctx, iface)
	if err != nil {
		return err
	}
	p, err := s.props(ctx, device, nmDevice)
	if err != nil {
		return err
	}
	path, profile, coming, err := s.upcoming(ctx, iface, p)
	if err != nil {
		return err
	}
	if path == "" {
		profile = settings{
			"connection":     {"id": v("Kalinka Ethernet"), "uuid": v(newUUID()), "type": v(ethernet), "interface-name": v(iface), "autoconnect": v(true)},
			"802-3-ethernet": {},
			"ipv6":           {"method": v("auto")},
		}
		SetIPv4(profile, ipv4)
		_, err = s.Call(ctx, nmSettings, nm+".Settings.AddConnection2", profile, toDisk, map[string]dbus.Variant{})
		return err
	}
	SetIPv4(profile, ipv4)
	if _, err = s.Call(ctx, path, nmConnection+".Update2", profile, toDisk, map[string]dbus.Variant{}); err != nil || !coming && value[uint32](p, "State") < ready {
		return err
	}
	// With a cable in and no DHCP server, it would wait out its old settings first, or has given up on them.
	_, err = s.Call(ctx, nmRoot, nm+".ActivateConnection", path, device, dbus.ObjectPath("/"))
	return err
}

// waiting is the profile Ethernet name would come up with, nil when it has
// none whose address a change can set.
func (s session) waiting(ctx context.Context, name string, device map[string]dbus.Variant) (*Connection, error) {
	_, profile, _, err := s.upcoming(ctx, name, device)
	if err != nil || profile == nil {
		return nil, err
	}
	saved, err := savedIPv4(profile["ipv4"])
	if err != nil {
		return nil, nil
	}
	return &Connection{Name: value[string](profile["connection"], "id"), Saved: saved}, nil
}

// upcoming is the profile Ethernet name comes up with, and whether it is
// coming up with it now, as it does while it waits for DHCP; else the one
// wiredProfile expects.
func (s session) upcoming(ctx context.Context, name string, device map[string]dbus.Variant) (path dbus.ObjectPath, profile settings, coming bool, err error) {
	if active := value[dbus.ObjectPath](device, "ActiveConnection"); active != "" && active != "/" {
		a, err := s.props(ctx, active, nm+".Connection.Active")
		if err == nil {
			path = value[dbus.ObjectPath](a, "Connection")
			profile, err = s.settings(ctx, path)
			return path, profile, true, err
		}
	}
	path, profile, err = s.wiredProfile(ctx, name, value[string](device, "HwAddress"))
	return path, profile, false, err
}

// wiredProfile is the saved profile Ethernet name would come up with: one
// bound to it by name, else one for any Ethernet device its hardware address
// allows, the latest used first, and none another device is up with. NetworkManager
// lists no profile as available for a device without a cable, so this is its choice made ahead.
func (s session) wiredProfile(ctx context.Context, name, hw string) (dbus.ObjectPath, settings, error) {
	inUse, err := s.inUse(ctx)
	if err != nil {
		return "", nil, err
	}
	profiles, err := s.profiles(ctx)
	if err != nil {
		return "", nil, err
	}
	var best dbus.ObjectPath
	var bestProfile settings
	bestRank, bestUsed := 0, uint64(0)
	for path, profile := range profiles {
		c := profile["connection"]
		if value[string](c, "type") != ethernet || inUse[path] {
			continue
		}
		rank := 0
		switch bound := value[string](c, "interface-name"); {
		case bound == name:
			rank = 2
		case bound == "" && macAllows(value[[]byte](profile[ethernet], "mac-address"), hw):
			rank = 1
		}
		used := value[uint64](c, "timestamp")
		if rank > bestRank || rank == bestRank && rank > 0 && (used > bestUsed || used == bestUsed && path < best) {
			best, bestProfile, bestRank, bestUsed = path, profile, rank, used
		}
	}
	return best, bestProfile, nil
}

func macAllows(mac []byte, hw string) bool {
	if len(mac) == 0 {
		return true
	}
	parts := make([]string, len(mac))
	for i, b := range mac {
		parts[i] = fmt.Sprintf("%02X", b)
	}
	return strings.EqualFold(strings.Join(parts, ":"), hw)
}

// profiles reads every saved profile; one deleted meanwhile is left out.
func (s session) profiles(ctx context.Context) (map[dbus.ObjectPath]settings, error) {
	body, err := s.Call(ctx, nmSettings, nm+".Settings.ListConnections")
	var paths []dbus.ObjectPath
	if err == nil {
		err = dbus.Store(body, &paths)
	}
	if err != nil {
		return nil, err
	}
	result := make(map[dbus.ObjectPath]settings, len(paths))
	for _, path := range paths {
		if profile, err := s.settings(ctx, path); err == nil {
			result[path] = profile
		}
	}
	return result, nil
}

// inUse is the profiles some device is up with, or coming up with.
func (s session) inUse(ctx context.Context) (map[dbus.ObjectPath]bool, error) {
	root, err := s.props(ctx, nmRoot, nm)
	if err != nil {
		return nil, err
	}
	result := map[dbus.ObjectPath]bool{}
	for _, active := range value[[]dbus.ObjectPath](root, "ActiveConnections") {
		if a, err := s.props(ctx, active, nm+".Connection.Active"); err == nil {
			result[value[dbus.ObjectPath](a, "Connection")] = true
		}
	}
	return result, nil
}

func newUUID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	h := hex.EncodeToString(b[:])
	return h[:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:]
}

func (n *NetworkManager) Leased(ctx context.Context, iface string) (netip.Addr, error) {
	s, err := n.open()
	if err != nil {
		return netip.Addr{}, err
	}
	defer s.Close()
	device, err := s.device(ctx, iface)
	if err != nil {
		return netip.Addr{}, err
	}
	p, err := s.props(ctx, device, nmDevice)
	if err != nil {
		return netip.Addr{}, err
	}
	config := value[dbus.ObjectPath](p, "Dhcp4Config")
	if config == "" || config == "/" {
		return netip.Addr{}, nil
	}
	d, err := s.props(ctx, config, nm+".DHCP4Config")
	if err != nil {
		return netip.Addr{}, err
	}
	address, _ := netip.ParseAddr(value[string](value[map[string]dbus.Variant](d, "Options"), "ip_address"))
	return address, nil
}

// SetIPv4 puts ipv4 into profile's IPv4 section, and takes the legacy keys
// out of both IP sections so the ones that replaced them count.
func SetIPv4(profile map[string]map[string]dbus.Variant, ipv4 IPv4) {
	for _, family := range []string{"ipv4", "ipv6"} {
		if section, ok := profile[family]; ok {
			for _, key := range legacy {
				delete(section, key)
			}
		}
	}
	section := profile["ipv4"]
	if section == nil {
		section = map[string]dbus.Variant{}
		profile["ipv4"] = section
	}
	delete(section, "gateway")
	delete(section, "dns-data")
	section["method"] = v(ipv4.Method)
	addresses := []map[string]dbus.Variant{}
	if ipv4.Address.IsValid() {
		addresses = append(addresses, addressEntry(ipv4.Address))
	}
	section["address-data"] = v(addresses)
	if ipv4.Gateway.IsValid() {
		section["gateway"] = v(ipv4.Gateway.String())
	}
	if len(ipv4.DNS) > 0 {
		servers := make([]string, len(ipv4.DNS))
		for i, server := range ipv4.DNS {
			servers[i] = server.String()
		}
		section["dns-data"] = v(servers)
	}
}

func addressEntry(p netip.Prefix) map[string]dbus.Variant {
	return map[string]dbus.Variant{"address": v(p.Addr().String()), "prefix": v(uint32(p.Bits()))}
}
