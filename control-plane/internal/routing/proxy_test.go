package routing

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"sync/atomic"
	"testing"
	"time"
)

func testBackend(t *testing.T, name string, weight uint16) (Endpoint, *atomic.Bool) {
	t.Helper()
	ready := new(atomic.Bool)
	ready.Store(true)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/ready" && !ready.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		fmt.Fprint(w, name)
	}))
	t.Cleanup(server.Close)
	return endpointFor(t, server, weight), ready
}

func endpointFor(t *testing.T, server *httptest.Server, weight uint16) Endpoint {
	t.Helper()
	address, err := url.Parse(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	port, err := strconv.ParseUint(address.Port(), 10, 16)
	if err != nil {
		t.Fatal(err)
	}
	return Endpoint{Port: uint16(port), Weight: weight}
}

func TestVersionedHealthAwareRouting(t *testing.T) {
	a, aReady := testBackend(t, "a", 2)
	b, bReady := testBackend(t, "b", 1)
	proxy := New()
	routes := []Route{{Host: "sample.test", Path: "/app", Endpoints: []Endpoint{a, b}}}
	if err := proxy.Apply(1, routes); err != nil {
		t.Fatal(err)
	}
	request := func(path string, status int, body string) {
		t.Helper()
		response := httptest.NewRecorder()
		proxy.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "http://sample.test"+path, nil))
		if response.Code != status || (body != "" && response.Body.String() != body) {
			t.Fatalf("%s: status %d, body %q", path, response.Code, response.Body.String())
		}
	}
	request("/app", http.StatusServiceUnavailable, "")
	request("/apple", http.StatusNotFound, "")
	proxy.Probe(context.Background())
	request("/app", http.StatusOK, "a")
	request("/app", http.StatusOK, "a")
	request("/app", http.StatusOK, "b")
	unready, unreadyFlag := testBackend(t, "candidate", 1)
	unreadyFlag.Store(false)
	if err := proxy.ApplyReady(context.Background(), 2, []Route{
		{Host: "sample.test", Path: "/app", Endpoints: []Endpoint{unready}},
	}); err == nil {
		t.Fatal("unready candidate replaced active route")
	}
	request("/app", http.StatusOK, "a")
	aReady.Store(false)
	proxy.Probe(context.Background())
	request("/app", http.StatusOK, "b")
	if err := proxy.Apply(1, nil); err == nil {
		t.Fatal("stale snapshot accepted")
	}
	bReady.Store(false)
	proxy.Probe(context.Background())
	request("/app", http.StatusServiceUnavailable, "")
	if err := proxy.Apply(2, nil); err != nil {
		t.Fatal(err)
	}
	request("/app", http.StatusNotFound, "")
}

func TestRouteCutoverLetsInflightRequestFinish(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	old := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/slow" {
			close(started)
			<-release
		}
		fmt.Fprint(w, "old")
	}))
	defer old.Close()
	defer close(release)
	next, _ := testBackend(t, "new", 1)
	proxy := New()
	publish := func(version uint64, endpoint Endpoint) <-chan struct{} {
		t.Helper()
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		drained, err := proxy.Activate(ctx, version, []Route{
			{Host: "sample.test", Path: "/", Endpoints: []Endpoint{endpoint}},
		})
		if err != nil {
			t.Fatal(err)
		}
		return drained
	}
	oldEndpoint := endpointFor(t, old, 1)
	publish(1, oldEndpoint)
	request := func(path string) *httptest.ResponseRecorder {
		response := httptest.NewRecorder()
		proxy.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "http://sample.test"+path, nil))
		return response
	}
	inflight := make(chan *httptest.ResponseRecorder, 1)
	go func() { inflight <- request("/slow") }()
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("old backend did not receive the in-flight request")
	}

	drained := publish(2, next)
	select {
	case <-drained:
		t.Fatal("old snapshot acknowledged while its request was still in flight")
	default:
	}
	if response := request("/"); response.Code != 200 || response.Body.String() != "new" {
		t.Fatalf("new request did not reach the new backend: %d %q", response.Code, response.Body.String())
	}
	select {
	case release <- struct{}{}:
	case <-time.After(5 * time.Second):
		t.Fatal("old backend stopped waiting before release")
	}
	select {
	case response := <-inflight:
		if response.Code != 200 || response.Body.String() != "old" {
			t.Fatalf("old request did not finish on its original backend: %d %q", response.Code, response.Body.String())
		}
	case <-time.After(5 * time.Second):
		t.Fatal("old request did not finish after cutover")
	}
	select {
	case <-drained:
	case <-time.After(5 * time.Second):
		t.Fatal("old snapshot did not acknowledge drain")
	}
	// Return traffic to the previous release using a higher snapshot version.
	publish(3, oldEndpoint)
	if response := request("/"); response.Code != 200 || response.Body.String() != "old" {
		t.Fatalf("restored route did not reach the old backend: %d %q", response.Code, response.Body.String())
	}
}

func TestLivenessFailureExcludesReadyBackend(t *testing.T) {
	var live atomic.Bool
	live.Store(true)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/health" && !live.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		fmt.Fprint(w, "backend")
	}))
	defer server.Close()

	proxy, err := NewWithLiveness("/health")
	if err != nil {
		t.Fatal(err)
	}
	endpoint := endpointFor(t, server, 1)
	if err := proxy.ApplyReady(context.Background(), 1, []Route{
		{Host: "sample.test", Path: "/", Endpoints: []Endpoint{endpoint}},
	}); err != nil {
		t.Fatal(err)
	}
	check := func(expected int) {
		t.Helper()
		response := httptest.NewRecorder()
		proxy.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "http://sample.test/version", nil))
		if response.Code != expected {
			t.Fatalf("routed response = %d, want %d", response.Code, expected)
		}
	}
	check(http.StatusOK)
	live.Store(false)
	proxy.Probe(context.Background())
	check(http.StatusServiceUnavailable)
	live.Store(true)
	proxy.Probe(context.Background())
	check(http.StatusOK)
}

