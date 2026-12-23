package main

import (
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"kalinka/supervisor/internal/control"
	"kalinka/supervisor/internal/wifi"
)

func TestOptions(t *testing.T) {
	o, err := parse(nil)
	if err != nil || o.listenPort != 8001 || o.corePort != 0 || o.IdentityFile != "/var/lib/kalinka/server_id" || o.config != "/etc/kalinka/kalinka_conf.cfg" {
		t.Fatalf("defaults = %+v, %v", o, err)
	}
	o, err = parse([]string{"--test", "--listen-port", "9010", "--port", "8123"})
	if err != nil || o.listenPort != 9010 || o.corePort != 8123 || !o.Test {
		t.Fatalf("explicit = %+v, %v", o, err)
	}
	for _, args := range [][]string{
		{"--backend", "invalid"}, {"--port", "65536"}, {"--listen-port", "0"}, {"--listen-port", "65536"},
		{"--test-address", "192.0.2.1"}, {"--test", "--test-result", "invalid"}, {"--test", "--test-address", "::1"},
		{"extra"}, {"provision"},
	} {
		if _, err := parse(args); err == nil {
			t.Errorf("accepted invalid options %v", args)
		}
	}
}

func TestRadioRecoveryOptions(t *testing.T) {
	for _, tc := range []struct {
		env  string
		args []string
		want string
	}{
		{"", nil, "off"}, {"first-run", nil, "first-run"}, {"always", nil, "always"},
		{"first-run", []string{"--radio-recovery=off"}, "off"},
	} {
		t.Setenv("KALINKA_RADIO_RECOVERY", tc.env)
		o, err := parse(tc.args)
		if err != nil || o.RadioRecovery != tc.want {
			t.Fatalf("%+v: %q, %v", tc, o.RadioRecovery, err)
		}
	}
	t.Setenv("KALINKA_RADIO_RECOVERY", "typo")
	if _, err := parse(nil); err == nil {
		t.Fatal("invalid policy accepted")
	}
}

func TestEnabled(t *testing.T) {
	dietpi := filepath.Join(t.TempDir(), "dietpi.txt")
	if !enabled("KALINKA_CONTROL_API", dietpi) {
		t.Fatal("missing DietPi configuration disables")
	}
	if err := os.WriteFile(dietpi, []byte("AUTO_SETUP_LOCALE=C.UTF-8\nKALINKA_CONTROL_API='0' # LAN power control off\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if enabled("KALINKA_CONTROL_API", dietpi) {
		t.Fatal("DietPi switch ignored")
	}
	if !enabled("KALINKA_BLE_SETUP", dietpi) {
		t.Fatal("one switch turned off the other")
	}
	t.Setenv("KALINKA_BLE_SETUP", "0")
	if enabled("KALINKA_BLE_SETUP", dietpi) {
		t.Fatal("environment switch ignored")
	}
}

func TestBothSwitchesOffExits(t *testing.T) {
	if os.Getenv("KALINKA_TEST_BOTH_OFF") == "1" {
		os.Args = []string{"kalinka-supervisor"}
		main()
		return
	}
	socket := filepath.Join(t.TempDir(), "notify")
	notify, err := net.ListenUnixgram("unixgram", &net.UnixAddr{Name: socket, Net: "unixgram"})
	if err != nil {
		t.Fatal(err)
	}
	defer notify.Close()
	cmd := exec.Command(os.Args[0], "-test.run=^TestBothSwitchesOffExits$")
	cmd.Env = append(os.Environ(), "KALINKA_TEST_BOTH_OFF=1", "KALINKA_BLE_SETUP=0", "KALINKA_WIFI_AP_SETUP=0", "KALINKA_CONTROL_API=0", "NOTIFY_SOCKET="+socket)
	output, err := cmd.CombinedOutput()
	if err != nil || !strings.Contains(string(output), "both disabled") {
		t.Fatalf("exit %v: %s", err, output)
	}
	_ = notify.SetReadDeadline(time.Now().Add(time.Second))
	message := make([]byte, 256)
	n, err := notify.Read(message)
	if err != nil || !strings.HasPrefix(string(message[:n]), "READY=1") {
		t.Fatalf("exited without telling systemd it started: %q, %v", message[:n], err)
	}
}

func freePort(t *testing.T) int {
	t.Helper()
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	return ln.Addr().(*net.TCPAddr).Port
}

func TestControlAPIServesAndStops(t *testing.T) {
	dir := t.TempDir()
	port := freePort(t)
	identity := filepath.Join(dir, "server_id")
	if err := os.WriteFile(identity, []byte("ee4d496c-3f6c-4388-a02e-f6a2f17829cd\n"), 0600); err != nil {
		t.Fatal(err)
	}
	o, err := parse([]string{"--test", "--listen-port", strconv.Itoa(port), "--server-config", filepath.Join(dir, "core.cfg"),
		"--server-id-file", identity, "--state-dir", filepath.Join(dir, "state"), "--runtime-dir", filepath.Join(dir, "run")})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	stopped := make(chan error)
	go func() { stopped <- run(ctx, o, false, true) }()
	base := "http://127.0.0.1:" + strconv.Itoa(port)
	var info struct {
		ServerID string `json:"server_id"`
		Protocol int
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		resp, err := http.Get(base + "/info")
		if err == nil {
			err = json.NewDecoder(resp.Body).Decode(&info)
			resp.Body.Close()
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("control API never answered: %v", err)
		}
		time.Sleep(20 * time.Millisecond)
	}
	if info.ServerID != "ee4d496c-3f6c-4388-a02e-f6a2f17829cd" || info.Protocol != 1 {
		t.Fatalf("info = %+v", info)
	}
	resp, err := http.Post(base+"/v1/actions/poweroff", "application/json", strings.NewReader(`{"server_id":"`+info.ServerID+`"}`))
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("simulated poweroff = %d %s", resp.StatusCode, body)
	}
	cancel()
	select {
	case err := <-stopped:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("supervisor did not stop")
	}
	if _, err := http.Get(base + "/info"); err == nil {
		t.Fatal("control API still listening after stop")
	}
}

