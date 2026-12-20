package control

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sys/unix"
)

const (
	recoveryFile   = "kalinka-recovery.key"
	previousFile   = "before-restore.kalinka"
	maxBackup      = 16 << 30
	reserveSpace   = 256 << 20
	safetyLifetime = 24 * time.Hour
)

// Exit statuses of the archive worker that call for their own answer.
const (
	workerDamagedData    = 3
	workerCustomLocation = 4
)

type preview struct {
	Mode     string    `json:"mode"`
	Expanded int64     `json:"expanded"`
	Images   int64     `json:"images"`
	Created  time.Time `json:"created"`
	Version  string    `json:"version"`
	Name     string    `json:"name"`
}

// Backups coordinates an unprivileged archive worker with Supervisor's service controls.
type Backups struct {
	controller       *Controller
	state            string
	boot             func() string
	worker           func(string, io.Reader, io.Writer) error
	stop             func(context.Context) error
	mu               sync.Mutex
	upload, download transfer
	job              atomic.Pointer[backupJob]
	estimateMu       sync.Mutex
	estimated        time.Time
	sizes            backupSize
	safetyTimer      *time.Timer
}

func NewBackups(c *Controller, state string, simulated bool) *Backups {
	if simulated {
		return nil
	}
	b := &Backups{
		controller: c, state: state, boot: backupBoot, worker: runBackupWorker,
		stop: func(ctx context.Context) error {
			return exec.CommandContext(ctx, "/usr/bin/systemctl", "stop", CoreUnit).Run()
		},
	}
	os.Remove(filepath.Join(state, ".before-restore.tmp"))
	b.expireSafetyCopy()
	return b
}

// Never put a recovery key in an unmounted directory or an unrelated PC's ESP.
func backupBoot() string {
	workers, _ := filepath.Glob("/opt/kalinka/venv/lib/python*/site-packages/kalinka_server/backup/__main__.py")
	if len(workers) == 0 {
		return ""
	}
	for _, boot := range []struct{ dir, marker string }{
		{"/boot/firmware", "config.txt"},
		{"/boot/efi", "EFI/kalinka/shimx64.efi"},
	} {
		dir, marker := boot.dir, filepath.Join(boot.dir, boot.marker)
		var fs unix.Statfs_t
		if _, err := os.Stat(marker); err == nil && unix.Statfs(dir, &fs) == nil && fs.Type == unix.MSDOS_SUPER_MAGIC {
			return dir
		}
	}
	return ""
}

func (b *Backups) previous() bool {
	info, err := os.Lstat(filepath.Join(b.state, previousFile))
	return err == nil && info.Mode().IsRegular() && time.Since(info.ModTime()) < safetyLifetime
}

// Schedule removal after a successful snapshot and re-arm on Supervisor restart.
func (b *Backups) expireSafetyCopy() {
	if b.safetyTimer != nil {
		b.safetyTimer.Stop()
	}
	path := filepath.Join(b.state, previousFile)
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return
	}
	left := time.Until(info.ModTime().Add(safetyLifetime))
	if left <= 0 {
		os.Remove(path)
		return
	}
	b.safetyTimer = time.AfterFunc(left, func() {
		b.mu.Lock()
		defer b.mu.Unlock()
		b.expireSafetyCopy()
	})
}

// A short write must never leave a partial key under the name users copy.
func provisionKey(dir string) error {
	f, err := os.CreateTemp(dir, ".kalinka-recovery-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	key := make([]byte, 32)
	defer clear(key)
	rand.Read(key)
	if _, err = f.WriteString(hex.EncodeToString(key) + "\n"); err == nil {
		err = f.Sync()
	}
	if err = errors.Join(err, f.Close()); err != nil {
		return err
	}
	// FAT has no hard links. Preserve any original key put back during creation.
	if err := unix.Renameat2(unix.AT_FDCWD, f.Name(), unix.AT_FDCWD, filepath.Join(dir, recoveryFile), unix.RENAME_NOREPLACE); err != nil {
		return err
	}
	return syncDir(dir)
}

// Only the first download may provision a key.
func (b *Backups) key(create bool) ([]byte, error) {
	dir := b.boot()
	if dir == "" {
		return nil, os.ErrNotExist
	}
	path := filepath.Join(dir, recoveryFile)
	if _, err := os.Lstat(path); os.IsNotExist(err) && create {
		if _, err = os.Lstat(filepath.Join(b.state, "backup-key-created")); !os.IsNotExist(err) {
			return nil, os.ErrNotExist
		}
		if err = provisionKey(dir); err != nil {
			return nil, err
		}
	}
	f, err := os.OpenFile(path, os.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return nil, os.ErrInvalid
	}
	data, err := io.ReadAll(io.LimitReader(f, 66))
	if err != nil || len(data) != 65 || data[64] != '\n' {
		return nil, os.ErrInvalid
	}
	key, err := hex.DecodeString(string(data[:64]))
	if err != nil {
		return nil, err
	}
	if create {
		err = b.rememberKey()
	}
	return key, err
}

// A missing key on an existing installation must never trigger silent rekeying.
func (b *Backups) rememberKey() error {
	marker := filepath.Join(b.state, "backup-key-created")
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		return err
	}
	if err := os.WriteFile(marker, []byte("1\n"), 0600); err != nil {
		return err
	}
	return syncDir(b.state)
}

