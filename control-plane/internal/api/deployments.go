package api

import (
	"encoding/json"
	"errors"
	"fmt"
	"time"
	"net/http"
	"strconv"

	"stratos.local/control-plane/internal/domain"
)

func deploymentReply(w http.ResponseWriter,status int,value any,err error) {
	switch {
	case errors.Is(err,domain.ErrMissing): problem(w,404,"resource not found")
	case errors.Is(err,domain.ErrUnapproved): problem(w,403,"source commit requires project approval")
	case errors.Is(err,domain.ErrQuota): problem(w,429,"tenant deployment queue is full")
	case errors.Is(err,domain.ErrKeyReuse): problem(w,409,"idempotency key already used")
	case errors.Is(err,domain.ErrConflict): problem(w,409,"resource conflict")
	case errors.Is(err,domain.ErrStale): problem(w,412,"resource version changed")
	case errors.Is(err,domain.ErrInvalid): problem(w,422,"invalid request parameters")
	case errors.Is(err, domain.ErrRollingUnavailable): problem(w, 409, "rolling deployment unavailable for this project")
	case errors.Is(err, domain.ErrRollingInProgress): problem(w, 409, "a progressive or rolling deployment already owns this project")
	case err != nil: problem(w,503,"deployment store unavailable")
	default:
		w.Header().Set("Content-Type","application/json")
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(value)
	}
}

func (h handler) deploy(w http.ResponseWriter,r *http.Request,actor domain.Principal) {
	keys := r.Header.Values("Idempotency-Key")
	if len(keys) != 1 || !domain.ValidID(keys[0]) {
		problem(w,400,"one UUID Idempotency-Key is required")
		return
	}
	var body struct {
		Commit  string                `json:"commit"`
		Rolling *domain.RollingPolicy `json:"rolling"`
		Canary *domain.CanaryPolicy `json:"canary"`
	}
	if !decode(w,r,&body) { return }
	if !domain.ValidCommit(body.Commit) { problem(w,422,"expected a full lowercase Git commit"); return }
	if body.Rolling != nil && !body.Rolling.Valid() {
		problem(w, 422, "invalid rolling deployment policy")
		return
	}
	if body.Canary != nil && (!body.Canary.Valid() || body.Rolling != nil) {
		problem(w,422,"invalid or conflicting progressive delivery policy")
		return
	}
	projectID := r.PathValue("id")
	start := time.Now()
	d, err := h.store.Enqueue(r.Context(), actor, projectID, body.Commit, keys[0], body.Rolling, body.Canary)
	if err == nil {
		h.metrics.deploysTotal.Add(1)
		w.Header().Set("Location","/api/v1/projects/"+projectID+"/deployments/"+d.ID)
		h.store.RecordTrace(r.Context(), actor.TenantID, &projectID, &d.ID, traceFromContext(r.Context()),
			"deployment.enqueue", "ok", int(time.Since(start).Milliseconds()), map[string]any{"commit": body.Commit})
	}
	deploymentReply(w,202,d,err)
}

func (h handler) deployment(w http.ResponseWriter,r *http.Request,actor domain.Principal) {
	id := r.PathValue("deployment")
	if !domain.ValidID(id) { problem(w,404,"deployment not found"); return }
	d,err := h.store.Deployment(r.Context(),actor.TenantID,r.PathValue("id"),id)
	deploymentReply(w,200,d,err)
}

func (h handler) events(w http.ResponseWriter,r *http.Request,actor domain.Principal) {
	id := r.PathValue("deployment")
	if !domain.ValidID(id) { problem(w,404,"deployment not found"); return }
	var after int64
	if raw := r.URL.Query().Get("after"); raw != "" {
		var err error
		after,err = strconv.ParseInt(raw,10,64)
		if err != nil || after < 0 { problem(w,400,"invalid event cursor"); return }
	}
	events,err := h.store.Events(r.Context(),actor.TenantID,r.PathValue("id"),id,after)
	deploymentReply(w,200,events,err)
}

// Each stream is deliberately short-lived. A reconnect with Last-Event-ID
// replays committed events and rechecks membership.
func (h handler) stream(w http.ResponseWriter, r *http.Request, actor domain.Principal) {
	select {
	case h.streams <- struct{}{}:
		defer func() { <-h.streams }()
	default:
		problem(w,429,"too many event streams")
		return
	}
	id := r.PathValue("deployment")
	if !domain.ValidID(id) { problem(w,404,"deployment not found"); return }
	raw := r.Header.Get("Last-Event-ID")
	if raw == "" { raw = r.URL.Query().Get("after") }
	var cursor int64
	if raw != "" {
		var err error
		cursor, err = strconv.ParseInt(raw,10,64)
		if err != nil || cursor < 0 { problem(w,400,"invalid event cursor"); return }
	}
	items,err := h.store.Events(r.Context(),actor.TenantID,r.PathValue("id"),id,cursor)
	if err != nil { deploymentReply(w,200,nil,err); return }
	flusher,ok := w.(http.Flusher)
	if !ok { problem(w,503,"stream unavailable"); return }
	w.Header().Set("Content-Type","text/event-stream")
	w.Header().Set("X-Accel-Buffering","no")
	if _,err = fmt.Fprint(w,"retry: 1000\n\n"); err != nil { return }
	flusher.Flush()
	tick := time.NewTicker(500*time.Millisecond)
	defer tick.Stop()
	for {
		for _,item := range items {
			data,err := json.Marshal(item)
			if err != nil { return }
			if _,err = fmt.Fprintf(w,"id: %d\nevent: deployment\ndata: %s\n\n",item.Sequence,data); err != nil { return }
			cursor = item.Sequence
		}
		flusher.Flush()
		select {
		case <-r.Context().Done(): return
		case <-tick.C:
			items,err = h.store.Events(r.Context(),actor.TenantID,r.PathValue("id"),id,cursor)
			if err != nil { return }
		}
	}
}
