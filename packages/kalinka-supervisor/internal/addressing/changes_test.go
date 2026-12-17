package addressing

import (
	"context"
	"errors"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"time"
)

type fakeNetwork struct {
	mu         sync.Mutex
	interfaces []Interface
	calls      []string
	tried      IPv4
	was        netip.Prefix
	kept       IPv4
	failTry    error
	failKeep   error
	// failRestore fails this many restores before one succeeds.
	failRestore int
	failSave    error
	saved       IPv4
	// saving, when set, holds Save until it is closed.
	saving chan struct{}
	lease  netip.Addr
}

func newFakeNetwork() *fakeNetwork {
	return &fakeNetwork{interfaces: []Interface{
		{Name: "eth0", Kind: Wired, Connected: true, Connection: &Connection{Name: "Wired connection 1", Saved: IPv4{Method: Auto}, Current: Config{Address: old}}},
		{Name: "eth1", Kind: Wired, Connection: &Connection{Name: "Wired connection 2", Saved: IPv4{Method: Auto}}},
		{Name: "wlan0", Kind: WiFi},
	}}
}

func (f *fakeNetwork) record(call string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, call)
}

func (f *fakeNetwork) called() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.calls)
}

func (f *fakeNetwork) Interfaces(context.Context) ([]Interface, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.interfaces, nil
}

func (f *fakeNetwork) Try(_ context.Context, iface string, s IPv4, was netip.Prefix) (string, error) {
	f.record("try " + iface)
	f.mu.Lock()
	defer f.mu.Unlock()
	f.tried, f.was = s, was
	return "uuid-" + iface, f.failTry
}

func (f *fakeNetwork) Keep(_ context.Context, profile string, s IPv4) error {
	f.record("keep " + profile)
	f.mu.Lock()
	defer f.mu.Unlock()
	f.kept = s
	return f.failKeep
}

func (f *fakeNetwork) Restore(_ context.Context, iface string) error {
	f.record("restore " + iface)
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failRestore > 0 {
		f.failRestore--
		return errors.New("NetworkManager is not answering")
	}
	return nil
}

func (f *fakeNetwork) Save(_ context.Context, iface string, s IPv4) error {
	f.record("save " + iface)
	if f.saving != nil {
		<-f.saving
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.saved = s
	return f.failSave
}

func (f *fakeNetwork) Leased(context.Context, string) (netip.Addr, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.lease, nil
}

func (f *fakeNetwork) setLease(a netip.Addr) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.lease = a
}

type harness struct {
	changes *Changes
	network *fakeNetwork
	state   string
	kept    chan string
}

func start(t *testing.T, network *fakeNetwork, prepare func(*Changes)) harness {
	t.Helper()
	h := harness{network: network, state: t.TempDir(), kept: make(chan string, 1)}
	h.changes = New(network, h.state, func(iface string) { h.kept <- iface })
	h.changes.poll, h.changes.retry = time.Millisecond, time.Millisecond
	if prepare != nil {
		prepare(h.changes)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		h.changes.Run(ctx)
	}()
	t.Cleanup(func() {
		cancel()
		<-done
	})
	return h
}

func (h harness) journaled() bool {
	_, err := os.Stat(filepath.Join(h.state, "ipv4-change.json"))
	return err == nil
}

// settled waits for the last change to leave Applying and Confirming.
func (h harness) settled(t *testing.T) Change {
	t.Helper()
	return h.waitFor(t, func(c Change) bool { return c.State == Kept || c.State == Reverted })
}

