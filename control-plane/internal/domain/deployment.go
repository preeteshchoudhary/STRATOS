package domain

import (
	"errors"
	"regexp"
	"time"
)

var (
	ErrQuota = errors.New("tenant deployment queue is full")
	ErrUnapproved = errors.New("commit is not approved for project")
	ErrKeyReuse = errors.New("request key belongs to another deployment request")
	ErrRollingUnavailable = errors.New("rolling deployment unavailable for this project")
	ErrRollingInProgress = errors.New("a rolling deployment already owns this project")
	commitPattern = regexp.MustCompile(`^[0-9a-f]{40}$`)
	repositoryPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$`)
)

func ValidCommit(value string) bool { return commitPattern.MatchString(value) }
func ValidRepository(value string) bool { return repositoryPattern.MatchString(value) }

type RollingPolicy struct {
	MaxSurge          int `json:"max_surge"`
	MaxUnavailable    int `json:"max_unavailable"`
	MinReadySeconds   int `json:"min_ready_seconds"`
	TimeoutSeconds    int `json:"timeout_seconds"`
	DrainGraceSeconds int `json:"drain_grace_seconds"`
}

type CanaryPolicy struct {
	BaselineWeight int `json:"baseline_weight"`
	CandidateWeight int `json:"candidate_weight"`
	SampleSize int `json:"sample_size"`
	MaxErrorRate float64 `json:"max_error_rate"`
}

func (p CanaryPolicy) Valid() bool {
	return p.BaselineWeight > 0 && p.CandidateWeight > 0 &&
		p.BaselineWeight+p.CandidateWeight == 100 &&
		p.SampleSize >= 1 && p.SampleSize <= 10000 &&
		p.MaxErrorRate >= 0 && p.MaxErrorRate <= 1
}

func (p RollingPolicy) Valid() bool {
	return p.MaxSurge >= 0 && p.MaxSurge <= 20 &&
		p.MaxUnavailable >= 0 && p.MaxUnavailable < 20 &&
		p.MaxSurge+p.MaxUnavailable > 0 &&
		p.TimeoutSeconds >= 10 && p.TimeoutSeconds <= 1800 &&
		p.MinReadySeconds >= 0 && p.MinReadySeconds < p.TimeoutSeconds &&
		p.DrainGraceSeconds >= 0 && p.DrainGraceSeconds < p.TimeoutSeconds
}

type Deployment struct {
	ID string `json:"id"`
	ProjectID string `json:"project_id"`
	Repository string `json:"repository"`
	Commit string `json:"commit"`
	SpecVersion int64 `json:"spec_version"`
	State string `json:"state"`
	Image *string `json:"image"`
	Rolling *RollingPolicy `json:"rolling,omitempty"`
	Canary *CanaryPolicy `json:"canary,omitempty"`
	Created time.Time `json:"created_at"`
}

type DeploymentEvent struct {
	Sequence int64 `json:"sequence"`
	State string `json:"state"`
	Reason string `json:"reason"`
	Created time.Time `json:"created_at"`
}

type DeploymentIncident struct {
	ID         string     `json:"id"`
	Deployment string     `json:"deployment_id"`
	Category   string     `json:"category"`
	Status     string     `json:"status"`
	Summary    string     `json:"summary"`
	OpenedAt   time.Time  `json:"opened_at"`
	ResolvedAt *time.Time `json:"resolved_at"`
}
