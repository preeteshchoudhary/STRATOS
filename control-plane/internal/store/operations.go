package store

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"time"

	"github.com/jackc/pgx/v5"
	"stratos.local/control-plane/internal/domain"
)

func (db DB) ListNodes(ctx context.Context) ([]domain.NodeSummary, error) {
	var raw []byte
	if err := db.Pool.QueryRow(ctx, "SELECT list_execution_nodes_summary()").Scan(&raw); err != nil {
		return nil, err
	}
	var nodes []domain.NodeSummary
	if err := json.Unmarshal(raw, &nodes); err != nil {
		return nil, err
	}
	return nodes, nil
}

func (db DB) ProjectTopology(ctx context.Context, tenant, projectID string) (domain.ProjectTopology, error) {
	var raw []byte
	err := db.Pool.QueryRow(ctx, "SELECT read_project_topology($1,$2)", tenant, projectID).Scan(&raw)
	if errors.Is(err, pgx.ErrNoRows) || len(raw) == 0 {
		return domain.ProjectTopology{}, domain.ErrMissing
	}
	if err != nil {
		return domain.ProjectTopology{}, err
	}
	var topo domain.ProjectTopology
	if err := json.Unmarshal(raw, &topo); err != nil {
		return domain.ProjectTopology{}, err
	}
	return topo, nil
}

func (db DB) SetNodeDrain(ctx context.Context, nodeID string, draining bool) error {
	var ok bool
	if err := db.Pool.QueryRow(ctx, "SELECT set_execution_node_drain($1,$2)", nodeID, draining).Scan(&ok); err != nil {
		return err
	}
	if !ok {
		return domain.ErrMissing
	}
	return nil
}

func (db DB) SetNodeEnabled(ctx context.Context, nodeID string, enabled bool) error {
	var ok bool
	if err := db.Pool.QueryRow(ctx, "SELECT set_execution_node_enabled($1,$2)", nodeID, enabled).Scan(&ok); err != nil {
		return err
	}
	if !ok {
		return domain.ErrMissing
	}
	return nil
}

func (db DB) RelocateRoute(ctx context.Context, projectID, newNodeID string) (string, error) {
	var target *string
	if err := db.Pool.QueryRow(ctx, "SELECT relocate_private_project_route($1,$2)::text", projectID, newNodeID).Scan(&target); err != nil {
		return "", err
	}
	if target == nil {
		return "", errors.New("relocation preconditions not satisfied")
	}
	return *target, nil
}

func (db DB) CanaryControl(ctx context.Context, actor domain.Principal, projectID, deploymentID, action string) error {
	if _, err := db.Deployment(ctx, actor.TenantID, projectID, deploymentID); err != nil {
		return err
	}
	var ok bool
	var err error
	switch action {
	case "pause":
		err = db.Pool.QueryRow(ctx, "SELECT set_canary_paused($1,$2,$3,true)", actor.TenantID, projectID, deploymentID).Scan(&ok)
	case "resume":
		err = db.Pool.QueryRow(ctx, "SELECT set_canary_paused($1,$2,$3,false)", actor.TenantID, projectID, deploymentID).Scan(&ok)
	case "promote":
		err = db.Pool.QueryRow(ctx, "SELECT promote_canary_rollout($1,$2,$3)", actor.TenantID, projectID, deploymentID).Scan(&ok)
	case "rollback":
		err = db.Pool.QueryRow(ctx, "SELECT rollback_canary_rollout($1,$2,$3)", actor.TenantID, projectID, deploymentID).Scan(&ok)
	default:
		return domain.ErrInvalid
	}
	if err != nil {
		return err
	}
	if !ok {
		return domain.ErrRollingUnavailable
	}
	return nil
}

func (db DB) BlueGreenRollback(ctx context.Context, actor domain.Principal, projectID, expectedActive string) (string, error) {
	if _, err := db.Get(ctx, actor.TenantID, projectID); err != nil {
		return "", err
	}
	var target *string
	if err := db.Pool.QueryRow(ctx, "SELECT request_tenant_route_rollback($1,$2,$3)::text",
		actor.TenantID, projectID, expectedActive).Scan(&target); err != nil {
		return "", err
	}
	if target == nil {
		return "", domain.ErrRollingUnavailable
	}
	return *target, nil
}

