// Package routing serves trusted, versioned route snapshots on a single execution node.
package routing

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type Endpoint struct {
	Port   uint16
	Weight uint16
}

type Route struct {
	Host      string
	Path      string
	Endpoints []Endpoint
}

type backend struct {
	weight  uint64
	target  *url.URL
	proxy   *httputil.ReverseProxy
	healthy atomic.Bool
	mu      sync.Mutex
	stats   BackendStats
}

type BackendStats struct {
	Port                uint16 `json:"port"`
	Healthy             bool   `json:"healthy"`
	Requests            uint64 `json:"requests"`
	UpstreamFailures    uint64 `json:"upstream_failures"`
	HeaderLatencyMicros uint64 `json:"header_latency_micros_total"`
}

type Stats struct {
	Version  uint64         `json:"version"`
	Backends []BackendStats `json:"backends"`
}

type entry struct {
	path     string
	backends []*backend
	requests atomic.Uint64
}

type snapshot struct {
	version  uint64
	hosts    map[string][]*entry
	inflight int
	retired  bool
	drained  chan struct{}
}

type Proxy struct {
	admission sync.Mutex
	current   atomic.Pointer[snapshot]
	transport *http.Transport
	probes    *http.Client
	liveness  string
}

func New() *Proxy {
	return newProxy("")
}

// NewWithLiveness also requires a successful liveness check before routing.
func NewWithLiveness(path string) (*Proxy, error) {
	if !strings.HasPrefix(path, "/") || strings.HasPrefix(path, "//") ||
		strings.ContainsAny(path, "?# \t\r\n") {
		return nil, errors.New("liveness probe requires an absolute HTTP path")
	}
	return newProxy(path), nil
}

