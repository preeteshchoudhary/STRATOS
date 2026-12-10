package api

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"strconv"
	"strings"
	"time"

	"stratos.local/control-plane/internal/domain"
)

type Store interface {
	ListProjects(context.Context, string, string) ([]domain.Project, error)
	ListDeployments(context.Context, string, string) ([]domain.Deployment, error)
	Enqueue(context.Context, domain.Principal, string, string, string, *domain.RollingPolicy, *domain.CanaryPolicy) (domain.Deployment,error)
	Deployment(context.Context, string, string, string) (domain.Deployment,error)
	Events(context.Context, string, string, string, int64) ([]domain.DeploymentEvent,error)
	Incidents(context.Context, string, string) ([]domain.DeploymentIncident,error)
	ResolveIncident(context.Context, domain.Principal, string, string) (domain.DeploymentIncident, error)
	Overview(context.Context, string) (domain.OverviewSummary, error)
	ListNodes(context.Context) ([]domain.NodeSummary, error)
	ProjectTopology(context.Context, string, string) (domain.ProjectTopology, error)
	BlueGreenRollback(context.Context, domain.Principal, string, string) (string, error)
	CanaryControl(context.Context, domain.Principal, string, string, string) error
	Provenance(context.Context, string, string, string) (domain.DeploymentProvenance, error)
	GetAutoscale(context.Context, string, string) (domain.AutoscaleStatus, error)
	SetAutoscale(context.Context, domain.Principal, string, domain.AutoscalePolicy) (domain.AutoscaleStatus, error)
	EvaluateAutoscale(context.Context, domain.Principal, string, domain.AutoscaleEvaluateRequest) (domain.AutoscaleDecision, error)
	ListEnvVars(context.Context, string, string) ([]domain.EnvVar, error)
	SetEnvVar(context.Context, domain.Principal, string, domain.EnvVarWrite) (domain.EnvVar, error)
	DeleteEnvVar(context.Context, domain.Principal, string, string) error
	ListTraces(context.Context, string) ([]domain.TraceSpan, error)
	RecordTrace(context.Context, string, *string, *string, string, string, string, int, map[string]any)
	RecordWebhookDelivery(context.Context, string, string, string, string) (bool, *string, error)
	Ready(context.Context) error
	Authenticate(context.Context, string) (domain.Principal, error)
	Create(context.Context, domain.Principal, string, domain.Spec) (domain.Project, error)
	Get(context.Context, string, string) (domain.Project, error)
	Replace(context.Context, domain.Principal, string, int64, domain.Spec) (domain.Project, error)
}

type handler struct {
	store   Store
	streams chan struct{}
	metrics *metricsCollector
}

func New(s Store) http.Handler {
	h := &handler{store: s, streams: make(chan struct{}, 64), metrics: &metricsCollector{}}
	mux := http.NewServeMux()
	registerDashboard(mux)
	mux.HandleFunc("GET /metrics", h.serveMetrics)
	mux.HandleFunc("POST /api/v1/webhooks/github", h.githubWebhook)
	mux.HandleFunc("GET /api/v1/overview", h.authorize(false, h.overview))
	mux.HandleFunc("GET /api/v1/nodes", h.authorize(false, h.listNodes))
	mux.HandleFunc("GET /api/v1/observability/traces", h.authorize(false, h.listTraces))
	mux.HandleFunc("GET /api/v1/projects", h.authorize(false, h.listProjects))
	mux.HandleFunc("GET /api/v1/projects/{id}/topology", h.authorize(false, h.projectTopology))
	mux.HandleFunc("GET /api/v1/projects/{id}/deployments", h.authorize(false, h.listDeployments))
	mux.HandleFunc("GET /api/v1/projects/{id}/incidents", h.authorize(false, h.listIncidents))
	mux.HandleFunc("POST /api/v1/projects/{id}/incidents/{incident}/resolve", h.authorize(true, h.resolveIncident))
	mux.HandleFunc("POST /api/v1/projects/{id}/rollback", h.authorize(true, h.blueGreenRollback))
	mux.HandleFunc("POST /api/v1/projects/{id}/deploy", h.authorize(true,h.deploy))
	mux.HandleFunc("GET /api/v1/projects/{id}/deployments/{deployment}", h.authorize(false,h.deployment))
	mux.HandleFunc("GET /api/v1/projects/{id}/deployments/{deployment}/provenance", h.authorize(false, h.provenance))
	mux.HandleFunc("POST /api/v1/projects/{id}/deployments/{deployment}/canary/pause", h.authorize(true, h.canaryAction("pause")))
	mux.HandleFunc("POST /api/v1/projects/{id}/deployments/{deployment}/canary/resume", h.authorize(true, h.canaryAction("resume")))
	mux.HandleFunc("POST /api/v1/projects/{id}/deployments/{deployment}/canary/promote", h.authorize(true, h.canaryAction("promote")))
	mux.HandleFunc("POST /api/v1/projects/{id}/deployments/{deployment}/canary/rollback", h.authorize(true, h.canaryAction("rollback")))
	mux.HandleFunc("GET /api/v1/projects/{id}/autoscale", h.authorize(false, h.getAutoscale))
	mux.HandleFunc("PUT /api/v1/projects/{id}/autoscale", h.authorize(true, h.putAutoscale))
	mux.HandleFunc("POST /api/v1/projects/{id}/autoscale/evaluate", h.authorize(true, h.evaluateAutoscale))
	mux.HandleFunc("GET /api/v1/projects/{id}/env", h.authorize(false, h.listEnvVars))
	mux.HandleFunc("PUT /api/v1/projects/{id}/env", h.authorize(true, h.putEnvVar))
	mux.HandleFunc("DELETE /api/v1/projects/{id}/env/{key}", h.authorize(true, h.deleteEnvVar))
	mux.HandleFunc("GET /api/v1/projects/{id}/deployments/{deployment}/events/stream", h.authorize(false,h.stream))
	mux.HandleFunc("GET /api/v1/projects/{id}/deployments/{deployment}/events", h.authorize(false,h.events))
	mux.HandleFunc("GET /livez", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		if err := s.Ready(r.Context()); err != nil {
			problem(w, 503, "database unavailable")
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("POST /api/v1/projects", h.authorize(true, h.create))
	mux.HandleFunc("GET /api/v1/projects/{id}", h.authorize(false, h.get))
	mux.HandleFunc("PUT /api/v1/projects/{id}/spec", h.authorize(true, h.replace))
	return h.observeMiddleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 6 * time.Second)
		defer cancel()
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		mux.ServeHTTP(w, r.WithContext(ctx))
	}))
}

