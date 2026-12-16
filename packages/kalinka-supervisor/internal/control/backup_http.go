package control

import (
	"bytes"
	"crypto/rand"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"time"

	"kalinka/supervisor/internal/coreconf"
)

// Unlinked files disappear on close, even after a crash. A confirmation
// refers to one verified upload, never to whichever file arrived last.
type transfer struct {
	file            *os.File
	token, filename string
	expires         time.Time
	timer           *time.Timer
	warned          bool
}

func (t *transfer) valid(token string) bool {
	return t.file != nil && token == t.token && time.Now().Before(t.expires)
}

func (t *transfer) take(token string) *os.File {
	if !t.valid(token) {
		return nil
	}
	f := t.file
	t.timer.Stop()
	*t = transfer{}
	return f
}

func (t *transfer) clear() {
	if t.file != nil {
		t.timer.Stop()
		t.file.Close()
		*t = transfer{}
	}
}

func (b *Backups) hold(t *transfer, f *os.File, filename string) string {
	t.clear()
	token := rand.Text()
	const ttl = 10 * time.Minute
	*t = transfer{file: f, token: token, filename: filename, expires: time.Now().Add(ttl)}
	t.timer = time.AfterFunc(ttl, func() {
		b.mu.Lock()
		defer b.mu.Unlock()
		if t.token == token {
			t.clear()
		}
	})
	return token
}

func (h *handler) offersBackup() bool {
	return h.cfg.Backups != nil && h.cfg.Backups.boot() != "" && h.cfg.CoreInstalled != nil && h.cfg.CoreInstalled()
}

func (h *handler) backup(w http.ResponseWriter, r *http.Request) string {
	b := h.cfg.Backups
	if !h.offersBackup() {
		return fail(w, "not_found")
	}
	if r.Method != http.MethodGet && !sameOrigin(r) {
		return fail(w, "origin_not_allowed")
	}
	if r.Method == http.MethodPost && r.Header.Get("X-Kalinka-Server") != coreconf.ReadID(h.cfg.ServerIDFile) {
		return fail(w, "wrong_server")
	}
	switch r.URL.Path {
	case "/v1/backup/progress":
		return b.reportProgress(w, r)
	case "/v1/backup/size":
		return b.reportSize(w)
	}
	if !b.mu.TryLock() {
		return fail(w, CodeBusy)
	}
	defer b.mu.Unlock()
	rc := http.NewResponseController(w)
	_ = rc.SetWriteDeadline(time.Now().Add(2 * time.Hour))
	switch r.URL.Path {
	case "/v1/backup/download":
		t := &b.download
		name := t.filename
		if r.Method != http.MethodGet {
			return fail(w, "method_not_allowed")
		}
		token := r.URL.Query().Get("token")
		if j := b.job.Load(); j != nil && j.token == token {
			return b.stream(w, r, j)
		}
		f := t.take(token)
		if f == nil {
			return fail(w, "backup_expired")
		}
		defer f.Close()
		size, err := f.Seek(0, io.SeekEnd)
		if err != nil {
			return fail(w, "backup_storage")
		}
		w.Header().Set("Content-Disposition", `attachment; filename="`+name+`"`)
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Header().Set("Content-Length", strconv.FormatInt(size, 10))
		if _, err = io.Copy(w, io.NewSectionReader(f, 0, size)); err != nil {
			return "download_interrupted"
		}
		return ""
	case "/v1/backup/cancel":
		f := b.upload.take(r.Header.Get("X-Kalinka-Backup"))
		if f == nil {
			return fail(w, "backup_expired")
		}
		f.Close()
		reply(w, http.StatusOK, struct{}{}, false)
	case "/v1/backup/previous":
		if !b.previous() {
			return fail(w, "not_found")
		}
		f, err := os.Open(filepath.Join(b.state, previousFile))
		if err != nil {
			return fail(w, "backup_storage")
		}
		reply(w, http.StatusOK, map[string]string{"token": b.hold(&b.download, f, previousFile)}, false)
	case "/v1/backup/restore":
		return b.apply(w, r.Header.Get("X-Kalinka-Backup"), r.Header.Get("X-Kalinka-Without-Copy") == "yes")
	case "/v1/backup/verify":
		_ = rc.SetReadDeadline(time.Now().Add(30 * time.Minute))
		return b.receive(w, r)
	case "/v1/backup/create":
		return b.ticket(w, r)
	default:
		return fail(w, "not_found")
	}
	return ""
}

