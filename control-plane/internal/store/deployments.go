package store

import (
	"context"
	"encoding/json"
	"errors"

	"github.com/jackc/pgx/v5"
	"stratos.local/control-plane/internal/domain"
)

const deploymentColumns = `id::text, project_id::text, repository, commit_sha, spec_version, state, image_ref, created_at,
	(SELECT policy FROM rolling_release_requests WHERE deployment_id=deployments.id),
	(SELECT jsonb_build_object('baseline_weight',weights[1],'candidate_weight',weights[2],
	 'sample_size',sample_size,'max_error_rate',max_error_rate) FROM canary_rollouts WHERE deployment_id=deployments.id)`

func deployment(row pgx.Row) (domain.Deployment, error) {
	var d domain.Deployment
	var policy []byte
	var canary []byte
	err := row.Scan(&d.ID, &d.ProjectID, &d.Repository, &d.Commit, &d.SpecVersion, &d.State, &d.Image, &d.Created, &policy, &canary)
	if errors.Is(err, pgx.ErrNoRows) {
		return d, domain.ErrMissing
	}
	if err == nil && policy != nil {
		err = json.Unmarshal(policy, &d.Rolling)
	}
	if err == nil && canary != nil { err = json.Unmarshal(canary,&d.Canary) }
	return d, err
}

func (db DB) ApproveSource(ctx context.Context, tenant, slug, repository, commit string) error {
	if !domain.ValidSlug(tenant) || !domain.ValidSlug(slug) || !domain.ValidRepository(repository) || !domain.ValidCommit(commit) {
		return errors.New("invalid tenant, project, GitHub owner/repository or commit")
	}
	tag, err := db.Pool.Exec(ctx, `INSERT INTO approved_sources(tenant_id,project_id,repository,commit_sha)
		SELECT p.tenant_id,p.id,$3,$4 FROM projects p JOIN tenants t ON t.id=p.tenant_id
		WHERE t.slug=$1 AND p.slug=$2
		ON CONFLICT (tenant_id,project_id) DO UPDATE SET repository=excluded.repository,
		commit_sha=excluded.commit_sha,approved_at=now()`, tenant, slug, repository, commit)
	if err == nil && tag.RowsAffected() == 0 {
		return domain.ErrMissing
	}
	return err
}

