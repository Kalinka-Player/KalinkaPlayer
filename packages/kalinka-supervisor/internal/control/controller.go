package control

import (
	"context"
	"errors"
	"regexp"
	"slices"
	"sync"
	"time"

	"kalinka/supervisor/internal/soundcard"
)

// Action names one privileged operation a client may request.
type Action string

const (
	RestartCore    Action = "restart_core"
	Reboot         Action = "reboot"
	PowerOff       Action = "poweroff"
	Reinstall      Action = "reinstall"
	SetSoundcard   Action = "set_soundcard"
	RemovePlugin   Action = "remove_plugin"
	SetTimezone    Action = "set_timezone"
	SetIPv4        Action = "set_ipv4"
	ForgetNetwork  Action = "forget_network"
	CheckOS        Action = "check_os_updates"
	UpdateOS       Action = "update_os"
	SetOSUpdates   Action = "set_os_updates"
	PreviewCleanup Action = "preview_os_cleanup"
	CleanupOS      Action = "cleanup_os"
	SetCleanup     Action = "set_os_cleanup"
)

// Supported lists every action this protocol version serves, in the order /info reports them.
var Supported = []Action{RestartCore, Reboot, PowerOff, Reinstall, SetSoundcard, RemovePlugin, SetTimezone, SetIPv4, ForgetNetwork, CheckOS, UpdateOS, SetOSUpdates, PreviewCleanup, CleanupOS, SetCleanup}

// heldOnly are carried out by their handlers under Hold; the controller has nothing of its own to run for them.
var heldOnly = []Action{SetIPv4, ForgetNetwork}

// Request carries an action and its validated parameters.
type Request struct {
	Action    Action
	Soundcard string
	Package   string
	Timezone  string
	PlanID    string
	Enabled   bool
	// Only the scheduler can set Automatic.
	Automatic bool
	// ConfirmPowerOff rechecks an automatic request after slow admission checks.
	ConfirmPowerOff func(context.Context) bool
}

var pluginPackage = regexp.MustCompile(`^kalinka-plugin-[a-z0-9][a-z0-9+.-]*$`)

// RemovablePackage reports whether name is a plugin package the supervisor
// may remove: one a plugin ships as, never the SDK the server depends on.
func RemovablePackage(name string) bool {
	return len(name) <= 100 && name != "kalinka-plugin-sdk" && pluginPackage.MatchString(name)
}

// SoundcardApplier makes a catalogued sound card the box's own.
type SoundcardApplier interface {
	// Apply reports whether the boot configuration changed, so the card loads only after a restart.
	Apply(ctx context.Context, name string) (bool, error)
}

// TimezoneSetter makes a zone from the box's tzdata its own; timezone.Setter is the production one.
type TimezoneSetter interface {
	Set(ctx context.Context, zone string) error
}

// target returns the shutdown target of an action that ends the supervisor along with the host.
func (a Action) target() (Target, bool) {
	switch a {
	case Reboot:
		return RebootTarget, true
	case PowerOff:
		return PowerOffTarget, true
	}
	return "", false
}

// needsCore reports whether the action acts on Core, which a box running only a renderer does not have.
func (a Action) needsCore() bool { return a == RestartCore || a == Reinstall || a == RemovePlugin }

// Refusal codes; each is a fixed, client-facing reason an action did not run.
const (
	CodeBusy           = "busy"
	CodeShuttingDown   = "shutting_down"
	CodeNoUpdates      = "no_os_updates"
	CodeRestartFirst   = "restart_required"
	CodeUpdatePlan     = "update_plan_changed"
	CodeCleanupPlan    = "cleanup_plan_changed"
	CodeUpgrade        = "upgrade_in_progress"
	CodeNetworkChange  = "network_change_in_progress"
	CodeTooSoon        = "too_soon"
	CodeUnavailable    = "unavailable"
	CodeSoundcard      = "soundcard_failed"
	CodeInvalidPackage = "invalid_package"
	CodeNotInstalled   = "not_installed"
)

// Refusal says why an action did not run, and when to retry if that is known.
type Refusal struct {
	Code       string
	RetryAfter time.Duration
}

func (r *Refusal) Error() string { return r.Code }

func refuse(code string) error { return &Refusal{Code: code} }

