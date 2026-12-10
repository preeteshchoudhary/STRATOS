package api

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"stratos.local/control-plane/internal/domain"
)

type fixture struct {
	Store
	role         string
	queries      int
	readyErr     error
	authErr      error
	createErr    error
	replaceErr   error
	enqueueErr   error
	eventsErr    error
	rollbackErr  error
	canaryErr    error
	autoscaleErr error
	deleteEnvErr error
	webhookErr   error
}

func (f *fixture) Ready(context.Context) error { return f.readyErr }
func (f *fixture) Authenticate(_ context.Context, token string) (domain.Principal, error) {
	if f.authErr != nil {
		return domain.Principal{}, f.authErr
	}
	if token != strings.Repeat("x", 43) {
		return domain.Principal{}, domain.ErrMissing
	}
	return domain.Principal{TenantID: "tenant", UserID: "user", Role: f.role}, nil
}
func (f *fixture) ListProjects(context.Context, string, string) ([]domain.Project, error) {
	f.queries++
	return []domain.Project{{ID: "12345678-1234-1234-1234-123456789abc", Slug: "alpha", Version: 1}}, nil
}
func (f *fixture) ListDeployments(context.Context, string, string) ([]domain.Deployment, error) {
	f.queries++
	return []domain.Deployment{{ID: "12345678-1234-1234-1234-123456789abd", State: "QUEUED"}}, nil
}
func (f *fixture) Incidents(context.Context, string, string) ([]domain.DeploymentIncident, error) {
	f.queries++
	return []domain.DeploymentIncident{{ID: "12345678-1234-1234-1234-123456789abe", Status: "open"}}, nil
}
func (f *fixture) Enqueue(_ context.Context, _ domain.Principal, projectID, commit, _ string, r *domain.RollingPolicy, c *domain.CanaryPolicy) (domain.Deployment, error) {
	f.queries++
	if f.enqueueErr != nil {
		return domain.Deployment{}, f.enqueueErr
	}
	return domain.Deployment{
		ID:        "12345678-1234-1234-1234-123456789abd",
		ProjectID: projectID,
		Commit:    commit,
		State:     "QUEUED",
		Rolling:   r,
		Canary:    c,
	}, nil
}
func (f *fixture) Deployment(_ context.Context, _, projectID, id string) (domain.Deployment, error) {
	f.queries++
	return domain.Deployment{ID: id, ProjectID: projectID, State: "READY"}, nil
}
func (f *fixture) Events(_ context.Context, _, _, _ string, after int64) ([]domain.DeploymentEvent, error) {
	f.queries++
	if f.eventsErr != nil {
		return nil, f.eventsErr
	}
	if after >= 1 {
		return nil, nil
	}
	return []domain.DeploymentEvent{{Sequence: 1, State: "QUEUED", Reason: "accepted", Created: time.Unix(0, 0).UTC()}}, nil
}
func (f *fixture) Create(context.Context, domain.Principal, string, domain.Spec) (domain.Project, error) {
	f.queries++
	if f.createErr != nil {
		return domain.Project{}, f.createErr
	}
	return domain.Project{ID: "12345678-1234-1234-1234-123456789abc", Version: 1}, nil
}
func (f *fixture) Get(_ context.Context, tenant, id string) (domain.Project, error) {
	f.queries++
	if tenant != "tenant" {
		return domain.Project{}, errors.New("wrong tenant")
	}
	return domain.Project{ID: id, Version: 1}, nil
}
func (f *fixture) Replace(context.Context, domain.Principal, string, int64, domain.Spec) (domain.Project, error) {
	f.queries++
	if f.replaceErr != nil {
		return domain.Project{}, f.replaceErr
	}
	return domain.Project{}, domain.ErrStale
}
func (f *fixture) ResolveIncident(_ context.Context, actor domain.Principal, projectID, incidentID string) (domain.DeploymentIncident, error) {
	f.queries++
	if actor.TenantID != "tenant" {
		return domain.DeploymentIncident{}, domain.ErrMissing
	}
	return domain.DeploymentIncident{ID: incidentID, Status: "resolved"}, nil
}
func (f *fixture) Overview(context.Context, string) (domain.OverviewSummary, error) {
	f.queries++
	return domain.OverviewSummary{ProjectCount: 1, HealthyNodes: 1, TotalNodes: 1}, nil
}
func (f *fixture) ListNodes(context.Context) ([]domain.NodeSummary, error) {
	f.queries++
	return []domain.NodeSummary{{ID: "12345678-1234-1234-1234-123456789abc", Enabled: true}}, nil
}
func (f *fixture) ProjectTopology(_ context.Context, _ string, projectID string) (domain.ProjectTopology, error) {
	f.queries++
	return domain.ProjectTopology{ProjectID: projectID}, nil
}
func (f *fixture) BlueGreenRollback(context.Context, domain.Principal, string, string) (string, error) {
	f.queries++
	if f.rollbackErr != nil {
		return "", f.rollbackErr
	}
	return "12345678-1234-1234-1234-123456789abc", nil
}
func (f *fixture) CanaryControl(context.Context, domain.Principal, string, string, string) error {
	f.queries++
	return f.canaryErr
}
func (f *fixture) Provenance(_ context.Context, _, _, depID string) (domain.DeploymentProvenance, error) {
	f.queries++
	return domain.DeploymentProvenance{DeploymentID: depID, Findings: []domain.ScanFinding{}}, nil
}
func (f *fixture) GetAutoscale(_ context.Context, _, projectID string) (domain.AutoscaleStatus, error) {
	f.queries++
	return domain.AutoscaleStatus{Policy: domain.AutoscalePolicy{ProjectID: projectID, Mode: "reactive", MinReplicas: 1, MaxReplicas: 5}}, nil
}
func (f *fixture) SetAutoscale(_ context.Context, _ domain.Principal, projectID string, p domain.AutoscalePolicy) (domain.AutoscaleStatus, error) {
	f.queries++
	if f.autoscaleErr != nil {
		return domain.AutoscaleStatus{}, f.autoscaleErr
	}
	p.ProjectID = projectID
	return domain.AutoscaleStatus{Policy: p}, nil
}
func (f *fixture) EvaluateAutoscale(_ context.Context, _ domain.Principal, _ string, in domain.AutoscaleEvaluateRequest) (domain.AutoscaleDecision, error) {
	f.queries++
	if len(in.RPSHistory) == 0 || in.P95LatencyMs < 0 {
		return domain.AutoscaleDecision{}, domain.ErrInvalid
	}
	for _, v := range in.RPSHistory {
		if v < 0 {
			return domain.AutoscaleDecision{}, domain.ErrInvalid
		}
	}
	return domain.AutoscaleDecision{Mode: "predictive", PreviousReplicas: 1, TargetReplicas: 3}, nil
}
func (f *fixture) ListEnvVars(context.Context, string, string) ([]domain.EnvVar, error) {
	f.queries++
	return []domain.EnvVar{{Key: "API_SECRET", Value: "••••••••", IsSecret: true, Version: 1}}, nil
}
func (f *fixture) SetEnvVar(_ context.Context, _ domain.Principal, _ string, in domain.EnvVarWrite) (domain.EnvVar, error) {
	f.queries++
	val := in.Value
	if in.IsSecret {
		val = "••••••••"
	}
	return domain.EnvVar{Key: in.Key, Value: val, IsSecret: in.IsSecret, Version: 1}, nil
}
func (f *fixture) DeleteEnvVar(context.Context, domain.Principal, string, string) error {
	f.queries++
	return f.deleteEnvErr
}
func (f *fixture) ListTraces(context.Context, string) ([]domain.TraceSpan, error) {
	f.queries++
	return []domain.TraceSpan{}, nil
}
func (f *fixture) RecordTrace(context.Context, string, *string, *string, string, string, string, int, map[string]any) {
}
func (f *fixture) RecordWebhookDelivery(context.Context, string, string, string, string) (bool, *string, error) {
	f.queries++
	if f.webhookErr != nil {
		return false, nil, f.webhookErr
	}
	pid := "12345678-1234-1234-1234-123456789abc"
	return true, &pid, nil
}