func syncDir(dir string) error {
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

// Give the worker the key by pipe so it never appears in argv or the journal.
func runBackupWorker(action string, input io.Reader, output io.Writer) error {
	cmd := exec.Command("/usr/bin/systemd-run", "--quiet", "--pipe", "--wait", "--collect",
		"--uid=kalusr", "--gid=kalusr", "-p", "UMask=0077", "-p", "NoNewPrivileges=yes",
		"-p", "PrivateNetwork=yes", "-p", "InaccessiblePaths=-/boot", "-p", "ProtectSystem=strict", "-p", "ProtectHome=yes",
		"-p", "ReadWritePaths=/var/lib/kalinka /etc/kalinka -/var/cache/kalinka", "-p", "RuntimeMaxSec=30min",
		"/opt/kalinka/venv/bin/python", "-I", "-m", "kalinka_server.backup", action)
	cmd.Stdin = input
	cmd.Stdout = output
	if stream, ok := output.(*progressOutput); ok {
		cmd.Stderr = &percentWriter{job: stream.job}
	}
	return cmd.Run()
}

// workerExit is the worker's exit status, or -1 when it did not run to an exit.
func workerExit(err error) int {
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return exit.ExitCode()
	}
	return -1
}

func (b *Backups) verify(key []byte, f *os.File) (preview, error) {
	var data bytes.Buffer
	var p preview
	if _, err := f.Seek(0, 0); err != nil {
		return p, err
	}
	if err := b.worker("verify", io.MultiReader(bytes.NewReader(key), f), &data); err != nil {
		return p, err
	}
	err := json.Unmarshal(data.Bytes(), &p)
	return p, err
}

// Keep Core stopped while reading closed databases, even on a slow transfer.
func (b *Backups) maintenance(restore bool, work func() string) (code string, err error) {
	c := b.controller
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	release, err := c.Hold(ctx, Request{Action: RestartCore})
	if err != nil {
		return "", err
	}
	defer release()
	unit, err := c.systemd.Unit(ctx, CoreUnit)
	if err != nil {
		return "", err
	}
	if unit.Queued || (unit.Running() && unit.Active != "active") {
		return "", refuse(CodeBusy)
	}
	defer func() {
		if !unit.Running() && !(restore && code == "" && unit.Active == "failed") {
			return
		}
		restart, done := context.WithTimeout(context.Background(), 10*time.Second)
		defer done()
		if c.systemd.RestartCore(restart) != nil {
			if code == "" && err == nil {
				code = "backup_restart"
			}
			return
		}
		c.mu.Lock()
		c.lastRestart = c.now()
		c.mu.Unlock()
	}()
	if unit.Running() {
		stop, done := context.WithTimeout(context.Background(), 100*time.Second)
		defer done()
		if err = b.stop(stop); err != nil {
			return "", err
		}
	}
	return work(), nil
}

func freeSpace(dir string) int64 {
	var fs unix.Statfs_t
	if unix.Statfs(dir, &fs) != nil {
		return 0
	}
	return int64(fs.Bavail)*int64(fs.Bsize) - reserveSpace
}

// Keep a reserve for Core and the operating system while writing the safety copy.
type backupWriter struct {
	out       io.Writer
	remaining int64
	full      bool
}

func (w *backupWriter) Write(p []byte) (int, error) {
	if int64(len(p)) > w.remaining {
		w.full = true
		return 0, unix.ENOSPC
	}
	n, err := w.out.Write(p)
	w.remaining -= int64(n)
	return n, err
}

// A damaged source can be replaced only after separate confirmation without undo.
func (b *Backups) snapshot(key []byte, mode string, needed int64) (bool, string) {
	tmp := filepath.Join(b.state, ".before-restore.tmp")
	// A power failure may have left an unpublished copy.
	if err := os.Remove(tmp); err != nil && !os.IsNotExist(err) {
		return false, "backup_storage"
	}
	f, err := os.OpenFile(tmp, os.O_CREATE|os.O_EXCL|os.O_RDWR, 0600)
	if err != nil {
		return false, "backup_storage"
	}
	defer f.Close()
	defer os.Remove(f.Name())
	budget := min(freeSpace(b.state)-needed, int64(maxBackup))
	if budget <= 0 {
		return false, "backup_storage"
	}
	writer := &backupWriter{out: f, remaining: budget}
	if err = b.worker(createAction(mode), bytes.NewReader(key), writer); err != nil {
		switch {
		case writer.full:
			return false, "backup_storage"
		case workerExit(err) == workerDamagedData:
			return false, ""
		case workerExit(err) == workerCustomLocation:
			return false, "backup_custom_location"
		}
		return false, "backup_failed"
	}
	if f.Sync() != nil {
		return false, "backup_storage"
	}
	if _, err = b.verify(key, f); err != nil {
		return false, "backup_failed"
	}
	if os.Rename(f.Name(), filepath.Join(b.state, previousFile)) != nil || syncDir(b.state) != nil {
		return false, "backup_storage"
	}
	b.expireSafetyCopy()
	return true, ""
}
