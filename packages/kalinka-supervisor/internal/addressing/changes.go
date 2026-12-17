package addressing

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log/slog"
	"math"
	"net/netip"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// Network is what Changes reads and changes; NetworkManager is the production one.
type Network interface {
	// Interfaces lists the box's Ethernet and Wi-Fi interfaces with the connection each has up.
	Interfaces(context.Context) ([]Interface, error)
	// Try runs the connection up on iface with s, and with the address was as
	// well where it is valid, leaving its saved profile as it is; it returns
	// that profile's identity for Keep.
	Try(ctx context.Context, iface string, s IPv4, was netip.Prefix) (profile string, err error)
	// Keep saves s in profile.
	Keep(ctx context.Context, profile string, s IPv4) error
	// Restore runs the connection up on iface with its saved profile again,
	// and with nothing Try added; an interface with nothing up has nothing to
	// restore.
	Restore(ctx context.Context, iface string) error
	// Save writes s to the profile Ethernet iface comes up with, making one
	// if it has none; for an interface with nothing up.
	Save(ctx context.Context, iface string, s IPv4) error
	// Leased is the address DHCP gave iface, invalid while it has none.
	Leased(ctx context.Context, iface string) (netip.Addr, error)
}

// States a change goes through: Applying until Try, Confirming until a client
// confirms it at its new address, then Kept; or Reverting, then Reverted. An
// automatic change has no address to confirm at until DHCP gives one.
const (
	Applying   = "applying"
	Confirming = "confirming"
	Reverting  = "reverting"
	Kept       = "kept"
	Reverted   = "reverted"
)

// Reasons a change was reverted.
const (
	NotApplied   = "not_applied"
	NotConfirmed = "not_confirmed"
	NoLease      = "no_address"
	NotSaved     = "not_saved"
	Interrupted  = "interrupted"
)

var (
	ErrBusy             = errors.New("another address change is in progress")
	ErrNoConnection     = errors.New("no connection is up on that interface")
	ErrNotConfirmable   = errors.New("no address change waits for this confirmation")
	ErrWrongAddress     = errors.New("the confirmation did not reach the new address")
	ErrUnavailable      = errors.New("the network configuration did not answer")
	ErrJournalUnwritten = errors.New("the change could not be recorded")
)

const (
	// Window is how long a client has to reach the box at its new address.
	Window = 2 * time.Minute
	// LeaseWait is how long DHCP has to give an address after a change to automatic.
	LeaseWait = time.Minute
	// networkTimeout bounds one call into the network configuration.
	networkTimeout = 15 * time.Second
)

// Change is a view of the last change: its Token only for the client that asked for it.
type Change struct {
	Interface string
	Settings  IPv4
	// Leased is the address DHCP gave an automatic change, invalid until then.
	Leased   netip.Addr
	Token    string
	State    string
	Reason   string
	Deadline time.Time
}

// Target is the address the change is confirmed at, invalid while an
// automatic one waits for DHCP.
func (c Change) Target() netip.Addr {
	if c.Settings.Method == Auto {
		return c.Leased
	}
	return c.Settings.Address.Addr()
}

// MarshalJSON writes the control API's shape, never the token.
func (c Change) MarshalJSON() ([]byte, error) {
	var address *string
	if target := c.Target(); target.IsValid() {
		a := target.String()
		address = &a
	}
	var remaining *int
	if c.State == Confirming {
		r := int(math.Ceil(max(0, time.Until(c.Deadline).Seconds())))
		remaining = &r
	}
	return json.Marshal(struct {
		State     string  `json:"state"`
		Interface string  `json:"interface"`
		Method    *string `json:"method"`
		Address   *string `json:"address"`
		Remaining *int    `json:"remaining_seconds"`
		Reason    *string `json:"reason"`
	}{c.State, c.Interface, orNull(c.Settings.Method), address, remaining, orNull(c.Reason)})
}

func orNull(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}

// Report is the box's interfaces and its last change, nil before the first.
type Report struct {
	Interfaces []Interface `json:"interfaces"`
	Change     *Change     `json:"change"`
}

