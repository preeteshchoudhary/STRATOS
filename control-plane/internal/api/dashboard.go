package api

import (
	"embed"
	"net/http"

	"stratos.local/control-plane/internal/domain"
)

//go:embed dashboard/*
var dashboardAssets embed.FS

func registerDashboard(mux *http.ServeMux) {
	for path, asset := range map[string]string{
		"/dashboard": "index.html",
		"/dashboard/app.js": "app.js",
		"/dashboard/style.css": "style.css",
	} {
		mux.HandleFunc("GET "+path, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
			w.Header().Set("Referrer-Policy", "no-referrer")
			http.ServeFileFS(w, r, dashboardAssets, "dashboard/"+asset)
		})
	}
}

func (h handler) listProjects(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	after := r.URL.Query().Get("after")
	if after != "" && !domain.ValidSlug(after) {
		problem(w, http.StatusBadRequest, "invalid project cursor")
		return
	}
	projects, err := h.store.ListProjects(r.Context(), actor.TenantID, after)
	deploymentReply(w, http.StatusOK, struct {
		Projects []domain.Project `json:"projects"`
		Role     string           `json:"role"`
	}{Projects: projects, Role: actor.Role}, err)
}

func (h handler) listDeployments(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	deployments, err := h.store.ListDeployments(r.Context(), actor.TenantID, r.PathValue("id"))
	deploymentReply(w, http.StatusOK, deployments, err)
}

func (h handler) listIncidents(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	items, err := h.store.Incidents(r.Context(), actor.TenantID, r.PathValue("id"))
	deploymentReply(w, http.StatusOK, items, err)
}

func (h handler) resolveIncident(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	incidentID := r.PathValue("incident")
	if !domain.ValidID(incidentID) {
		problem(w, http.StatusNotFound, "incident not found")
		return
	}
	item, err := h.store.ResolveIncident(r.Context(), actor, r.PathValue("id"), incidentID)
	deploymentReply(w, http.StatusOK, item, err)
}
