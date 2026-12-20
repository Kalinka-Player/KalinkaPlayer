package control

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sync/atomic"
	"time"
)

type backupSize struct {
	Files   int64 `json:"files"`
	Artwork int64 `json:"artwork"`
	Images  int64 `json:"images"`
}

// A large library can have hundreds of thousands of covers. Share a recent
// estimate across page loads, without holding the controller during the walk.
func (b *Backups) reportSize(w http.ResponseWriter) string {
	b.estimateMu.Lock()
	defer b.estimateMu.Unlock()
	if time.Since(b.estimated) > time.Minute {
		var data bytes.Buffer
		if b.worker("estimate", nil, &data) != nil || json.Unmarshal(data.Bytes(), &b.sizes) != nil {
			return fail(w, "backup_failed")
		}
		b.estimated = time.Now()
	}
	reply(w, http.StatusOK, b.sizes, false)
	return ""
}

// Only a short-lived, single-use ticket exists before a browser starts
// downloading. The GET needs this capability, issued by a same-origin POST.
type backupJob struct {
	token, mode string
	expires     time.Time
	started     atomic.Bool
	percent     atomic.Int32
	done        chan struct{}
	code        string // read only after done is closed
}

func createAction(mode string) string {
	if mode == "settings" {
		return "settings"
	}
	return "create"
}

func (b *Backups) ticket(w http.ResponseWriter, r *http.Request) string {
	mode := r.Header.Get("X-Kalinka-Backup-Mode")
	if mode == "" {
		mode = "full"
	}
	if mode != "full" && mode != "settings" {
		return fail(w, "backup_mode")
	}
	// Report cooldown and busy responses to the POST, where the browser can
	// display Retry-After. The download reserves the controller again at use.
	b.controller.mu.Lock()
	err := b.controller.availableLocked(RestartCore)
	b.controller.mu.Unlock()
	if err != nil {
		return refusal(w, err)
	}
	ctx, cancel := context.WithTimeout(r.Context(), phaseTimeout)
	defer cancel()
	if err := b.controller.admit(ctx, Request{Action: RestartCore}); err != nil {
		return refusal(w, err)
	}
	j := &backupJob{token: rand.Text(), mode: mode, expires: time.Now().Add(time.Minute), done: make(chan struct{})}
	j.percent.Store(-1)
	b.job.Store(j)
	reply(w, http.StatusOK, map[string]string{"token": j.token}, false)
	return ""
}

func (b *Backups) reportProgress(w http.ResponseWriter, r *http.Request) string {
	j := b.job.Load()
	if j == nil || j.token != r.URL.Query().Get("token") || (!j.started.Load() && time.Now().After(j.expires)) {
		return fail(w, "backup_expired")
	}
	select {
	case <-j.done:
		if j.code != "" {
			return fail(w, j.code)
		}
		reply(w, http.StatusOK, map[string]any{"done": true, "percent": 100}, false)
	default:
		reply(w, http.StatusOK, map[string]any{"done": false, "percent": j.percent.Load()}, false)
	}
	return ""
}

type progressOutput struct {
	io.Writer
	job *backupJob
}

// The worker sends only integer percentages on stderr. Ignore any diagnostics.
type percentWriter struct {
	job    *backupJob
	value  int
	digits int
}

func (p *percentWriter) Write(buf []byte) (int, error) {
	for _, ch := range buf {
		switch {
		case ch == '\n':
			if p.digits > 0 && p.digits <= 3 && p.value <= 100 {
				p.job.percent.Store(int32(p.value))
			}
			p.value, p.digits = 0, 0
		case ch >= '0' && ch <= '9' && p.digits < 3:
			p.value = p.value*10 + int(ch-'0')
			p.digits++
		default:
			p.digits = 4
		}
	}
	return len(buf), nil
}

// A stalled browser must not hold playback down indefinitely.
type downloadWriter struct {
	w    http.ResponseWriter
	next time.Time
}

func (d *downloadWriter) Write(p []byte) (int, error) {
	now := time.Now()
	if now.After(d.next) {
		_ = http.NewResponseController(d.w).SetWriteDeadline(now.Add(time.Minute))
		d.next = now.Add(10 * time.Second)
	}
	return d.w.Write(p)
}

// Keep a bounded pipe between the producer and verifier. Tee only encrypted
// bytes to the browser. Failure aborts the HTTP stream before its end marker.
func (b *Backups) stream(w http.ResponseWriter, r *http.Request, j *backupJob) string {
	if time.Now().After(j.expires) || j.started.Swap(true) {
		return fail(w, "backup_expired")
	}
	defer close(j.done)
	j.code = "backup_failed"
	filename := fmt.Sprintf("kalinka-%s-%s.kalinka", j.mode, time.Now().UTC().Format("2006-01-02-150405"))
	w.Header().Set("Content-Disposition", `attachment; filename="`+filename+`"`)
	w.Header().Set("Content-Type", "application/octet-stream")
	out := &backupWriter{out: &downloadWriter{w: w}, remaining: maxBackup}
	code, err := b.maintenance(false, func() string {
		key, err := b.key(true)
		if err != nil {
			return "backup_key"
		}
		defer clear(key)
		reader, writer := io.Pipe()
		finished := make(chan error, 1)
		go func() {
			err := b.worker(createAction(j.mode), bytes.NewReader(key), &progressOutput{writer, j})
			writer.CloseWithError(err)
			finished <- err
		}()
		input := io.MultiReader(bytes.NewReader(key), io.TeeReader(reader, out))
		err = b.worker("verify", input, io.Discard)
		reader.Close()
		createErr := <-finished
		if workerExit(createErr) == workerCustomLocation {
			return "backup_custom_location"
		}
		if err != nil || createErr != nil || r.Context().Err() != nil || out.remaining == maxBackup {
			return "backup_failed"
		}
		return ""
	})
	if err != nil {
		code = CodeUnavailable
		var reason *Refusal
		if errors.As(err, &reason) {
			code = reason.Code
		}
	}
	j.code = code
	if code != "" && code != "backup_restart" {
		if out.remaining < maxBackup {
			panic(http.ErrAbortHandler)
		}
		w.Header().Del("Content-Disposition")
		w.WriteHeader(http.StatusNoContent)
	}
	return code
}