type change struct {
	Change
	// was is the address the interface had, which it keeps through the trial
	// so a client can still follow the change from there.
	was       netip.Prefix
	profile   string
	handed    bool
	confirmed chan struct{}
	settled   chan struct{}
}

func (c *change) final() bool { return c.State == Kept || c.State == Reverted }

type journalEntry struct {
	Interface string `json:"interface"`
}

// Changes changes one interface's IPv4 settings at a time. Begin admits a
// change, Apply has Run carry it out, and Run keeps it once Confirm arrives
// at the new address, and otherwise restores the saved settings: at the
// deadline, or at the next Run after the supervisor stopped midway. Through
// the trial the interface keeps its old address too. Safe for concurrent use.
type Changes struct {
	network   Network
	journal   string
	kept      func(iface string)
	anywhere  bool
	window    time.Duration
	leaseWait time.Duration
	poll      time.Duration
	retry     time.Duration
	applied   chan *change

	mu      sync.Mutex
	current *change
}

// New changes network, recording a change under state until it is settled.
// A change the supervisor left unsettled when it last stopped holds off
// another until Run has restored the saved settings. kept, if set, hears of
// each interface whose change was saved.
func New(network Network, state string, kept func(iface string)) *Changes {
	c := &Changes{
		network: network, journal: filepath.Join(state, "ipv4-change.json"), kept: kept,
		window: Window, leaseWait: LeaseWait, poll: time.Second, retry: 10 * time.Second,
		applied: make(chan *change, 1),
	}
	if iface, ok := c.recorded(); ok {
		c.current = &change{Change: Change{Interface: iface, State: Reverting, Reason: Interrupted}, settled: make(chan struct{})}
	}
	return c
}

// ChangingNetwork reports whether a change is being tried, so nothing that
// would interrupt it may start. One being reverted does not count: a reboot
// would bring the saved settings back as well.
func (c *Changes) ChangingNetwork() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.current != nil && (c.current.State == Applying || c.current.State == Confirming)
}

func (c *Changes) busyLocked() bool {
	return c.current != nil && !c.current.final()
}

