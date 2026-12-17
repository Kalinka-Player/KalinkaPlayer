package addressing

import (
	"cmp"
	"context"
	"errors"
	"slices"
	"unicode/utf8"

	"github.com/godbus/dbus/v5"
)

// SavedNetwork is a Wi-Fi network the box keeps a profile for.
type SavedNetwork struct {
	SSID  string `json:"ssid"`
	InUse bool   `json:"in_use"`
}

var (
	ErrInUse          = errors.New("the box is connected to that network")
	ErrUnknownNetwork = errors.New("no saved network has that name")
)

// Saved is the box's list of Wi-Fi networks it can join again; NetworkManager
// is the production one.
type Saved interface {
	// SavedNetworks lists them, the one in use first, then the latest used. A
	// network saved more than once, as each join saves it again, is listed once.
	SavedNetworks(ctx context.Context) ([]SavedNetwork, error)
	// Forget deletes every profile saved for ssid; not the network in use.
	Forget(ctx context.Context, ssid string) error
}

func (n *NetworkManager) SavedNetworks(ctx context.Context) ([]SavedNetwork, error) {
	s, err := n.open()
	if err != nil {
		return nil, err
	}
	defer s.Close()
	profiles, inUse, err := s.wifiProfiles(ctx)
	if err != nil {
		return nil, err
	}
	used := map[string]uint64{}
	networks := map[string]*SavedNetwork{}
	for path, profile := range profiles {
		ssid := ssidOf(profile)
		network := networks[ssid]
		if network == nil {
			network = &SavedNetwork{SSID: ssid}
			networks[ssid] = network
		}
		network.InUse = network.InUse || inUse[path]
		used[ssid] = max(used[ssid], value[uint64](profile["connection"], "timestamp"))
	}
	result := make([]SavedNetwork, 0, len(networks))
	for _, network := range networks {
		result = append(result, *network)
	}
	slices.SortFunc(result, func(a, b SavedNetwork) int {
		inUseFirst := func(n SavedNetwork) int {
			if n.InUse {
				return 0
			}
			return 1
		}
		return cmp.Or(cmp.Compare(inUseFirst(a), inUseFirst(b)), cmp.Compare(used[b.SSID], used[a.SSID]), cmp.Compare(a.SSID, b.SSID))
	})
	return result, nil
}

func (n *NetworkManager) Forget(ctx context.Context, ssid string) error {
	s, err := n.open()
	if err != nil {
		return err
	}
	defer s.Close()
	profiles, inUse, err := s.wifiProfiles(ctx)
	if err != nil {
		return err
	}
	var doomed []dbus.ObjectPath
	for path, profile := range profiles {
		if ssidOf(profile) != ssid {
			continue
		}
		if inUse[path] {
			return ErrInUse
		}
		doomed = append(doomed, path)
	}
	if len(doomed) == 0 {
		return ErrUnknownNetwork
	}
	slices.Sort(doomed)
	for _, path := range doomed {
		if _, err := s.Call(ctx, path, nmConnection+".Delete"); err != nil {
			return err
		}
	}
	return nil
}

// wifiProfiles is the profiles that join a Wi-Fi network, and which profiles are in use.
func (s session) wifiProfiles(ctx context.Context) (map[dbus.ObjectPath]settings, map[dbus.ObjectPath]bool, error) {
	inUse, err := s.inUse(ctx)
	if err != nil {
		return nil, nil, err
	}
	profiles, err := s.profiles(ctx)
	if err != nil {
		return nil, nil, err
	}
	for path, profile := range profiles {
		if ssidOf(profile) == "" {
			delete(profiles, path)
		}
	}
	return profiles, inUse, nil
}

// ssidOf is the network a profile joins, empty for one that joins none, as
// a hotspot's does, or whose name is not text.
func ssidOf(profile settings) string {
	wireless, ok := profile["802-11-wireless"]
	if !ok || value[string](profile["connection"], "type") != "802-11-wireless" {
		return ""
	}
	if mode := value[string](wireless, "mode"); mode != "" && mode != "infrastructure" {
		return ""
	}
	ssid := value[[]byte](wireless, "ssid")
	if !utf8.Valid(ssid) {
		return ""
	}
	return string(ssid)
}
