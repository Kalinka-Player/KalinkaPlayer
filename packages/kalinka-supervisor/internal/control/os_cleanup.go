package control

import (
	"context"
	"errors"
	"os"
	"strings"
)

type osCleanup struct {
	Record
	enabledFile, pendingFile, bootFile, requestFile, planFile string
}

func (c osCleanup) enabled() bool {
	_, err := os.Stat(c.enabledFile)
	return err == nil
}

func (c osCleanup) setEnabled(on bool) error {
	if on {
		return os.WriteFile(c.enabledFile, nil, 0600)
	}
	for _, file := range []string{c.pendingFile, c.enabledFile} {
		if err := os.Remove(file); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	return nil
}

func (u *OSUpdates) cleanupPending() bool {
	if _, err := os.Stat(u.Cleanup.pendingFile); err != nil || !u.Cleanup.enabled() {
		return false
	}
	state, _ := u.Outcome()
	return state == "succeeded"
}

// A supervisor restart must never stand in for a successful boot.
func (c osCleanup) sameBoot() bool {
	pending, err := os.ReadFile(c.pendingFile)
	if errors.Is(err, os.ErrNotExist) {
		return false
	}
	boot, readErr := os.ReadFile(c.bootFile)
	before, current := strings.TrimSpace(string(pending)), strings.TrimSpace(string(boot))
	return err != nil || readErr != nil || len(before) != 36 || len(current) != 36 || before == current
}

func (c *Controller) playerReady(ctx context.Context) bool {
	if _, simulated := c.systemd.(Simulated); simulated {
		return true
	}
	if c.installed == nil {
		return false
	}
	found := false
	for _, unit := range []struct{ pkg, name string }{
		{"kalinka-server", CoreUnit}, {"kalinka-renderer", RendererUnit},
	} {
		if !c.installed(unit.pkg) {
			continue
		}
		state, err := c.systemd.Unit(ctx, unit.name)
		if err != nil || state.Active != "active" || state.Queued {
			return false
		}
		// Type=simple is active while plugins are still starting.
		if unit.name == CoreUnit && (c.coreReady == nil || !c.coreReady(ctx)) {
			return false
		}
		found = true
	}
	return found
}

func (c osCleanup) plan() (string, []string) {
	data, err := os.ReadFile(c.planFile)
	if err != nil {
		return "", nil
	}
	packages := []string{}
	for line := range strings.Lines(string(data)) {
		f := strings.Fields(line)
		if len(f) != 3 {
			return "", nil
		}
		packages = append(packages, f[0]+" "+f[1]+" ("+f[2]+")")
	}
	return planID(data), packages
}

func (c osCleanup) matches(id string) bool {
	state, _ := c.Outcome()
	current, packages := c.plan()
	return state == "succeeded" && len(packages) > 0 && current == id
}

func (c osCleanup) request(r Request) error {
	mode := r.PlanID
	if r.Action == PreviewCleanup {
		mode = "preview"
	} else if r.Automatic {
		mode = "automatic"
	}
	return os.WriteFile(c.requestFile, []byte(mode+"\n"), 0600)
}

func (c osCleanup) simulate() error {
	mode, err := os.ReadFile(c.requestFile)
	if err != nil {
		return err
	}
	if string(mode) == "preview\n" {
		if err := os.WriteFile(c.planFile, []byte("example-unused 1.0 arm64\n"), 0600); err != nil {
			return err
		}
	} else if err := os.Remove(c.planFile); err != nil {
		return err
	}
	if err := os.WriteFile(c.LogFile, []byte("Preview only. No packages removed.\n"), 0600); err != nil {
		return err
	}
	return os.WriteFile(c.ResultFile, []byte("success\n"), 0600)
}