// Report lists the interfaces and the last change.
func (c *Changes) Report(ctx context.Context) (Report, error) {
	interfaces, err := c.network.Interfaces(ctx)
	if err != nil {
		return Report{}, ErrUnavailable
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	report := Report{Interfaces: interfaces}
	if c.current != nil {
		view := c.current.Change
		report.Change = &view
	}
	return report, nil
}

// Begin admits s for the connection up on iface and records it, so a
// supervisor that stops before the change settles restores the saved
// settings when it starts again. Nothing changes on the network until Apply.
// Ethernet with nothing up takes s at once, and the change is already Kept.
func (c *Changes) Begin(ctx context.Context, iface string, s IPv4) (Change, error) {
	if err := s.Validate(); err != nil {
		return Change{}, err
	}
	c.mu.Lock()
	busy := c.busyLocked()
	c.mu.Unlock()
	if busy {
		return Change{}, ErrBusy
	}
	interfaces, err := c.network.Interfaces(ctx)
	if err != nil {
		return Change{}, ErrUnavailable
	}
	target := find(interfaces, iface)
	if target == nil || target.Connected && target.Connection == nil || !target.Connected && target.Kind != Wired {
		return Change{}, ErrNoConnection
	}
	c.mu.Lock()
	if c.busyLocked() {
		c.mu.Unlock()
		return Change{}, ErrBusy
	}
	if !target.Connected {
		// Handed already: Run has nothing to try it on.
		ch := &change{Change: Change{Interface: iface, Settings: s, State: Applying}, handed: true, settled: make(chan struct{})}
		c.current = ch
		c.mu.Unlock()
		return c.save(ctx, ch)
	}
	defer c.mu.Unlock()
	if err := c.record(iface); err != nil {
		return Change{}, ErrJournalUnwritten
	}
	c.current = &change{
		Change:    Change{Interface: iface, Settings: s, Token: token(), State: Applying},
		was:       target.Connection.Current.Address,
		confirmed: make(chan struct{}),
		settled:   make(chan struct{}),
	}
	return c.current.Change, nil
}

func find(interfaces []Interface, name string) *Interface {
	for i := range interfaces {
		if interfaces[i].Name == name {
			return &interfaces[i]
		}
	}
	return nil
}

// save gives Ethernet with nothing up its settings straight away: there is
// no connection to try them on, and none to lose.
func (c *Changes) save(ctx context.Context, ch *change) (Change, error) {
	saving, cancel := context.WithTimeout(ctx, networkTimeout)
	err := c.network.Save(saving, ch.Interface, ch.Settings)
	cancel()
	if err != nil {
		slog.Warn("IPv4 settings not saved", "interface", ch.Interface, "error", err)
		c.settle(ch, Reverted, NotSaved)
		return Change{}, ErrUnavailable
	}
	c.settle(ch, Kept, "")
	slog.Info("IPv4 settings saved for when the interface comes up", "interface", ch.Interface, "method", ch.Settings.Method, "address", ch.Settings.Address)
	c.mu.Lock()
	defer c.mu.Unlock()
	return ch.Change, nil
}

func token() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

// Apply hands the change Begin admitted to Run; call it once the client has
// its answer, which a new address would otherwise cut off.
func (c *Changes) Apply() {
	c.mu.Lock()
	ch := c.current
	ready := ch != nil && ch.State == Applying && !ch.handed
	if ready {
		ch.handed = true
	}
	c.mu.Unlock()
	// Begin admits nothing new until Run settles this one, so the buffer is free.
	if ready {
		c.applied <- ch
	}
}

// Confirm keeps the change token names once a client reached the box at its
// new address, and returns the change as it settled. A confirmation that
// overtakes the trial takes effect once the trial is up.
func (c *Changes) Confirm(ctx context.Context, token string, reached netip.Addr) (Change, error) {
	c.mu.Lock()
	ch := c.current
	// A change saved at once has no token and nothing to confirm.
	if ch == nil || ch.confirmed == nil || ch.State != Applying && ch.State != Confirming ||
		subtle.ConstantTimeCompare([]byte(token), []byte(ch.Token)) != 1 {
		c.mu.Unlock()
		return Change{}, ErrNotConfirmable
	}
	if target := ch.Target(); !c.anywhere && (!target.IsValid() || reached.Unmap() != target) {
		c.mu.Unlock()
		return Change{}, ErrWrongAddress
	}
	select {
	case <-ch.confirmed:
	default:
		close(ch.confirmed)
	}
	c.mu.Unlock()
	select {
	case <-ch.settled:
	case <-ctx.Done():
		return Change{}, ctx.Err()
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	return ch.Change, nil
}

// Run carries changes out until ctx ends, first restoring the saved settings
// of one the supervisor left unsettled when it last stopped.
func (c *Changes) Run(ctx context.Context) {
	c.mu.Lock()
	left := c.current
	leftover := left != nil && left.State == Reverting
	c.mu.Unlock()
	if leftover {
		slog.Warn("Restoring the saved IPv4 settings of a change the supervisor did not settle", "interface", left.Interface)
		c.revert(ctx, left, Interrupted)
	}
	for {
		select {
		case <-ctx.Done():
			return
		case ch := <-c.applied:
			c.follow(ctx, ch)
		}
	}
}

func (c *Changes) follow(ctx context.Context, ch *change) {
	trying, cancel := context.WithTimeout(ctx, networkTimeout)
	profile, err := c.network.Try(trying, ch.Interface, ch.Settings, ch.was)
	cancel()
	if err != nil {
		slog.Warn("IPv4 change not applied", "interface", ch.Interface, "error", err)
		c.revert(ctx, ch, NotApplied)
		return
	}
	wait := c.window
	if ch.Settings.Method == Auto {
		wait = c.leaseWait
	}
	c.mu.Lock()
	ch.profile, ch.State, ch.Deadline = profile, Confirming, time.Now().Add(wait)
	c.mu.Unlock()
	if ch.Settings.Method == Auto && !c.awaitLease(ctx, ch) {
		return
	}
	c.mu.Lock()
	target := ch.Target()
	c.mu.Unlock()
	slog.Info("IPv4 change applied; waiting for confirmation", "interface", ch.Interface, "method", ch.Settings.Method, "address", target)
	deadline := time.NewTimer(c.window)
	defer deadline.Stop()
	select {
	case <-ctx.Done():
	case <-ch.confirmed:
		c.keep(ctx, ch)
	case <-deadline.C:
		c.revert(ctx, ch, NotConfirmed)
	}
}

// awaitLease waits for DHCP to give an automatic change its address, and
// restores the saved settings if none comes in time.
func (c *Changes) awaitLease(ctx context.Context, ch *change) bool {
	slog.Info("IPv4 change applied; waiting for an address", "interface", ch.Interface)
	deadline := time.NewTimer(c.leaseWait)
	defer deadline.Stop()
	ticker := time.NewTicker(c.poll)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return false
		case <-ticker.C:
			asking, cancel := context.WithTimeout(ctx, networkTimeout)
			address, err := c.network.Leased(asking, ch.Interface)
			cancel()
			if err == nil && address.IsValid() {
				c.mu.Lock()
				ch.Leased, ch.Deadline = address, time.Now().Add(c.window)
				c.mu.Unlock()
				return true
			}
		case <-deadline.C:
			c.revert(ctx, ch, NoLease)
			return false
		}
	}
}