func (h harness) waitFor(t *testing.T, ok func(Change) bool) Change {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		report, err := h.changes.Report(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		if report.Change != nil && ok(*report.Change) {
			return *report.Change
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("the change did not get there")
	return Change{}
}

var (
	fixed = manual("192.168.1.20/24", "192.168.1.1", "192.168.1.1")
	old   = netip.MustParsePrefix("192.168.1.23/24")
)

func TestNothingChangesBeforeApply(t *testing.T) {
	h := start(t, newFakeNetwork(), nil)
	change, err := h.changes.Begin(context.Background(), "eth0", fixed)
	if err != nil {
		t.Fatal(err)
	}
	if change.State != Applying || len(change.Token) != 32 || change.Interface != "eth0" {
		t.Fatalf("Begin = %+v", change)
	}
	if !h.journaled() || !h.changes.ChangingNetwork() {
		t.Fatal("an admitted change is neither recorded nor holding the network")
	}
	time.Sleep(20 * time.Millisecond)
	if calls := h.network.called(); len(calls) != 0 {
		t.Fatalf("the network changed before Apply: %v", calls)
	}
}

func TestBeginRefuses(t *testing.T) {
	h := start(t, newFakeNetwork(), nil)
	for _, tc := range []struct {
		iface string
		s     IPv4
		want  error
	}{
		{"eth0", manual("192.168.1.0/24", ""), ErrAddress},
		{"wlan0", fixed, ErrNoConnection},
		{"eth9", fixed, ErrNoConnection},
	} {
		if _, err := h.changes.Begin(context.Background(), tc.iface, tc.s); !errors.Is(err, tc.want) {
			t.Errorf("Begin(%s, %+v) = %v; want %v", tc.iface, tc.s, err, tc.want)
		}
	}
	if h.journaled() || h.changes.ChangingNetwork() {
		t.Fatal("a refused change was recorded")
	}
	if _, err := h.changes.Begin(context.Background(), "eth0", fixed); err != nil {
		t.Fatal(err)
	}
	if _, err := h.changes.Begin(context.Background(), "eth0", IPv4{Method: Auto}); !errors.Is(err, ErrBusy) {
		t.Fatalf("a second change while the first is open = %v", err)
	}
}

func TestEthernetWithNothingUpIsSavedAtOnce(t *testing.T) {
	for _, profile := range []*Connection{{Name: "Wired connection 2", Saved: IPv4{Method: Auto}}, nil} {
		network := newFakeNetwork()
		network.interfaces[1].Connection = profile
		h := start(t, network, nil)
		change, err := h.changes.Begin(context.Background(), "eth1", fixed)
		if err != nil || change.State != Kept || change.Token != "" {
			t.Fatalf("Begin = %+v, %v", change, err)
		}
		h.changes.Apply()
		time.Sleep(10 * time.Millisecond)
		if got, want := network.called(), []string{"save eth1"}; !slices.Equal(got, want) {
			t.Fatalf("calls = %v; want %v", got, want)
		}
		if network.saved.Address != fixed.Address || h.journaled() || h.changes.ChangingNetwork() {
			t.Fatalf("saved %+v, journaled %v", network.saved, h.journaled())
		}
		if c := h.settled(t); c.State != Kept || c.Interface != "eth1" {
			t.Fatalf("change = %+v", c)
		}
		if _, err := h.changes.Confirm(context.Background(), "", fixed.Address.Addr()); !errors.Is(err, ErrNotConfirmable) {
			t.Fatalf("confirming a saved change = %v", err)
		}
		if _, err := h.changes.Begin(context.Background(), "eth1", IPv4{Method: Auto}); err != nil {
			t.Fatalf("another change after it = %v", err)
		}
	}
}

func TestASaveUnderWayCannotBeConfirmed(t *testing.T) {
	network := newFakeNetwork()
	network.saving = make(chan struct{})
	h := start(t, network, nil)
	begun := make(chan error, 1)
	go func() {
		_, err := h.changes.Begin(context.Background(), "eth1", fixed)
		begun <- err
	}()
	for !slices.Contains(network.called(), "save eth1") {
		time.Sleep(time.Millisecond)
	}
	if _, err := h.changes.Confirm(context.Background(), "", fixed.Address.Addr()); !errors.Is(err, ErrNotConfirmable) {
		t.Fatalf("Confirm during the save = %v", err)
	}
	close(network.saving)
	if err := <-begun; err != nil {
		t.Fatalf("Begin = %v", err)
	}
	if _, err := h.changes.Begin(context.Background(), "eth1", IPv4{Method: Auto}); err != nil {
		t.Fatalf("a change after it = %v", err)
	}
}

func TestEthernetSettingsThatCannotBeSavedAreReported(t *testing.T) {
	network := newFakeNetwork()
	network.failSave = errors.New("read-only file system")
	h := start(t, network, nil)
	if _, err := h.changes.Begin(context.Background(), "eth1", fixed); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("Begin = %v", err)
	}
	if c := h.settled(t); c.State != Reverted || c.Reason != NotSaved {
		t.Fatalf("change = %+v", c)
	}
}

func TestAConfirmationAtTheNewAddressKeepsTheChange(t *testing.T) {
	h := start(t, newFakeNetwork(), nil)
	change, err := h.changes.Begin(context.Background(), "eth0", fixed)
	if err != nil {
		t.Fatal(err)
	}
	h.changes.Apply()
	h.changes.Apply()
	h.waitFor(t, func(c Change) bool { return c.State == Confirming })
	if _, err := h.changes.Confirm(context.Background(), "not the token", fixed.Address.Addr()); !errors.Is(err, ErrNotConfirmable) {
		t.Fatalf("a wrong token = %v", err)
	}
	if _, err := h.changes.Confirm(context.Background(), change.Token, netip.MustParseAddr("192.168.1.23")); !errors.Is(err, ErrWrongAddress) {
		t.Fatalf("a confirmation through the old address = %v", err)
	}
	kept, err := h.changes.Confirm(context.Background(), change.Token, netip.MustParseAddr("::ffff:192.168.1.20"))
	if err != nil || kept.State != Kept {
		t.Fatalf("Confirm = %+v, %v", kept, err)
	}
	if got, want := h.network.called(), []string{"try eth0", "keep uuid-eth0", "restore eth0"}; !slices.Equal(got, want) {
		t.Fatalf("calls = %v; want %v", got, want)
	}
	if h.network.was != old {
		t.Fatalf("the trial dropped the old address: %v", h.network.was)
	}
	if h.network.kept.Address != fixed.Address {
		t.Fatalf("kept %+v", h.network.kept)
	}
	if iface := <-h.kept; iface != "eth0" {
		t.Fatalf("kept reported %q", iface)
	}
	if h.journaled() || h.changes.ChangingNetwork() {
		t.Fatal("a kept change is still open")
	}
	if _, err := h.changes.Confirm(context.Background(), change.Token, fixed.Address.Addr()); !errors.Is(err, ErrNotConfirmable) {
		t.Fatalf("confirming again = %v", err)
	}
}

func TestAConfirmationAheadOfTheTrialWaitsForIt(t *testing.T) {
	network := newFakeNetwork()
	h := start(t, network, nil)
	change, err := h.changes.Begin(context.Background(), "eth0", fixed)
	if err != nil {
		t.Fatal(err)
	}
	confirmed := make(chan Change, 1)
	go func() {
		c, _ := h.changes.Confirm(context.Background(), change.Token, fixed.Address.Addr())
		confirmed <- c
	}()
	time.Sleep(10 * time.Millisecond)
	h.changes.Apply()
	if c := <-confirmed; c.State != Kept {
		t.Fatalf("Confirm = %+v", c)
	}
	if got, want := network.called(), []string{"try eth0", "keep uuid-eth0", "restore eth0"}; !slices.Equal(got, want) {
		t.Fatalf("calls = %v; want %v", got, want)
	}
}

func TestAnUnconfirmedChangeIsReverted(t *testing.T) {
	h := start(t, newFakeNetwork(), func(c *Changes) { c.window = 20 * time.Millisecond })
	if _, err := h.changes.Begin(context.Background(), "eth0", fixed); err != nil {
		t.Fatal(err)
	}
	h.changes.Apply()
	if c := h.settled(t); c.State != Reverted || c.Reason != NotConfirmed {
		t.Fatalf("change = %+v", c)
	}
	if got, want := h.network.called(), []string{"try eth0", "restore eth0"}; !slices.Equal(got, want) {
		t.Fatalf("calls = %v; want %v", got, want)
	}
	if h.journaled() || h.changes.ChangingNetwork() {
		t.Fatal("a reverted change is still open")
	}
	if _, err := h.changes.Begin(context.Background(), "eth0", fixed); err != nil {
		t.Fatalf("a new change after a reverted one = %v", err)
	}
}

func TestARefusedOrUnsavedChangeIsReverted(t *testing.T) {
	for _, tc := range []struct {
		name   string
		break_ func(*fakeNetwork)
		reason string
		calls  []string
	}{
		{"refused", func(n *fakeNetwork) { n.failTry = errors.New("Can't reapply") }, NotApplied, []string{"try eth0", "restore eth0"}},
		{"not saved", func(n *fakeNetwork) { n.failKeep = errors.New("read-only file system") }, NotSaved, []string{"try eth0", "keep uuid-eth0", "restore eth0"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			network := newFakeNetwork()
			tc.break_(network)
			h := start(t, network, nil)
			change, err := h.changes.Begin(context.Background(), "eth0", fixed)
			if err != nil {
				t.Fatal(err)
			}
			h.changes.Apply()
			if tc.reason == NotSaved {
				h.waitFor(t, func(c Change) bool { return c.State == Confirming })
				if c, err := h.changes.Confirm(context.Background(), change.Token, fixed.Address.Addr()); err != nil || c.State != Reverted {
					t.Fatalf("Confirm = %+v, %v", c, err)
				}
			}
			if c := h.settled(t); c.State != Reverted || c.Reason != tc.reason {
				t.Fatalf("change = %+v", c)
			}
			if got := h.network.called(); !slices.Equal(got, tc.calls) {
				t.Fatalf("calls = %v; want %v", got, tc.calls)
			}
			select {
			case iface := <-h.kept:
				t.Fatalf("kept reported %q", iface)
			default:
			}
		})
	}
}

func TestAutomaticIsConfirmedAtTheAddressDHCPGave(t *testing.T) {
	network := newFakeNetwork()
	network.interfaces[0].Connection.Saved = fixed
	h := start(t, network, nil)
	change, err := h.changes.Begin(context.Background(), "eth0", IPv4{Method: Auto})
	if err != nil {
		t.Fatal(err)
	}
	h.changes.Apply()
	h.waitFor(t, func(c Change) bool { return c.State == Confirming })
	if _, err := h.changes.Confirm(context.Background(), change.Token, old.Addr()); !errors.Is(err, ErrWrongAddress) {
		t.Fatalf("a confirmation before DHCP gave an address = %v", err)
	}
	leased := netip.MustParseAddr("192.168.1.57")
	network.setLease(leased)
	if c := h.waitFor(t, func(c Change) bool { return c.Target().IsValid() }); c.Target() != leased || c.State != Confirming {
		t.Fatalf("change = %+v", c)
	}
	if network.was != old {
		t.Fatalf("the trial dropped the old address: %v", network.was)
	}
	if _, err := h.changes.Confirm(context.Background(), change.Token, old.Addr()); !errors.Is(err, ErrWrongAddress) {
		t.Fatalf("a confirmation through the old address = %v", err)
	}
	kept, err := h.changes.Confirm(context.Background(), change.Token, leased)
	if err != nil || kept.State != Kept || kept.Target() != leased {
		t.Fatalf("Confirm = %+v, %v", kept, err)
	}
	if network.kept.Method != Auto {
		t.Fatalf("kept %+v", network.kept)
	}
	if got, want := network.called(), []string{"try eth0", "keep uuid-eth0", "restore eth0"}; !slices.Equal(got, want) {
		t.Fatalf("calls = %v; want %v", got, want)
	}
}

func TestAnAutomaticAddressNobodyConfirmsIsReverted(t *testing.T) {
	network := newFakeNetwork()
	network.lease = netip.MustParseAddr("192.168.1.57")
	h := start(t, network, func(c *Changes) { c.window = 20 * time.Millisecond })
	if _, err := h.changes.Begin(context.Background(), "eth0", IPv4{Method: Auto}); err != nil {
		t.Fatal(err)
	}
	h.changes.Apply()
	if c := h.settled(t); c.State != Reverted || c.Reason != NotConfirmed {
		t.Fatalf("change = %+v", c)
	}
}

func TestAKeptChangeStaysKeptWhenTheOldAddressLingers(t *testing.T) {
	network := newFakeNetwork()
	network.failRestore = 1
	h := start(t, network, nil)
	change, err := h.changes.Begin(context.Background(), "eth0", fixed)
	if err != nil {
		t.Fatal(err)
	}
	h.changes.Apply()
	if c, err := h.changes.Confirm(context.Background(), change.Token, fixed.Address.Addr()); err != nil || c.State != Kept {
		t.Fatalf("Confirm = %+v, %v", c, err)
	}
	if got, want := network.called(), []string{"try eth0", "keep uuid-eth0", "restore eth0"}; !slices.Equal(got, want) {
		t.Fatalf("calls = %v; want %v", got, want)
	}
}

func TestAutomaticWithoutDHCPIsReverted(t *testing.T) {
	h := start(t, newFakeNetwork(), func(c *Changes) { c.leaseWait = 20 * time.Millisecond })
	if _, err := h.changes.Begin(context.Background(), "eth0", IPv4{Method: Auto}); err != nil {
		t.Fatal(err)
	}
	h.changes.Apply()
	if c := h.settled(t); c.State != Reverted || c.Reason != NoLease {
		t.Fatalf("change = %+v", c)
	}
}

func TestARestoreIsRetriedUntilItTakes(t *testing.T) {
	network := newFakeNetwork()
	network.failRestore = 2
	h := start(t, network, func(c *Changes) { c.window = time.Millisecond })
	if _, err := h.changes.Begin(context.Background(), "eth0", fixed); err != nil {
		t.Fatal(err)
	}
	h.changes.Apply()
	if c := h.settled(t); c.State != Reverted {
		t.Fatalf("change = %+v", c)
	}
	if got, want := h.network.called(), []string{"try eth0", "restore eth0", "restore eth0", "restore eth0"}; !slices.Equal(got, want) {
		t.Fatalf("calls = %v; want %v", got, want)
	}
}

func TestAChangeLeftOpenIsRevertedAtTheNextStart(t *testing.T) {
	state := t.TempDir()
	first := New(newFakeNetwork(), state, nil)
	if _, err := first.Begin(context.Background(), "eth0", fixed); err != nil {
		t.Fatal(err)
	}
	network := newFakeNetwork()
	network.failRestore = 1
	h := harness{network: network, state: state}
	h.changes = New(network, state, nil)
	h.changes.retry = time.Millisecond
	if h.changes.ChangingNetwork() {
		t.Fatal("a change being reverted holds off a reboot, which would revert it too")
	}
	if _, err := h.changes.Begin(context.Background(), "eth0", fixed); !errors.Is(err, ErrBusy) {
		t.Fatalf("a change before the one left open is restored = %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go h.changes.Run(ctx)
	if c := h.settled(t); c.State != Reverted || c.Reason != Interrupted || c.Interface != "eth0" {
		t.Fatalf("change = %+v", c)
	}
	if got, want := network.called(), []string{"restore eth0", "restore eth0"}; !slices.Equal(got, want) {
		t.Fatalf("calls = %v; want %v", got, want)
	}
	if h.journaled() {
		t.Fatal("the restored change is still recorded")
	}
}

func TestAnUnreadableRecordIsDropped(t *testing.T) {
	state := t.TempDir()
	if err := os.WriteFile(filepath.Join(state, "ipv4-change.json"), []byte("{"), 0600); err != nil {
		t.Fatal(err)
	}
	changes := New(newFakeNetwork(), state, nil)
	if changes.ChangingNetwork() {
		t.Fatal("an unreadable record holds the network")
	}
	if _, err := os.Stat(changes.journal); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("the unreadable record stayed")
	}
}

func TestSimulatedConfirmsFromAnywhere(t *testing.T) {
	changes := NewSimulated(t.TempDir())
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go changes.Run(ctx)
	change, err := changes.Begin(ctx, "wlan0", fixed)
	if err != nil {
		t.Fatal(err)
	}
	changes.Apply()
	h := harness{changes: changes}
	h.waitFor(t, func(c Change) bool { return c.State == Confirming })
	kept, err := changes.Confirm(ctx, change.Token, netip.MustParseAddr("127.0.0.1"))
	if err != nil || kept.State != Kept {
		t.Fatalf("Confirm = %+v, %v", kept, err)
	}
	report, _ := changes.Report(ctx)
	wifi := report.Interfaces[1].Connection
	if wifi.Saved.Address != fixed.Address || wifi.Current.Address != fixed.Address {
		t.Fatalf("the simulated Wi-Fi = %+v", wifi)
	}
}