func (db DB) GetAutoscale(ctx context.Context, tenant, projectID string) (domain.AutoscaleStatus, error) {
	p, err := db.Get(ctx, tenant, projectID)
	if err != nil {
		return domain.AutoscaleStatus{}, err
	}
	out := domain.AutoscaleStatus{
		Policy: domain.AutoscalePolicy{
			ProjectID:       projectID,
			Enabled:         false,
			Mode:            "reactive",
			MinReplicas:     p.Spec.Replicas,
			MaxReplicas:     max(p.Spec.Replicas, 5),
			TargetRPS:       50,
			TargetP95Ms:     100,
			CooldownSeconds: 30,
			UpdatedAt:       p.Updated,
		},
		Budget: domain.SLOBudget{
			TargetAvailability:   0.99,
			BudgetRemainingRatio: 1.0,
			UpdatedAt:            p.Updated,
		},
		Decisions: []domain.AutoscaleDecision{},
	}
	err = db.Pool.QueryRow(ctx, `SELECT enabled,mode,min_replicas,max_replicas,target_rps,target_p95_ms,cooldown_seconds,updated_at
		FROM autoscale_policies WHERE tenant_id=$1 AND project_id=$2`, tenant, projectID).Scan(
		&out.Policy.Enabled, &out.Policy.Mode, &out.Policy.MinReplicas, &out.Policy.MaxReplicas,
		&out.Policy.TargetRPS, &out.Policy.TargetP95Ms, &out.Policy.CooldownSeconds, &out.Policy.UpdatedAt)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return domain.AutoscaleStatus{}, err
	}
	err = db.Pool.QueryRow(ctx, `SELECT target_availability,total_requests,failed_requests,budget_remaining_ratio,updated_at
		FROM slo_error_budgets WHERE tenant_id=$1 AND project_id=$2`, tenant, projectID).Scan(
		&out.Budget.TargetAvailability, &out.Budget.TotalRequests, &out.Budget.FailedRequests,
		&out.Budget.BudgetRemainingRatio, &out.Budget.UpdatedAt)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return domain.AutoscaleStatus{}, err
	}
	rows, err := db.Pool.Query(ctx, `SELECT id,mode,previous_replicas,target_replicas,observed_rps,predicted_rps,p95_latency_ms,reason,decided_at
		FROM autoscale_decisions WHERE tenant_id=$1 AND project_id=$2 ORDER BY decided_at DESC,id DESC LIMIT 25`, tenant, projectID)
	if err != nil {
		return domain.AutoscaleStatus{}, err
	}
	defer rows.Close()
	for rows.Next() {
		var d domain.AutoscaleDecision
		if err := rows.Scan(&d.ID, &d.Mode, &d.PreviousReplicas, &d.TargetReplicas,
			&d.ObservedRPS, &d.PredictedRPS, &d.P95LatencyMs, &d.Reason, &d.DecidedAt); err != nil {
			return domain.AutoscaleStatus{}, err
		}
		out.Decisions = append(out.Decisions, d)
	}
	return out, rows.Err()
}

func (db DB) SetAutoscale(ctx context.Context, actor domain.Principal, projectID string, policy domain.AutoscalePolicy) (domain.AutoscaleStatus, error) {
	if _, err := db.Get(ctx, actor.TenantID, projectID); err != nil {
		return domain.AutoscaleStatus{}, err
	}
	_, err := db.Pool.Exec(ctx, `INSERT INTO autoscale_policies(project_id,tenant_id,enabled,mode,min_replicas,max_replicas,target_rps,target_p95_ms,cooldown_seconds,updated_at)
		VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,clock_timestamp())
		ON CONFLICT(project_id) DO UPDATE SET enabled=excluded.enabled,mode=excluded.mode,
		min_replicas=excluded.min_replicas,max_replicas=excluded.max_replicas,target_rps=excluded.target_rps,
		target_p95_ms=excluded.target_p95_ms,cooldown_seconds=excluded.cooldown_seconds,updated_at=clock_timestamp()`,
		projectID, actor.TenantID, policy.Enabled, policy.Mode, policy.MinReplicas, policy.MaxReplicas,
		policy.TargetRPS, policy.TargetP95Ms, policy.CooldownSeconds)
	if err != nil {
		return domain.AutoscaleStatus{}, err
	}
	return db.GetAutoscale(ctx, actor.TenantID, projectID)
}