func (c *Changes) keep(ctx context.Context, ch *change) {
	saving, cancel := context.WithTimeout(ctx, networkTimeout)
	err := c.network.Keep(saving, ch.profile, ch.Settings)
	cancel()
	if err != nil {
		slog.Warn("IPv4 change confirmed but not saved", "interface", ch.Interface, "error", err)
		c.revert(ctx, ch, NotSaved)
		return
	}
	restoring, cancel := context.WithTimeout(ctx, networkTimeout)
	err = c.network.Restore(restoring, ch.Interface)
	cancel()
	if err != nil {
		slog.Warn("The interface keeps its previous IPv4 address beside the new one until it reconnects", "interface", ch.Interface, "error", err)
	}
	// Restoring the saved profile now changes nothing, so a record left behind is harmless.
	if err := c.forget(); err != nil {
		slog.Warn("The kept IPv4 change is still recorded", "error", err)
	}
	c.mu.Lock()
	target := ch.Target()
	c.mu.Unlock()
	c.settle(ch, Kept, "")
	slog.Info("IPv4 change kept", "interface", ch.Interface, "method", ch.Settings.Method, "address", target)
	if c.kept != nil {
		c.kept(ch.Interface)
	}
}

// revert restores the saved settings, retrying until the network configuration takes them or ctx ends.
func (c *Changes) revert(ctx context.Context, ch *change, reason string) {
	c.mu.Lock()
	ch.State, ch.Reason = Reverting, reason
	c.mu.Unlock()
	for {
		restoring, cancel := context.WithTimeout(ctx, networkTimeout)
		err := c.network.Restore(restoring, ch.Interface)
		cancel()
		if err == nil {
			break
		}
		slog.Warn("Could not restore the saved IPv4 settings; retrying", "interface", ch.Interface, "error", err)
		select {
		case <-ctx.Done():
			return
		case <-time.After(c.retry):
		}
	}
	if err := c.forget(); err != nil {
		slog.Warn("The reverted IPv4 change is still recorded", "error", err)
	}
	c.settle(ch, Reverted, reason)
	slog.Info("IPv4 change reverted", "interface", ch.Interface, "reason", reason)
}

func (c *Changes) settle(ch *change, state, reason string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	ch.State, ch.Reason = state, reason
	close(ch.settled)
}

func (c *Changes) record(iface string) error {
	b, err := json.Marshal(journalEntry{iface})
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(c.journal), 0700); err != nil {
		return err
	}
	temp := c.journal + ".new"
	if err := os.WriteFile(temp, b, 0600); err != nil {
		return err
	}
	return os.Rename(temp, c.journal)
}

func (c *Changes) recorded() (string, bool) {
	b, err := os.ReadFile(c.journal)
	if err != nil {
		return "", false
	}
	var entry journalEntry
	if json.Unmarshal(b, &entry) != nil || entry.Interface == "" {
		slog.Warn("Ignoring an unreadable record of an IPv4 change", "path", c.journal)
		_ = c.forget()
		return "", false
	}
	return entry.Interface, true
}

func (c *Changes) forget() error {
	if err := os.Remove(c.journal); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}