func (db DB) Enqueue(ctx context.Context, actor domain.Principal, projectID, commit, key string, rolling *domain.RollingPolicy, canary *domain.CanaryPolicy) (domain.Deployment, error) {
	var d domain.Deployment
	err := pgx.BeginFunc(ctx, db.Pool, func(tx pgx.Tx) error {
		p, err := project(tx.QueryRow(ctx,"SELECT "+columns+" FROM projects WHERE tenant_id=$1 AND id=$2 FOR UPDATE",actor.TenantID,projectID))
		if err != nil { return err }
		d, err = deployment(tx.QueryRow(ctx,"SELECT "+deploymentColumns+" FROM deployments WHERE tenant_id=$1 AND project_id=$2 AND request_key=$3",actor.TenantID,projectID,key))
		if err == nil {
			if d.Commit != commit || (d.Rolling == nil) != (rolling == nil) || (d.Canary == nil) != (canary == nil) ||
				(d.Rolling != nil && *d.Rolling != *rolling) {
				return domain.ErrKeyReuse
			}
			if d.Canary != nil && *d.Canary != *canary { return domain.ErrKeyReuse }
			return nil
		}
		if !errors.Is(err,domain.ErrMissing) { return err }
		var rollingInProgress bool
		err = tx.QueryRow(ctx, `SELECT EXISTS (
			SELECT 1 FROM rolling_release_requests r JOIN deployments d ON d.id=r.deployment_id
			WHERE r.tenant_id=$1 AND r.project_id=$2 AND d.state NOT IN ('READY','FAILED','SUPERSEDED')
		) OR EXISTS (
			SELECT 1 FROM canary_rollouts c WHERE c.tenant_id=$1 AND c.project_id=$2
		)`, actor.TenantID, projectID).Scan(&rollingInProgress)
		if err != nil {
			return err
		}
		if rollingInProgress {
			return domain.ErrRollingInProgress
		}
		// Serialize admission across projects belonging to the same tenant.
		if _,err = tx.Exec(ctx,"SELECT pg_advisory_xact_lock(hashtextextended($1::text, 37129))",actor.TenantID); err != nil { return err }
		var full bool
		err = tx.QueryRow(ctx,`SELECT (SELECT count(*) FROM deployments WHERE tenant_id=$1 AND state NOT IN
			('READY','FAILED','SUPERSEDED')) >= max_pending FROM tenant_budgets WHERE tenant_id=$1`,actor.TenantID).Scan(&full)
		if err != nil { return err }
		if full { return domain.ErrQuota }
		var repo string
		err = tx.QueryRow(ctx,"SELECT repository FROM approved_sources WHERE tenant_id=$1 AND project_id=$2 AND commit_sha=$3",actor.TenantID,projectID,commit).Scan(&repo)
		if errors.Is(err,pgx.ErrNoRows) { return domain.ErrUnapproved }
		if err != nil { return err }
		d, err = deployment(tx.QueryRow(ctx,`INSERT INTO deployments(tenant_id,project_id,actor_id,request_key,repository,commit_sha,spec_version,replicas,cpu_millis,memory_mib)
			VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING `+deploymentColumns,
			actor.TenantID,projectID,actor.UserID,key,repo,commit,p.Version,p.Spec.Replicas,p.Spec.CPUMillis,p.Spec.MemoryMiB))
		if err != nil { return err }
		if rolling != nil {
			policy, err := json.Marshal(rolling)
			if err != nil {
				return err
			}
			var admitted bool
			err = tx.QueryRow(ctx, "SELECT reserve_rolling_admission($1,$2,$3,$4::jsonb)",
				actor.TenantID, projectID, d.ID, string(policy)).Scan(&admitted)
			if err != nil {
				return err
			}
			if !admitted {
				return domain.ErrRollingUnavailable
			}
			d.Rolling = rolling
		}
		if canary != nil {
			var admitted bool
			err = tx.QueryRow(ctx,"SELECT reserve_canary_admission($1,$2,$3,$4::smallint[],$5,$6)",
				actor.TenantID,projectID,d.ID,[]int16{int16(canary.BaselineWeight),int16(canary.CandidateWeight)},
				canary.SampleSize,canary.MaxErrorRate).Scan(&admitted)
			if err != nil { return err }
			if !admitted { return domain.ErrRollingUnavailable }
			d.Canary = canary
		}
		_, err = tx.Exec(ctx,`INSERT INTO deployment_heads(tenant_id,project_id,deployment_id) VALUES($1,$2,$3)
			ON CONFLICT(tenant_id,project_id) DO UPDATE SET deployment_id=excluded.deployment_id`,actor.TenantID,projectID,d.ID)
		if err != nil { return err }
		if _,err = tx.Exec(ctx,"INSERT INTO deployment_jobs(deployment_id,stage) VALUES($1,'build')",d.ID); err != nil { return err }
		_,err = tx.Exec(ctx,"INSERT INTO deployment_events(deployment_id,state,reason) VALUES($1,'QUEUED','approved commit accepted')",d.ID)
		return err
	})
	return d,err
}

func (db DB) Deployment(ctx context.Context, tenant, projectID, id string) (domain.Deployment,error) {
	return deployment(db.Pool.QueryRow(ctx,"SELECT "+deploymentColumns+" FROM deployments WHERE tenant_id=$1 AND project_id=$2 AND id=$3",tenant,projectID,id))
}

func (db DB) ListDeployments(ctx context.Context, tenant, projectID string) ([]domain.Deployment, error) {
	if _, err := db.Get(ctx, tenant, projectID); err != nil {
		return nil, err
	}
	rows, err := db.Pool.Query(ctx, "SELECT "+deploymentColumns+
		" FROM deployments WHERE tenant_id=$1 AND project_id=$2 ORDER BY created_at DESC,id DESC LIMIT 50",
		tenant, projectID)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (domain.Deployment, error) {
		return deployment(row)
	})
}

func (db DB) Events(ctx context.Context, tenant, projectID,id string, after int64) ([]domain.DeploymentEvent,error) {
	if _,err := db.Deployment(ctx,tenant,projectID,id); err != nil { return nil,err }
	rows, err := db.Pool.Query(ctx,`SELECT e.seq,e.state,e.reason,e.created_at FROM deployment_events e
		JOIN deployments d ON d.id=e.deployment_id WHERE d.tenant_id=$1 AND d.project_id=$2 AND d.id=$3 AND e.seq>$4 ORDER BY e.seq LIMIT 100`,tenant,projectID,id,after)
	if err != nil { return nil,err }
	defer rows.Close()
	events := make([]domain.DeploymentEvent,0)
	for rows.Next() {
		var event domain.DeploymentEvent
		if err := rows.Scan(&event.Sequence,&event.State,&event.Reason,&event.Created); err != nil { return nil,err }
		events = append(events,event)
	}
	return events,rows.Err()
}