func holtForecast(series []float64) float64 {
	if len(series) == 0 {
		return 0
	}
	if len(series) == 1 {
		return math.Max(0, series[0])
	}
	const alpha, beta, horizon = 0.45, 0.35, 2.0
	level := series[0]
	trend := series[1] - series[0]
	for _, val := range series[1:] {
		nextLevel := alpha*val + (1-alpha)*(level+trend)
		nextTrend := beta*(nextLevel-level) + (1-beta)*trend
		level, trend = nextLevel, nextTrend
	}
	return math.Max(0, level+horizon*math.Max(0, trend))
}

func (db DB) EvaluateAutoscale(ctx context.Context, actor domain.Principal, projectID string, in domain.AutoscaleEvaluateRequest) (domain.AutoscaleDecision, error) {
	if len(in.RPSHistory) == 0 || len(in.RPSHistory) > 256 || in.P95LatencyMs < 0 || in.P95LatencyMs > 600000 ||
		math.IsNaN(in.P95LatencyMs) || math.IsInf(in.P95LatencyMs, 0) || in.Requests < 0 || in.Errors < 0 || in.Errors > in.Requests {
		return domain.AutoscaleDecision{}, domain.ErrInvalid
	}
	for _, sample := range in.RPSHistory {
		if math.IsNaN(sample) || math.IsInf(sample, 0) || sample < 0 || sample > 1e7 {
			return domain.AutoscaleDecision{}, domain.ErrInvalid
		}
	}
	var out domain.AutoscaleDecision
	err := pgx.BeginFunc(ctx, db.Pool, func(tx pgx.Tx) error {
		p, err := project(tx.QueryRow(ctx, "SELECT "+columns+" FROM projects WHERE tenant_id=$1 AND id=$2 FOR UPDATE", actor.TenantID, projectID))
		if err != nil {
			return err
		}
		var pol domain.AutoscalePolicy
		err = tx.QueryRow(ctx, `SELECT enabled,mode,min_replicas,max_replicas,target_rps,target_p95_ms,cooldown_seconds
			FROM autoscale_policies WHERE tenant_id=$1 AND project_id=$2 FOR UPDATE`, actor.TenantID, projectID).Scan(
			&pol.Enabled, &pol.Mode, &pol.MinReplicas, &pol.MaxReplicas, &pol.TargetRPS, &pol.TargetP95Ms, &pol.CooldownSeconds)
		if errors.Is(err, pgx.ErrNoRows) {
			return domain.ErrMissing
		}
		if err != nil {
			return err
		}

		// Update SLO error budget atomically
		var totalReq, failedReq int64
		var targetAvail float64 = 0.99
		err = tx.QueryRow(ctx, `SELECT target_availability,total_requests,failed_requests
			FROM slo_error_budgets WHERE tenant_id=$1 AND project_id=$2 FOR UPDATE`, actor.TenantID, projectID).Scan(
			&targetAvail, &totalReq, &failedReq)
		if errors.Is(err, pgx.ErrNoRows) {
			totalReq, failedReq = in.Requests, in.Errors
		} else if err != nil {
			return err
		} else {
			totalReq += in.Requests
			failedReq += in.Errors
		}
		allowedErrors := math.Max(1.0, float64(totalReq)*(1.0-targetAvail))
		remainingRatio := (allowedErrors - float64(failedReq)) / allowedErrors
		if _, err := tx.Exec(ctx, `INSERT INTO slo_error_budgets(project_id,tenant_id,target_availability,total_requests,failed_requests,budget_remaining_ratio,updated_at)
			VALUES($1,$2,$3,$4,$5,$6,clock_timestamp())
			ON CONFLICT(project_id) DO UPDATE SET total_requests=excluded.total_requests,failed_requests=excluded.failed_requests,
			budget_remaining_ratio=excluded.budget_remaining_ratio,updated_at=clock_timestamp()`,
			projectID, actor.TenantID, targetAvail, totalReq, failedReq, remainingRatio); err != nil {
			return err
		}

		var lastDecisionAt *time.Time
		err = tx.QueryRow(ctx, `SELECT decided_at FROM autoscale_decisions
			WHERE tenant_id=$1 AND project_id=$2 AND target_replicas <> previous_replicas
			ORDER BY decided_at DESC,id DESC LIMIT 1`, actor.TenantID, projectID).Scan(&lastDecisionAt)
		if err != nil && !errors.Is(err, pgx.ErrNoRows) {
			return err
		}

		observed := math.Max(0, in.RPSHistory[len(in.RPSHistory)-1])
		predicted := observed
		if pol.Mode == "predictive" {
			predicted = holtForecast(in.RPSHistory)
		}
		signal := math.Max(observed, predicted)
		desired := int(math.Ceil(signal / pol.TargetRPS))
		if in.P95LatencyMs/pol.TargetP95Ms > 1.15 {
			latReplicas := int(math.Ceil(float64(p.Spec.Replicas) * math.Min(in.P95LatencyMs/pol.TargetP95Ms, 2.0)))
			if latReplicas > desired {
				desired = latReplicas
			}
		}
		desired = max(pol.MinReplicas, min(pol.MaxReplicas, desired))

		target := p.Spec.Replicas
		reason := "within target band"
		inCooldown := lastDecisionAt != nil && time.Since(*lastDecisionAt) < time.Duration(pol.CooldownSeconds)*time.Second
		if !pol.Enabled {
			reason = "autoscaling disabled"
		} else if desired > p.Spec.Replicas {
			if inCooldown {
				reason = "scale-up held by cooldown"
			} else {
				target = min(desired, p.Spec.Replicas+4, pol.MaxReplicas)
				reason = fmt.Sprintf("%s scale-up: signal=%.1f rps, p95=%.1fms", pol.Mode, signal, in.P95LatencyMs)
			}
		} else if desired < p.Spec.Replicas {
			if remainingRatio <= 0 {
				reason = "scale-down blocked by SLO error-budget burn"
			} else if inCooldown {
				reason = "scale-down held by cooldown"
			} else if signal > 0.70*float64(p.Spec.Replicas)*pol.TargetRPS {
				reason = "held by hysteresis band"
			} else {
				target = max(desired, p.Spec.Replicas-1, pol.MinReplicas)
				reason = fmt.Sprintf("%s scale-down: signal=%.1f rps", pol.Mode, signal)
			}
		}

		if target != p.Spec.Replicas {
			updated, err := project(tx.QueryRow(ctx, `UPDATE projects SET replicas=$3,
				desired_generation=desired_generation+1,resource_version=resource_version+1,updated_at=clock_timestamp()
				WHERE tenant_id=$1 AND id=$2 RETURNING `+columns, actor.TenantID, projectID, target))
			if err != nil {
				return err
			}
			if err := audit(ctx, tx, actor, updated, "project.updated"); err != nil {
				return err
			}
		}
		err = tx.QueryRow(ctx, `INSERT INTO autoscale_decisions(tenant_id,project_id,mode,previous_replicas,target_replicas,observed_rps,predicted_rps,p95_latency_ms,reason)
			VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING id,mode,previous_replicas,target_replicas,observed_rps,predicted_rps,p95_latency_ms,reason,decided_at`,
			actor.TenantID, projectID, pol.Mode, p.Spec.Replicas, target, observed, predicted, in.P95LatencyMs, reason).Scan(
			&out.ID, &out.Mode, &out.PreviousReplicas, &out.TargetReplicas,
			&out.ObservedRPS, &out.PredictedRPS, &out.P95LatencyMs, &out.Reason, &out.DecidedAt)
		return err
	})
	return out, err
}

