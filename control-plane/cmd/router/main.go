// The single-node router reads snapshots supplied by a trusted local publisher.
package main

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"stratos.local/control-plane/internal/routing"
)

const snapshotLimit = 256 << 10

type routeFile struct {
	Version     uint64
	Routes      []routing.Route
	Publication string
}

func readSnapshot(path string) (routeFile, error) {
	var snapshot routeFile
	file, err := os.Open(path)
	if err != nil {
		return snapshot, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, snapshotLimit+1))
	if err != nil {
		return snapshot, err
	}
	if len(data) > snapshotLimit {
		return snapshot, errors.New("route snapshot too large")
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&snapshot); err != nil {
		return snapshot, err
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return snapshot, errors.New("expected exactly one route snapshot")
	}
	return snapshot, nil
}

type acknowledgement struct {
	Version     uint64 `json:"version"`
	Publication string `json:"publication"`
}

func writeJSON(path string, value any) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), ".router-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	defer tmp.Close()
	if err := tmp.Chmod(0640); err != nil {
		return err
	}
	if err := json.NewEncoder(tmp).Encode(value); err != nil {
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

func refresh(ctx context.Context, proxy *routing.Proxy, path string, applied acknowledgement, requirePublication bool) (acknowledgement, <-chan struct{}, error) {
	snapshot, err := readSnapshot(path)
	if err != nil {
		return applied, nil, err
	}
	if requirePublication {
		raw, err := hex.DecodeString(snapshot.Publication)
		if err != nil || len(raw) != 16 {
			return applied, nil, errors.New("snapshot requires a 128-bit publication ID")
		}
	}
	next := acknowledgement{Version: snapshot.Version, Publication: snapshot.Publication}
	if next == applied && applied.Version != 0 {
		return applied, nil, nil
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	drained, err := proxy.Activate(ctx, snapshot.Version, snapshot.Routes)
	if err != nil {
		return applied, nil, err
	}
	log.Printf("activated route snapshot version %d", snapshot.Version)
	return next, drained, nil
}

func maintainRoutes(ctx context.Context, proxy *routing.Proxy, path, ackPath, metricsPath string, current acknowledgement) {
	probes := time.NewTicker(time.Second)
	reloads := time.NewTicker(2 * time.Second)
	defer probes.Stop()
	defer reloads.Stop()
	lastError := ""
	metricsFailed := false
	pending := ackPath != ""
	var drained <-chan struct{}
	for {
		select {
		case <-ctx.Done():
			return
		case <-probes.C:
			proxy.Probe(ctx)
			if metricsPath != "" {
				sample := struct {
					routing.Stats
					Publication string    `json:"publication"`
					SampledAt   time.Time `json:"sampled_at"`
				}{proxy.Stats(), current.Publication, time.Now().UTC()}
				err := writeJSON(metricsPath, sample)
				if err != nil && !metricsFailed {
					log.Printf("write router metrics: %v", err)
				}
				metricsFailed = err != nil
			}
		case <-drained:
			log.Printf("predecessor drained for route snapshot version %d", current.Version)
			drained = nil
			pending = ackPath != ""
		case <-reloads.C:
			if drained != nil {
				continue
			}
			if pending {
				if err := writeJSON(ackPath, current); err != nil {
					log.Printf("route acknowledgement failed: %v", err)
					continue
				}
				pending = false
			}
			var err error
			current, drained, err = refresh(ctx, proxy, path, current, ackPath != "")
			if err == nil {
				lastError = ""
			} else if err.Error() != lastError {
				lastError = err.Error()
				log.Printf("route snapshot rejected: %v", err)
			}
		}
	}
}

func run(ctx context.Context, address, path, ackPath, metricsPath, metricsListen, liveness string) error {
	host, _, err := net.SplitHostPort(address)
	if err != nil || host != "127.0.0.1" {
		return errors.New("router listen address must be on IPv4 loopback")
	}
	if metricsListen != "" {
		mh, _, merr := net.SplitHostPort(metricsListen)
		if merr != nil || mh != "127.0.0.1" {
			return errors.New("router metrics listen address must be on IPv4 loopback")
		}
	}
	seen := make(map[string]bool)
	for _, filename := range []string{path, ackPath, metricsPath} {
		if filename == "" {
			continue
		}
		directory, err := filepath.EvalSymlinks(filepath.Dir(filename))
		if err != nil {
			return err
		}
		resolved, err := filepath.Abs(filepath.Join(directory, filepath.Base(filename)))
		if err != nil {
			return err
		}
		if seen[resolved] {
			return errors.New("route, acknowledgement and metrics paths must be distinct")
		}
		seen[resolved] = true
	}
	proxy := routing.New()
	if liveness != "" {
		proxy, err = routing.NewWithLiveness(liveness)
		if err != nil {
			return err
		}
	}
	current, _, err := refresh(ctx, proxy, path, acknowledgement{}, ackPath != "")
	if err != nil {
		return fmt.Errorf("load initial route snapshot: %w", err)
	}
	listener, err := net.Listen("tcp4", address)
	if err != nil {
		return err
	}
	defer listener.Close()
	server := &http.Server{
		Handler:           proxy,
		ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout:       30 * time.Second,
		MaxHeaderBytes:    32 << 10,
	}
	go maintainRoutes(ctx, proxy, path, ackPath, metricsPath, current)
	if metricsListen != "" {
		mListener, merr := net.Listen("tcp4", metricsListen)
		if merr != nil {
			return merr
		}
		defer mListener.Close()
		mMux := http.NewServeMux()
		mMux.HandleFunc("GET /metrics", func(w http.ResponseWriter, _ *http.Request) {
			stats := proxy.Stats()
			w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
			fmt.Fprintf(w, "# HELP stratos_router_snapshot_version Active route snapshot version.\n")
			fmt.Fprintf(w, "# TYPE stratos_router_snapshot_version gauge\n")
			fmt.Fprintf(w, "stratos_router_snapshot_version %d\n", stats.Version)
			fmt.Fprintf(w, "# HELP stratos_router_backend_requests_total Upstream requests per backend port.\n")
			fmt.Fprintf(w, "# TYPE stratos_router_backend_requests_total counter\n")
			for _, b := range stats.Backends {
				fmt.Fprintf(w, "stratos_router_backend_requests_total{port=\"%d\"} %d\n", b.Port, b.Requests)
			}
			fmt.Fprintf(w, "# HELP stratos_router_backend_failures_total Upstream 5xx/transport failures per backend port.\n")
			fmt.Fprintf(w, "# TYPE stratos_router_backend_failures_total counter\n")
			for _, b := range stats.Backends {
				fmt.Fprintf(w, "stratos_router_backend_failures_total{port=\"%d\"} %d\n", b.Port, b.UpstreamFailures)
			}
			fmt.Fprintf(w, "# HELP stratos_router_backend_healthy Backend readiness/liveness state (1=healthy).\n")
			fmt.Fprintf(w, "# TYPE stratos_router_backend_healthy gauge\n")
			for _, b := range stats.Backends {
				h := 0
				if b.Healthy {
					h = 1
				}
				fmt.Fprintf(w, "stratos_router_backend_healthy{port=\"%d\"} %d\n", b.Port, h)
			}
		})
		mSrv := &http.Server{Handler: mMux, ReadHeaderTimeout: 3 * time.Second}
		go func() { _ = mSrv.Serve(mListener) }()
		go func() { <-ctx.Done(); _ = mSrv.Close() }()
	}
	drained := make(chan struct{})
	go func() {
		<-ctx.Done()
		defer close(drained)
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		if server.Shutdown(shutdownCtx) != nil {
			server.Close()
		}
	}()
	log.Printf("private router listening on %s", listener.Addr())
	if err := server.Serve(listener); !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	<-drained
	return nil
}

func main() {
	address := flag.String("listen", "127.0.0.1:18080", "IPv4 loopback listener")
	path := flag.String("routes", "", "path to the trusted snapshot JSON file")
	ackPath := flag.String("ack", "", "path to write drained snapshot acknowledgements")
	metricsPath := flag.String("metrics-file", "", "path to write private upstream metrics JSON")
	metricsListen := flag.String("metrics-listen", "", "optional IPv4 loopback address for Prometheus /metrics")
	liveness := flag.String("liveness-path", "", "optional backend HTTP liveness probe path")
	flag.Parse()
	if *path == "" {
		log.Fatal("-routes is required")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, *address, *path, *ackPath, *metricsPath, *metricsListen, *liveness); err != nil {
		log.Fatal(err)
	}
}
