package addressing

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"net/netip"
	"reflect"
	"slices"
	"testing"

	"github.com/godbus/dbus/v5"
	"kalinka/supervisor/internal/dbusx"
)

type busCall struct {
	path   dbus.ObjectPath
	method string
	args   []any
}

// fakeNM answers as NetworkManager 1.52 does, with the shapes a Pi 5 returned.
type fakeNM struct {
	order    []dbus.ObjectPath
	objects  map[dbus.ObjectPath]map[string]map[string]dbus.Variant
	profiles map[dbus.ObjectPath]settings
	applied  map[dbus.ObjectPath]settings
	version  uint64
	fail     map[string]error
	calls    []busCall
}

func (f *fakeNM) Close() error { return nil }

func (f *fakeNM) Call(_ context.Context, path dbus.ObjectPath, method string, args ...any) ([]any, error) {
	f.calls = append(f.calls, busCall{path, method, args})
	if err := f.fail[method]; err != nil {
		return nil, err
	}
	switch method {
	case nm + ".GetDevices":
		return []any{f.order}, nil
	case getAll:
		props, ok := f.objects[path][args[0].(string)]
		if !ok {
			return nil, dbus.NewError("org.freedesktop.DBus.Error.UnknownObject", nil)
		}
		return []any{props}, nil
	case nmConnection + ".GetSettings":
		return []any{f.profiles[path]}, nil
	case nm + ".GetDeviceByIpIface":
		for _, device := range f.order {
			if value[string](f.objects[device][nmDevice], "Interface") == args[0] {
				return []any{device}, nil
			}
		}
		return nil, dbus.NewError(unknownDevice, []any{"No device found for the requested iface."})
	case nmDevice + ".GetAppliedConnection":
		return []any{f.applied[path], f.version}, nil
	case nm + ".Settings.GetConnectionByUuid":
		for p, s := range f.profiles {
			if value[string](s["connection"], "uuid") == args[0] {
				return []any{p}, nil
			}
		}
		return nil, dbus.NewError(nm+".Settings.InvalidConnection", nil)
	case nmDevice + ".Reapply", nmConnection + ".Update2":
		return nil, nil
	case nm + ".Settings.ListConnections":
		paths := slices.Sorted(maps.Keys(f.profiles))
		return []any{paths}, nil
	case nm + ".Settings.AddConnection2":
		return []any{dbus.ObjectPath("/s/new"), map[string]dbus.Variant{}}, nil
	case nm + ".ActivateConnection":
		return []any{dbus.ObjectPath("/a/new")}, nil
	case nmConnection + ".Delete":
		delete(f.profiles, path)
		return nil, nil
	}
	return nil, errors.New("unexpected call " + method)
}

func (f *fakeNM) network() *NetworkManager {
	return &NetworkManager{dial: func() (dbusx.Bus, error) { return f, nil }}
}

func (f *fakeNM) called(method string) []busCall {
	var out []busCall
	for _, c := range f.calls {
		if c.method == method {
			out = append(out, c)
		}
	}
	return out
}

func addressData(address string, prefix uint32) []map[string]dbus.Variant {
	return []map[string]dbus.Variant{{"address": v(address), "prefix": v(prefix)}}
}

func wifiProfile() settings {
	return settings{
		"connection":               {"id": v("Kalinka setup 3d6aea79"), "uuid": v("3d6aea79-2a21-4855-aea6-1d4b1ede826e"), "type": v("802-11-wireless"), "interface-name": v("wlan0")},
		"802-11-wireless":          {"ssid": v([]byte("Home")), "mode": v("infrastructure")},
		"802-11-wireless-security": {"key-mgmt": v("wpa-psk")},
		"ipv4": {"method": v("auto"), "address-data": v([]map[string]dbus.Variant{}), "addresses": v([][]uint32{}),
			"dhcp-timeout": v(int32(30)), "route-data": v([]map[string]dbus.Variant{}), "routes": v([][]uint32{})},
		"ipv6": {"method": v("auto"), "address-data": v([]map[string]dbus.Variant{}), "addresses": v([]any{}),
			"route-data": v([]map[string]dbus.Variant{}), "routes": v([]any{})},
	}
}

