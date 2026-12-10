package api

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"

	"stratos.local/control-plane/internal/domain"
)

func (h *handler) overview(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	summary, err := h.store.Overview(r.Context(), actor.TenantID)
	deploymentReply(w, http.StatusOK, summary, err)
}

func (h *handler) listNodes(w http.ResponseWriter, r *http.Request, _ domain.Principal) {
	nodes, err := h.store.ListNodes(r.Context())
	deploymentReply(w, http.StatusOK, nodes, err)
}

func (h *handler) projectTopology(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	topo, err := h.store.ProjectTopology(r.Context(), actor.TenantID, r.PathValue("id"))
	deploymentReply(w, http.StatusOK, topo, err)
}

func (h *handler) blueGreenRollback(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	var body struct {
		ExpectedActive string `json:"expected_active_deployment_id"`
	}
	if !decode(w, r, &body) {
		return
	}
	if !domain.ValidID(body.ExpectedActive) {
		problem(w, http.StatusUnprocessableEntity, "invalid expected active deployment ID")
		return
	}
	start := time.Now()
	target, err := h.store.BlueGreenRollback(r.Context(), actor, r.PathValue("id"), body.ExpectedActive)
	if err != nil {
		deploymentReply(w, http.StatusOK, nil, err)
		return
	}
	h.metrics.rollbacksTotal.Add(1)
	pid := r.PathValue("id")
	h.store.RecordTrace(r.Context(), actor.TenantID, &pid, &target, traceFromContext(r.Context()),
		"release.rollback", "ok", int(time.Since(start).Milliseconds()), map[string]any{"from": body.ExpectedActive, "to": target})
	deploymentReply(w, http.StatusOK, map[string]string{"restored_deployment_id": target}, nil)
}

func (h *handler) canaryAction(action string) endpoint {
	return func(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
		depID := r.PathValue("deployment")
		if !domain.ValidID(depID) {
			problem(w, http.StatusNotFound, "deployment not found")
			return
		}
		start := time.Now()
		err := h.store.CanaryControl(r.Context(), actor, r.PathValue("id"), depID, action)
		if err != nil {
			deploymentReply(w, http.StatusOK, nil, err)
			return
		}
		if action == "rollback" {
			h.metrics.rollbacksTotal.Add(1)
		}
		pid := r.PathValue("id")
		h.store.RecordTrace(r.Context(), actor.TenantID, &pid, &depID, traceFromContext(r.Context()),
			"canary."+action, "ok", int(time.Since(start).Milliseconds()), nil)
		deploymentReply(w, http.StatusOK, map[string]string{"status": action + "d", "deployment_id": depID}, nil)
	}
}

func (h *handler) provenance(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	depID := r.PathValue("deployment")
	if !domain.ValidID(depID) {
		problem(w, http.StatusNotFound, "deployment not found")
		return
	}
	prov, err := h.store.Provenance(r.Context(), actor.TenantID, r.PathValue("id"), depID)
	deploymentReply(w, http.StatusOK, prov, err)
}

func (h *handler) getAutoscale(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	status, err := h.store.GetAutoscale(r.Context(), actor.TenantID, r.PathValue("id"))
	deploymentReply(w, http.StatusOK, status, err)
}

func (h *handler) putAutoscale(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	var body domain.AutoscalePolicy
	if !decode(w, r, &body) {
		return
	}
	if !body.Valid() {
		problem(w, http.StatusUnprocessableEntity, "invalid autoscale policy")
		return
	}
	status, err := h.store.SetAutoscale(r.Context(), actor, r.PathValue("id"), body)
	deploymentReply(w, http.StatusOK, status, err)
}

func (h *handler) evaluateAutoscale(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	var body domain.AutoscaleEvaluateRequest
	if !decode(w, r, &body) {
		return
	}
	decision, err := h.store.EvaluateAutoscale(r.Context(), actor, r.PathValue("id"), body)
	if errors.Is(err, domain.ErrInvalid) {
		problem(w, http.StatusUnprocessableEntity, "invalid scaling metrics sample")
		return
	}
	deploymentReply(w, http.StatusOK, decision, err)
}

