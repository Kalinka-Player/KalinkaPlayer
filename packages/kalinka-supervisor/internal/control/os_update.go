package control

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// OSUpdates shares the package jobs' records between the dashboard and the scheduler.
type OSUpdates struct {
	Record
	Check                                         Record
	Cleanup                                       osCleanup
	nightlyFile, rebootFile, localtime            string
	planFile, linksFile, requestFile, updatedFile string
}

func NewOSUpdates(stateDir string, simulated bool) *OSUpdates {
	logs := logDir
	if simulated {
		logs = stateDir
	}
	state := func(name string) string {
		if simulated {
			name += "-preview"
		}
		return filepath.Join(stateDir, name)
	}
	record := func(name string) Record {
		return Record{ResultFile: state(name + "-result"), LogFile: filepath.Join(logs, name+".log")}
	}
	u := &OSUpdates{
		Record: record("os-update"), Check: record("os-check"),
		nightlyFile: state("os-update-nightly"), requestFile: state("os-update-request"),
		planFile: state("os-update-plan"), linksFile: state("os-update-changelogs"),
		rebootFile: "/run/reboot-required", updatedFile: "/run/kalinka-os-updated",
		localtime: "/etc/localtime",
		Cleanup: osCleanup{
			Record: record("os-cleanup"), enabledFile: state("os-cleanup-enabled"),
			pendingFile: state("os-cleanup-pending"), requestFile: state("os-cleanup-request"),
			planFile: state("os-cleanup-plan"), bootFile: "/proc/sys/kernel/random/boot_id",
		},
	}
	if simulated {
		u.rebootFile = ""
		u.updatedFile = state("os-updated")
	}
	return u
}

type osPackage struct {
	Name      string `json:"name"`
	Installed string `json:"installed"`
	Candidate string `json:"candidate"`
	Arch      string `json:"arch"`
	Security  bool   `json:"security"`
}

func planID(data []byte) string {
	return fmt.Sprintf("%x", sha256.Sum256(data))
}

// A missing or invalid plan means a new check is needed. An empty plan means up to date.
func (u *OSUpdates) plan() (string, []osPackage) {
	data, err := os.ReadFile(u.planFile)
	if err != nil {
		return "", nil
	}
	packages := []osPackage{}
	for line := range strings.Lines(string(data)) {
		f := strings.Fields(line)
		if len(f) != 5 || (f[4] != "security" && f[4] != "regular") {
			return "", nil
		}
		packages = append(packages, osPackage{f[0], f[1], f[2], f[3], f[4] == "security"})
	}
	return planID(data), packages
}

func (u *OSUpdates) changelogs(packages []osPackage) map[string]string {
	// Debian's main archive often lacks changelogs for versions in the security archive.
	// Its tracker publishes those changes with the upload, including the version's epoch.
	security := map[string]string{}
	for _, pkg := range packages {
		if pkg.Security {
			version := pkg.Candidate
			if _, rest, ok := strings.Cut(version, ":"); ok {
				version = rest
			}
			security[version] = pkg.Candidate
		}
	}
	links := map[string]string{}
	data, _ := os.ReadFile(u.linksFile)
	for line := range strings.Lines(string(data)) {
		name, raw, ok := strings.Cut(strings.TrimSpace(line), " ")
		link, err := url.Parse(raw)
		if !ok || err != nil || link.Scheme != "https" || link.User != nil || link.RawQuery != "" ||
			!strings.HasPrefix(link.Path, "/changelogs/") {
			continue
		}
		switch link.Host {
		case "metadata.ftp-master.debian.org":
			version := strings.TrimSuffix(strings.TrimPrefix(filepath.Base(link.Path), name+"_"), "_changelog")
			if candidate, ok := security[version]; ok {
				raw = "https://tracker.debian.org/pkg/" + url.PathEscape(name) + "/news/#:~:text=" + url.QueryEscape(candidate)
			}
		case "changelogs.ubuntu.com":
		default:
			continue
		}
		links[name] = raw
	}
	return links
}

func (u *OSUpdates) availablePlan() string {
	state, _ := u.Check.Outcome()
	if state == "succeeded" {
		id, packages := u.plan()
		if len(packages) > 0 {
			return id
		}
	}
	return ""
}

func (u *OSUpdates) request(automatic bool) error {
	mode := "manual"
	if automatic {
		mode = "automatic"
	}
	return os.WriteFile(u.requestFile, []byte(mode+"\n"), 0600)
}

func (u *OSUpdates) rebootRequired() bool {
	_, native := os.Stat(u.rebootFile)
	_, updated := os.Stat(u.updatedFile)
	return native == nil || updated == nil
}

func (u *OSUpdates) autoRestart() bool {
	// This boot's successful automatic installation alone authorises a restart.
	mode, _ := os.ReadFile(u.updatedFile)
	state, _ := u.Outcome()
	return bytes.Equal(mode, []byte("automatic\n")) && state == "succeeded" && u.automatic()
}

func (u *OSUpdates) automatic() bool {
	_, err := os.Stat(u.nightlyFile)
	return err == nil
}

func (u *OSUpdates) setAutomatic(on bool) error {
	if on {
		return os.WriteFile(u.nightlyFile, nil, 0600)
	}
	if u.autoRestart() {
		if err := os.WriteFile(u.updatedFile, []byte("manual\n"), 0600); err != nil {
			return err
		}
	}
	err := os.Remove(u.nightlyFile)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}

// Read the live zone because the supervisor can change it without restarting.
func (c *Controller) scheduledAction(ctx context.Context, now time.Time) Action {
	u := c.osUpdates
	zone := time.UTC
	data, err := os.ReadFile(u.localtime)
	if err == nil {
		zone, err = time.LoadLocationFromTZData("Local", data)
	}
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return ""
	}
	local := now.In(zone)
	// Core's automatic upgrades run from 03:00 until 06:00, including renderer updates.
	if local.Hour() >= 3 && local.Hour() < 6 {
		return ""
	}
	if u.cleanupPending() && !u.Cleanup.sameBoot() && !u.rebootRequired() && c.playerReady(ctx) {
		return CleanupOS
	}
	if local.Hour() < 6 {
		return ""
	}
	inWindow := local.Hour() == 6
	update, installed := u.Outcome()
	elapsed := now.Sub(installed)
	if u.autoRestart() && (inWindow || (elapsed >= 0 && elapsed < 30*time.Minute)) {
		return Reboot
	}
	_, checked := u.Check.Outcome()
	start := time.Date(local.Year(), local.Month(), local.Day(), 6, 0, 0, 0, zone)
	if checked.Before(start) {
		return CheckOS
	}
	if inWindow && u.automatic() && (update == "" || installed.Before(start)) && u.availablePlan() != "" {
		return UpdateOS
	}
	return ""
}

// RunOSUpdates retries busy admissions and follows completed jobs through the same controller.
func (c *Controller) RunOSUpdates(ctx context.Context) {
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		c.tryOSUpdate(ctx)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (c *Controller) tryOSUpdate(ctx context.Context) {
	action := c.scheduledAction(ctx, c.now())
	if action == "" {
		return
	}
	acting, cancel := context.WithTimeout(ctx, 2*phaseTimeout)
	defer cancel()
	op, err := c.Begin(acting, Request{Action: action, Automatic: true})
	if err != nil {
		return
	}
	target, err := op.Run(acting)
	if err == nil && target != "" {
		err = op.Shutdown(acting)
	}
	if err != nil {
		slog.Warn("Scheduled OS action failed", "action", action, "error", err)
		return
	}
	slog.Info("Scheduled OS action queued", "action", action)
}