func TestWeightedCandidateTrafficAndFailureCounters(t *testing.T) {
	stable, _ := testBackend(t, "stable", 9)
	var broken atomic.Bool
	candidateServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/work" && broken.Load() {
			w.WriteHeader(http.StatusInternalServerError)
		}
		fmt.Fprint(w, "candidate")
	}))
	defer candidateServer.Close()
	candidate := endpointFor(t, candidateServer, 1)
	proxy := New()
	publish := func(version uint64, endpoints ...Endpoint) {
		t.Helper()
		if err := proxy.ApplyReady(t.Context(), version, []Route{
			{Host: "candidate.test", Path: "/", Endpoints: endpoints},
		}); err != nil {
			t.Fatal(err)
		}
	}
	publish(1, stable, candidate)
	router := httptest.NewServer(proxy)
	defer router.Close()
	request := func() (int, string) {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), http.MethodGet, router.URL+"/work", nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Host = "candidate.test"
		resp, err := router.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		body, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		return resp.StatusCode, string(body)
	}
	for cycle := range 2 {
		broken.Store(cycle == 1)
		counts := make(map[string]int)
		for range 10 {
			status, release := request()
			want := http.StatusOK
			if broken.Load() && release == "candidate" {
				want = http.StatusInternalServerError
			}
			if status != want {
				t.Fatalf("status for %s = %d, want %d", release, status, want)
			}
			counts[release]++
		}
		if counts["stable"] != 9 || counts["candidate"] != 1 {
			t.Fatalf("weighted sample = %v", counts)
		}
	}
	proxy.Probe(t.Context())
	stats := proxy.Stats()
	if stats.Version != 1 || len(stats.Backends) != 2 {
		t.Fatalf("unexpected snapshot stats: %+v", stats)
	}
	for _, backend := range stats.Backends {
		if !backend.Healthy {
			t.Fatalf("expected %d to remain ready", backend.Port)
		}
		wantRequests, wantFailures := uint64(18), uint64(0)
		if backend.Port == candidate.Port {
			wantRequests, wantFailures = 2, 1
		}
		if backend.Requests != wantRequests || backend.UpstreamFailures != wantFailures {
			t.Fatalf("unexpected traffic counters: %+v", backend)
		}
	}
	publish(2, stable)
	for range 10 {
		if status, release := request(); status != http.StatusOK || release != "stable" {
			t.Fatalf("restored traffic received %d from %s", status, release)
		}
	}
	restored := proxy.Stats()
	if restored.Version != 2 || len(restored.Backends) != 1 || restored.Backends[0].Requests != 10 {
		t.Fatalf("unexpected restored counters: %+v", restored)
	}
}

func TestLivenessAndSnapshotValidation(t *testing.T) {
	for _, bad := range []string{"", "health", "//evil", "/ready?foo=1", "/a#b"} {
		if _, err := NewWithLiveness(bad); err == nil {
			t.Fatalf("accepted invalid liveness path %q", bad)
		}
	}
	healthy := new(atomic.Bool)
	healthy.Store(true)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" && !healthy.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		fmt.Fprint(w, "ok")
	}))
	defer srv.Close()
	ep := endpointFor(t, srv, 1)
	proxy, err := NewWithLiveness("/healthz")
	if err != nil {
		t.Fatal(err)
	}
	proxy.Probe(context.Background()) // empty snapshot no-op
	if err := proxy.ApplyReady(context.Background(), 1, []Route{{Host: "app.test", Path: "/", Endpoints: []Endpoint{ep}}}); err != nil {
		t.Fatal(err)
	}
	healthy.Store(false)
	proxy.Probe(context.Background())
	rec := httptest.NewRecorder()
	proxy.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "http://app.test:18080/", nil))
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 after liveness failure, got %d", rec.Code)
	}

	ep2 := endpointFor(t, srv, 2)
	for _, bad := range []struct {
		version uint64
		routes  []Route
	}{
		{0, nil},
		{1, nil},
		{2, []Route{{Host: "bad host", Path: "/", Endpoints: []Endpoint{ep}}}},
		{2, []Route{{Host: "dup.test", Path: "/a", Endpoints: []Endpoint{ep}}, {Host: "dup.test", Path: "/a", Endpoints: []Endpoint{ep}}}},
		{2, []Route{{Host: "empty.test", Path: "/", Endpoints: nil}}},
		{2, []Route{{Host: "dup-ep.test", Path: "/", Endpoints: []Endpoint{ep, ep}}}},
		{2, []Route{{Host: "conflict.test", Path: "/a", Endpoints: []Endpoint{ep}}, {Host: "conflict.test", Path: "/b", Endpoints: []Endpoint{ep2}}}},
	} {
		if err := proxy.Apply(bad.version, bad.routes); err == nil {
			t.Fatalf("invalid snapshot accepted: v=%d routes=%+v", bad.version, bad.routes)
		}
	}
}

func BenchmarkWeightedBackendSelection(b *testing.B) {
	for _, replicas := range []int{2, 20, 64} {
		b.Run(strconv.Itoa(replicas), func(b *testing.B) {
			route := entry{backends: make([]*backend, replicas)}
			for index := range route.backends {
				target := &backend{weight: uint64(index%5 + 1)}
				target.healthy.Store(index%4 != 0)
				route.backends[index] = target
			}
			b.ReportAllocs()
			for b.Loop() {
				if route.pick() == nil {
					b.Fatal("no healthy backend")
				}
			}
		})
	}
}