func newProxy(liveness string) *Proxy {
	transport := &http.Transport{
		DialContext:           (&net.Dialer{Timeout: 3 * time.Second}).DialContext,
		MaxIdleConns:          128,
		MaxIdleConnsPerHost:   8,
		IdleConnTimeout:      60 * time.Second,
		ResponseHeaderTimeout: 10 * time.Second,
	}
	return &Proxy{
		transport: transport,
		liveness:  liveness,
		probes: &http.Client{
			Transport: transport,
			Timeout:   time.Second,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}
}

// Apply installs a complete snapshot. Requests already using its predecessor
// can finish on their chosen backend while new requests use the new snapshot.
func (p *Proxy) Apply(version uint64, routes []Route) error {
	_, err := p.apply(nil, version, routes)
	return err
}

// ApplyReady probes every candidate before publishing a new snapshot.
func (p *Proxy) ApplyReady(ctx context.Context, version uint64, routes []Route) error {
	_, err := p.Activate(ctx, version, routes)
	return err
}

// Activate publishes a ready snapshot and returns a signal that closes after
// requests admitted to the immediately preceding snapshot have finished.
func (p *Proxy) Activate(ctx context.Context, version uint64, routes []Route) (<-chan struct{}, error) {
	return p.apply(ctx, version, routes)
}

func (p *Proxy) apply(ctx context.Context, version uint64, routes []Route) (<-chan struct{}, error) {
	if version == 0 {
		return nil, errors.New("route version must be positive")
	}
	if old := p.current.Load(); old != nil && version <= old.version {
		return nil, errors.New("stale route version")
	}
	next := &snapshot{version: version, hosts: make(map[string][]*entry)}
	probed := make(map[uint16]*backend)
	for _, route := range routes {
		host := strings.ToLower(route.Host)
		if host == "" || strings.ContainsAny(host, ":/ \t\r\n") || !strings.HasPrefix(route.Path, "/") ||
			(route.Path != "/" && strings.HasSuffix(route.Path, "/")) {
			return nil, errors.New("invalid route host or path")
		}
		for _, existing := range next.hosts[host] {
			if existing.path == route.Path {
				return nil, errors.New("duplicate route")
			}
		}
		if len(route.Endpoints) == 0 || len(route.Endpoints) > 64 {
			return nil, errors.New("route backend count outside limits")
		}
		item := &entry{path: route.Path}
		seen := make(map[uint16]bool)
		for _, endpoint := range route.Endpoints {
			if endpoint.Port == 0 || endpoint.Weight == 0 || seen[endpoint.Port] {
				return nil, errors.New("invalid or duplicate backend")
			}
			seen[endpoint.Port] = true
			b, ok := probed[endpoint.Port]
			if !ok {
				b = p.newBackend(endpoint)
				probed[endpoint.Port] = b
			} else if b.weight != uint64(endpoint.Weight) {
				return nil, errors.New("conflicting weights for a shared backend")
			}
			item.backends = append(item.backends, b)
		}
		next.hosts[host] = append(next.hosts[host], item)
	}
	for _, entries := range next.hosts {
		sort.Slice(entries, func(i, j int) bool { return len(entries[i].path) > len(entries[j].path) })
	}
	if ctx != nil {
		for _, candidate := range probed {
			if err := p.probe(ctx, candidate); err != nil {
				return nil, fmt.Errorf("candidate backend %s is unready: %w", candidate.target.Host, err)
			}
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
	}
	p.admission.Lock()
	defer p.admission.Unlock()
	old := p.current.Load()
	if old != nil && version <= old.version {
		return nil, errors.New("stale route version")
	}
	next.drained = make(chan struct{})
	p.current.Store(next)
	if old == nil {
		drained := make(chan struct{})
		close(drained)
		return drained, nil
	}
	old.retired = true
	if old.inflight == 0 {
		close(old.drained)
	}
	return old.drained, nil
}

func (p *Proxy) newBackend(endpoint Endpoint) *backend {
	target := &url.URL{Scheme: "http", Host: "127.0.0.1:" + strconv.Itoa(int(endpoint.Port))}
	b := &backend{weight: uint64(endpoint.Weight), target: target, stats: BackendStats{Port: endpoint.Port}}
	b.proxy = &httputil.ReverseProxy{
		Transport: measuredTransport{upstream: p.transport, backend: b},
		Rewrite: func(req *httputil.ProxyRequest) {
			req.SetURL(target)
			req.SetXForwarded()
		},
	}
	return b
}

type measuredTransport struct {
	upstream http.RoundTripper
	backend  *backend
}

func (t measuredTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	start := time.Now()
	response, err := t.upstream.RoundTrip(request)
	elapsed := time.Since(start)
	t.backend.mu.Lock()
	t.backend.stats.Requests++
	t.backend.stats.HeaderLatencyMicros += uint64(elapsed.Microseconds())
	if err != nil || response.StatusCode >= 500 {
		t.backend.stats.UpstreamFailures++
	}
	t.backend.mu.Unlock()
	return response, err
}

// Stats reports upstream attempts for the current snapshot. Readiness probes
// and requests completed against retired snapshots are outside these totals.
func (p *Proxy) Stats() Stats {
	result := Stats{Backends: []BackendStats{}}
	current := p.current.Load()
	if current == nil {
		return result
	}
	result.Version = current.version
	seen := make(map[*backend]bool)
	for _, entries := range current.hosts {
		for _, item := range entries {
			for _, b := range item.backends {
				if seen[b] {
					continue
				}
				seen[b] = true
				b.mu.Lock()
				stats := b.stats
				b.mu.Unlock()
				stats.Healthy = b.healthy.Load()
				result.Backends = append(result.Backends, stats)
			}
		}
	}
	sort.Slice(result.Backends, func(i, j int) bool {
		return result.Backends[i].Port < result.Backends[j].Port
	})
	return result
}

// Probe refreshes readiness for the current snapshot. An endpoint is ineligible
// until a direct request to its loopback readiness endpoint succeeds.
func (p *Proxy) Probe(ctx context.Context) {
	current := p.current.Load()
	if current == nil {
		return
	}
	seen := make(map[*backend]bool)
	for _, entries := range current.hosts {
		for _, item := range entries {
			for _, b := range item.backends {
				if !seen[b] && ctx.Err() == nil {
					seen[b] = true
					p.probe(ctx, b)
				}
			}
		}
	}
}

func (p *Proxy) probe(ctx context.Context, b *backend) error {
	err := p.check(ctx, b, "/ready")
	if err == nil && p.liveness != "" && p.liveness != "/ready" {
		err = p.check(ctx, b, p.liveness)
	}
	b.healthy.Store(err == nil)
	return err
}

func (p *Proxy) check(ctx context.Context, b *backend, path string) error {
	target := *b.target
	target.Path = path
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, target.String(), nil)
	if err != nil {
		return err
	}
	response, err := p.probes.Do(request)
	if err != nil {
		return fmt.Errorf("%s probe: %w", path, err)
	}
	response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		return fmt.Errorf("%s probe returned HTTP %d", path, response.StatusCode)
	}
	return nil
}

func (p *Proxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	p.admission.Lock()
	current := p.current.Load()
	if current != nil {
		current.inflight++
	}
	p.admission.Unlock()
	if current != nil {
		defer func() {
			p.admission.Lock()
			current.inflight--
			if current.retired && current.inflight == 0 {
				close(current.drained)
			}
			p.admission.Unlock()
		}()
		host := r.Host
		if name, _, err := net.SplitHostPort(host); err == nil {
			host = name
		}
		for _, item := range current.hosts[strings.ToLower(host)] {
			if item.path == "/" || r.URL.Path == item.path || strings.HasPrefix(r.URL.Path, item.path+"/") {
				if target := item.pick(); target != nil {
					target.proxy.ServeHTTP(w, r)
					return
				}
				http.Error(w, "no healthy backend", http.StatusServiceUnavailable)
				return
			}
		}
	}
	http.NotFound(w, r)
}

func (e *entry) pick() *backend {
	var total uint64
	var eligible [64]*backend
	count := 0
	for _, b := range e.backends {
		if b.healthy.Load() {
			eligible[count] = b
			count++
			total += b.weight
		}
	}
	if total == 0 {
		return nil
	}
	slot := (e.requests.Add(1) - 1) % total
	for _, b := range eligible[:count] {
		if slot < b.weight {
			return b
		}
		slot -= b.weight
	}
	return nil
}