func TestAuthorizationAndRequestValidation(t *testing.T) {
	const projects = "/api/v1/projects"
	const item = projects + "/12345678-1234-1234-1234-123456789abc"
	const create = `{"slug":"alpha","spec":{"replicas":1,"cpu_millis":10,"memory_mib":16}}`
	const spec = `{"replicas":1,"cpu_millis":10,"memory_mib":16}`
	valid := strings.Repeat("x", 43)
	tests := []struct{
		role, method, path, token, payload, match string
		status, queries int
	}{
		{"editor", "GET", item, "", "", "", 401, 0}, 
		{"editor", "GET", item, strings.Repeat("z", 43), "", "", 401, 0}, 
		{"viewer", "GET", item, valid, "", "", 200, 1}, 
		{"viewer", "POST", projects, valid, create, "", 403, 0}, 
		{"editor", "POST", projects, valid, create, "", 201, 1}, 
		{"editor", "POST", projects, valid, create+" {}", "", 400, 0}, 
		{"editor", "POST", projects, valid, `{"slug":"x","tenant_id":"z"}`, "", 400, 0}, 
		{"editor", "POST", projects, valid, "{}", "", 422, 0}, 
		{"editor", "POST", projects, valid, strings.Repeat(" ", 9000), "", 413, 0}, 
		{"editor", "PUT", item+"/spec", valid, spec, "", 428, 0}, 
		{"editor", "PUT", item+"/spec", valid, spec, "*", 400, 0}, 
		{"editor", "PUT", item+"/spec", valid, spec, `"1"`, 412, 1}, 
		{"editor", "GET", projects+"/invalid", valid, "", "", 404, 0}, 
		{"viewer", "POST", item+"/incidents/12345678-1234-1234-1234-123456789abc/resolve", valid, "", "", 403, 0},
		{"editor", "POST", item+"/incidents/bad/resolve", valid, "", "", 404, 0},
		{"editor", "POST", item+"/incidents/12345678-1234-1234-1234-123456789abc/resolve", valid, "", "", 200, 1},
	}
	for _, test := range tests {
		f := &fixture{role: test.role}
		request := httptest.NewRequest(test.method, test.path, strings.NewReader(test.payload))
		request.Header.Set("Content-Type", "application/json")
		if test.token != "" {
			request.Header.Set("Authorization", "Bearer "+test.token)
		}
		if test.match != "" {
			request.Header.Set("If-Match", test.match)
		}
		rec := httptest.NewRecorder()
		New(f).ServeHTTP(rec, request)
		if rec.Code != test.status || f.queries != test.queries {
			t.Errorf("%s %s: code=%d queries=%d; want %d, %d", test.method, test.path, rec.Code, f.queries, test.status, test.queries)
		}
	}
}

