package domain

import (
	"strings"
	"testing"
)

func TestTransitionBoundaries(t *testing.T) {
	tests := []struct { from, to string; allowed bool }{
		{"RECEIVED", "QUEUED", true}, {"STARTING", "ACTIVE", false}, 
		{"VERIFYING", "READY", true}, {"READY", "CANARY", true}, 
		{"CANARY", "ROLLING_BACK", true}, {"ROLLING_BACK", "ROLLED_BACK", true}, 
		{"FAILED", "BUILDING", false}, {"ACTIVE", "BUILDING", false}, 
		{"", "ACTIVE", false}, {"READY", "garbage", false}, 
	}
	for _, test := range tests {
		if AllowsTransition(test.from, test.to) != test.allowed {
			t.Errorf("%s -> %s", test.from, test.to)
		}
	}
}

func TestSpecAndSlug(t *testing.T) {
	for _, s := range []Spec{{1, 10, 16}, {20, 8000, 16384}} {
		if !s.Valid() {
			t.Fatal(s)
		}
	}
	for _, s := range []Spec{{0, 10, 16}, {21, 10, 16}, {1, 9, 16}, {1, 8001, 16}, {1, 10, 15}, {1, 10, 16385}} {
		if s.Valid() {
			t.Fatal(s)
		}
	}
	for _, s := range []string{"a", "app-1", "my-service"} {
		if !ValidSlug(s) {
			t.Fatal(s)
		}
	}
	for _, s := range []string{"", "1app", "-app", "App", "app-", "my--service", "a/b"} {
		if ValidSlug(s) {
			t.Fatal(s)
		}
	}
}

func TestIdentifiersCommitsReposAndPolicies(t *testing.T) {
	if !ValidID("12345678-1234-1234-1234-123456789abc") {
		t.Fatal("valid uuid rejected")
	}
	for _, bad := range []string{"", "bad", "12345678-1234-1234-1234-123456789ABC"} {
		if ValidID(bad) {
			t.Fatalf("invalid uuid accepted: %q", bad)
		}
	}

	if !ValidCommit(strings.Repeat("a0", 20)) {
		t.Fatal("valid commit rejected")
	}
	for _, bad := range []string{"", strings.Repeat("a", 39), strings.Repeat("A", 40), strings.Repeat("g", 40)} {
		if ValidCommit(bad) {
			t.Fatalf("invalid commit accepted: %q", bad)
		}
	}

	for _, okRepo := range []string{"org/app", "a1/repo_name-1.0"} {
		if !ValidRepository(okRepo) {
			t.Fatalf("valid repository rejected: %q", okRepo)
		}
	}
	for _, badRepo := range []string{"", "noslash", "-org/app", "org/", "https://github.com/org/app"} {
		if ValidRepository(badRepo) {
			t.Fatalf("invalid repository accepted: %q", badRepo)
		}
	}

	if !(RollingPolicy{MaxSurge: 1, MaxUnavailable: 0, MinReadySeconds: 2, TimeoutSeconds: 60, DrainGraceSeconds: 5}).Valid() {
		t.Fatal("valid rolling policy rejected")
	}
	for _, bad := range []RollingPolicy{
		{MaxSurge: 0, MaxUnavailable: 0, TimeoutSeconds: 60},
		{MaxSurge: 1, TimeoutSeconds: 9},
		{MaxSurge: 1, TimeoutSeconds: 60, MinReadySeconds: 60},
		{MaxSurge: 1, TimeoutSeconds: 60, DrainGraceSeconds: 60},
		{MaxSurge: 21, TimeoutSeconds: 60},
	} {
		if bad.Valid() {
			t.Fatalf("invalid rolling policy accepted: %+v", bad)
		}
	}

	if !(CanaryPolicy{BaselineWeight: 90, CandidateWeight: 10, SampleSize: 10, MaxErrorRate: 0.05}).Valid() {
		t.Fatal("valid canary policy rejected")
	}
	for _, bad := range []CanaryPolicy{
		{BaselineWeight: 100, CandidateWeight: 0, SampleSize: 10, MaxErrorRate: 0.05},
		{BaselineWeight: 80, CandidateWeight: 10, SampleSize: 10, MaxErrorRate: 0.05},
		{BaselineWeight: 90, CandidateWeight: 10, SampleSize: 0, MaxErrorRate: 0.05},
		{BaselineWeight: 90, CandidateWeight: 10, SampleSize: 10, MaxErrorRate: 1.5},
	} {
		if bad.Valid() {
			t.Fatalf("invalid canary policy accepted: %+v", bad)
		}
	}

	if !(AutoscalePolicy{Mode: "predictive", MinReplicas: 1, MaxReplicas: 10, TargetRPS: 50, TargetP95Ms: 100, CooldownSeconds: 30}).Valid() {
		t.Fatal("valid autoscale policy rejected")
	}
	for _, bad := range []AutoscalePolicy{
		{Mode: "manual", MinReplicas: 1, MaxReplicas: 5, TargetRPS: 50, TargetP95Ms: 100},
		{Mode: "reactive", MinReplicas: 3, MaxReplicas: 2, TargetRPS: 50, TargetP95Ms: 100},
		{Mode: "reactive", MinReplicas: 1, MaxReplicas: 21, TargetRPS: 50, TargetP95Ms: 100},
		{Mode: "reactive", MinReplicas: 1, MaxReplicas: 5, TargetRPS: 0, TargetP95Ms: 100},
		{Mode: "reactive", MinReplicas: 1, MaxReplicas: 5, TargetRPS: 50, TargetP95Ms: 100, CooldownSeconds: 3601},
	} {
		if bad.Valid() {
			t.Fatalf("invalid autoscale policy accepted: %+v", bad)
		}
	}

	if !ValidEnvKey("API_KEY_1") || ValidEnvKey("lower") || ValidEnvKey("1KEY") {
		t.Fatal("env key validation mismatch")
	}
	if !ValidEnvValue("ok-value") || ValidEnvValue("a\nb") || ValidEnvValue("a\rb") || ValidEnvValue("a\x00b") || ValidEnvValue(strings.Repeat("x", 4097)) {
		t.Fatal("env value validation mismatch")
	}
	if ErrInvalid.Error() == "" {
		t.Fatal("ErrInvalid message should not be empty")
	}
}