func TestUnitRunsUnconditionally(t *testing.T) {
	b, err := os.ReadFile("../../systemd/kalinka-supervisor.service")
	if err != nil {
		t.Fatal(err)
	}
	unit := string(b)
	for _, absent := range []string{"Condition", "ExecCondition", "RestartPreventExitStatus", " provision "} {
		if strings.Contains(unit, absent) {
			t.Errorf("unit still has %q", absent)
		}
	}
	for _, present := range []string{"RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK AF_PACKET", "\nWantedBy=multi-user.target\n", "\nRestartSec=10\n", "\nExecStart=/usr/lib/kalinka-supervisor/kalinka-supervisor --backend auto\n"} {
		if !strings.Contains(unit, present) {
			t.Errorf("unit lacks %q", strings.TrimSpace(present))
		}
	}
}

func TestUnitLetsTheSupervisorWriteTheFilesItKeeps(t *testing.T) {
	b, err := os.ReadFile("../../systemd/kalinka-supervisor.service")
	if err != nil {
		t.Fatal(err)
	}
	writable := map[string]bool{}
	for _, line := range strings.Split(string(b), "\n") {
		if paths, ok := strings.CutPrefix(line, "ReadWritePaths="); ok {
			for _, path := range strings.Fields(paths) {
				writable[strings.TrimPrefix(path, "-")] = true
			}
		}
	}
	for dir, consequence := range map[string]string{
		filepath.Dir(wifi.NewNetworkManager("wlan0", t.TempDir()).RegulatoryConf): "every join rolls back",
		filepath.Dir("/" + wifi.PowerSavingConf):                                  "the dashboard cannot switch Wi-Fi power saving",
		"/etc/hosts":                                                              "a renamed box keeps its old name on 127.0.1.1",
	} {
		if !writable[dir] {
			t.Errorf("unit keeps %s read-only, so %s", dir, consequence)
		}
	}
}

func TestUnitLetsTheSupervisorClearAuthorizedRadioBlocks(t *testing.T) {
	b, err := os.ReadFile("../../systemd/kalinka-supervisor.service")
	if err != nil {
		t.Fatal(err)
	}
	for _, line := range strings.Split(string(b), "\n") {
		key, value, _ := strings.Cut(line, "=")
		key, value = strings.TrimSpace(key), strings.TrimSpace(value)
		if key == "ProtectKernelTunables" && value != "no" {
			t.Errorf("unit sets %s, so authorized radio recovery cannot clear a soft block", line)
		}
	}
}

func TestHTTPSetupRunsWithoutBluetooth(t *testing.T) {
	dir := t.TempDir()
	port := freePort(t)
	o, err := parse([]string{"--test", "--no-ble", "--no-ap", "--listen-port", strconv.Itoa(port), "--state-dir", filepath.Join(dir, "state"), "--runtime-dir", filepath.Join(dir, "run")})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stopped := make(chan error, 1)
	go func() { stopped <- run(ctx, o, true, true) }()
	base := "http://127.0.0.1:" + strconv.Itoa(port)
	eventually(t, "HTTP network setup", func() bool {
		resp, err := http.Get(base + "/v1/setup")
		if err != nil {
			return false
		}
		defer resp.Body.Close()
		var status struct{ Available bool }
		return json.NewDecoder(resp.Body).Decode(&status) == nil && status.Available
	})
	req, _ := http.NewRequest(http.MethodPost, base+"/v1/setup", strings.NewReader(`{"v":1,"op":"scan","country":"GB"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Kalinka-Setup-Client", "0123456789abcdef")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 202 {
		t.Fatal(resp.StatusCode)
	}
	cancel()
	select {
	case err := <-stopped:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("setup did not stop")
	}
}

type restartingSystemd struct{ restarts int }

func (s *restartingSystemd) RestartCore(context.Context) error { s.restarts++; return nil }
func (s *restartingSystemd) CleanupOS(context.Context) error   { return nil }
func (s *restartingSystemd) CheckOS(context.Context) error     { return nil }
func (s *restartingSystemd) UpdateOS(context.Context) error    { return nil }
func (s *restartingSystemd) Reinstall(context.Context) error   { return nil }
func (s *restartingSystemd) RemovePlugin(context.Context) error {
	return nil
}
func (s *restartingSystemd) RestartKiosk(context.Context) error                { return nil }
func (s *restartingSystemd) CheckTarget(context.Context, control.Target) error { return nil }
func (s *restartingSystemd) Shutdown(context.Context, control.Target) error    { return nil }
func (s *restartingSystemd) Unit(context.Context, string) (control.UnitState, error) {
	return control.UnitState{Active: "inactive"}, nil
}

func TestCoreRestartRefusedForNowIsAskedForAgain(t *testing.T) {
	systemd := &restartingSystemd{}
	now := time.Unix(1000, 0)
	controller := control.NewController(control.Config{Systemd: systemd, Now: func() time.Time { return now }})
	op, err := controller.Begin(context.Background(), control.Request{Action: control.RestartCore})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := op.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	var waited []time.Duration
	restartCore(context.Background(), controller, func(d time.Duration) <-chan time.Time {
		waited = append(waited, d)
		now = now.Add(d)
		return time.After(0)
	})
	if systemd.restarts != 2 || len(waited) != 1 || waited[0] < coreRestartRetry {
		t.Fatalf("restarts %d, waited %v", systemd.restarts, waited)
	}
}
