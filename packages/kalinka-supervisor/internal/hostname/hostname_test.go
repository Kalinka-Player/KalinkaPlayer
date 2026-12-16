package hostname

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/godbus/dbus/v5"
	"kalinka/supervisor/internal/dbusx"
)

func TestValid(t *testing.T) {
	for name, want := range map[string]bool{
		"kalinka":       true,
		"living-room":   true,
		"Kalinka2":      true,
		"a":             true,
		"":              false,
		"-kalinka":      false,
		"kalinka-":      false,
		"living room":   false,
		"kalinka.local": false,
		"гостиная":      false,
	} {
		if got := Valid(name); got != want {
			t.Errorf("Valid(%q) = %v", name, got)
		}
	}
	long := "a"
	for len(long) < 63 {
		long += "b"
	}
	if !Valid(long) || Valid(long+"c") {
		t.Error("the 63-character label limit is wrong")
	}
}

func TestWithHostName(t *testing.T) {
	for _, tc := range []struct{ name, hosts, want string }{
		{"Debian's file", "127.0.0.1\tlocalhost\n127.0.1.1\tkalinka\n::1\tlocalhost\n",
			"127.0.0.1\tlocalhost\n127.0.1.1\tlivingroom\n::1\tlocalhost\n"},
		{"no line for the name", "127.0.0.1\tlocalhost\n", "127.0.0.1\tlocalhost\n127.0.1.1\tlivingroom\n"},
		{"no final newline", "127.0.0.1 localhost\n127.0.1.1 kalinka kalinka.lan", "127.0.0.1 localhost\n127.0.1.1\tlivingroom\n"},
		{"no file", "", "127.0.1.1\tlivingroom\n"},
		{"comments kept", "# static\n127.0.1.1\tkalinka\n", "# static\n127.0.1.1\tlivingroom\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := withHostName(tc.hosts, "livingroom"); got != tc.want {
				t.Fatalf("got %q; want %q", got, tc.want)
			}
		})
	}
}

type busCall struct {
	dest   string
	path   dbus.ObjectPath
	method string
	args   []any
}

type fakeBus struct {
	dest  string
	calls *[]busCall
	fail  map[string]error
}

func (b fakeBus) Call(_ context.Context, path dbus.ObjectPath, method string, args ...any) ([]any, error) {
	*b.calls = append(*b.calls, busCall{b.dest, path, method, args})
	return nil, b.fail[method]
}
func (fakeBus) Close() error { return nil }

func stage(t *testing.T, fail map[string]error) (*Host, string, *[]busCall) {
	t.Helper()
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "etc"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "etc/hosts"), []byte("127.0.0.1\tlocalhost\n127.0.1.1\tkalinka\n"), 0644); err != nil {
		t.Fatal(err)
	}
	calls := &[]busCall{}
	h := New(root, false, "kalinka-renderer.service")
	h.dial = func(dest string) (dbusx.Bus, error) { return fakeBus{dest, calls, fail}, nil }
	return h, root, calls
}

func TestSetRenamesThroughHostnamedHostsAvahiAndFollowers(t *testing.T) {
	h, root, calls := stage(t, nil)
	if err := h.Set(context.Background(), "livingroom"); err != nil {
		t.Fatal(err)
	}
	want := []busCall{
		{hostname1, hostnamePath, hostname1 + ".SetStaticHostname", []any{"livingroom", false}},
		{hostname1, hostnamePath, hostname1 + ".SetHostname", []any{"livingroom", false}},
		{avahi, "/", avahi + ".Server.SetHostName", []any{"livingroom"}},
		{systemd1, systemdPath, systemd1 + ".Manager.TryRestartUnit", []any{"kalinka-renderer.service", "replace"}},
	}
	if !reflect.DeepEqual(*calls, want) {
		t.Fatalf("calls = %v", *calls)
	}
	hosts, _ := os.ReadFile(filepath.Join(root, "etc/hosts"))
	if string(hosts) != "127.0.0.1\tlocalhost\n127.0.1.1\tlivingroom\n" {
		t.Fatalf("hosts = %q", hosts)
	}
}