// NetworkActivity reports whether a network change that a shutdown or reinstall would interrupt is underway.
type NetworkActivity interface {
	ChangingNetwork() bool
}

// NetworkActivities is changing the network while any of them is.
type NetworkActivities []NetworkActivity

func (n NetworkActivities) ChangingNetwork() bool {
	return slices.ContainsFunc(n, NetworkActivity.ChangingNetwork)
}

// Operation is an admitted action. Exactly one Run must follow Begin. Run
// names the shutdown the action ends in, or "" for none; a named one is
// started by exactly one Shutdown, once the reply is on the wire. The
// controller admits nothing else until the last of them returns.
type Operation interface {
	Run(context.Context) (Target, error)
	Shutdown(context.Context) error
}

// Outcome is where a unit of its own stands: "running", "succeeded", "failed"
// or "idle" if it has never run; Finished is when its last run ended, zero if
// none has.
type Outcome struct {
	State    string
	Finished time.Time
}

// Status is a point-in-time view of what the controller looks after.
// RemovedPackage names the package of the last plugin removal, "" if none
// has been asked for.
type Status struct {
	Core           string
	Upgrading      bool
	Pending        Action
	Reinstall      Outcome
	OSCheck        Outcome
	OSUpdate       Outcome
	OSCleanup      Outcome
	PluginRemoval  Outcome
	RemovedPackage string
}

// Config is what a Controller drives and consults.
type Config struct {
	Systemd Systemd
	// Network is what changes the network, such as nearby setup; nil for nothing.
	Network    NetworkActivity
	Reinstalls Record
	OSUpdates  *OSUpdates
	Removals   PluginRemovals
	// Installed reports whether a Debian package is installed on the box.
	Installed func(string) bool
	// CoreReady checks that the local server is answering API requests.
	CoreReady  func(context.Context) bool
	Soundcards SoundcardApplier
	Timezone   TimezoneSetter
	Now        func() time.Time
}

// Controller admits one privileged operation at a time and decides whether
// each may run now. Future operations are serialized through it as well.
// Safe for concurrent use.
type Controller struct {
	systemd         Systemd
	network         NetworkActivity
	reinstalls      Record
	osUpdates       *OSUpdates
	removals        PluginRemovals
	installed       func(string) bool
	coreReady       func(context.Context) bool
	soundcards      SoundcardApplier
	timezone        TimezoneSetter
	now             func() time.Time
	restartInterval time.Duration

	mu          sync.Mutex
	running     bool
	pending     Action
	lastRestart time.Time
}

func NewController(c Config) *Controller {
	return &Controller{
		systemd: c.Systemd, network: c.Network, reinstalls: c.Reinstalls, osUpdates: c.OSUpdates, removals: c.Removals, installed: c.Installed,
		coreReady: c.CoreReady, soundcards: c.Soundcards, timezone: c.Timezone, now: c.Now, restartInterval: 15 * time.Second,
	}
}

// Begin admits r, or returns a *Refusal saying why it may not run now.
func (c *Controller) Begin(ctx context.Context, r Request) (Operation, error) {
	if slices.Contains(heldOnly, r.Action) {
		return nil, refuse(CodeUnavailable)
	}
	if r.Action == RemovePlugin {
		if !RemovablePackage(r.Package) {
			return nil, refuse(CodeInvalidPackage)
		}
		if c.installed == nil || !c.installed(r.Package) {
			return nil, refuse(CodeNotInstalled)
		}
	}
	if err := c.acquire(ctx, r); err != nil {
		return nil, err
	}
	return &operation{c: c, req: r}, nil
}

// Hold admits r as Begin does, for an action its caller carries out itself;
// nothing else is admitted until release.
func (c *Controller) Hold(ctx context.Context, r Request) (release func(), err error) {
	if err := c.acquire(ctx, r); err != nil {
		return nil, err
	}
	return func() { c.release(nil) }, nil
}

func (c *Controller) acquire(ctx context.Context, r Request) error {
	if err := c.reserve(r.Action); err != nil {
		return err
	}
	if err := c.admit(ctx, r); err != nil {
		c.release(nil)
		return err
	}
	return nil
}

func (c *Controller) reserve(a Action) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.availableLocked(a); err != nil {
		return err
	}
	c.running = true
	return nil
}

