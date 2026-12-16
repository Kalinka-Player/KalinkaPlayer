// Package hostname renames the box on the network: systemd-hostnamed keeps
// the name, Debian's 127.0.1.1 line in /etc/hosts follows it, avahi
// publishes it as <name>.local, and services that read it only when they
// start are restarted.
package hostname

import (
	"context"
	"errors"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"

	"github.com/godbus/dbus/v5"
	"kalinka/supervisor/internal/dbusx"
)

const (
	// hostnamed is activated over D-Bus; without this file nobody answers its name.
	hostnamedService = "usr/share/dbus-1/system-services/org.freedesktop.hostname1.service"
	hostnamedUnit    = "etc/systemd/system/systemd-hostnamed.service"
	hostname1        = "org.freedesktop.hostname1"
	hostnamePath     = dbus.ObjectPath("/org/freedesktop/hostname1")
	avahi            = "org.freedesktop.Avahi"
	avahiUnchanged   = "org.freedesktop.Avahi.NoChangeError"
	systemd1         = "org.freedesktop.systemd1"
	systemdPath      = dbus.ObjectPath("/org/freedesktop/systemd1")
	noSuchUnit       = systemd1 + ".NoSuchUnit"
)

var label = regexp.MustCompile(`^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$`)

// ErrInvalid refuses a name that is not a single DNS label.
var ErrInvalid = errors.New("not a host name")

// Valid reports whether name is one DNS label, all an mDNS host name may be.
func Valid(name string) bool { return label.MatchString(name) }

// Host reads and changes the box's host name. Safe for concurrent use.
type Host struct {
	root      string
	simulated bool
	kernel    func() (string, error)
	dial      func(string) (dbusx.Bus, error)
	followers []string
	mu        sync.Mutex
}

// New renames the box under root for real unless simulated. followers are
// units that read the host name only when they start; a rename restarts
// those that run.
func New(root string, simulated bool, followers ...string) *Host {
	return &Host{root: root, simulated: simulated, kernel: os.Hostname, dial: dbusx.System, followers: followers}
}

// Name is the kernel's host name, or "" when it cannot be read.
func (h *Host) Name() string {
	name, err := h.kernel()
	if err != nil {
		return ""
	}
	return name
}

// Supported reports whether hostnamed is there to keep a new name.
func (h *Host) Supported() bool {
	_, service := os.Stat(filepath.Join(h.root, hostnamedService))
	mask, _ := os.Readlink(filepath.Join(h.root, hostnamedUnit))
	return service == nil && mask != "/dev/null"
}

// Set makes name the box's own. Once hostnamed has it, a failure to rewrite
// /etc/hosts, to tell avahi or to restart a follower is logged rather than
// returned: the name stands.
func (h *Host) Set(ctx context.Context, name string) error {
	if !Valid(name) {
		return ErrInvalid
	}
	if h.simulated {
		slog.Info("Simulated host name change", "name", name)
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if err := h.keep(ctx, name); err != nil {
		slog.Warn("Host name change failed", "name", name, "error", err)
		return err
	}
	if err := h.hosts(name); err != nil {
		slog.Warn("Could not give the new host name to /etc/hosts", "name", name, "error", err)
	}
	if err := h.publish(ctx, name); err != nil {
		slog.Warn("avahi keeps announcing the previous host name until it restarts", "error", err)
	}
	for _, unit := range h.followers {
		if err := h.restart(ctx, unit); err != nil {
			slog.Warn("Keeps the previous host name until it restarts", "unit", unit, "error", err)
		}
	}
	slog.Info("Host name set", "name", name)
	return nil
}

// keep sets the static name and the kernel's, as hostnamectl does.
func (h *Host) keep(ctx context.Context, name string) error {
	bus, err := h.dial(hostname1)
	if err != nil {
		return err
	}
	defer bus.Close()
	if _, err = bus.Call(ctx, hostnamePath, hostname1+".SetStaticHostname", name, false); err != nil {
		return err
	}
	_, err = bus.Call(ctx, hostnamePath, hostname1+".SetHostname", name, false)
	return err
}

func (h *Host) hosts(name string) error {
	path := filepath.Join(h.root, "etc/hosts")
	text, err := os.ReadFile(path)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	// The sandbox may write this file but not the read-only /etc it would be renamed into.
	return os.WriteFile(path, []byte(withHostName(string(text), name)), 0644)
}

// withHostName gives 127.0.1.1, Debian's address for the machine's own name, to name.
func withHostName(hosts, name string) string {
	entry := "127.0.1.1\t" + name
	var b strings.Builder
	found := false
	for line := range strings.Lines(hosts) {
		line = strings.TrimSuffix(line, "\n")
		if fields := strings.Fields(line); len(fields) > 0 && fields[0] == "127.0.1.1" {
			line = entry
		}
		found = found || line == entry
		b.WriteString(line + "\n")
	}
	if !found {
		b.WriteString(entry + "\n")
	}
	return b.String()
}

// publish tells a running avahi, which reads the kernel's name only when it starts.
func (h *Host) publish(ctx context.Context, name string) error {
	bus, err := h.dial(avahi)
	if err != nil {
		return err
	}
	defer bus.Close()
	_, err = bus.Call(ctx, "/", avahi+".Server.SetHostName", name)
	if dbusx.ErrorName(err) == avahiUnchanged {
		return nil
	}
	return err
}

// restart restarts unit if it runs, and does nothing on a box without it.
func (h *Host) restart(ctx context.Context, unit string) error {
	bus, err := h.dial(systemd1)
	if err != nil {
		return err
	}
	defer bus.Close()
	_, err = bus.Call(ctx, systemdPath, systemd1+".Manager.TryRestartUnit", unit, "replace")
	if dbusx.ErrorName(err) == noSuchUnit {
		return nil
	}
	return err
}
