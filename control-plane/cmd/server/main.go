package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"stratos.local/control-plane/internal/api"
	"stratos.local/control-plane/internal/config"
	"stratos.local/control-plane/internal/domain"
	"stratos.local/control-plane/internal/store"
	"stratos.local/control-plane/migrations"
)

func run(ctx context.Context, args []string) error {
	if len(args) == 1 && args[0] == "probe" {
		addr, err := config.Address()
		if err != nil {
			return err
		}
		host, port, _ := net.SplitHostPort(addr)
		if host == "" || host == "0.0.0.0" || host == "::" {
			host = "127.0.0.1"
		}
		client := http.Client{Timeout: 2 * time.Second}
		resp, err := client.Get("http://" + net.JoinHostPort(host, port) + "/readyz")
		if err != nil {
			return err
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusNoContent {
			return errors.New("API unavailable")
		}
		return nil
	}
	startup, cancel := context.WithTimeout(ctx, 30 * time.Second)
	defer cancel()
	pool, err := config.Connect(startup)
	if err != nil {
		return err
	}
	defer pool.Close()
	db := store.DB{Pool: pool}
	switch {
	case len(args) == 1 && args[0] == "migrate":
		return migrations.Apply(startup, pool)
	case len(args) == 5 && args[0] == "approve-source":
		return db.ApproveSource(startup,args[1],args[2],args[3],args[4])
	case len(args) == 3 && args[0] == "rollback-route":
		if !domain.ValidID(args[1]) || !domain.ValidID(args[2]) {
			return errors.New("rollback-route requires project and expected active deployment UUIDs")
		}
		var target *string
		if err := pool.QueryRow(startup, "SELECT request_private_route_rollback($1,$2)::text", args[1], args[2]).Scan(&target); err != nil {
			return err
		}
		if target == nil {
			return errors.New("no retained release available for the expected active deployment")
		}
		fmt.Println(*target)
		return nil
	case len(args) == 4 && args[0] == "issue-token":
		token, id, err := db.Issue(startup, args[1], args[2], args[3])
		if err != nil {
			return err
		}
		fmt.Fprintln(os.Stderr, "token ID", id)
		fmt.Println(token)
		return nil
	case len(args) == 2 && args[0] == "revoke-token":
		return db.Revoke(startup, args[1])
	case len(args) == 3 && args[0] == "drain-node":
		if !domain.ValidID(args[1]) || (args[2] != "true" && args[2] != "false") {
			return errors.New("drain-node requires NODE_UUID true|false")
		}
		return db.SetNodeDrain(startup, args[1], args[2] == "true")
	case len(args) == 3 && args[0] == "enable-node":
		if !domain.ValidID(args[1]) || (args[2] != "true" && args[2] != "false") {
			return errors.New("enable-node requires NODE_UUID true|false")
		}
		return db.SetNodeEnabled(startup, args[1], args[2] == "true")
	case len(args) == 3 && args[0] == "relocate-route":
		if !domain.ValidID(args[1]) || !domain.ValidID(args[2]) {
			return errors.New("relocate-route requires PROJECT_UUID NEW_NODE_UUID")
		}
		target, err := db.RelocateRoute(startup, args[1], args[2])
		if err != nil {
			return err
		}
		fmt.Println(target)
		return nil
	case len(args) == 1 && args[0] == "serve":
		var login string
		if err := pool.QueryRow(startup, "SELECT current_user").Scan(&login); err != nil {
			return err
		}
		if login != "stratos_app" {
			return errors.New("API requires the restricted stratos_app login")
		}
		if err := db.Ready(startup); err != nil {
			return err
		}
		addr, err := config.Address()
		if err != nil {
			return err
		}
		srv := &http.Server{Addr: addr, Handler: api.New(db), ReadHeaderTimeout: 3 * time.Second, 
			ReadTimeout: 8 * time.Second, WriteTimeout: 10 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 16384}
		fail := make(chan error, 1)
		go func() { fail <- srv.ListenAndServe() }()
		slog.Info("starting foundation API", "address", addr)
		select {
		case err := <-fail:
			return err
		case <-ctx.Done():
			drain, done := context.WithTimeout(context.Background(), 10 * time.Second)
			defer done()
			return srv.Shutdown(drain)
		}
	default:
		return errors.New("expected serve, migrate, issue-token TENANT USER ROLE, revoke-token ID, approve-source TENANT PROJECT REPOSITORY COMMIT, rollback-route PROJECT ACTIVE, drain-node NODE BOOL, enable-node NODE BOOL, relocate-route PROJECT NODE or probe")
	}
}

func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stderr, nil)))
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	if err := run(ctx, os.Args[1:]); err != nil {
		slog.Error("command failed", "error", err)
		os.Exit(1)
	}
}