func TestHealthDashboardDeploymentsStreamingAndErrors(t *testing.T) {
	valid := strings.Repeat("x", 43)
	const pid = "12345678-1234-1234-1234-123456789abc"
	const did = "12345678-1234-1234-1234-123456789abd"
	const key = "12345678-1234-1234-1234-123456789abf"
	commit := strings.Repeat("a", 40)

	// Health probes and readiness outage reporting on /readyz and /metrics
	down := New(&fixture{role: "editor", readyErr: errors.New("db down")})
	for _, tc := range []struct {
		path string
		want int
		sub  string
	}{
		{"/livez", 204, ""},
		{"/readyz", 503, "database unavailable"},
		{"/metrics", 200, "stratos_db_ready 0"},
		{"/dashboard", 200, "STRATOS Operations"},
		{"/dashboard/app.js", 200, ""},
		{"/dashboard/style.css", 200, ""},
	} {
		rec := httptest.NewRecorder()
		down.ServeHTTP(rec, httptest.NewRequest("GET", tc.path, nil))
		if rec.Code != tc.want || (tc.sub != "" && !strings.Contains(rec.Body.String(), tc.sub)) {
			t.Fatalf("GET %s = %d (%q), want %d", tc.path, rec.Code, rec.Body.String(), tc.want)
		}
		if strings.HasPrefix(tc.path, "/dashboard") && !strings.Contains(rec.Header().Get("Content-Security-Policy"), "frame-ancestors 'none'") {
			t.Fatalf("missing CSP on %s", tc.path)
		}
	}
	rec := httptest.NewRecorder()
	New(&fixture{role: "editor"}).ServeHTTP(rec, httptest.NewRequest("GET", "/readyz", nil))
	if rec.Code != 204 {
		t.Fatalf("/readyz healthy returned %d, want 204", rec.Code)
	}

	// Auth failure modes (multiple headers -> 401, store error -> 503, project Replace conflict/missing/503)
	authDown := New(&fixture{role: "editor", authErr: errors.New("db unavailable")})
	ar := httptest.NewRequest("GET", "/api/v1/projects", nil)
	ar.Header.Set("Authorization", "Bearer "+valid)
	arec := httptest.NewRecorder()
	authDown.ServeHTTP(arec, ar)
	if arec.Code != 503 {
		t.Fatalf("auth store error returned %d, want 503", arec.Code)
	}

	multiAuth := httptest.NewRequest("GET", "/api/v1/projects", nil)
	multiAuth.Header.Add("Authorization", "Bearer "+valid)
	multiAuth.Header.Add("Authorization", "Bearer "+valid)
	mrec := httptest.NewRecorder()
	New(&fixture{role: "editor"}).ServeHTTP(mrec, multiAuth)
	if mrec.Code != 401 {
		t.Fatalf("multiple Authorization headers returned %d, want 401", mrec.Code)
	}

	for _, tc := range []struct {
		err  error
		want int
	}{
		{domain.ErrMissing, 404},
		{domain.ErrConflict, 409},
		{errors.New("boom"), 503},
	} {
		h := New(&fixture{role: "editor", replaceErr: tc.err})
		req := httptest.NewRequest("PUT", "/api/v1/projects/"+pid+"/spec", strings.NewReader(`{"replicas":1,"cpu_millis":10,"memory_mib":16}`))
		req.Header.Set("Authorization", "Bearer "+valid)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("If-Match", `"1"`)
		r := httptest.NewRecorder()
		h.ServeHTTP(r, req)
		if r.Code != tc.want {
			t.Fatalf("replace with err=%v returned %d, want %d", tc.err, r.Code, tc.want)
		}
	}

	multiMatch := httptest.NewRequest("PUT", "/api/v1/projects/"+pid+"/spec", strings.NewReader(`{"replicas":1,"cpu_millis":10,"memory_mib":16}`))
	multiMatch.Header.Set("Authorization", "Bearer "+valid)
	multiMatch.Header.Add("If-Match", `"1"`)
	multiMatch.Header.Add("If-Match", `"2"`)
	mmr := httptest.NewRecorder()
	New(&fixture{role: "editor"}).ServeHTTP(mmr, multiMatch)
	if mmr.Code != 400 {
		t.Fatalf("multiple If-Match returned %d, want 400", mmr.Code)
	}

	// Traceparent / X-Request-ID propagation & rejection of invalid trace headers
	th := New(&fixture{role: "viewer"})
	tReq := httptest.NewRequest("GET", "/api/v1/projects", nil)
	tReq.Header.Set("Authorization", "Bearer "+valid)
	tReq.Header.Set("Traceparent", "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01")
	tRec := httptest.NewRecorder()
	th.ServeHTTP(tRec, tReq)
	if tRec.Code != 200 || tRec.Header().Get("X-Request-ID") != "0123456789abcdef0123456789abcdef" {
		t.Fatalf("traceparent not propagated: %d %q", tRec.Code, tRec.Header().Get("X-Request-ID"))
	}
	xReq := httptest.NewRequest("GET", "/api/v1/projects?after=Bad!", nil)
	xReq.Header.Set("Authorization", "Bearer "+valid)
	xReq.Header.Set("X-Request-ID", "fedcba9876543210fedcba9876543210")
	xRec := httptest.NewRecorder()
	th.ServeHTTP(xRec, xReq)
	if xRec.Code != 400 || xRec.Header().Get("X-Request-ID") != "fedcba9876543210fedcba9876543210" {
		t.Fatalf("bad cursor / X-Request-ID returned %d %q", xRec.Code, xRec.Header().Get("X-Request-ID"))
	}

	// Deployment, Events, SSE Stream & Error Mapping
	dh := New(&fixture{role: "editor"})
	for _, tc := range []struct {
		method, path, body, idemp, ct string
		want                          int
	}{
		{"GET", "/api/v1/projects/" + pid + "/deployments", "", "", "", 200},
		{"GET", "/api/v1/projects/" + pid + "/incidents", "", "", "", 200},
		{"GET", "/api/v1/projects/" + pid + "/deployments/bad", "", "", "", 404},
		{"GET", "/api/v1/projects/" + pid + "/deployments/" + did, "", "", "", 200},
		{"GET", "/api/v1/projects/" + pid + "/deployments/" + did + "/events?after=-1", "", "", "", 400},
		{"GET", "/api/v1/projects/" + pid + "/deployments/" + did + "/events?after=0", "", "", "", 200},
		{"GET", "/api/v1/projects/" + pid + "/deployments/bad/events", "", "", "", 404},
		{"GET", "/api/v1/projects/" + pid + "/autoscale", "", "", "", 200},
		{"PUT", "/api/v1/projects/" + pid + "/autoscale", `{"enabled":true,"mode":"invalid","min_replicas":1,"max_replicas":5,"target_rps":10,"target_p95_ms":10}`, "", "application/json", 422},
		{"DELETE", "/api/v1/projects/" + pid + "/env/bad-key", "", "", "", 404},
		{"GET", "/api/v1/projects/" + pid + "/deployments/bad/provenance", "", "", "", 404},
		{"POST", "/api/v1/projects/" + pid + "/deployments/bad/canary/pause", "", "", "", 404},
		{"POST", "/api/v1/projects/" + pid + "/deploy", `{"commit":"` + commit + `"}`, "", "application/json", 400},
		{"POST", "/api/v1/projects/" + pid + "/deploy", `{"commit":"` + commit + `"}`, key, "text/plain", 415},
		{"POST", "/api/v1/projects/" + pid + "/deploy", `{"commit":"bad"}`, key, "application/json", 422},
		{"POST", "/api/v1/projects/" + pid + "/deploy", `{"commit":"` + commit + `","rolling":{"max_surge":0}}`, key, "application/json", 422},
		{"POST", "/api/v1/projects/" + pid + "/deploy", `{"commit":"` + commit + `","canary":{"baseline_weight":90,"candidate_weight":20,"sample_size":5,"max_error_rate":0.05}}`, key, "application/json", 422},
		{"POST", "/api/v1/projects/" + pid + "/deploy", `{"commit":"` + commit + `"}`, key, "application/json", 202},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		req.Header.Set("Authorization", "Bearer "+valid)
		if tc.ct != "" {
			req.Header.Set("Content-Type", tc.ct)
		}
		if tc.idemp != "" {
			req.Header.Set("Idempotency-Key", tc.idemp)
		}
		r := httptest.NewRecorder()
		dh.ServeHTTP(r, req)
		if r.Code != tc.want {
			t.Fatalf("%s %s = %d (%s), want %d", tc.method, tc.path, r.Code, r.Body.String(), tc.want)
		}
	}

	// Deployment reply error codes
	for _, tc := range []struct {
		err  error
		want int
	}{
		{domain.ErrMissing, 404},
		{domain.ErrUnapproved, 403},
		{domain.ErrQuota, 429},
		{domain.ErrKeyReuse, 409},
		{domain.ErrConflict, 409},
		{domain.ErrStale, 412},
		{domain.ErrInvalid, 422},
		{domain.ErrRollingUnavailable, 409},
		{domain.ErrRollingInProgress, 409},
		{errors.New("db outage"), 503},
	} {
		eh := New(&fixture{role: "editor", enqueueErr: tc.err})
		req := httptest.NewRequest("POST", "/api/v1/projects/"+pid+"/deploy", strings.NewReader(`{"commit":"`+commit+`"}`))
		req.Header.Set("Authorization", "Bearer "+valid)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Idempotency-Key", key)
		r := httptest.NewRecorder()
		eh.ServeHTTP(r, req)
		if r.Code != tc.want {
			t.Fatalf("deploy error %v returned %d, want %d", tc.err, r.Code, tc.want)
		}
	}

	// SSE streaming: initial error, bad cursor, live tick replay, plus stream limit 429
	errStream := httptest.NewRequest("GET", "/api/v1/projects/"+pid+"/deployments/"+did+"/events/stream", nil)
	errStream.Header.Set("Authorization", "Bearer "+valid)
	esRec := httptest.NewRecorder()
	New(&fixture{role: "editor", eventsErr: domain.ErrMissing}).ServeHTTP(esRec, errStream)
	if esRec.Code != 404 {
		t.Fatalf("stream missing deployment returned %d, want 404", esRec.Code)
	}
	badUUIDStream := httptest.NewRequest("GET", "/api/v1/projects/"+pid+"/deployments/bad/events/stream", nil)
	badUUIDStream.Header.Set("Authorization", "Bearer "+valid)
	buRec := httptest.NewRecorder()
	dh.ServeHTTP(buRec, badUUIDStream)
	if buRec.Code != 404 {
		t.Fatalf("stream bad deployment uuid returned %d, want 404", buRec.Code)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 600*time.Millisecond)
	defer cancel()
	sReq := httptest.NewRequest("GET", "/api/v1/projects/"+pid+"/deployments/"+did+"/events/stream", nil).WithContext(ctx)
	sReq.Header.Set("Authorization", "Bearer "+valid)
	sRec := httptest.NewRecorder()
	dh.ServeHTTP(sRec, sReq)
	if sRec.Code != 200 || !strings.Contains(sRec.Body.String(), "event: deployment") {
		t.Fatalf("SSE stream failed: %d %q", sRec.Code, sRec.Body.String())
	}
	badStream := httptest.NewRequest("GET", "/api/v1/projects/"+pid+"/deployments/"+did+"/events/stream", nil)
	badStream.Header.Set("Authorization", "Bearer "+valid)
	badStream.Header.Set("Last-Event-ID", "-9")
	bsRec := httptest.NewRecorder()
	dh.ServeHTTP(bsRec, badStream)
	if bsRec.Code != 400 {
		t.Fatalf("invalid stream cursor returned %d, want 400", bsRec.Code)
	}

	// Fill 64 stream slots directly on handler to confirm 429 enforcement
	hFull := &handler{store: &fixture{role: "editor"}, streams: make(chan struct{}, 1), metrics: &metricsCollector{}}
	hFull.streams <- struct{}{}
	muxFull := http.NewServeMux()
	muxFull.HandleFunc("GET /s/{id}/{deployment}", hFull.authorize(false, hFull.stream))
	fReq := httptest.NewRequest("GET", "/s/"+pid+"/"+did, nil)
	fReq.Header.Set("Authorization", "Bearer "+valid)
	fRec := httptest.NewRecorder()
	muxFull.ServeHTTP(fRec, fReq)
	if fRec.Code != 429 {
		t.Fatalf("saturated stream returned %d, want 429", fRec.Code)
	}
}