func TestSetRefusesWhatIsNotAHostName(t *testing.T) {
	h, root, calls := stage(t, nil)
	if err := h.Set(context.Background(), "living room"); !errors.Is(err, ErrInvalid) || len(*calls) != 0 {
		t.Fatalf("Set = %v, calls %v", err, *calls)
	}
	hosts, _ := os.ReadFile(filepath.Join(root, "etc/hosts"))
	if string(hosts) != "127.0.0.1\tlocalhost\n127.0.1.1\tkalinka\n" {
		t.Fatalf("hosts changed: %q", hosts)
	}
}

func TestARefusedNameLeavesHostsAndAvahiAlone(t *testing.T) {
	refused := dbus.Error{Name: "org.freedesktop.DBus.Error.InvalidArgs"}
	h, root, calls := stage(t, map[string]error{hostname1 + ".SetStaticHostname": refused})
	if err := h.Set(context.Background(), "livingroom"); dbusx.ErrorName(err) != refused.Name {
		t.Fatalf("Set = %v", err)
	}
	if len(*calls) != 1 {
		t.Fatalf("calls after a refusal: %v", *calls)
	}
	hosts, _ := os.ReadFile(filepath.Join(root, "etc/hosts"))
	if string(hosts) != "127.0.0.1\tlocalhost\n127.0.1.1\tkalinka\n" {
		t.Fatalf("hosts changed: %q", hosts)
	}
}

func TestTheNameStandsWhateverAvahiSays(t *testing.T) {
	for _, err := range []error{
		dbus.Error{Name: avahiUnchanged},
		dbus.Error{Name: "org.freedesktop.DBus.Error.ServiceUnknown"},
	} {
		h, _, _ := stage(t, map[string]error{avahi + ".Server.SetHostName": err})
		if got := h.Set(context.Background(), "livingroom"); got != nil {
			t.Fatalf("avahi's %v failed the rename: %v", err, got)
		}
	}
}

func TestTheNameStandsWhateverAFollowerDoes(t *testing.T) {
	for _, err := range []error{
		dbus.Error{Name: noSuchUnit},
		dbus.Error{Name: "org.freedesktop.systemd1.UnitMasked"},
	} {
		h, _, _ := stage(t, map[string]error{systemd1 + ".Manager.TryRestartUnit": err})
		if got := h.Set(context.Background(), "livingroom"); got != nil {
			t.Fatalf("the follower's %v failed the rename: %v", err, got)
		}
	}
}

func TestSimulatedSetLeavesTheBoxAlone(t *testing.T) {
	h, root, calls := stage(t, nil)
	h.simulated = true
	if err := h.Set(context.Background(), "livingroom"); err != nil || len(*calls) != 0 {
		t.Fatalf("simulated Set = %v, calls %v", err, *calls)
	}
	hosts, _ := os.ReadFile(filepath.Join(root, "etc/hosts"))
	if string(hosts) != "127.0.0.1\tlocalhost\n127.0.1.1\tkalinka\n" {
		t.Fatalf("hosts changed: %q", hosts)
	}
}

func TestSupported(t *testing.T) {
	root := t.TempDir()
	if New(root, false).Supported() {
		t.Fatal("supported without hostnamed")
	}
	service := filepath.Join(root, hostnamedService)
	if err := os.MkdirAll(filepath.Dir(service), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(service, nil, 0644); err != nil {
		t.Fatal(err)
	}
	if !New(root, false).Supported() {
		t.Fatal("hostnamed is not supported")
	}
	unit := filepath.Join(root, hostnamedUnit)
	if err := os.MkdirAll(filepath.Dir(unit), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("/dev/null", unit); err != nil {
		t.Fatal(err)
	}
	if New(root, false).Supported() {
		t.Fatal("a masked hostnamed is supported")
	}
}

func TestName(t *testing.T) {
	h := New(t.TempDir(), false)
	h.kernel = func() (string, error) { return "kalinka", nil }
	if h.Name() != "kalinka" {
		t.Fatal(h.Name())
	}
	h.kernel = func() (string, error) { return "", errors.New("no name") }
	if h.Name() != "" {
		t.Fatal(h.Name())
	}
}