func wiredProfile() settings {
	return settings{
		"connection": {"id": v("Wired connection 1"), "uuid": v("e2021e74-8369-3a01-a0f4-ef98496701d9"), "type": v("802-3-ethernet")},
		"ipv4": {"method": v("manual"), "address-data": v(addressData("192.168.50.20", 24)), "addresses": v([][]uint32{{0x1432a8c0, 24, 0x0132a8c0}}),
			"gateway": v("192.168.50.1"), "dns-data": v([]string{"192.168.50.1", "1.1.1.1#cloudflare-dns.com"}), "dns": v([]uint32{0x0132a8c0, 0x01010101})},
	}
}

func device(name string, kind, state uint32, managed bool, active, ip4 dbus.ObjectPath) map[string]map[string]dbus.Variant {
	return map[string]map[string]dbus.Variant{nmDevice: {
		"Interface": v(name), "DeviceType": v(kind), "State": v(state), "Managed": v(managed),
		"ActiveConnection": v(active), "Ip4Config": v(ip4), "Dhcp4Config": v(dbus.ObjectPath("/")),
		"HwAddress": v("98:FE:54:71:52:" + fmt.Sprintf("%02X", len(name))),
	}}
}

func active(profile dbus.ObjectPath) map[string]map[string]dbus.Variant {
	return map[string]map[string]dbus.Variant{nm + ".Connection.Active": {"Connection": v(profile)}}
}

func stagedNM() *fakeNM {
	hotspot := wifiProfile()
	hotspot["ipv4"]["method"] = v("shared")
	hotspot["connection"]["id"] = v("Kalinka setup hotspot")
	hotspot["802-11-wireless"] = map[string]dbus.Variant{"ssid": v([]byte("Kalinka-5218")), "mode": v("ap")}
	return &fakeNM{
		order: []dbus.ObjectPath{"/d/lo", "/d/wlan0", "/d/end0", "/d/end1", "/d/wlan1", "/d/usb0"},
		objects: map[dbus.ObjectPath]map[string]map[string]dbus.Variant{
			"/d/lo":    device("lo", 32, 100, false, "/a/lo", "/"),
			"/d/wlan0": device("wlan0", 2, 100, true, "/a/wlan0", "/ip4/wlan0"),
			"/d/end0":  device("end0", 1, 100, true, "/a/end0", "/ip4/end0"),
			"/d/end1":  device("end1", 1, 20, true, "/", "/"),
			"/d/wlan1": device("wlan1", 2, 100, true, "/a/wlan1", "/ip4/wlan1"),
			"/d/usb0":  device("usb0", 1, 100, false, "/a/usb0", "/"),
			nmRoot:     {nm: {"ActiveConnections": v([]dbus.ObjectPath{"/a/wlan0", "/a/end0", "/a/wlan1"})}},
			"/a/wlan0": active("/s/1"),
			"/a/end0":  active("/s/2"),
			"/a/wlan1": active("/s/3"),
			"/ip4/wlan0": {nm + ".IP4Config": {
				"AddressData":    v(addressData("192.168.50.104", 24)),
				"Gateway":        v("192.168.50.1"),
				"NameserverData": v([]map[string]dbus.Variant{{"address": v("192.168.50.1"), "uri": v("192.168.50.1")}}),
			}},
			"/ip4/end0": {nm + ".IP4Config": {"AddressData": v(addressData("192.168.50.20", 24)), "Gateway": v("192.168.50.1")}},
		},
		profiles: map[dbus.ObjectPath]settings{"/s/1": wifiProfile(), "/s/2": wiredProfile(), "/s/3": hotspot},
		applied:  map[dbus.ObjectPath]settings{"/d/wlan0": wifiProfile(), "/d/wlan1": hotspot},
		version:  7,
	}
}

