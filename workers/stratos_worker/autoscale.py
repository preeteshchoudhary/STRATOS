"""Reactive and predictive autoscaling controller with bounds, cooldown, and SLO error-budget guard."""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class AutoscalePolicy:
    enabled: bool
    mode: str  # "reactive" | "predictive"
    min_replicas: int
    max_replicas: int
    target_rps_per_replica: float
    target_p95_latency_ms: float
    cooldown_seconds: int
    scale_up_step: int = 4
    scale_down_step: int = 1

    def __post_init__(self):
        if self.mode not in {"reactive", "predictive"}:
            raise ValueError("autoscale mode must be reactive or predictive")
        if not 1 <= self.min_replicas <= self.max_replicas <= 20:
            raise ValueError("replica bounds must satisfy 1 <= min <= max <= 20")
        if self.target_rps_per_replica <= 0 or self.target_p95_latency_ms <= 0:
            raise ValueError("autoscale targets must be positive")
        if self.cooldown_seconds < 0:
            raise ValueError("cooldown cannot be negative")


@dataclass(frozen=True)
class MetricSample:
    timestamp: float
    rps: float
    p95_latency_ms: float
    error_rate: float = 0.0
    cpu_utilization: float = 0.0


@dataclass(frozen=True)
class ScaleDecision:
    target_replicas: int
    changed: bool
    observed_rps: float
    predicted_rps: float
    reason: str


def predict_rps(series, alpha=0.45, beta=0.35, horizon=2):
    """Holt's linear trend double exponential smoothing for short-horizon RPS forecasting."""
    if not series:
        return 0.0
    if len(series) == 1:
        return max(0.0, float(series[0]))
    level = float(series[0])
    trend = float(series[1]) - float(series[0])
    for value in series[1:]:
        val = float(value)
        next_level = alpha * val + (1.0 - alpha) * (level + trend)
        next_trend = beta * (next_level - level) + (1.0 - beta) * trend
        level, trend = next_level, next_trend
    forecast = level + horizon * max(0.0, trend)
    return max(0.0, forecast)


def evaluate_scaling(policy, current_replicas, samples, last_scaled_at, now, *, budget_exhausted=False):
    if not policy.enabled or not samples:
        latest_rps = float(samples[-1].rps) if samples else 0.0
        clamped = max(policy.min_replicas, min(policy.max_replicas, current_replicas))
        return ScaleDecision(clamped, clamped != current_replicas, latest_rps, latest_rps,
                             "autoscaling disabled; bounds applied" if clamped != current_replicas else "autoscaling disabled")

    latest = samples[-1]
    observed_rps = max(0.0, float(latest.rps))
    predicted = predict_rps([s.rps for s in samples[-8:]]) if policy.mode == "predictive" else observed_rps
    signal_rps = max(observed_rps, predicted) if policy.mode == "predictive" else observed_rps

    rps_replicas = math.ceil(signal_rps / policy.target_rps_per_replica) if signal_rps > 0 else policy.min_replicas
    latency_ratio = max(0.0, float(latest.p95_latency_ms)) / policy.target_p95_latency_ms
    cpu_ratio = max(0.0, float(latest.cpu_utilization)) / 0.75
    pressure = max(latency_ratio, cpu_ratio)
    pressure_replicas = policy.min_replicas
    if pressure > 1.15:
        pressure_replicas = math.ceil(current_replicas * min(pressure, 2.0))
    elif pressure > 0.70:
        pressure_replicas = current_replicas

    desired = max(rps_replicas, pressure_replicas)
    desired = max(policy.min_replicas, min(policy.max_replicas, desired))

    if desired > current_replicas:
        if last_scaled_at is not None and (now - last_scaled_at) < policy.cooldown_seconds:
            return ScaleDecision(current_replicas, False, observed_rps, predicted, "scale-up held by cooldown")
        stepped = min(desired, current_replicas + policy.scale_up_step, policy.max_replicas)
        return ScaleDecision(stepped, stepped != current_replicas, observed_rps, predicted,
                             f"{policy.mode} scale-up: signal={signal_rps:.1f} rps, latency={latest.p95_latency_ms:.1f}ms")

    if desired < current_replicas:
        if budget_exhausted:
            return ScaleDecision(current_replicas, False, observed_rps, predicted, "scale-down blocked by SLO error-budget burn")
        if last_scaled_at is not None and (now - last_scaled_at) < policy.cooldown_seconds:
            return ScaleDecision(current_replicas, False, observed_rps, predicted, "scale-down held by cooldown")
        # Require hysteresis below 70% of target capacity across recent samples before scaling down.
        recent_max_rps = max(float(s.rps) for s in samples[-3:])
        effective_load = max(recent_max_rps, predicted if policy.mode == "predictive" else recent_max_rps)
        if effective_load > 0.70 * current_replicas * policy.target_rps_per_replica or pressure > 0.70:
            return ScaleDecision(current_replicas, False, observed_rps, predicted, "held by hysteresis band")
        stepped = max(desired, current_replicas - policy.scale_down_step, policy.min_replicas)
        return ScaleDecision(stepped, stepped != current_replicas, observed_rps, predicted,
                             f"{policy.mode} scale-down: load={effective_load:.1f} rps")

    return ScaleDecision(current_replicas, False, observed_rps, predicted, "within target band")
