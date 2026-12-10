"""Unit tests for reactive and predictive autoscaling decisions."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "workers"))

from stratos_worker.autoscale import AutoscalePolicy, MetricSample, evaluate_scaling, predict_rps


class AutoscalingTests(unittest.TestCase):
    def test_predictive_scales_earlier_than_reactive_on_burst_ramp(self):
        samples = [
            MetricSample(0, 20, 12),
            MetricSample(5, 35, 14),
            MetricSample(10, 60, 18),
            MetricSample(15, 95, 22),
        ]
        reactive = AutoscalePolicy(True, "reactive", 1, 10, 50, 100, 10)
        predictive = AutoscalePolicy(True, "predictive", 1, 10, 50, 100, 10)
        r_dec = evaluate_scaling(reactive, 2, samples, last_scaled_at=0, now=15)
        p_dec = evaluate_scaling(predictive, 2, samples, last_scaled_at=0, now=15)
        self.assertEqual(r_dec.target_replicas, 2)
        self.assertGreater(p_dec.predicted_rps, r_dec.observed_rps)
        self.assertGreater(p_dec.target_replicas, r_dec.target_replicas)

    def test_cooldown_bounds_and_error_budget_guard(self):
        policy = AutoscalePolicy(True, "reactive", 2, 6, 50, 100, 30)
        low = [MetricSample(0, 10, 10), MetricSample(10, 10, 10), MetricSample(20, 10, 10)]
        # Held by cooldown
        held = evaluate_scaling(policy, 4, low, last_scaled_at=10, now=20)
        self.assertFalse(held.changed)
        self.assertEqual(held.target_replicas, 4)
        # Blocked by SLO error-budget burn even after cooldown
        guarded = evaluate_scaling(policy, 4, low, last_scaled_at=0, now=40, budget_exhausted=True)
        self.assertFalse(guarded.changed)
        self.assertIn("error-budget", guarded.reason)
        # Allowed after cooldown when budget healthy, clamped by step=1 and min=2
        down = evaluate_scaling(policy, 4, low, last_scaled_at=0, now=40, budget_exhausted=False)
        self.assertTrue(down.changed)
        self.assertEqual(down.target_replicas, 3)

    def test_max_replicas_and_disabled_clamping(self):
        policy = AutoscalePolicy(False, "predictive", 2, 5, 50, 100, 10)
        dec = evaluate_scaling(policy, 1, [MetricSample(0, 500, 300)], last_scaled_at=None, now=10)
        self.assertEqual(dec.target_replicas, 2)
        enabled = AutoscalePolicy(True, "predictive", 2, 5, 50, 100, 10)
        capped = evaluate_scaling(enabled, 3, [MetricSample(0, 1000, 500)], last_scaled_at=None, now=10)
        self.assertEqual(capped.target_replicas, 5)
        self.assertGreaterEqual(predict_rps([10, 20, 30]), 30)


if __name__ == "__main__":
    unittest.main()