func (b *Backups) receive(w http.ResponseWriter, r *http.Request) string {
	if r.Header.Get("Content-Type") != "application/octet-stream" || r.ContentLength <= 0 || r.ContentLength > maxBackup {
		return fail(w, "backup_size")
	}
	if r.ContentLength > freeSpace(b.state) {
		return fail(w, "backup_storage")
	}
	key, err := b.key(false)
	if err != nil {
		return fail(w, "backup_key")
	}
	defer clear(key)
	f, err := os.CreateTemp(b.state, ".transfer-*")
	if err != nil {
		return fail(w, "backup_storage")
	}
	defer func() {
		if f != nil {
			f.Close()
		}
	}()
	if os.Remove(f.Name()) != nil {
		return fail(w, "backup_storage")
	}
	n, err := io.Copy(f, http.MaxBytesReader(w, r.Body, r.ContentLength))
	if err != nil || n != r.ContentLength {
		return fail(w, "backup_upload")
	}
	if f.Sync() != nil {
		return fail(w, "backup_storage")
	}
	p, err := b.verify(key, f)
	if err != nil {
		return fail(w, "backup_invalid")
	}
	if p.needed() > freeSpace(b.state) {
		return fail(w, "backup_storage")
	}
	reply(w, http.StatusOK, map[string]any{"token": b.hold(&b.upload, f, ""), "backup": p}, false)
	f = nil
	return ""
}

// Compressed bytes are not a safe estimate of the space needed to restore.
// Include a block per cover for filesystem rounding.
func (p preview) needed() int64 { return p.Expanded + p.Images*4096 }

func (b *Backups) apply(w http.ResponseWriter, token string, withoutCopy bool) string {
	if !b.upload.valid(token) {
		return fail(w, "backup_expired")
	}
	// An upgrade or a recent restart can temporarily block maintenance.
	// Keep the verified file for a retry in that case, under its original expiry.
	f := b.upload.file
	retry := false
	defer func() {
		if !retry {
			b.upload.clear()
		}
	}()
	key, err := b.key(false)
	if err != nil {
		return fail(w, "backup_key")
	}
	defer clear(key)
	// The key may have changed physically since the preview.
	p, err := b.verify(key, f)
	if err != nil {
		return fail(w, "backup_invalid")
	}
	size, err := f.Seek(0, io.SeekEnd)
	if err != nil || p.needed() > freeSpace(b.state) {
		return fail(w, "backup_storage")
	}
	var saved bool
	code, err := b.maintenance(true, func() string {
		if b.rememberKey() != nil {
			return "backup_storage"
		}
		var problem string
		saved, problem = b.snapshot(key, p.Mode, p.needed())
		if problem != "" {
			return problem
		}
		if !saved && !(b.upload.warned && withoutCopy) {
			b.upload.warned = true
			retry = true
			return "backup_no_copy"
		}
		if p.needed() > freeSpace(b.state) {
			return "backup_storage"
		}
		input := io.MultiReader(bytes.NewReader(key), io.NewSectionReader(f, 0, size))
		if b.worker("restore", input, io.Discard) != nil {
			return "restore_failed"
		}
		return ""
	})
	if err != nil {
		retry = true
		return refusal(w, err)
	}
	if code != "" {
		return fail(w, code)
	}
	b.estimateMu.Lock()
	b.estimated = time.Time{}
	b.estimateMu.Unlock()
	reply(w, http.StatusOK, map[string]bool{"saved": saved}, false)
	return ""
}