func TestInterfacesReadsNetworkManager(t *testing.T) {
	got, err := stagedNM().network().Interfaces(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	gateway := netip.MustParseAddr("192.168.50.1")
	want := []Interface{
		{Name: "end0", Kind: Wired, Connected: true, Cable: true, Connection: &Connection{
			Name:    "Wired connection 1",
			Saved:   IPv4{Method: Manual, Config: Config{Address: netip.MustParsePrefix("192.168.50.20/24"), Gateway: gateway, DNS: []netip.Addr{gateway, netip.MustParseAddr("1.1.1.1")}}},
			Current: Config{Address: netip.MustParsePrefix("192.168.50.20/24"), Gateway: gateway},
		}},
		{Name: "end1", Kind: Wired},
		{Name: "wlan0", Kind: WiFi, Connected: true, Connection: &Connection{
			Name: "Kalinka setup 3d6aea79", SSID: "Home",
			Saved:   IPv4{Method: Auto},
			Current: Config{Address: netip.MustParsePrefix("192.168.50.104/24"), Gateway: gateway, DNS: []netip.Addr{gateway}},
		}},
		{Name: "wlan1", Kind: WiFi, Connected: true},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("Interfaces() =\n%+v\nwant\n%+v", got, want)
	}
}

// unplugged stages end0 without its cable: its profile, bound to it by name, is up nowhere.
func unplugged() *fakeNM {
	f := stagedNM()
	f.objects["/d/end0"] = device("end0", 1, 20, true, "/", "/")
	f.objects[nmRoot][nm]["ActiveConnections"] = v([]dbus.ObjectPath{"/a/wlan0", "/a/wlan1"})
	f.profiles["/s/2"]["connection"]["interface-name"] = v("end0")
	return f
}

func TestAnUnpluggedEthernetOffersTheProfileItWouldComeUpWith(t *testing.T) {
	f := unplugged()
	generic := wiredProfile()
	generic["connection"] = map[string]dbus.Variant{"id": v("Office"), "uuid": v("0f0f"), "type": v(ethernet), "timestamp": v(uint64(5))}
	generic[ethernet] = map[string]dbus.Variant{"mac-address": v([]byte{0x98, 0xFE, 0x54, 0x71, 0x52, 0x04})}
	generic["ipv4"] = map[string]dbus.Variant{"method": v("auto")}
	other := wiredProfile()
	other["connection"] = map[string]dbus.Variant{"id": v("Someone else's"), "uuid": v("1f1f"), "type": v(ethernet)}
	other[ethernet] = map[string]dbus.Variant{"mac-address": v([]byte{1, 2, 3, 4, 5, 6})}
	f.profiles["/s/4"], f.profiles["/s/5"] = generic, other
	got, err := f.network().Interfaces(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	end0, end1 := got[0], got[1]
	if end0.Connected || end0.Connection == nil || end0.Connection.Name != "Wired connection 1" || end0.Connection.Saved.Method != Manual || end0.Connection.Current.Address.IsValid() {
		t.Fatalf("end0 = %+v %+v", end0, end0.Connection)
	}
	if end1.Connected || end1.Connection == nil || end1.Connection.Name != "Office" {
		t.Fatalf("end1 = %+v %+v", end1, end1.Connection)
	}
}

func TestSaveWritesTheProfileEthernetComesUpWith(t *testing.T) {
	f := unplugged()
	if err := f.network().Save(context.Background(), "end0", IPv4{Method: Auto}); err != nil {
		t.Fatal(err)
	}
	updates := f.called(nmConnection + ".Update2")
	if len(updates) != 1 || updates[0].path != "/s/2" || updates[0].args[1] != toDisk {
		t.Fatalf("Update2 = %+v", updates)
	}
	if got := updates[0].args[0].(settings)["ipv4"]["method"].Value(); got != Auto {
		t.Fatalf("method saved = %v", got)
	}
	if len(f.called(nmDevice+".Reapply")) != 0 || len(f.called(nm+".ActivateConnection")) != 0 {
		t.Fatal("saving brought a connection up")
	}
}

func TestEthernetWaitingForDHCPTakesSettingsOnTheProfileItIsBringingUp(t *testing.T) {
	f := stagedNM()
	f.objects["/d/end0"] = device("end0", 1, 70, true, "/a/end0", "/")
	other := wiredProfile()
	other["connection"] = map[string]dbus.Variant{"id": v("Office"), "uuid": v("0f0f"), "type": v(ethernet), "interface-name": v("end0"), "timestamp": v(uint64(99))}
	f.profiles["/s/4"] = other
	got, err := f.network().Interfaces(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if end0 := got[0]; end0.Connected || end0.Connection == nil || end0.Connection.Name != "Wired connection 1" {
		t.Fatalf("end0 = %+v %+v", end0, end0.Connection)
	}
	if err := f.network().Save(context.Background(), "end0", fixed); err != nil {
		t.Fatal(err)
	}
	if updates := f.called(nmConnection + ".Update2"); len(updates) != 1 || updates[0].path != "/s/2" {
		t.Fatalf("Update2 = %+v", updates)
	}
	activated := f.called(nm + ".ActivateConnection")
	if len(activated) != 1 || !reflect.DeepEqual(activated[0].args, []any{dbus.ObjectPath("/s/2"), dbus.ObjectPath("/d/end0"), dbus.ObjectPath("/")}) {
		t.Fatalf("ActivateConnection = %+v", activated)
	}
	if len(f.called(nm+".Settings.AddConnection2")) != 0 {
		t.Fatal("saving made another profile")
	}
}

func TestEthernetDHCPGaveUpOnComesUpWithTheSettingsSaved(t *testing.T) {
	f := unplugged()
	f.objects["/d/end0"] = device("end0", 1, 30, true, "/", "/")
	got, err := f.network().Interfaces(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if end0 := got[0]; end0.Connected || !end0.Cable || got[1].Cable {
		t.Fatalf("end0 = %+v, end1 = %+v", end0, got[1])
	}
	if err := f.network().Save(context.Background(), "end0", fixed); err != nil {
		t.Fatal(err)
	}
	if activated := f.called(nm + ".ActivateConnection"); len(activated) != 1 || activated[0].args[0] != dbus.ObjectPath("/s/2") {
		t.Fatalf("ActivateConnection = %+v", activated)
	}
}

func TestSaveMakesAProfileForEthernetWithoutOne(t *testing.T) {
	f := unplugged()
	if err := f.network().Save(context.Background(), "end1", fixed); err != nil {
		t.Fatal(err)
	}
	added := f.called(nm + ".Settings.AddConnection2")
	if len(added) != 1 || added[0].args[1] != toDisk {
		t.Fatalf("AddConnection2 = %+v", added)
	}
	profile := added[0].args[0].(settings)
	c := profile["connection"]
	if value[string](c, "type") != ethernet || value[string](c, "interface-name") != "end1" || !value[bool](c, "autoconnect") || len(value[string](c, "uuid")) != 36 {
		t.Fatalf("connection = %v", c)
	}
	if !reflect.DeepEqual(profile["ipv4"]["address-data"].Value(), addressData("192.168.1.20", 24)) {
		t.Fatalf("ipv4 = %v", profile["ipv4"])
	}
}

func TestSavedNetworksListsEachWiFiNetworkOnce(t *testing.T) {
	f := stagedNM()
	again := wifiProfile()
	again["connection"] = map[string]dbus.Variant{"id": v("Kalinka setup 11111111"), "uuid": v("1111"), "type": v("802-11-wireless"), "timestamp": v(uint64(9))}
	cafe := wifiProfile()
	cafe["connection"] = map[string]dbus.Variant{"id": v("Cafe"), "uuid": v("2222"), "type": v("802-11-wireless"), "timestamp": v(uint64(3))}
	cafe["802-11-wireless"] = map[string]dbus.Variant{"ssid": v([]byte("Cafe"))}
	library := wifiProfile()
	library["connection"] = map[string]dbus.Variant{"id": v("Library"), "uuid": v("3333"), "type": v("802-11-wireless"), "timestamp": v(uint64(7))}
	library["802-11-wireless"] = map[string]dbus.Variant{"ssid": v([]byte("Library")), "mode": v("infrastructure")}
	f.profiles["/s/6"], f.profiles["/s/7"], f.profiles["/s/8"] = again, cafe, library
	got, err := f.network().SavedNetworks(context.Background())
	want := []SavedNetwork{{SSID: "Home", InUse: true}, {SSID: "Library"}, {SSID: "Cafe"}}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("SavedNetworks = %+v, %v; want %+v", got, err, want)
	}

	if err := f.network().Forget(context.Background(), "Home"); !errors.Is(err, ErrInUse) {
		t.Fatalf("forgetting the network in use = %v", err)
	}
	if err := f.network().Forget(context.Background(), "Kalinka-5218"); !errors.Is(err, ErrUnknownNetwork) {
		t.Fatalf("forgetting the hotspot = %v", err)
	}
	if len(f.called(nmConnection+".Delete")) != 0 {
		t.Fatal("a refused forget deleted a profile")
	}
	f.objects[nmRoot][nm]["ActiveConnections"] = v([]dbus.ObjectPath{"/a/end0"})
	if err := f.network().Forget(context.Background(), "Home"); err != nil {
		t.Fatal(err)
	}
	deleted := f.called(nmConnection + ".Delete")
	if len(deleted) != 2 || deleted[0].path != "/s/1" || deleted[1].path != "/s/6" {
		t.Fatalf("Delete = %+v", deleted)
	}
}

func TestTryReappliesTheRunningConnectionOnly(t *testing.T) {
	f := stagedNM()
	profile, err := f.network().Try(context.Background(), "wlan0", fixed, netip.Prefix{})
	if err != nil || profile != "3d6aea79-2a21-4855-aea6-1d4b1ede826e" {
		t.Fatalf("Try = %q, %v", profile, err)
	}
	if len(f.called(nmConnection+".Update2")) != 0 {
		t.Fatal("a trial wrote the profile")
	}
	reapplied := f.called(nmDevice + ".Reapply")
	if len(reapplied) != 1 || reapplied[0].path != "/d/wlan0" || reapplied[0].args[1] != uint64(7) || reapplied[0].args[2] != uint32(0) {
		t.Fatalf("Reapply = %+v", reapplied)
	}
	sent := reapplied[0].args[0].(settings)
	want := map[string]dbus.Variant{
		"method": v("manual"), "address-data": v(addressData("192.168.1.20", 24)), "gateway": v("192.168.1.1"),
		"dns-data": v([]string{"192.168.1.1"}), "dhcp-timeout": v(int32(30)), "route-data": v([]map[string]dbus.Variant{}),
	}
	if !reflect.DeepEqual(sent["ipv4"], want) {
		t.Fatalf("ipv4 sent = %v\nwant %v", sent["ipv4"], want)
	}
	for _, key := range legacy {
		if _, ok := sent["ipv6"][key]; ok {
			t.Errorf("ipv6 still carries the legacy %q", key)
		}
	}
	if !reflect.DeepEqual(sent["802-11-wireless"], wifiProfile()["802-11-wireless"]) {
		t.Fatal("a trial changed more than the IP settings")
	}
}

func TestATrialKeepsTheAddressTheInterfaceHad(t *testing.T) {
	was := netip.MustParsePrefix("192.168.50.104/24")
	for _, tc := range []struct {
		name string
		s    IPv4
		want []map[string]dbus.Variant
	}{
		{"fixed", fixed, append(addressData("192.168.1.20", 24), addressData("192.168.50.104", 24)...)},
		{"automatic", IPv4{Method: Auto}, addressData("192.168.50.104", 24)},
		{"the same address", manual("192.168.50.104/24", ""), addressData("192.168.50.104", 24)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := stagedNM()
			if _, err := f.network().Try(context.Background(), "wlan0", tc.s, was); err != nil {
				t.Fatal(err)
			}
			sent := f.called(nmDevice + ".Reapply")[0].args[0].(settings)
			if got := sent["ipv4"]["address-data"].Value(); !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("address-data = %v; want %v", got, tc.want)
			}
			if got := sent["ipv4"]["method"].Value(); got != tc.s.Method {
				t.Fatalf("method = %v", got)
			}
		})
	}
}

func TestTryLeavesTheHotspotAlone(t *testing.T) {
	f := stagedNM()
	if _, err := f.network().Try(context.Background(), "wlan1", fixed, netip.Prefix{}); err == nil {
		t.Fatal("Try changed the setup hotspot")
	}
	if len(f.called(nmDevice+".Reapply")) != 0 {
		t.Fatal("the hotspot was reapplied")
	}
}

func TestKeepSavesTheProfileToDiskWithoutSecrets(t *testing.T) {
	f := stagedNM()
	if err := f.network().Keep(context.Background(), "e2021e74-8369-3a01-a0f4-ef98496701d9", IPv4{Method: Auto}); err != nil {
		t.Fatal(err)
	}
	updates := f.called(nmConnection + ".Update2")
	if len(updates) != 1 || updates[0].path != "/s/2" || updates[0].args[1] != toDisk {
		t.Fatalf("Update2 = %+v", updates)
	}
	sent := updates[0].args[0].(settings)
	want := map[string]dbus.Variant{"method": v("auto"), "address-data": v([]map[string]dbus.Variant{})}
	if !reflect.DeepEqual(sent["ipv4"], want) {
		t.Fatalf("ipv4 saved = %v\nwant %v", sent["ipv4"], want)
	}
	if !reflect.DeepEqual(sent["connection"], wiredProfile()["connection"]) || len(sent) != 2 {
		t.Fatalf("saved %v", sent)
	}

	f = stagedNM()
	if err := f.network().Keep(context.Background(), "3d6aea79-2a21-4855-aea6-1d4b1ede826e", fixed); err != nil {
		t.Fatal(err)
	}
	saved := f.called(nmConnection + ".Update2")[0].args[0].(settings)
	if !reflect.DeepEqual(saved["802-11-wireless-security"], map[string]dbus.Variant{"key-mgmt": v("wpa-psk")}) {
		t.Fatalf("the security section sent = %v", saved["802-11-wireless-security"])
	}
}

func TestRestoreReappliesTheSavedProfile(t *testing.T) {
	f := stagedNM()
	if err := f.network().Restore(context.Background(), "end0"); err != nil {
		t.Fatal(err)
	}
	reapplied := f.called(nmDevice + ".Reapply")
	if len(reapplied) != 1 || reapplied[0].path != "/d/end0" || len(reapplied[0].args[0].(settings)) != 0 || reapplied[0].args[1] != uint64(0) {
		t.Fatalf("Reapply = %+v", reapplied)
	}
	for name, fail := range map[string]map[string]error{
		"a device that is down": {nmDevice + ".Reapply": dbus.NewError(notActive, []any{"Device is not activated"})},
		"a device that is gone": {nm + ".GetDeviceByIpIface": dbus.NewError(unknownDevice, nil)},
	} {
		f = stagedNM()
		f.fail = fail
		if err := f.network().Restore(context.Background(), "end0"); err != nil {
			t.Errorf("%s: Restore = %v", name, err)
		}
	}
	f = stagedNM()
	f.fail = map[string]error{nmDevice + ".Reapply": errors.New("no reply")}
	if err := f.network().Restore(context.Background(), "end0"); err == nil {
		t.Error("a Reapply that got no answer counts as restored")
	}
}

func TestLeasedIsTheDHCPAddress(t *testing.T) {
	f := stagedNM()
	address, err := f.network().Leased(context.Background(), "wlan0")
	if err != nil || address.IsValid() {
		t.Fatalf("Leased without DHCP = %v, %v", address, err)
	}
	f.objects["/d/wlan0"][nmDevice]["Dhcp4Config"] = v(dbus.ObjectPath("/dhcp4/1"))
	f.objects["/dhcp4/1"] = map[string]map[string]dbus.Variant{nm + ".DHCP4Config": {"Options": v(map[string]dbus.Variant{"ip_address": v("192.168.50.104")})}}
	address, err = f.network().Leased(context.Background(), "wlan0")
	if err != nil || address != netip.MustParseAddr("192.168.50.104") {
		t.Fatalf("Leased = %v, %v", address, err)
	}
}