func (db DB) ListEnvVars(ctx context.Context, tenant, projectID string) ([]domain.EnvVar, error) {
	if _, err := db.Get(ctx, tenant, projectID); err != nil {
		return nil, err
	}
	rows, err := db.Pool.Query(ctx, `SELECT var_key,
		CASE WHEN is_secret THEN '••••••••' ELSE var_value END,
		is_secret, version, updated_at
		FROM project_env_vars WHERE tenant_id=$1 AND project_id=$2 ORDER BY var_key`, tenant, projectID)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (domain.EnvVar, error) {
		var item domain.EnvVar
		err := row.Scan(&item.Key, &item.Value, &item.IsSecret, &item.Version, &item.UpdatedAt)
		return item, err
	})
}

func (db DB) SetEnvVar(ctx context.Context, actor domain.Principal, projectID string, in domain.EnvVarWrite) (domain.EnvVar, error) {
	if _, err := db.Get(ctx, actor.TenantID, projectID); err != nil {
		return domain.EnvVar{}, err
	}
	var item domain.EnvVar
	err := db.Pool.QueryRow(ctx, `INSERT INTO project_env_vars(tenant_id,project_id,var_key,var_value,is_secret,version,updated_at)
		VALUES($1,$2,$3,$4,$5,1,clock_timestamp())
		ON CONFLICT(project_id,var_key) DO UPDATE SET var_value=excluded.var_value,is_secret=excluded.is_secret,
		version=project_env_vars.version+1,updated_at=clock_timestamp()
		RETURNING var_key, CASE WHEN is_secret THEN '••••••••' ELSE var_value END, is_secret, version, updated_at`,
		actor.TenantID, projectID, in.Key, in.Value, in.IsSecret).Scan(
		&item.Key, &item.Value, &item.IsSecret, &item.Version, &item.UpdatedAt)
	return item, err
}

