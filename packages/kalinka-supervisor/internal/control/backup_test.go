package control

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// Core tests the archive format. This worker checks the process boundary.
func backupBox(t *testing.T) (*handler, *Backups, *fakeSystemd) {
	t.Helper()
	sd := &fakeSystemd{units: map[string]UnitState{CoreUnit: {Active: "active"}}}
	c := NewController(Config{Systemd: sd, Now: time.Now})
	c.restartInterval = 0
	b := NewBackups(c, t.TempDir(), false)
	boot := t.TempDir()
	b.boot = func() string { return boot }
	b.stop = func(context.Context) error { sd.record("stop"); return nil }
	b.worker = func(action string, input io.Reader, output io.Writer) error {
		if action == "estimate" {
			_, err := io.WriteString(output, `{"files":5678,"artwork":567890123,"images":321}`)
			return err
		}
		data, err := io.ReadAll(input)
		if err != nil {
			return err
		}
		key, err := os.ReadFile(filepath.Join(boot, recoveryFile))
		if err != nil || len(data) < 32 || hex.EncodeToString(data[:32])+"\n" != string(key) {
			t.Fatal("wrong key framing")
		}
		data = data[32:]
		switch action {
		case "create", "settings":
			if len(data) != 0 {
				t.Fatal("unexpected request data")
			}
			_, err = io.WriteString(output, "encrypted")
		case "verify":
			if string(data) != "encrypted" {
				return errors.New("invalid backup")
			}
			_, err = io.WriteString(output, `{"created":"2026-06-01T12:00:00Z","name":"Office","version":"4.3.0"}`)
		case "restore":
			if string(data) != "encrypted" {
				t.Fatal("unverified restore")
			}
			sd.record("restore")
		default:
			t.Fatal(action)
		}
		return err
	}
	t.Cleanup(func() {
		b.upload.clear()
		b.download.clear()
		if b.safetyTimer != nil {
			b.safetyTimer.Stop()
		}
	})
	h := newTestHandler(t, c, true).(*handler)
	h.cfg.Backups = b
	return h, b, sd
}

func backupPost(h http.Handler, action, data, token string) *httptest.ResponseRecorder {
	return serve(h, "POST", "/v1/backup/"+action, data, func(r *http.Request) {
		r.Header.Set("Origin", "http://"+r.Host)
		r.Header.Set("Content-Type", "application/octet-stream")
		r.Header.Set("X-Kalinka-Backup", token)
		r.Header.Set("X-Kalinka-Server", testID)
	})
}

func backupToken(t *testing.T, w *httptest.ResponseRecorder) string {
	t.Helper()
	var result struct{ Token string }
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &result) != nil || result.Token == "" {
		t.Fatalf("missing token %d %s", w.Code, w.Body)
	}
	return result.Token
}