func (c *Controller) availableLocked(a Action) error {
	switch {
	case c.pending != "":
		return refuse(CodeShuttingDown)
	case c.running:
		return refuse(CodeBusy)
	}
	if a == RestartCore && !c.lastRestart.IsZero() {
		if wait := c.lastRestart.Add(c.restartInterval).Sub(c.now()); wait > 0 {
			return &Refusal{Code: CodeTooSoon, RetryAfter: wait}
		}
	}
	return nil
}

func (c *Controller) admit(ctx context.Context, r Request) error {
	a := r.Action
	apply, err := c.systemd.Unit(ctx, soundcard.ApplyUnit)
	if err != nil {
		return refuse(CodeUnavailable)
	}
	if apply.Busy() {
		return refuse(CodeBusy)
	}
	// The boot hook waits for the network at every boot. Only its run holds actions off; its wait holds off
	// just a change of card, which would race it for the helper.
	boot, err := c.systemd.Unit(ctx, soundcard.BootUnit)
	if err != nil {
		return refuse(CodeUnavailable)
	}
	if boot.Running() || r.Action == SetSoundcard && boot.Busy() {
		return refuse(CodeBusy)
	}
	installing, err := c.installing(ctx)
	if err != nil {
		return err
	}
	if len(installing) > 0 {
		return refuse(CodeUpgrade)
	}
	if (a == CheckOS || a == UpdateOS || a == SetOSUpdates || a == PreviewCleanup || a == CleanupOS || a == SetCleanup) && c.osUpdates == nil {
		return refuse(CodeUnavailable)
	}
	if r.Automatic && (c.osUpdates == nil || c.scheduledAction(ctx, c.now()) != a) {
		return refuse(CodeBusy)
	}
	if a == SetTimezone && c.timezone == nil {
		return refuse(CodeUnavailable)
	}
	// These leave the network alone, so a Wi-Fi join in progress does not hold them.
	if a == RestartCore || a == RemovePlugin || a == SetTimezone || a == SetOSUpdates || a == SetCleanup {
		return nil
	}
	// Core being mid-start blocks nothing: a wedged bootstrap is a main reason to reboot or reinstall.
	if c.network != nil && c.network.ChangingNetwork() {
		return refuse(CodeNetworkChange)
	}
	if a == PreviewCleanup || a == CleanupOS {
		if c.osUpdates.rebootRequired() || c.osUpdates.Cleanup.sameBoot() {
			return refuse(CodeRestartFirst)
		}
		if a == CleanupOS && !r.Automatic {
			if !c.osUpdates.Cleanup.matches(r.PlanID) {
				return refuse(CodeCleanupPlan)
			}
			if !c.playerReady(ctx) {
				return refuse(CodeBusy)
			}
		}
	}
	if a == UpdateOS && !r.Automatic {
		current := c.osUpdates.availablePlan()
		if current == "" {
			return refuse(CodeNoUpdates)
		}
		if current != r.PlanID {
			return refuse(CodeUpdatePlan)
		}
	}
	if a == SetSoundcard {
		if c.soundcards == nil {
			return refuse(CodeUnavailable)
		}
		// Checked first: a card applied without the restart it needs would stay silent.
		if c.systemd.CheckTarget(ctx, RebootTarget) != nil {
			return refuse(CodeUnavailable)
		}
		return nil
	}
	target, terminal := a.target()
	if !terminal {
		return nil
	}
	if c.systemd.CheckTarget(ctx, target) != nil {
		return refuse(CodeUnavailable)
	}
	if a == PowerOff && r.ConfirmPowerOff != nil && !r.ConfirmPowerOff(ctx) {
		return refuse(CodeBusy)
	}
	c.mu.Lock()
	c.pending = a
	c.mu.Unlock()
	return nil
}

type operation struct {
	c      *Controller
	req    Request
	target Target
}

