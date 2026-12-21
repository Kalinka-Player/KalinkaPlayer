package control

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"strconv"
	"time"

	"kalinka/supervisor/internal/coreconf"
)

// coreAnswerLimit bounds what is read of an answer, with room for a service name Core does not cap.
const coreAnswerLimit = 16 << 10

// errCoreUnreachable is a Core listening on an interface that has no IPv4 address.
var errCoreUnreachable = errors.New("no address to reach Core at")

// CoreAPI reaches Core's HTTP API where Core listens on this box. An answer
// counts only when it carries this box's Core identity, so whatever else
// holds the port cannot speak for Core. Safe for concurrent use.
type CoreAPI struct {
	config   func() coreconf.Config
	identity func() string
	resolve  func(string) (string, error)
	client   *http.Client
}

func NewCoreAPI(config func() coreconf.Config, identity func() string) *CoreAPI {
	return &CoreAPI{
		config: config, identity: identity, resolve: InterfaceIPv4,
		client: &http.Client{
			Timeout:       3 * time.Second,
			Transport:     &http.Transport{Proxy: nil},
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}
}

// url is where Core serves path; false while it listens on an interface without an IPv4 address.
func (c *CoreAPI) url(path string) (string, bool) {
	cfg := c.config()
	host := "127.0.0.1"
	if cfg.Interface != coreconf.AllInterfaces {
		var err error
		host, err = c.resolve(cfg.Interface)
		if err != nil || net.ParseIP(host) == nil {
			return "", false
		}
	}
	return "http://" + net.JoinHostPort(host, strconv.Itoa(cfg.Port)) + path, true
}

// fetch decodes Core's small JSON answer at path into answer and reports
// whether the whole of it came from this box's Core.
func (c *CoreAPI) fetch(ctx context.Context, path string, answer any) bool {
	id := c.identity()
	if id == "" {
		return false
	}
	body, ok := c.get(ctx, path, coreAnswerLimit)
	if !ok {
		return false
	}
	var own struct {
		ServerID string `json:"server_id"`
	}
	return decodeWhole(body, answer) && json.Unmarshal(body, &own) == nil && own.ServerID == id
}

// get reads at most limit bytes of what the port answers at path. The caller
// checks that the answer is this box's Core's.
func (c *CoreAPI) get(ctx context.Context, path string, limit int64) ([]byte, bool) {
	url, ok := c.url(path)
	if !ok {
		return nil, false
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, false
	}
	res, err := c.client.Do(req)
	if err != nil {
		return nil, false
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return nil, false
	}
	body, err := io.ReadAll(io.LimitReader(res.Body, limit))
	return body, err == nil
}

// put sends body to Core as JSON and returns the status Core answered with.
func (c *CoreAPI) put(ctx context.Context, path string, body any) (int, error) {
	url, ok := c.url(path)
	if !ok {
		return 0, errCoreUnreachable
	}
	raw, err := json.Marshal(body)
	if err != nil {
		return 0, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, url, bytes.NewReader(raw))
	if err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", "application/json")
	res, err := c.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer res.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(res.Body, 64<<10))
	return res.StatusCode, nil
}

func decodeWhole(body []byte, v any) bool {
	decoder := json.NewDecoder(bytes.NewReader(body))
	return decoder.Decode(v) == nil && decoder.Decode(&struct{}{}) == io.EOF
}