func TestRecoveryKey(t *testing.T) {
	_, b, _ := backupBox(t)
	path := filepath.Join(b.boot(), recoveryFile)
	if _, err := b.key(false); err == nil {
		t.Fatal("restore provisioned key")
	}
	key, err := b.key(true)
	if err != nil || len(key) != 32 {
		t.Fatal(err)
	}
	if err := provisionKey(b.boot()); !errors.Is(err, os.ErrExist) {
		t.Fatal("provisioning did not preserve the existing key", err)
	}
	if files, err := os.ReadDir(b.boot()); err != nil || len(files) != 1 || files[0].Name() != recoveryFile {
		t.Fatal("left a temporary key behind", err)
	}
	again, err := b.key(true)
	if err != nil || !bytes.Equal(key, again) {
		t.Fatal("changed key")
	}
	_, dest, _ := backupBox(t)
	other, err := dest.key(true)
	if err != nil || bytes.Equal(key, other) {
		t.Fatal("shared key")
	}
	if err = os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if _, err = b.key(true); err == nil {
		t.Fatal("silently replaced lost key")
	}
	for _, bad := range []string{"", strings.Repeat("G", 64) + "\n", strings.Repeat("0", 66)} {
		if err = os.WriteFile(path, []byte(bad), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err = b.key(true); err == nil {
			t.Fatal("replaced or accepted corrupt key")
		}
	}
	os.Remove(path)
	if err = os.Symlink(filepath.Join(dest.boot(), recoveryFile), path); err != nil {
		t.Fatal(err)
	}
	if _, err = b.key(false); err == nil {
		t.Fatal("followed symlink")
	}
}

func TestBackupAccess(t *testing.T) {
	h, b, sd := backupBox(t)
	if !strings.Contains(serve(h, "GET", "/", "").Body.String(), "Download encrypted backup") {
		t.Fatal("missing controls")
	}
	for _, origin := range []string{"", "http://kalinka.local:8000", "http://example.org"} {
		w := serve(h, "POST", "/v1/backup/create", "", func(r *http.Request) { r.Header.Set("Origin", origin) })
		if w.Code != 403 {
			t.Fatalf("allowed origin %q", origin)
		}
	}
	if w := backupPost(h, "verify", "encrypted", ""); w.Code != 409 {
		t.Fatal(w.Body)
	}
	if _, err := os.Stat(filepath.Join(b.boot(), recoveryFile)); !os.IsNotExist(err) {
		t.Fatal("created key")
	}
	sd.units[ReinstallUnit] = UnitState{Active: "active"}
	if w := backupPost(h, "create", "", ""); w.Code != 409 {
		t.Fatal(w.Body)
	}
	if _, err := os.Stat(filepath.Join(b.boot(), recoveryFile)); !os.IsNotExist(err) {
		t.Fatal("provisioned a key despite an upgrade")
	}
	h.cfg.CoreInstalled = func() bool { return false }
	if w := backupPost(h, "create", "", ""); w.Code != 404 || len(sd.calls) != 0 {
		t.Fatal(w.Body)
	}
	if strings.Contains(serve(h, "GET", "/", "").Body.String(), "Download encrypted backup") {
		t.Fatal("renderer offers backups")
	}
}

func TestBackupConfirmAndDownload(t *testing.T) {
	h, b, sd := backupBox(t)
	w := backupPost(h, "create", "", "")
	path := "/v1/backup/download?token=" + backupToken(t, w)
	d := serve(h, "GET", path, "")
	if d.Body.String() != "encrypted" || !strings.Contains(d.Header().Get("Content-Disposition"), "kalinka-full-") || d.Header().Get("Cache-Control") != "no-store" {
		t.Fatal(d)
	}
	if serve(h, "GET", path, "").Code != 409 {
		t.Fatal("download token reused")
	}
	if w = backupPost(h, "verify", "damaged", ""); w.Code != 422 {
		t.Fatal(w.Body)
	}
	verify := func() string {
		w := backupPost(h, "verify", "encrypted", "")
		if !strings.Contains(w.Body.String(), "Office") {
			t.Fatal(w.Body)
		}
		return backupToken(t, w)
	}
	token := verify()
	if backupPost(h, "cancel", "", token).Code != 200 || backupPost(h, "restore", "", token).Code != 409 {
		t.Fatal("cancelled upload restored")
	}
	stale := verify()
	token = verify()
	if backupPost(h, "restore", "", stale).Code != 409 || backupPost(h, "restore", "", "").Code != 409 {
		t.Fatal("wrong confirmation accepted")
	}
	if !slices.Equal(sd.calls, []string{"stop", "restart"}) {
		t.Fatal(sd.calls)
	}
	w = backupPost(h, "restore", "", token)
	if w.Code != 200 || !b.previous() || !slices.Equal(sd.calls, []string{"stop", "restart", "stop", "restore", "restart"}) {
		t.Fatal(w.Body, sd.calls)
	}
	if backupPost(h, "restore", "", token).Code != 409 {
		t.Fatal("confirmation reused")
	}
	old := backupToken(t, backupPost(h, "previous", "", ""))
	if serve(h, "GET", "/v1/backup/download?token="+old, "").Body.String() != "encrypted" {
		t.Fatal("no safety copy")
	}
}

func TestBackupFailureRestartsCoreAndReleasesLock(t *testing.T) {
	h, b, sd := backupBox(t)
	worker := b.worker
	b.worker = func(string, io.Reader, io.Writer) error { return errors.New("private details") }
	token1 := backupToken(t, backupPost(h, "create", "", ""))
	if status := serve(h, "GET", "/v1/backup/download?token="+token1, "").Code; status != 204 {
		t.Fatal(status)
	}
	w := serve(h, "GET", "/v1/backup/progress?token="+token1, "")
	if w.Code != 500 || strings.Contains(w.Body.String(), "private details") || !slices.Equal(sd.calls, []string{"stop", "restart"}) {
		t.Fatal(w.Body, sd.calls)
	}
	b.worker = worker
	sd.units[CoreUnit] = UnitState{Active: "failed"}
	token := backupToken(t, backupPost(h, "verify", "encrypted", ""))
	w = backupPost(h, "restore", "", token)
	if w.Code != 200 || !slices.Equal(sd.calls, []string{"stop", "restart", "restore", "restart"}) {
		t.Fatal(w.Body, sd.calls)
	}
}

func TestBackupWaitsForMaintenanceAndExpires(t *testing.T) {
	h, b, sd := backupBox(t)
	if _, err := b.key(true); err != nil {
		t.Fatal(err)
	}
	token := backupToken(t, backupPost(h, "verify", "encrypted", ""))
	b.controller.restartInterval = 15 * time.Second
	b.controller.lastRestart = time.Now()
	if w := backupPost(h, "create", "", ""); w.Code != 429 || w.Header().Get("Retry-After") == "" || b.job.Load() != nil {
		t.Fatal("issued a download during the restart cooldown", w.Body)
	}
	if w := backupPost(h, "restore", "", token); w.Code != 429 || w.Header().Get("Retry-After") == "" {
		t.Fatal(w.Body)
	}
	b.controller.lastRestart = time.Now().Add(-time.Minute)
	sd.units[ReinstallUnit] = UnitState{Active: "active"}
	if w := backupPost(h, "restore", "", token); w.Code != 409 || len(sd.calls) != 0 {
		t.Fatal(w.Body, sd.calls)
	}
	delete(sd.units, ReinstallUnit)
	if w := backupPost(h, "restore", "", token); w.Code != 200 {
		t.Fatal(w.Body)
	}
	token = backupToken(t, backupPost(h, "verify", "encrypted", ""))
	b.upload.expires = time.Now().Add(-time.Second)
	if w := backupPost(h, "restore", "", token); w.Code != 409 || !strings.Contains(w.Body.String(), "backup_expired") {
		t.Fatal(w.Body)
	}
}

func TestBackupRequiresNewConfirmationForUnreadableData(t *testing.T) {
	h, b, sd := backupBox(t)
	if _, err := b.key(true); err != nil {
		t.Fatal(err)
	}
	worker := b.worker
	b.worker = func(action string, in io.Reader, out io.Writer) error {
		if action == "create" {
			return exec.Command("sh", "-c", "exit 3").Run()
		}
		return worker(action, in, out)
	}
	token := backupToken(t, backupPost(h, "verify", "encrypted", ""))
	restore := func(accept string) *httptest.ResponseRecorder {
		return serve(h, "POST", "/v1/backup/restore", "", func(r *http.Request) {
			r.Header.Set("Origin", "http://"+r.Host)
			r.Header.Set("X-Kalinka-Server", testID)
			r.Header.Set("X-Kalinka-Backup", token)
			r.Header.Set("X-Kalinka-Without-Copy", accept)
		})
	}
	for _, accept := range []string{"yes", "no"} {
		w := restore(accept)
		if w.Code != 409 || !strings.Contains(w.Body.String(), "backup_no_copy") || slices.Contains(sd.calls, "restore") {
			t.Fatal(w.Body, sd.calls)
		}
	}
	if w := restore("yes"); w.Code != 200 || !strings.Contains(w.Body.String(), `"saved":false`) || !slices.Contains(sd.calls, "restore") {
		t.Fatal(w.Body, sd.calls)
	}
	token = backupToken(t, backupPost(h, "verify", "encrypted", ""))
	if w := restore("yes"); w.Code != 409 {
		t.Fatal("consent carried over to a new upload", w.Body)
	}
}

func TestBackupNamesCustomLibraryLocation(t *testing.T) {
	h, b, sd := backupBox(t)
	worker := b.worker
	b.worker = func(action string, in io.Reader, out io.Writer) error {
		if action == "create" {
			return exec.Command("sh", "-c", "exit 4").Run()
		}
		return worker(action, in, out)
	}
	token := backupToken(t, backupPost(h, "create", "", ""))
	if w := serve(h, "GET", "/v1/backup/download?token="+token, ""); w.Code != 204 {
		t.Fatal(w.Code, w.Body)
	}
	w := serve(h, "GET", "/v1/backup/progress?token="+token, "")
	if w.Code != 409 || !strings.Contains(w.Body.String(), "backup_custom_location") || !slices.Equal(sd.calls, []string{"stop", "restart"}) {
		t.Fatal(w.Body, sd.calls)
	}
	token = backupToken(t, backupPost(h, "verify", "encrypted", ""))
	w = backupPost(h, "restore", "", token)
	if w.Code != 409 || !strings.Contains(w.Body.String(), "backup_custom_location") || slices.Contains(sd.calls, "restore") {
		t.Fatal(w.Body, sd.calls)
	}
}

func TestBackupChecksSizeAndIdentity(t *testing.T) {
	h, b, sd := backupBox(t)
	if _, err := b.key(true); err != nil {
		t.Fatal(err)
	}
	for _, size := range []int64{0, -1, maxBackup + 1} {
		w := serve(h, "POST", "/v1/backup/verify", "", func(r *http.Request) {
			r.Header.Set("Origin", "http://"+r.Host)
			r.Header.Set("X-Kalinka-Server", testID)
			r.Header.Set("Content-Type", "application/octet-stream")
			r.ContentLength = size
		})
		if w.Code != 413 {
			t.Fatal(w.Body)
		}
	}
	w := serve(h, "POST", "/v1/backup/create", "", func(r *http.Request) {
		r.Header.Set("Origin", "http://"+r.Host)
		r.Header.Set("X-Kalinka-Server", "other")
	})
	if w.Code != 409 || len(sd.calls) != 0 {
		t.Fatal(w.Body, sd.calls)
	}
	if w := backupPost(h, "key", "new key", ""); w.Code != 404 {
		t.Fatal(w.Body)
	}
}

func TestBackupSizesAndMode(t *testing.T) {
	h, b, _ := backupBox(t)
	w := serve(h, "GET", "/v1/backup/size", "")
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"artwork":567890123`) {
		t.Fatal(w.Body)
	}
	mode := func(value string) *httptest.ResponseRecorder {
		return serve(h, "POST", "/v1/backup/create", "", func(r *http.Request) {
			r.Header.Set("Origin", "http://"+r.Host)
			r.Header.Set("X-Kalinka-Server", testID)
			r.Header.Set("X-Kalinka-Backup-Mode", value)
		})
	}
	if mode("bad").Code != 400 {
		t.Fatal("unknown backup mode")
	}
	token := backupToken(t, mode("settings"))
	if b.job.Load().mode != "settings" {
		t.Fatal("mode ignored")
	}
	b.job.Load().expires = time.Now().Add(-time.Minute)
	if serve(h, "GET", "/v1/backup/download?token="+token, "").Code != 409 {
		t.Fatal("expired download accepted")
	}
	token = backupToken(t, mode("settings"))
	if w = serve(h, "GET", "/v1/backup/download?token="+token, ""); w.Code != 200 || !strings.Contains(w.Header().Get("Content-Disposition"), "kalinka-settings-") {
		t.Fatal(w)
	}
}

func TestBackupProgressDuringStream(t *testing.T) {
	h, b, sd := backupBox(t)
	token := backupToken(t, backupPost(h, "create", "", ""))
	progress := "/v1/backup/progress?token=" + token
	if serve(h, "GET", progress+"bad", "").Code != 409 {
		t.Fatal("wrong token")
	}
	worker := b.worker
	b.worker = func(action string, in io.Reader, out io.Writer) error {
		if action == "create" {
			report := &percentWriter{job: out.(*progressOutput).job}
			report.Write([]byte("diagnostic\n4"))
			report.Write([]byte("2\n"))
			w := serve(h, "GET", progress, "")
			if w.Code != 200 || !strings.Contains(w.Body.String(), `"percent":42`) {
				t.Errorf("progress while locked: %v", w)
			}
		}
		return worker(action, in, out)
	}
	if w := serve(h, "GET", "/v1/backup/download?token="+token, ""); w.Code != 200 {
		t.Fatal(w)
	}
	if !strings.Contains(serve(h, "GET", progress, "").Body.String(), `"done":true`) {
		t.Fatal("not done")
	}
	if !slices.Equal(sd.calls, []string{"stop", "restart"}) {
		t.Fatal(sd.calls)
	}
	files, _ := os.ReadDir(b.state)
	if len(files) != 1 || files[0].Name() != "backup-key-created" {
		t.Fatal("left download behind", files)
	}
}

func TestBackupSafetyCopyExpiresOnRestart(t *testing.T) {
	_, b, _ := backupBox(t)
	previous := filepath.Join(b.state, previousFile)
	if err := os.WriteFile(previous, []byte("encrypted"), 0600); err != nil {
		t.Fatal(err)
	}
	if !b.previous() {
		t.Fatal("new file invisible")
	}
	old := time.Now().Add(-safetyLifetime)
	if err := os.Chtimes(previous, old, old); err != nil {
		t.Fatal(err)
	}
	NewBackups(b.controller, b.state, false)
	if _, err := os.Stat(previous); !os.IsNotExist(err) {
		t.Fatal("expired copy still on disk")
	}
}

func TestBackupInterruptedTransferReleasesCore(t *testing.T) {
	h, b, sd := backupBox(t)
	token := backupToken(t, backupPost(h, "create", "", ""))
	worker := b.worker
	b.worker = func(action string, in io.Reader, out io.Writer) error {
		if action == "create" {
			out.Write([]byte("partial"))
			return errors.New("read failed")
		}
		return worker(action, in, out)
	}
	defer func() {
		if recover() != http.ErrAbortHandler {
			t.Fatal("incomplete file was reported as a successful download")
		}
		if !slices.Equal(sd.calls, []string{"stop", "restart"}) {
			t.Fatal(sd.calls)
		}
		if w := serve(h, "GET", "/v1/backup/progress?token="+token, ""); w.Code != 500 {
			t.Fatal(w.Body)
		}
	}()
	serve(h, "GET", "/v1/backup/download?token="+token, "")
}
