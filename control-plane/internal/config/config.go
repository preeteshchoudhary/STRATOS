package config

import (
	"context"
	"errors"
	"net"
	"os"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

func Address() (string, error) {
	addr := os.Getenv("STRATOS_LISTEN")
	if addr == "" {
		addr = "127.0.0.1:8080"
	}
	if _, _, err := net.SplitHostPort(addr); err != nil {
		return "", errors.New("invalid STRATOS_LISTEN")
	}
	return addr, nil
}

// PGHOST, PGPORT, PGDATABASE, PGUSER and PGSSLMODE follow libpq conventions.
func Connect(ctx context.Context) (*pgxpool.Pool, error) {
	if os.Getenv("PGHOST") == "" || os.Getenv("PGDATABASE") == "" || os.Getenv("PGUSER") == "" {
		return nil, errors.New("PGHOST, PGDATABASE and PGUSER are required")
	}
	cfg, err := pgxpool.ParseConfig("")
	if err != nil {
		return nil, errors.New("invalid PostgreSQL configuration")
	}
	path := os.Getenv("STRATOS_DB_PASSWORD_FILE")
	if path != "" {
		password, err := os.ReadFile(path)
		if err != nil {
			return nil, errors.New("database password file unavailable")
		}
		cfg.ConnConfig.Password = strings.TrimRight(string(password), "\r\n")
	}
	if cfg.ConnConfig.Password == "" {
		return nil, errors.New("empty database password")
	}
	cfg.MaxConns = 12
	cfg.ConnConfig.ConnectTimeout = 4 * time.Second
	cfg.ConnConfig.RuntimeParams["statement_timeout"] = "8000"
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	if err := pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, errors.New("PostgreSQL unavailable")
	}
	return pool, nil
}
