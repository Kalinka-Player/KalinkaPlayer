package control

import (
	"context"
	"log/slog"
	"net/http"
	"strings"
	"unicode"
	"unicode/utf8"

	"kalinka/supervisor/internal/protocol"
)

const serverNamePath = "base_config.server.service_name"

// CoreServerName reads and changes the name Core announces the streamer by,
// which the app shows and receivers without a name of their own inherit.
// Safe for concurrent use.
type CoreServerName struct{ core *CoreAPI }

func NewCoreServerName(core *CoreAPI) *CoreServerName { return &CoreServerName{core} }

// Name is Core's server name; false while this box's Core does not answer.
func (n *CoreServerName) Name(ctx context.Context) (string, bool) {
	var answer struct {
		Name string `json:"name"`
	}
	if !n.core.fetch(ctx, "/server/name", &answer) {
		return "", false
	}
	return answer.Name, true
}

// SetName saves name the way the app's settings do, so Core re-announces the
// streamer and tells its receivers. protocol.Invalid is a name Core refused.
func (n *CoreServerName) SetName(ctx context.Context, name string) error {
	if !validServerName(name) {
		return protocol.Invalid
	}
	// Asking first proves the port is this box's Core before anything is written to it.
	if _, ok := n.Name(ctx); !ok {
		return protocol.Unavailable
	}
	status, err := n.core.put(ctx, "/server/config", map[string]any{"changes": map[string]any{serverNamePath: name}})
	switch {
	case err == nil && status == http.StatusOK:
		slog.Info("Server name set", "name", name)
		return nil
	case err == nil && status == http.StatusUnprocessableEntity:
		return protocol.Invalid
	}
	slog.Warn("Server name change failed", "status", status, "error", err)
	return protocol.Unavailable
}

func validServerName(name string) bool {
	return utf8.ValidString(name) && strings.TrimSpace(name) != "" &&
		!strings.ContainsFunc(name, unicode.IsControl)
}
