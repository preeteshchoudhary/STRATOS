package store

import (
	"context"
	"errors"

	"github.com/jackc/pgx/v5"
	"stratos.local/control-plane/internal/domain"
)

const incidentColumns = `id::text,deployment_id::text,category,status,summary,opened_at,resolved_at`

func scanIncident(row pgx.Row) (domain.DeploymentIncident, error) {
	var item domain.DeploymentIncident
	err := row.Scan(&item.ID, &item.Deployment, &item.Category, &item.Status, &item.Summary, &item.OpenedAt, &item.ResolvedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return item, domain.ErrMissing
	}
	return item, err
}

func (db DB) Incidents(ctx context.Context, tenant, projectID string) ([]domain.DeploymentIncident, error) {
	if _, err := db.Get(ctx, tenant, projectID); err != nil {
		return nil, err
	}
	rows, err := db.Pool.Query(ctx, `SELECT `+incidentColumns+`
		FROM deployment_incidents WHERE tenant_id=$1 AND project_id=$2
		ORDER BY opened_at DESC,id DESC LIMIT 100`, tenant, projectID)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (domain.DeploymentIncident, error) {
		return scanIncident(row)
	})
}

func (db DB) ResolveIncident(ctx context.Context, actor domain.Principal, projectID, incidentID string) (domain.DeploymentIncident, error) {
	var ok bool
	if err := db.Pool.QueryRow(ctx, "SELECT resolve_deployment_incident($1,$2,$3,$4)",
		actor.TenantID, projectID, incidentID, actor.UserID).Scan(&ok); err != nil {
		return domain.DeploymentIncident{}, err
	}
	if !ok {
		return domain.DeploymentIncident{}, domain.ErrMissing
	}
	return scanIncident(db.Pool.QueryRow(ctx, `SELECT `+incidentColumns+`
		FROM deployment_incidents WHERE tenant_id=$1 AND project_id=$2 AND id=$3`,
		actor.TenantID, projectID, incidentID))
}
