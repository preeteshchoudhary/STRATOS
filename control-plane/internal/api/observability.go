package api

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"time"
)

type traceKey struct{}

type metricsCollector struct {
	requestsTotal   atomic.Uint64
	errors5xxTotal  atomic.Uint64
	errors4xxTotal  atomic.Uint64
	durationMicros  atomic.Uint64
	deploysTotal    atomic.Uint64
	rollbacksTotal  atomic.Uint64
	webhooksTotal   atomic.Uint64
	webhooksInvalid atomic.Uint64
}

func newTraceID() string {
	var buf [16]byte
	_, _ = rand.Read(buf[:])
	return hex.EncodeToString(buf[:])
}

func newSpanID() string {
	var buf [8]byte
	_, _ = rand.Read(buf[:])
	return hex.EncodeToString(buf[:])
}

func traceFromContext(ctx context.Context) string {
	if v, ok := ctx.Value(traceKey{}).(string); ok && len(v) == 32 {
		return v
	}
	return newTraceID()
}

func extractTraceID(r *http.Request) string {
	if tp := strings.TrimSpace(r.Header.Get("Traceparent")); tp != "" {
		parts := strings.Split(tp, "-")
		if len(parts) == 4 && len(parts[1]) == 32 && isLowerHex(parts[1]) {
			return parts[1]
		}
	}
	if reqID := strings.TrimSpace(r.Header.Get("X-Request-ID")); len(reqID) == 32 && isLowerHex(reqID) {
		return reqID
	}
	return newTraceID()
}

func isLowerHex(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) {
			return false
		}
	}
	return true
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (sr *statusRecorder) WriteHeader(code int) {
	sr.status = code
	sr.ResponseWriter.WriteHeader(code)
}

func (sr *statusRecorder) Flush() {
	if f, ok := sr.ResponseWriter.(http.Flusher); ok {
		f.Flush()
	}
}

func (h *handler) observeMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		traceID := extractTraceID(r)
		w.Header().Set("X-Request-ID", traceID)
		w.Header().Set("Traceparent", fmt.Sprintf("00-%s-%s-01", traceID, newSpanID()))
		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		ctx := context.WithValue(r.Context(), traceKey{}, traceID)
		next.ServeHTTP(rec, r.WithContext(ctx))
		elapsed := time.Since(start)
		h.metrics.requestsTotal.Add(1)
		h.metrics.durationMicros.Add(uint64(elapsed.Microseconds()))
		if rec.status >= 500 {
			h.metrics.errors5xxTotal.Add(1)
		} else if rec.status >= 400 {
			h.metrics.errors4xxTotal.Add(1)
		}
		if r.URL.Path != "/livez" && r.URL.Path != "/readyz" && r.URL.Path != "/metrics" {
			slog.Info("http_request",
				"trace_id", traceID,
				"method", r.Method,
				"path", r.URL.Path,
				"status", rec.status,
				"duration_ms", elapsed.Milliseconds())
		}
	})
}

func (h *handler) serveMetrics(w http.ResponseWriter, r *http.Request) {
	dbReady := 1
	if err := h.store.Ready(r.Context()); err != nil {
		dbReady = 0
	}
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	fmt.Fprintf(w, "# HELP stratos_api_requests_total Total HTTP requests handled by the control plane.\n")
	fmt.Fprintf(w, "# TYPE stratos_api_requests_total counter\n")
	fmt.Fprintf(w, "stratos_api_requests_total %d\n", h.metrics.requestsTotal.Load())
	fmt.Fprintf(w, "# HELP stratos_api_errors_total HTTP 4xx and 5xx responses.\n")
	fmt.Fprintf(w, "# TYPE stratos_api_errors_total counter\n")
	fmt.Fprintf(w, "stratos_api_errors_total{class=\"4xx\"} %d\n", h.metrics.errors4xxTotal.Load())
	fmt.Fprintf(w, "stratos_api_errors_total{class=\"5xx\"} %d\n", h.metrics.errors5xxTotal.Load())
	fmt.Fprintf(w, "# HELP stratos_api_request_duration_microseconds_total Cumulative request latency in microseconds.\n")
	fmt.Fprintf(w, "# TYPE stratos_api_request_duration_microseconds_total counter\n")
	fmt.Fprintf(w, "stratos_api_request_duration_microseconds_total %d\n", h.metrics.durationMicros.Load())
	fmt.Fprintf(w, "# HELP stratos_deployments_submitted_total Total deployments submitted through the API.\n")
	fmt.Fprintf(w, "# TYPE stratos_deployments_submitted_total counter\n")
	fmt.Fprintf(w, "stratos_deployments_submitted_total %d\n", h.metrics.deploysTotal.Load())
	fmt.Fprintf(w, "# HELP stratos_rollbacks_triggered_total Total rollbacks triggered via the API.\n")
	fmt.Fprintf(w, "# TYPE stratos_rollbacks_triggered_total counter\n")
	fmt.Fprintf(w, "stratos_rollbacks_triggered_total %d\n", h.metrics.rollbacksTotal.Load())
	fmt.Fprintf(w, "# HELP stratos_github_webhooks_total GitHub webhook deliveries processed.\n")
	fmt.Fprintf(w, "# TYPE stratos_github_webhooks_total counter\n")
	fmt.Fprintf(w, "stratos_github_webhooks_total{status=\"accepted\"} %d\n", h.metrics.webhooksTotal.Load())
	fmt.Fprintf(w, "stratos_github_webhooks_total{status=\"rejected\"} %d\n", h.metrics.webhooksInvalid.Load())
	fmt.Fprintf(w, "# HELP stratos_db_ready Whether the control-plane database is ready (1=ready, 0=unavailable).\n")
	fmt.Fprintf(w, "# TYPE stratos_db_ready gauge\n")
	fmt.Fprintf(w, "stratos_db_ready %d\n", dbReady)
}

func webhookSecret() string {
	if path := os.Getenv("STRATOS_GITHUB_WEBHOOK_SECRET_FILE"); path != "" {
		raw, err := os.ReadFile(path)
		if err == nil {
			return strings.TrimSpace(string(raw))
		}
	}
	return strings.TrimSpace(os.Getenv("STRATOS_GITHUB_WEBHOOK_SECRET"))
}
