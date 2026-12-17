package control

import (
	"context"
	"net"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"kalinka/supervisor/internal/coreconf"
)

// Binding keeps the control API listening on Core's interface at its own
// port, and never on the port Core is configured to use. On an interface it
// listens at every IPv4 address the interface has, as it holds two while a
// new address is tried, and keeps a listener for as long as its address
// stays. Reconcile and Close are called from one goroutine.
type Binding struct {
	port    int
	handler http.Handler
	resolve func(iface string) ([]string, error)
	listen  func(addr string) (net.Listener, error)

	listeners map[string]net.Listener
	server    *http.Server
	serving   sync.WaitGroup
}

func NewBinding(port int, h http.Handler) *Binding {
	return &Binding{port: port, handler: h, resolve: InterfaceIPv4s, listen: func(addr string) (net.Listener, error) {
		return net.Listen("tcp4", addr)
	}}
}

// InterfaceIPv4 returns the first IPv4 address of the named interface, as Core binds it, or "" while it has none.
func InterfaceIPv4(name string) (string, error) {
	addresses, err := InterfaceIPv4s(name)
	if err != nil || len(addresses) == 0 {
		return "", err
	}
	return addresses[0], nil
}

// InterfaceIPv4s returns every IPv4 address of the named interface, in the order the kernel lists them.
func InterfaceIPv4s(name string) ([]string, error) {
	iface, err := net.InterfaceByName(name)
	if err != nil {
		return nil, err
	}
	addrs, err := iface.Addrs()
	if err != nil {
		return nil, err
	}
	var result []string
	for _, a := range addrs {
		if n, ok := a.(*net.IPNet); ok && n.IP.To4() != nil {
			result = append(result, n.IP.String())
		}
	}
	return result, nil
}

// Reconcile moves the listener to where core says it belongs, and describes the result in a few words.
func (b *Binding) Reconcile(core coreconf.Config) string {
	want, status := b.desired(core)
	return b.reconcile(want, status)
}

// ReconcileAddress binds the setup listener to the AP only, independently of Core's interface.
func (b *Binding) ReconcileAddress(address string, active bool) string {
	if !active {
		return b.reconcile(nil, "off")
	}
	addr := net.JoinHostPort(address, strconv.Itoa(b.port))
	return b.reconcile([]string{addr}, "listening on "+addr)
}

func (b *Binding) reconcile(want []string, status string) string {
	if len(want) == 0 {
		b.stop()
		return status
	}
	for addr, ln := range b.listeners {
		if !slices.Contains(want, addr) {
			_ = ln.Close()
			delete(b.listeners, addr)
		}
	}
	if b.server == nil {
		b.server = &http.Server{
			Handler:           b.handler,
			ReadHeaderTimeout: 5 * time.Second,
			ReadTimeout:       10 * time.Second,
			WriteTimeout:      max(powerSavingTimeout, soundcardTimeout, timezoneTimeout) + 2*phaseTimeout,
			IdleTimeout:       60 * time.Second,
			MaxHeaderBytes:    8 << 10,
		}
		b.listeners = map[string]net.Listener{}
	}
	for _, addr := range want {
		if _, ok := b.listeners[addr]; ok {
			continue
		}
		ln, err := b.listen(addr)
		if err != nil {
			status = "cannot listen on " + addr
			continue
		}
		b.listeners[addr] = ln
		srv := b.server
		b.serving.Go(func() { _ = srv.Serve(ln) })
	}
	if len(b.listeners) == 0 {
		b.stop()
	}
	return status
}

func (b *Binding) desired(core coreconf.Config) (addrs []string, status string) {
	if core.Port == b.port {
		return nil, "leaving port " + strconv.Itoa(b.port) + " to Core"
	}
	hosts := []string{"0.0.0.0"}
	if core.Interface != coreconf.AllInterfaces {
		ips, err := b.resolve(core.Interface)
		if err != nil || len(ips) == 0 {
			return nil, "waiting for an address on " + core.Interface
		}
		hosts = ips
	}
	for _, host := range hosts {
		addrs = append(addrs, net.JoinHostPort(host, strconv.Itoa(b.port)))
	}
	return addrs, "listening on " + strings.Join(addrs, ", ")
}

// Close lets requests in flight finish for up to five seconds, then closes the listeners.
func (b *Binding) Close() { b.stop() }

func (b *Binding) stop() {
	if b.server == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if b.server.Shutdown(ctx) != nil {
		_ = b.server.Close()
	}
	b.serving.Wait()
	b.server, b.listeners = nil, nil
}