func problem(w http.ResponseWriter, code int, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": message})
}

type endpoint func(http.ResponseWriter, *http.Request, domain.Principal)

func (h handler) authorize(write bool, next endpoint) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		header := r.Header.Values("Authorization")
		var token string
		if len(header) == 1 {
			scheme, value, ok := strings.Cut(header[0], " ")
			if ok && strings.EqualFold(scheme, "Bearer") {
				token = value
			}
		}
		if len(token) != 43 {
			w.Header().Set("WWW-Authenticate", "Bearer")
			problem(w, 401, "invalid credential")
			return
		}
		actor, err := h.store.Authenticate(r.Context(), token)
		if errors.Is(err, domain.ErrMissing) {
			w.Header().Set("WWW-Authenticate", "Bearer")
			problem(w, 401, "invalid credential")
			return
		}
		if err != nil {
			problem(w, 503, "authentication unavailable")
			return
		}
		if (actor.Role != "editor" && actor.Role != "viewer") || (write && actor.Role != "editor") {
			problem(w, 403, "insufficient permission")
			return
		}
		if id := r.PathValue("id"); id != "" && !domain.ValidID(id) {
			problem(w, 404, "project not found")
			return
		}
		next(w, r, actor)
	}
}

func decode(w http.ResponseWriter, r *http.Request, target any) bool {
	media, _, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if media != "application/json" {
		problem(w, 415, "expected application/json")
		return false
	}
	body := http.MaxBytesReader(w, r.Body, 8192)
	dec := json.NewDecoder(body)
	dec.DisallowUnknownFields()
	err := dec.Decode(target)
	if err == nil {
		err = dec.Decode(new(any))
		if errors.Is(err, io.EOF) {
			return true
		}
	}
	var size *http.MaxBytesError
	if errors.As(err, &size) {
		problem(w, 413, "body too large")
	} else {
		problem(w, 400, "invalid JSON document")
	}
	return false
}

func (h handler) create(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	var in struct {
		Slug string `json:"slug"`
		Spec domain.Spec `json:"spec"`
	}
	if !decode(w, r, &in) {
		return
	}
	if !domain.ValidSlug(in.Slug) || !in.Spec.Valid() {
		problem(w, 422, "invalid slug or resource specification")
		return
	}
	p, err := h.store.Create(r.Context(), actor, in.Slug, in.Spec)
	if err == nil {
		w.Header().Set("Location", "/api/v1/projects/"+p.ID)
	}
	respond(w, 201, p, err)
}

func (h handler) get(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	p, err := h.store.Get(r.Context(), actor.TenantID, r.PathValue("id"))
	respond(w, 200, p, err)
}

func (h handler) replace(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	match := r.Header.Get("If-Match")
	if len(r.Header.Values("If-Match")) > 1 {
		problem(w, 400, "expected one quoted version")
		return
	}
	if match == "" {
		problem(w, 428, "If-Match required")
		return
	}
	n, err := strconv.ParseInt(strings.Trim(match, `"`), 10, 64)
	if err != nil || n < 1 || match != fmt.Sprintf("%q", strconv.FormatInt(n, 10)) {
		problem(w, 400, "expected one quoted version")
		return
	}
	var spec domain.Spec
	if !decode(w, r, &spec) {
		return
	}
	if !spec.Valid() {
		problem(w, 422, "invalid resource specification")
		return
	}
	p, err := h.store.Replace(r.Context(), actor, r.PathValue("id"), n, spec)
	respond(w, 200, p, err)
}

func respond(w http.ResponseWriter, code int, p domain.Project, err error) {
	switch {
	case errors.Is(err, domain.ErrMissing):
		problem(w, 404, "project not found")
	case errors.Is(err, domain.ErrConflict):
		problem(w, 409, "slug already exists")
	case errors.Is(err, domain.ErrStale):
		problem(w, 412, "resource version changed")
	case err != nil:
		slog.Error("project request failed", "error_type", fmt.Sprintf("%T", err))
		problem(w, 503, "project store unavailable")
	default:
		w.Header().Set("ETag", fmt.Sprintf("%q", strconv.FormatInt(p.Version, 10)))
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		_ = json.NewEncoder(w).Encode(p)
	}
}