func TestOperationalEndpointsMetricsAndWebhooks(t *testing.T) {
	valid := strings.Repeat("x", 43)
	const pid = "12345678-1234-1234-1234-123456789abc"
	const did = "12345678-1234-1234-1234-123456789abd"
	h := New(&fixture{role: "editor"})

	// Prometheus metrics and correlation headers
	mReq := httptest.NewRequest("GET", "/metrics", nil)
	mRec := httptest.NewRecorder()
	h.ServeHTTP(mRec, mReq)
	if mRec.Code != 200 || !strings.Contains(mRec.Body.String(), "stratos_api_requests_total") {
		t.Fatalf("unexpected /metrics response: %d %s", mRec.Code, mRec.Body.String())
	}
	if mRec.Header().Get("X-Request-ID") == "" || !strings.HasPrefix(mRec.Header().Get("Traceparent"), "00-") {
		t.Fatalf("missing correlation headers: %v", mRec.Header())
	}

	// Secret env var must be masked in response; multiline env values must be rejected with 422
	badEnvReq := httptest.NewRequest("PUT", "/api/v1/projects/"+pid+"/env", strings.NewReader(`{"key":"BAD_ENV","value":"line1\nline2","is_secret":false}`))
	badEnvReq.Header.Set("Authorization", "Bearer "+valid)
	badEnvReq.Header.Set("Content-Type", "application/json")
	badEnvRec := httptest.NewRecorder()
	h.ServeHTTP(badEnvRec, badEnvReq)
	if badEnvRec.Code != 422 {
		t.Fatalf("multiline env var returned %d, want 422", badEnvRec.Code)
	}

	envReq := httptest.NewRequest("PUT", "/api/v1/projects/"+pid+"/env", strings.NewReader(`{"key":"DB_PASS","value":"supersecret","is_secret":true}`))
	envReq.Header.Set("Authorization", "Bearer "+valid)
	envReq.Header.Set("Content-Type", "application/json")
	envRec := httptest.NewRecorder()
	h.ServeHTTP(envRec, envReq)
	if envRec.Code != 200 || strings.Contains(envRec.Body.String(), "supersecret") || !strings.Contains(envRec.Body.String(), "••••••••") {
		t.Fatalf("env secret leaked or rejected: %d %s", envRec.Code, envRec.Body.String())
	}

	// GitHub webhook HMAC verification
	t.Setenv("STRATOS_GITHUB_WEBHOOK_SECRET", "test-webhook-secret")
	payload := `{"after":"` + strings.Repeat("a", 40) + `","repository":{"full_name":"example/app"}}`
	mac := hmac.New(sha256.New, []byte("test-webhook-secret"))
	mac.Write([]byte(payload))
	sig := "sha256=" + hex.EncodeToString(mac.Sum(nil))

	badHook := httptest.NewRequest("POST", "/api/v1/webhooks/github", strings.NewReader(payload))
	badHook.Header.Set("X-GitHub-Delivery", "deliv-1")
	badHook.Header.Set("X-GitHub-Event", "push")
	badHook.Header.Set("X-Hub-Signature-256", "sha256="+strings.Repeat("0", 64))
	badRec := httptest.NewRecorder()
	h.ServeHTTP(badRec, badHook)
	if badRec.Code != 401 {
		t.Fatalf("forged webhook returned %d, want 401", badRec.Code)
	}

	goodHook := httptest.NewRequest("POST", "/api/v1/webhooks/github", strings.NewReader(payload))
	goodHook.Header.Set("X-GitHub-Delivery", "deliv-1")
	goodHook.Header.Set("X-GitHub-Event", "push")
	goodHook.Header.Set("X-Hub-Signature-256", sig)
	goodRec := httptest.NewRecorder()
	h.ServeHTTP(goodRec, goodHook)
	if goodRec.Code != 202 {
		t.Fatalf("valid webhook returned %d: %s", goodRec.Code, goodRec.Body.String())
	}

	// Additional webhook failure paths: missing headers, bad hex, invalid JSON, bad commit, oversized, secret file, conflict, 503
	signBody := func(sec, b string) string {
		m := hmac.New(sha256.New, []byte(sec))
		m.Write([]byte(b))
		return "sha256=" + hex.EncodeToString(m.Sum(nil))
	}
	for _, hdr := range []struct {
		deliv, evt, sig string
		body            string
		want            int
	}{
		{"", "push", sig, payload, 401},
		{"d2", "push", "sha256=nothex", payload, 401},
		{"d2", "push", signBody("test-webhook-secret", `{`), `{`, 400},
		{"d2", "push", signBody("test-webhook-secret", `{"after":"bad","repository":{"full_name":"example/app"}}`), `{"after":"bad","repository":{"full_name":"example/app"}}`, 422},
		{"d2", "push", sig, strings.Repeat(" ", 66000), 413},
	} {
		req := httptest.NewRequest("POST", "/api/v1/webhooks/github", strings.NewReader(hdr.body))
		if hdr.deliv != "" {
			req.Header.Set("X-GitHub-Delivery", hdr.deliv)
		}
		req.Header.Set("X-GitHub-Event", hdr.evt)
		req.Header.Set("X-Hub-Signature-256", hdr.sig)
		r := httptest.NewRecorder()
		h.ServeHTTP(r, req)
		if r.Code != hdr.want {
			t.Fatalf("webhook (%s) = %d, want %d", hdr.body, r.Code, hdr.want)
		}
	}

	// Secret read from STRATOS_GITHUB_WEBHOOK_SECRET_FILE & duplicate conflict
	secPath := filepath.Join(t.TempDir(), "wh.secret")
	if err := os.WriteFile(secPath, []byte("file-secret\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("STRATOS_GITHUB_WEBHOOK_SECRET_FILE", secPath)
	t.Setenv("STRATOS_GITHUB_WEBHOOK_SECRET", "")
	mac2 := hmac.New(sha256.New, []byte("file-secret"))
	mac2.Write([]byte(payload))
	sig2 := "sha256=" + hex.EncodeToString(mac2.Sum(nil))
	conflictHook := httptest.NewRequest("POST", "/api/v1/webhooks/github", strings.NewReader(payload))
	conflictHook.Header.Set("X-GitHub-Delivery", "deliv-dup")
	conflictHook.Header.Set("X-GitHub-Event", "push")
	conflictHook.Header.Set("X-Hub-Signature-256", sig2)
	cRec := httptest.NewRecorder()
	New(&fixture{role: "editor", webhookErr: domain.ErrConflict}).ServeHTTP(cRec, conflictHook)
	if cRec.Code != 409 {
		t.Fatalf("duplicate webhook returned %d, want 409", cRec.Code)
	}
	dbErrHook := httptest.NewRequest("POST", "/api/v1/webhooks/github", strings.NewReader(payload))
	dbErrHook.Header.Set("X-GitHub-Delivery", "deliv-db-err")
	dbErrHook.Header.Set("X-GitHub-Event", "push")
	dbErrHook.Header.Set("X-Hub-Signature-256", sig2)
	dbRec := httptest.NewRecorder()
	New(&fixture{role: "editor", webhookErr: errors.New("db outage")}).ServeHTTP(dbRec, dbErrHook)
	if dbRec.Code != 503 {
		t.Fatalf("webhook db outage returned %d, want 503", dbRec.Code)
	}

	// Bad JSON payloads on operational POST/PUT endpoints
	for _, path := range []string{
		"/api/v1/projects/" + pid + "/rollback",
		"/api/v1/projects/" + pid + "/autoscale",
		"/api/v1/projects/" + pid + "/autoscale/evaluate",
		"/api/v1/projects/" + pid + "/env",
	} {
		method := "POST"
		if strings.HasSuffix(path, "/autoscale") || strings.HasSuffix(path, "/env") {
			method = "PUT"
		}
		badReq := httptest.NewRequest(method, path, strings.NewReader(`{`))
		badReq.Header.Set("Authorization", "Bearer "+valid)
		badReq.Header.Set("Content-Type", "application/json")
		br := httptest.NewRecorder()
		h.ServeHTTP(br, badReq)
		if br.Code != 400 {
			t.Fatalf("%s %s bad json returned %d, want 400", method, path, br.Code)
		}
	}

	t.Setenv("STRATOS_GITHUB_WEBHOOK_SECRET_FILE", "")
	unconfHook := httptest.NewRequest("POST", "/api/v1/webhooks/github", strings.NewReader(payload))
	unconfRec := httptest.NewRecorder()
	h.ServeHTTP(unconfRec, unconfHook)
	if unconfRec.Code != 503 {
		t.Fatalf("unconfigured webhook returned %d, want 503", unconfRec.Code)
	}

	// Error cases for delete env, rollback, and canary controls
	rMissing := httptest.NewRequest("DELETE", "/api/v1/projects/"+pid+"/env/MISSING", nil)
	rMissing.Header.Set("Authorization", "Bearer "+valid)
	rmRec := httptest.NewRecorder()
	New(&fixture{role: "editor", deleteEnvErr: domain.ErrMissing}).ServeHTTP(rmRec, rMissing)
	if rmRec.Code != 404 {
		t.Fatalf("delete missing env returned %d, want 404", rmRec.Code)
	}
	rRb := httptest.NewRequest("POST", "/api/v1/projects/"+pid+"/rollback", strings.NewReader(`{"expected_active_deployment_id":"`+did+`"}`))
	rRb.Header.Set("Authorization", "Bearer "+valid)
	rRb.Header.Set("Content-Type", "application/json")
	rbRec := httptest.NewRecorder()
	New(&fixture{role: "editor", rollbackErr: domain.ErrRollingUnavailable}).ServeHTTP(rbRec, rRb)
	if rbRec.Code != 409 {
		t.Fatalf("rollback error returned %d, want 409", rbRec.Code)
	}
	rCan := httptest.NewRequest("POST", "/api/v1/projects/"+pid+"/deployments/"+did+"/canary/pause", nil)
	rCan.Header.Set("Authorization", "Bearer "+valid)
	canRec := httptest.NewRecorder()
	New(&fixture{role: "editor", canaryErr: domain.ErrRollingUnavailable}).ServeHTTP(canRec, rCan)
	if canRec.Code != 409 {
		t.Fatalf("canary error returned %d, want 409", canRec.Code)
	}

	// Canary pause, autoscale policy, nodes
	for _, tc := range []struct {
		method, path, body string
		want               int
	}{
		{"GET", "/api/v1/nodes", "", 200},
		{"GET", "/api/v1/overview", "", 200},
		{"GET", "/api/v1/projects/" + pid + "/topology", "", 200},
		{"GET", "/api/v1/projects/" + pid + "/deployments/" + did + "/provenance", "", 200},
		{"GET", "/api/v1/projects/" + pid + "/env", "", 200},
		{"DELETE", "/api/v1/projects/" + pid + "/env/DB_PASS", "", 204},
		{"GET", "/api/v1/observability/traces", "", 200},
		{"POST", "/api/v1/projects/" + pid + "/rollback", `{"expected_active_deployment_id":"` + did + `"}`, 200},
		{"POST", "/api/v1/projects/" + pid + "/rollback", `{"expected_active_deployment_id":"bad"}`, 422},
		{"POST", "/api/v1/projects/" + pid + "/deployments/" + did + "/canary/pause", "", 200},
		{"POST", "/api/v1/projects/" + pid + "/deployments/" + did + "/canary/resume", "", 200},
		{"POST", "/api/v1/projects/" + pid + "/deployments/" + did + "/canary/promote", "", 200},
		{"POST", "/api/v1/projects/" + pid + "/deployments/" + did + "/canary/rollback", "", 200},
		{"PUT", "/api/v1/projects/" + pid + "/autoscale", `{"enabled":true,"mode":"predictive","min_replicas":1,"max_replicas":4,"target_rps":50,"target_p95_ms":100,"cooldown_seconds":30}`, 200},
		{"POST", "/api/v1/projects/" + pid + "/autoscale/evaluate", `{"rps_history":[-1,10],"p95_latency_ms":25,"requests":100,"errors":0}`, 422},
		{"POST", "/api/v1/projects/" + pid + "/autoscale/evaluate", `{"rps_history":[20,45,80],"p95_latency_ms":25,"requests":100,"errors":0}`, 200},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		req.Header.Set("Authorization", "Bearer "+valid)
		if tc.body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != tc.want {
			t.Errorf("%s %s returned %d (%s), want %d", tc.method, tc.path, rec.Code, rec.Body.String(), tc.want)
		}
	}
}