func (db DB) DeleteEnvVar(ctx context.Context, actor domain.Principal, projectID, key string) error {
	if _, err := db.Get(ctx, actor.TenantID, projectID); err != nil {
		return err
	}
	tag, err := db.Pool.Exec(ctx, "DELETE FROM project_env_vars WHERE tenant_id=$1 AND project_id=$2 AND var_key=$3",
		actor.TenantID, projectID, key)
	if err == nil && tag.RowsAffected() == 0 {
		return domain.ErrMissing
	}
	return err
}

func (db DB) Provenance(ctx context.Context, tenant, projectID, deploymentID string) (domain.DeploymentProvenance, error) {
	var out domain.DeploymentProvenance
	var rawEvidence []byte
	err := db.Pool.QueryRow(ctx, `SELECT id::text, image_ref, commit_sha, build_evidence
		FROM deployments WHERE tenant_id=$1 AND project_id=$2 AND id=$3`,
		tenant, projectID, deploymentID).Scan(&out.DeploymentID, &out.ImageRef, &out.Commit, &rawEvidence)
	if errors.Is(err, pgx.ErrNoRows) {
		return out, domain.ErrMissing
	}
	if err != nil {
		return out, err
	}
	out.Findings = []domain.ScanFinding{}
	if len(rawEvidence) > 0 {
		var ev struct {
			ContextSHA    string `json:"context_index_sha256"`
			DockerfileSHA string `json:"dockerfile_sha256"`
			SBOMSHA       string `json:"sbom_sha256"`
			SBOM          struct {
				SPDXVersion string `json:"spdxVersion"`
				Packages    []any  `json:"packages"`
			} `json:"sbom"`
		}
		if json.Unmarshal(rawEvidence, &ev) == nil {
			out.ContextSHA256 = ev.ContextSHA
			out.DockerfileSHA256 = ev.DockerfileSHA
			out.SBOMSHA256 = ev.SBOMSHA
			out.SBOMFormat = ev.SBOM.SPDXVersion
			out.SBOMPackages = len(ev.SBOM.Packages)
		}
	}
	rows, err := db.Pool.Query(ctx, `SELECT id::text,scanner,status,high_count,critical_count,secret_count,sbom_package_count,summary,recorded_at
		FROM deployment_scan_findings WHERE tenant_id=$1 AND project_id=$2 AND deployment_id=$3
		ORDER BY recorded_at DESC`, tenant, projectID, deploymentID)
	if err != nil {
		return out, err
	}
	defer rows.Close()
	for rows.Next() {
		var f domain.ScanFinding
		if err := rows.Scan(&f.ID, &f.Scanner, &f.Status, &f.HighCount, &f.CriticalCount,
			&f.SecretCount, &f.SBOMPackageCount, &f.Summary, &f.RecordedAt); err != nil {
			return out, err
		}
		out.Findings = append(out.Findings, f)
	}
	return out, rows.Err()
}

