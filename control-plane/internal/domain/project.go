package domain

import (
	"errors"
	"regexp"
	"time"
)

var (
	ErrMissing = errors.New("resource not found")
	ErrConflict = errors.New("slug already exists")
	ErrStale = errors.New("resource version changed")
	slug = regexp.MustCompile(`^[a-z][a-z0-9]*(-[a-z0-9]+)*$`)
	identifier = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

func ValidID(s string) bool { return identifier.MatchString(s) }
func ValidSlug(s string) bool { return len(s) <= 63 && slug.MatchString(s) }

type Spec struct {
	Replicas int `json:"replicas"`
	CPUMillis int `json:"cpu_millis"`
	MemoryMiB int `json:"memory_mib"`
}

func (s Spec) Valid() bool {
	return s.Replicas >= 1 && s.Replicas <= 20 &&
		s.CPUMillis >= 10 && s.CPUMillis <= 8000 &&
		s.MemoryMiB >= 16 && s.MemoryMiB <= 16384
}

type Principal struct {
	TenantID string
	UserID string
	Role string
}

type Project struct {
	ID string `json:"id"`
	Slug string `json:"slug"`
	Spec Spec `json:"spec"`
	Desired int64 `json:"desired_generation"`
	Observed int64 `json:"observed_generation"`
	Version int64 `json:"resource_version"`
	State string `json:"state"`
	Created time.Time `json:"created_at"`
	Updated time.Time `json:"updated_at"`
	Reconciled *time.Time `json:"last_reconciled_at"`
}
