package migrations

import (
	"context"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

//go:embed *.sql
var files embed.FS

func Apply(ctx context.Context, pool *pgxpool.Pool) error {
	return pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, "SELECT pg_advisory_xact_lock(716604091)"); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `CREATE TABLE IF NOT EXISTS schema_migrations
			(name text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())`); err != nil {
			return err
		}
		names, err := fs.Glob(files, "*.sql")
		if err != nil {
			return err
		}
		var recorded int
		if err := tx.QueryRow(ctx, "SELECT count(*) FROM schema_migrations").Scan(&recorded); err != nil {
			return err
		}
		if recorded > len(names) {
			return errors.New("database schema is newer than the binary")
		}
		for i, name := range names {
			data, err := files.ReadFile(name)
			if err != nil {
				return err
			}
			hash := sha256.Sum256(data)
			checksum := hex.EncodeToString(hash[:])
			var applied string
			err = tx.QueryRow(ctx, "SELECT checksum FROM schema_migrations WHERE name=$1", name).Scan(&applied)
			switch {
			case errors.Is(err, pgx.ErrNoRows):
				if i < recorded {
					return fmt.Errorf("unexpected migration history at %s", name)
				}
				if _, err := tx.Exec(ctx, string(data)); err != nil {
					return fmt.Errorf("%s: %w", name, err)
				}
				_, err = tx.Exec(ctx, "INSERT INTO schema_migrations(name,checksum) VALUES($1,$2)", name, checksum)
				if err != nil {
					return err
				}
			case err != nil:
				return err
			case applied != checksum:
				return fmt.Errorf("migration checksum mismatch: %s", name)
			}
		}
		return nil
	})
}
