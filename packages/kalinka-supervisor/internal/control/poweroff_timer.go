package control

import (
	"context"
	"log/slog"
	"sync"
	"time"
)

// PowerOffTimer owns an explicit sleep timer and follows Core's inactivity clock.
// Both use the normal shutdown guards. Without an explicit timer, a missing,
// unreachable or older Core never authorizes a shutdown.
type PowerOffTimer struct {
	coord Coordinator
	core  *CoreAPI
	// Serializes timer changes with shutdown admission. Once shutdown is
	// admitted, cancellation reports shutting_down instead of a false success.
	mu       sync.Mutex
	now      func() time.Time
	deadline time.Time
	owner    string
}

func NewPowerOffTimer(coord Coordinator, core *CoreAPI) *PowerOffTimer {
	return &PowerOffTimer{coord: coord, core: core, now: time.Now}
}

func (t *PowerOffTimer) identity() string { return t.core.identity() }

// Run checks the sleep timer or a fresh Core decision every five seconds.
func (t *PowerOffTimer) Run(ctx context.Context) {
	defer t.core.client.CloseIdleConnections()
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			t.check(ctx)
		}
	}
}

func (t *PowerOffTimer) due(ctx context.Context) bool {
	var decision struct {
		Due bool `json:"due"`
	}
	return t.core.fetch(ctx, "/server/power-off-timer", &decision) && decision.Due
}

func (t *PowerOffTimer) check(ctx context.Context) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.owner != "" && t.owner != t.identity() {
		t.deadline, t.owner = time.Time{}, ""
	}
	if !t.deadline.IsZero() {
		if !t.now().Before(t.deadline) {
			t.powerOffScheduled(ctx)
		}
		// An explicit sleep timer takes precedence over inactivity settings.
		return
	}
	if !t.due(ctx) {
		return
	}
	acting, cancel := context.WithTimeout(ctx, 2*phaseTimeout)
	defer cancel()
	op, err := t.coord.Begin(acting, Request{Action: PowerOff, ConfirmPowerOff: t.due})
	if err != nil {
		return
	}
	if _, err = op.Run(acting); err == nil {
		err = op.Shutdown(acting)
	}
	if err != nil {
		slog.Warn("Inactivity power-off failed; a fresh Core decision is required to retry")
	} else {
		slog.Info("Inactivity power-off accepted")
	}
}
