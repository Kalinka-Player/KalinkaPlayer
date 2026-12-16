package control

import (
	"bytes"
	"context"
	"embed"
	"errors"
	"html/template"
	"mime"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"kalinka/supervisor/internal/coreconf"
	"kalinka/supervisor/internal/wifi"
)

//go:embed web
var web embed.FS

var dashboardPage = template.Must(template.ParseFS(web, "web/index.html"))

// powerSavingTimeout covers NetworkManager rereading its configuration, then iw on each interface.
const powerSavingTimeout = 15 * time.Second

// WiFiPowerSaving is the box's Wi-Fi power-saving switch; wifi.PowerSaving is the production one.
type WiFiPowerSaving interface {
	Offered() bool
	Enabled() bool
	Set(context.Context, bool) error
}

type pageData struct {
	Backups, Previous bool
	Simulated         bool
	ServerID          string
	Error             string
	WiFi              *wifiPowerSavingData
}

// wifiPowerSavingData is the row's words: State is the choice in force, Next the
// one its button offers, Result what the last submission did ("applied", "saved"
// for the next activation only, or "").
type wifiPowerSavingData struct {
	State, Next, Result string
}

// wifiPowerSaving is the switch when the box has one to offer.
func (h *handler) wifiPowerSaving() WiFiPowerSaving {
	if h.cfg.WiFiPowerSaving == nil || !h.cfg.WiFiPowerSaving.Offered() {
		return nil
	}
	return h.cfg.WiFiPowerSaving
}

func (h *handler) page(w http.ResponseWriter, r *http.Request, status int, message string) string {
	data := pageData{Simulated: h.cfg.Simulated, ServerID: coreconf.ReadID(h.cfg.ServerIDFile), Error: message}
	data.Backups = h.offersBackup()
	data.Previous = data.Backups && h.cfg.Backups.previous()
	if saving := h.wifiPowerSaving(); saving != nil {
		data.WiFi = &wifiPowerSavingData{State: "off", Next: "on"}
		if saving.Enabled() {
			data.WiFi.State, data.WiFi.Next = "on", "off"
		}
		if result := r.URL.Query().Get("powersave"); result == "applied" || result == "saved" {
			data.WiFi.Result = result
		}
	}
	var body bytes.Buffer
	if err := dashboardPage.Execute(&body, data); err != nil {
		return fail(w, "not_found")
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	// Browsers suppress the form's Origin under no-referrer, even on this page's own host.
	w.Header().Set("Referrer-Policy", "same-origin")
	w.Header().Set("Content-Length", strconv.Itoa(body.Len()))
	w.WriteHeader(status)
	if r.Method != http.MethodHead {
		_, _ = w.Write(body.Bytes())
	}
	return ""
}

func sameOrigin(r *http.Request) bool {
	scheme := "http"
	if r.TLS != nil {
		scheme = "https"
	}
	return r.Header.Get("Origin") == scheme+"://"+r.Host
}

// Browsers can post the Wi-Fi form without a preflight. Require the dashboard's exact origin.
func (h *handler) form(w http.ResponseWriter, r *http.Request) string {
	saving := h.wifiPowerSaving()
	if saving == nil {
		return fail(w, "method_not_allowed")
	}
	reject := func(status int, code, message string) string {
		h.page(w, r, status, message)
		return code
	}
	if !sameOrigin(r) {
		return reject(http.StatusForbidden, "origin_not_allowed", "Submit the form from this dashboard.")
	}
	media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || media != "application/x-www-form-urlencoded" {
		return reject(http.StatusUnsupportedMediaType, "unsupported_media_type", "Submit the form from this dashboard.")
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxBody)
	if r.ParseForm() != nil {
		return reject(http.StatusBadRequest, "invalid_request", "The form could not be read. Try again.")
	}
	if r.PostForm.Get("action") != "set_wifi_powersave" {
		return reject(http.StatusBadRequest, "invalid_request", "Unknown dashboard action.")
	}
	if !exactly(r.PostForm, "action", "server_id", "powersave") {
		return reject(http.StatusBadRequest, "invalid_request", "The form could not be read. Try again.")
	}
	if r.PostForm.Get("server_id") != coreconf.ReadID(h.cfg.ServerIDFile) {
		return reject(http.StatusConflict, "wrong_server", "The streamer's identity changed. Check its address and try again.")
	}
	return h.setWiFiPowerSaving(w, r, saving, reject)
}

// exactly reports whether form has names and nothing else, each once.
func exactly(form url.Values, names ...string) bool {
	if len(form) != len(names) {
		return false
	}
	for _, name := range names {
		if len(form[name]) != 1 {
			return false
		}
	}
	return true
}

func (h *handler) setWiFiPowerSaving(w http.ResponseWriter, r *http.Request, saving WiFiPowerSaving, reject func(int, string, string) string) string {
	var on bool
	switch r.PostForm.Get("powersave") {
	case "on":
		on = true
	case "off":
	default:
		return reject(http.StatusBadRequest, "invalid_request", "The form could not be read. Try again.")
	}
	ctx, cancel := context.WithTimeout(context.Background(), powerSavingTimeout)
	defer cancel()
	err := saving.Set(ctx, on)
	result := "applied"
	if errors.Is(err, wifi.ErrNotApplied) {
		result, err = "saved", nil
	}
	if err != nil {
		return reject(http.StatusServiceUnavailable, "powersave_failed", "The Wi-Fi power-saving choice could not be saved. The supervisor's journal says why.")
	}
	http.Redirect(w, r, "/?powersave="+result+"#wifi-powersave", http.StatusSeeOther)
	return "powersave_" + result
}

// asset is one file of the control page, built into the binary so the page
// works with Core, the network and the disk in any state.
type asset struct {
	file, contentType string
}

var assets = map[string]asset{
	"/app.js":                             {"web/app.js", "text/javascript; charset=utf-8"},
	"/style.css":                          {"web/style.css", "text/css; charset=utf-8"},
	"/logo.svg":                           {"web/logo.svg", "image/svg+xml"},
	"/icon.svg":                           {"web/icon.svg", "image/svg+xml"},
	"/fonts/IBMPlexSans-Regular.woff2":    {"web/fonts/IBMPlexSans-Regular.woff2", "font/woff2"},
	"/fonts/IBMPlexSans-Medium.woff2":     {"web/fonts/IBMPlexSans-Medium.woff2", "font/woff2"},
	"/fonts/IBMPlexMono-Regular.woff2":    {"web/fonts/IBMPlexMono-Regular.woff2", "font/woff2"},
	"/fonts/PlayfairDisplay-Medium.woff2": {"web/fonts/PlayfairDisplay-Medium.woff2", "font/woff2"},
	"/fonts/OFL-IBMPlex.txt":              {"web/fonts/OFL-IBMPlex.txt", "text/plain; charset=utf-8"},
	"/fonts/OFL-PlayfairDisplay.txt":      {"web/fonts/OFL-PlayfairDisplay.txt", "text/plain; charset=utf-8"},
}

func (a asset) serve(w http.ResponseWriter) string {
	b, err := web.ReadFile(a.file)
	if err != nil {
		return fail(w, "not_found")
	}
	w.Header().Set("Content-Type", a.contentType)
	w.Header().Set("Content-Length", strconv.Itoa(len(b)))
	_, _ = w.Write(b)
	return ""
}