func (h *handler) listEnvVars(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	items, err := h.store.ListEnvVars(r.Context(), actor.TenantID, r.PathValue("id"))
	deploymentReply(w, http.StatusOK, items, err)
}

func (h *handler) putEnvVar(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	var body domain.EnvVarWrite
	if !decode(w, r, &body) {
		return
	}
	if !domain.ValidEnvKey(body.Key) || !domain.ValidEnvValue(body.Value) {
		problem(w, http.StatusUnprocessableEntity, "invalid environment variable key or single-line value")
		return
	}
	item, err := h.store.SetEnvVar(r.Context(), actor, r.PathValue("id"), body)
	deploymentReply(w, http.StatusOK, item, err)
}

func (h *handler) deleteEnvVar(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	key := r.PathValue("key")
	if !domain.ValidEnvKey(key) {
		problem(w, http.StatusNotFound, "environment variable not found")
		return
	}
	err := h.store.DeleteEnvVar(r.Context(), actor, r.PathValue("id"), key)
	if err != nil {
		deploymentReply(w, http.StatusOK, nil, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func (h *handler) listTraces(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	spans, err := h.store.ListTraces(r.Context(), actor.TenantID)
	deploymentReply(w, http.StatusOK, spans, err)
}

func (h *handler) githubWebhook(w http.ResponseWriter, r *http.Request) {
	secret := webhookSecret()
	if secret == "" {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusServiceUnavailable, "webhook verification secret is not configured")
		return
	}
	deliveryID := strings.TrimSpace(r.Header.Get("X-GitHub-Delivery"))
	eventType := strings.TrimSpace(r.Header.Get("X-GitHub-Event"))
	sigHeader := strings.TrimSpace(r.Header.Get("X-Hub-Signature-256"))
	if deliveryID == "" || len(deliveryID) > 128 || eventType == "" || len(eventType) > 64 || !strings.HasPrefix(sigHeader, "sha256=") {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusUnauthorized, "missing or invalid webhook signature headers")
		return
	}
	providedSig, err := hex.DecodeString(strings.TrimPrefix(sigHeader, "sha256="))
	if err != nil || len(providedSig) != sha256.Size {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusUnauthorized, "invalid webhook signature format")
		return
	}
	rawBody, err := io.ReadAll(io.LimitReader(r.Body, 65536+1))
	if err != nil || len(rawBody) > 65536 {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusRequestEntityTooLarge, "webhook payload too large")
		return
	}
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write(rawBody)
	if !hmac.Equal(mac.Sum(nil), providedSig) {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusUnauthorized, "webhook signature verification failed")
		return
	}
	var payload struct {
		After      string `json:"after"`
		Repository struct {
			FullName string `json:"full_name"`
		} `json:"repository"`
	}
	if err := json.Unmarshal(rawBody, &payload); err != nil || !domain.ValidRepository(payload.Repository.FullName) {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusBadRequest, "invalid GitHub webhook payload")
		return
	}
	commit := payload.After
	if commit != "" && !domain.ValidCommit(commit) {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusUnprocessableEntity, "invalid commit sha in webhook")
		return
	}
	accepted, projectID, err := h.store.RecordWebhookDelivery(r.Context(), deliveryID, eventType, payload.Repository.FullName, commit)
	if errors.Is(err, domain.ErrConflict) {
		h.metrics.webhooksInvalid.Add(1)
		problem(w, http.StatusConflict, "duplicate webhook delivery")
		return
	}
	if err != nil {
		problem(w, http.StatusServiceUnavailable, "webhook store unavailable")
		return
	}
	h.metrics.webhooksTotal.Add(1)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusAccepted)
	_ = json.NewEncoder(w).Encode(map[string]any{
		"delivery_id": deliveryID,
		"repository":  payload.Repository.FullName,
		"commit":      commit,
		"approved":    accepted,
		"project_id":  projectID,
	})
}
