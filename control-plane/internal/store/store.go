package store

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"stratos.local/control-plane/internal/domain"
)

type DB struct { Pool *pgxpool.Pool }

func (db DB) Ready(ctx context.Context) error {
	var accessible bool
	err := db.Pool.QueryRow(ctx, "SELECT EXISTS(SELECT 1 FROM projects LIMIT 1)").Scan(&accessible)
	return err
}

func (db DB) Authenticate(ctx context.Context, token string) (domain.Principal, error) {
	digest := sha256.Sum256([]byte(token))
	var p domain.Principal
	err := db.Pool.QueryRow(ctx, `SELECT t.tenant_id::text, t.user_id::text, m.role FROM api_tokens t
		JOIN memberships m USING (tenant_id,user_id) WHERE t.digest=$1 AND t.revoked_at IS NULL`, digest[:]).Scan(&p.TenantID, &p.UserID, &p.Role)
	if errors.Is(err, pgx.ErrNoRows) {
		return p, domain.ErrMissing
	}
	return p, err
}

const columns = `id::text,slug,replicas,cpu_millis,memory_mib,desired_generation,observed_generation,
	resource_version,state,created_at,updated_at,last_reconciled_at`

func project(row pgx.Row) (domain.Project, error) {
	var p domain.Project
	err := row.Scan(&p.ID, &p.Slug, &p.Spec.Replicas, &p.Spec.CPUMillis, &p.Spec.MemoryMiB, 
		&p.Desired, &p.Observed, &p.Version, &p.State, &p.Created, &p.Updated, &p.Reconciled)
	if errors.Is(err, pgx.ErrNoRows) {
		return p, domain.ErrMissing
	}
	return p, err
}

func (db DB) Get(ctx context.Context, tenant, id string) (domain.Project, error) {
	return project(db.Pool.QueryRow(ctx, "SELECT "+columns+" FROM projects WHERE tenant_id=$1 AND id=$2", tenant, id))
}

func (db DB) ListProjects(ctx context.Context, tenant, after string) ([]domain.Project, error) {
	rows, err := db.Pool.Query(ctx, "SELECT "+columns+
		" FROM projects WHERE tenant_id=$1 AND slug>$2 ORDER BY slug LIMIT 50", tenant, after)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (domain.Project, error) {
		return project(row)
	})
}

func audit(ctx context.Context, tx pgx.Tx, actor domain.Principal, p domain.Project, action string) error {
	_, err := tx.Exec(ctx, `INSERT INTO audit_records(tenant_id,project_id,actor_id,action,resource_version)
		VALUES($1,$2,$3,$4,$5)`, actor.TenantID, p.ID, actor.UserID, action, p.Version)
	return err
}

func (db DB) Create(ctx context.Context, actor domain.Principal, slug string, spec domain.Spec) (domain.Project, error) {
	var p domain.Project
	err := pgx.BeginFunc(ctx, db.Pool, func(tx pgx.Tx) error {
		var err error
		p, err = project(tx.QueryRow(ctx, `INSERT INTO projects(tenant_id,slug,replicas,cpu_millis,memory_mib)
			VALUES($1,$2,$3,$4,$5) RETURNING `+columns, actor.TenantID, slug, spec.Replicas, spec.CPUMillis, spec.MemoryMiB))
		var dbErr *pgconn.PgError
		if errors.As(err, &dbErr) && dbErr.Code == "23505" && dbErr.ConstraintName == "projects_tenant_id_slug_key" {
			return domain.ErrConflict
		}
		if err != nil {
			return err
		}
		return audit(ctx, tx, actor, p, "project.created")
	})
	return p, err
}

func (db DB) Replace(ctx context.Context, actor domain.Principal, id string, version int64, spec domain.Spec) (domain.Project, error) {
	var p domain.Project
	err := pgx.BeginFunc(ctx, db.Pool, func(tx pgx.Tx) error {
		var err error
		p, err = project(tx.QueryRow(ctx, `UPDATE projects SET replicas=$4,cpu_millis=$5,memory_mib=$6,
			desired_generation=desired_generation+1,resource_version=resource_version+1,updated_at=clock_timestamp()
			WHERE tenant_id=$1 AND id=$2 AND resource_version=$3 RETURNING `+columns, 
			actor.TenantID, id, version, spec.Replicas, spec.CPUMillis, spec.MemoryMiB))
		if errors.Is(err, domain.ErrMissing) {
			var owned bool
			err := tx.QueryRow(ctx, "SELECT EXISTS(SELECT 1 FROM projects WHERE tenant_id=$1 AND id=$2)", actor.TenantID, id).Scan(&owned)
			if err != nil {
				return err
			}
			if owned {
				return domain.ErrStale
			}
			return domain.ErrMissing
		}
		if err != nil {
			return err
		}
		return audit(ctx, tx, actor, p, "project.updated")
	})
	return p, err
}

// Issue is an operator-only transaction. Existing membership grants cannot
// be silently changed by issuing another token.
func (db DB) Issue(ctx context.Context, tenant, user, role string) (string, string, error) {
	if !domain.ValidSlug(tenant) || len(user) < 1 || len(user) > 128 || (role != "editor" && role != "viewer") {
		return "", "", errors.New("invalid tenant, user or role")
	}
	var raw [32]byte
	if _, err := rand.Read(raw[:]); err != nil {
		return "", "", err
	}
	token := base64.RawURLEncoding.EncodeToString(raw[:])
	digest := sha256.Sum256([]byte(token))
	var id string
	err := pgx.BeginFunc(ctx, db.Pool, func(tx pgx.Tx) error {
		var tid, uid, actual string
		err := tx.QueryRow(ctx, `INSERT INTO tenants(slug) VALUES($1) ON CONFLICT(slug)
			DO UPDATE SET slug=excluded.slug RETURNING id::text`, tenant).Scan(&tid)
		if err != nil {
			return err
		}
		err = tx.QueryRow(ctx, `INSERT INTO users(name) VALUES($1) ON CONFLICT(name)
			DO UPDATE SET name=excluded.name RETURNING id::text`, user).Scan(&uid)
		if err != nil {
			return err
		}
		err = tx.QueryRow(ctx, `INSERT INTO memberships(tenant_id,user_id,role) VALUES($1,$2,$3)
			ON CONFLICT(tenant_id,user_id) DO UPDATE SET role=memberships.role RETURNING role`, tid, uid, role).Scan(&actual)
		if err != nil {
			return err
		}
		if actual != role {
			return errors.New("requested role differs from existing membership")
		}
		return tx.QueryRow(ctx, "INSERT INTO api_tokens(tenant_id,user_id,digest) VALUES($1,$2,$3) RETURNING id::text", tid, uid, digest[:]).Scan(&id)
	})
	if err != nil {
		return "", "", err
	}
	return token, id, nil
}

func (db DB) Revoke(ctx context.Context, id string) error {
	if !domain.ValidID(id) {
		return errors.New("invalid token id")
	}
	tag, err := db.Pool.Exec(ctx, "UPDATE api_tokens SET revoked_at=COALESCE(revoked_at,now()) WHERE id=$1", id)
	if err == nil && tag.RowsAffected() == 0 {
		return domain.ErrMissing
	}
	return err
}
