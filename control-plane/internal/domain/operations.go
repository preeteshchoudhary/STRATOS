package domain

import (
	"regexp"
	"strings"
	"time"
)

var (
	envKeyPattern = regexp.MustCompile(`^[A-Z][A-Z0-9_]{0,63}$`)
	ErrInvalid    = errorString("invalid input")
)

type errorString string

func (e errorString) Error() string { return string(e) }

func ValidEnvKey(k string) bool { return envKeyPattern.MatchString(k) }

func ValidEnvValue(v string) bool {
	return len(v) <= 4096 && !strings.ContainsAny(v, "\r\n\x00")
}

type NodeSummary struct {
	ID                string     `json:"id"`
	CPUMillis         int        `json:"cpu_millis"`
	MemoryMiB         int        `json:"memory_mib"`
	ObservedCPUMillis *int       `json:"observed_cpu_millis"`
	ObservedMemoryMiB *int       `json:"observed_memory_mib"`
	ReservedCPUMillis int64      `json:"reserved_cpu_millis"`
	ReservedMemoryMiB int64      `json:"reserved_memory_mib"`
	Enabled           bool       `json:"enabled"`
	Draining          bool       `json:"draining"`
	RollingReady      bool       `json:"rolling_ready"`
	LastHeartbeatAt   *time.Time `json:"last_heartbeat_at"`
	HeartbeatFresh    bool       `json:"heartbeat_fresh"`
}

type EndpointPort struct {
	Port int `json:"port"`
}

type ProjectTopology struct {
	ProjectID            string         `json:"project_id"`
	Hostname             *string        `json:"hostname"`
	NodeID               *string        `json:"node_id"`
	ActiveDeploymentID   *string        `json:"active_deployment_id"`
	PreviousDeploymentID *string        `json:"previous_deployment_id"`
	HeadDeploymentID     *string        `json:"head_deployment_id"`
	HeadState            *string        `json:"head_state"`
	ActiveEndpoints      []EndpointPort `json:"active_endpoints"`
	HeadEndpoints        []EndpointPort `json:"head_endpoints"`
	ReservedNodeID       *string        `json:"reserved_node_id"`
}

type AutoscalePolicy struct {
	ProjectID       string    `json:"project_id"`
	Enabled         bool      `json:"enabled"`
	Mode            string    `json:"mode"`
	MinReplicas     int       `json:"min_replicas"`
	MaxReplicas     int       `json:"max_replicas"`
	TargetRPS       float64   `json:"target_rps"`
	TargetP95Ms     float64   `json:"target_p95_ms"`
	CooldownSeconds int       `json:"cooldown_seconds"`
	UpdatedAt       time.Time `json:"updated_at"`
}

func (p AutoscalePolicy) Valid() bool {
	return (p.Mode == "reactive" || p.Mode == "predictive") &&
		p.MinReplicas >= 1 && p.MaxReplicas >= p.MinReplicas && p.MaxReplicas <= 20 &&
		p.TargetRPS > 0 && p.TargetRPS <= 100000 &&
		p.TargetP95Ms > 0 && p.TargetP95Ms <= 60000 &&
		p.CooldownSeconds >= 0 && p.CooldownSeconds <= 3600
}

type AutoscaleDecision struct {
	ID               int64     `json:"id"`
	Mode             string    `json:"mode"`
	PreviousReplicas int       `json:"previous_replicas"`
	TargetReplicas   int       `json:"target_replicas"`
	ObservedRPS      float64   `json:"observed_rps"`
	PredictedRPS     float64   `json:"predicted_rps"`
	P95LatencyMs     float64   `json:"p95_latency_ms"`
	Reason           string    `json:"reason"`
	DecidedAt        time.Time `json:"decided_at"`
}

type SLOBudget struct {
	TargetAvailability   float64   `json:"target_availability"`
	TotalRequests        int64     `json:"total_requests"`
	FailedRequests       int64     `json:"failed_requests"`
	BudgetRemainingRatio float64   `json:"budget_remaining_ratio"`
	UpdatedAt            time.Time `json:"updated_at"`
}

type AutoscaleStatus struct {
	Policy    AutoscalePolicy     `json:"policy"`
	Budget    SLOBudget           `json:"slo_budget"`
	Decisions []AutoscaleDecision `json:"decisions"`
}

type AutoscaleEvaluateRequest struct {
	RPSHistory   []float64 `json:"rps_history"`
	P95LatencyMs float64   `json:"p95_latency_ms"`
	Requests     int64     `json:"requests"`
	Errors       int64     `json:"errors"`
}

type EnvVar struct {
	Key       string    `json:"key"`
	Value     string    `json:"value"`
	IsSecret  bool      `json:"is_secret"`
	Version   int       `json:"version"`
	UpdatedAt time.Time `json:"updated_at"`
}

type EnvVarWrite struct {
	Key      string `json:"key"`
	Value    string `json:"value"`
	IsSecret bool   `json:"is_secret"`
}

type ScanFinding struct {
	ID               string    `json:"id"`
	Scanner          string    `json:"scanner"`
	Status           string    `json:"status"`
	HighCount        int       `json:"high_count"`
	CriticalCount    int       `json:"critical_count"`
	SecretCount      int       `json:"secret_count"`
	SBOMPackageCount int       `json:"sbom_package_count"`
	Summary          string    `json:"summary"`
	RecordedAt       time.Time `json:"recorded_at"`
}

type DeploymentProvenance struct {
	DeploymentID     string        `json:"deployment_id"`
	ImageRef         *string       `json:"image_ref"`
	Commit           string        `json:"commit"`
	ContextSHA256    string        `json:"context_sha256,omitempty"`
	DockerfileSHA256 string        `json:"dockerfile_sha256,omitempty"`
	SBOMSHA256       string        `json:"sbom_sha256,omitempty"`
	SBOMFormat       string        `json:"sbom_format,omitempty"`
	SBOMPackages     int           `json:"sbom_packages"`
	Findings         []ScanFinding `json:"findings"`
}

type TraceSpan struct {
	ID           int64          `json:"id"`
	ProjectID    *string        `json:"project_id,omitempty"`
	DeploymentID *string        `json:"deployment_id,omitempty"`
	TraceID      string         `json:"trace_id"`
	SpanName     string         `json:"span_name"`
	Status       string         `json:"status"`
	DurationMs   int            `json:"duration_ms"`
	Attributes   map[string]any `json:"attributes"`
	RecordedAt   time.Time      `json:"recorded_at"`
}

type OverviewSummary struct {
	ProjectCount     int   `json:"project_count"`
	ActiveDeployments int  `json:"active_deployments"`
	ReadyDeployments int   `json:"ready_deployments"`
	FailedDeployments int  `json:"failed_deployments"`
	OpenIncidents    int   `json:"open_incidents"`
	HealthyNodes     int   `json:"healthy_nodes"`
	TotalNodes       int   `json:"total_nodes"`
}