func (o *operation) Run(ctx context.Context) (Target, error) {
	c := o.c
	switch o.req.Action {
	case Reboot, PowerOff:
		o.target, _ = o.req.Action.target()
		return o.target, nil
	case SetSoundcard:
		return o.setSoundcard(ctx)
	case CheckOS:
		return "", o.finish(c.systemd.CheckOS(ctx))
	case UpdateOS:
		if err := c.osUpdates.request(o.req.Automatic); err != nil {
			return "", o.finish(err)
		}
		return "", o.finish(c.systemd.UpdateOS(ctx))
	case SetOSUpdates:
		return "", o.finish(c.osUpdates.setAutomatic(o.req.Enabled))
	case SetCleanup:
		return "", o.finish(c.osUpdates.Cleanup.setEnabled(o.req.Enabled))
	case PreviewCleanup, CleanupOS:
		if err := c.osUpdates.Cleanup.request(o.req); err != nil {
			return "", o.finish(err)
		}
		return "", o.finish(c.systemd.CleanupOS(ctx))
	case Reinstall:
		return "", o.finish(c.systemd.Reinstall(ctx))
	case RemovePlugin:
		if err := c.removals.Request(o.req.Package); err != nil {
			return "", o.finish(err)
		}
		return "", o.finish(c.systemd.RemovePlugin(ctx))
	case SetTimezone:
		if err := c.timezone.Set(ctx, o.req.Timezone); err != nil {
			return "", o.finish(err)
		}
		return "", o.finish(c.systemd.RestartKiosk(ctx))
	}
	err := c.systemd.RestartCore(ctx)
	if err == nil {
		c.mu.Lock()
		c.lastRestart = c.now()
		c.mu.Unlock()
	}
	return "", o.finish(err)
}

func (o *operation) setSoundcard(ctx context.Context) (Target, error) {
	c := o.c
	reboot, err := c.soundcards.Apply(ctx, o.req.Soundcard)
	if errors.Is(err, soundcard.ErrBusy) {
		o.finish(nil)
		return "", refuse(CodeBusy)
	}
	if err != nil {
		o.finish(nil)
		return "", refuse(CodeSoundcard)
	}
	if !reboot {
		return "", o.finish(nil)
	}
	c.mu.Lock()
	c.pending = Reboot
	c.mu.Unlock()
	o.target = RebootTarget
	return o.target, nil
}

func (o *operation) Shutdown(ctx context.Context) error {
	return o.finish(o.c.systemd.Shutdown(ctx, o.target))
}

func (o *operation) finish(err error) error { return o.c.release(err) }

// A failure also abandons any pending shutdown, so the action can be retried.
func (c *Controller) release(err error) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.running = false
	if err != nil {
		c.pending = ""
		return refuse(CodeUnavailable)
	}
	return nil
}

// installing names the UpgradeUnits that are busy.
func (c *Controller) installing(ctx context.Context) (map[string]bool, error) {
	busy := map[string]bool{}
	for _, unit := range UpgradeUnits {
		state, err := c.systemd.Unit(ctx, unit)
		if err != nil {
			return nil, refuse(CodeUnavailable)
		}
		if state.Busy() {
			busy[unit] = true
		}
	}
	return busy, nil
}

// Status never waits for an operation in progress.
func (c *Controller) Status(ctx context.Context) (Status, error) {
	core, err := c.systemd.Unit(ctx, CoreUnit)
	if err != nil {
		return Status{}, refuse(CodeUnavailable)
	}
	installing, err := c.installing(ctx)
	if err != nil {
		return Status{}, err
	}
	s := Status{
		Core:           core.Active,
		Upgrading:      len(installing) > 0,
		Reinstall:      outcome(c.reinstalls, installing[ReinstallUnit]),
		PluginRemoval:  outcome(c.removals.Record, installing[PluginRemovalUnit]),
		RemovedPackage: c.removals.Package(),
	}
	if c.osUpdates != nil {
		s.OSCheck = outcome(c.osUpdates.Check, installing[OSCheckUnit])
		s.OSCleanup = outcome(c.osUpdates.Cleanup.Record, installing[OSCleanupUnit])
		s.OSUpdate = outcome(c.osUpdates.Record, installing[OSUpdateUnit])
	}
	c.mu.Lock()
	s.Pending = c.pending
	c.mu.Unlock()
	return s, nil
}

func outcome(r Record, running bool) Outcome {
	if running {
		return Outcome{State: "running"}
	}
	state, finished := r.Outcome()
	if state == "" {
		state = "idle"
	}
	return Outcome{state, finished}
}