func (db DB) RecordWebhookDelivery(ctx context.Context, deliveryID, eventType, repo, commit string) (bool, *string, error) {
	var accepted bool
	var matchedProject *string
	err := pgx.BeginFunc(ctx, db.Pool, func(tx pgx.Tx) error {
		var projID string
		err := tx.QueryRow(ctx, `SELECT project_id::text FROM approved_sources
			WHERE repository=$1 AND commit_sha=$2 ORDER BY approved_at DESC, project_id LIMIT 1`,
			repo, commit).Scan(&projID)
		if err == nil {
			accepted = true
			matchedProject = &projID
		} else if !errors.Is(err, pgx.ErrNoRows) {
			return err
		}
		var commitParam *string
		if commit != "" {
			commitParam = &commit
		}
		var inserted string
		err = tx.QueryRow(ctx, `INSERT INTO github_webhook_deliveries(delivery_id,event_type,repository,commit_sha,project_id,accepted)
			VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT (delivery_id) DO NOTHING RETURNING delivery_id`,
			deliveryID, eventType, repo, commitParam, matchedProject, accepted).Scan(&inserted)
		if errors.Is(err, pgx.ErrNoRows) {
			return domain.ErrConflict
		}
		return err
	})
	return accepted, matchedProject, err
}

func NewTraceID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func (db DB) RecordTrace(ctx context.Context, tenant string, projectID, deploymentID *string, traceID, spanName, status string, durationMs int, attrs map[string]any) {
	if tenant == "" || len(traceID) != 32 {
		return
	}
	raw, _ := json.Marshal(attrs)
	_, _ = db.Pool.Exec(ctx, `INSERT INTO observability_traces(tenant_id,project_id,deployment_id,trace_id,span_name,status,duration_ms,attributes)
		VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb)`,
		tenant, projectID, deploymentID, traceID, spanName, status, max(0, durationMs), string(raw))
}

func (db DB) ListTraces(ctx context.Context, tenant string) ([]domain.TraceSpan, error) {
	rows, err := db.Pool.Query(ctx, `SELECT id,project_id::text,deployment_id::text,trace_id,span_name,status,duration_ms,attributes,recorded_at
		FROM observability_traces WHERE tenant_id=$1 ORDER BY recorded_at DESC,id DESC LIMIT 50`, tenant)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []domain.TraceSpan{}
	for rows.Next() {
		var span domain.TraceSpan
		var raw []byte
		if err := rows.Scan(&span.ID, &span.ProjectID, &span.DeploymentID, &span.TraceID,
			&span.SpanName, &span.Status, &span.DurationMs, &raw, &span.RecordedAt); err != nil {
			return nil, err
		}
		_ = json.Unmarshal(raw, &span.Attributes)
		out = append(out, span)
	}
	return out, rows.Err()
}

func (db DB) Overview(ctx context.Context, tenant string) (domain.OverviewSummary, error) {
	var out domain.OverviewSummary
	err := db.Pool.QueryRow(ctx, `SELECT
		(SELECT count(*) FROM projects WHERE tenant_id=$1),
		(SELECT count(*) FROM deployments WHERE tenant_id=$1 AND state NOT IN ('READY','FAILED','SUPERSEDED')),
		(SELECT count(*) FROM deployments WHERE tenant_id=$1 AND state='READY'),
		(SELECT count(*) FROM deployments WHERE tenant_id=$1 AND state='FAILED'),
		(SELECT count(*) FROM deployment_incidents WHERE tenant_id=$1 AND status='open')`, tenant).Scan(
		&out.ProjectCount, &out.ActiveDeployments, &out.ReadyDeployments,
		&out.FailedDeployments, &out.OpenIncidents)
	if err != nil {
		return out, err
	}
	nodes, err := db.ListNodes(ctx)
	if err != nil {
		return out, err
	}
	out.TotalNodes = len(nodes)
	for _, n := range nodes {
		if n.Enabled && !n.Draining && n.HeartbeatFresh {
			out.HealthyNodes++
		}
	}
	return out, nil
}
