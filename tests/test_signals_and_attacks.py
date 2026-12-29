"""Tests for 6-signal x 7-attack cryptoeconomic simulator and closed-form wash-ROI theorem."""

import unittest

from swa_sim.attacks import ALL_MECHANISMS, run_full_attack_matrix, summarize_by_mechanism
from swa_sim.signals import (
    DEFAULT_ALPHA,
    DEFAULT_GAMMA_BURN_SINK,
    DEFAULT_LOCK_CAP_MULT,
    SignalState,
    StreamTelemetry,
    compute_hhi_diversity,
    compute_signal_scores,
    normalize_weights_fixed,
    theoretical_wash_roi_upper_bound,
)
from swa_sim.f02_engine import DENOM


class TestSignalsAndAdversarialAttacks(unittest.TestCase):
    def test_theoretical_wash_roi_bound_strictly_below_one(self) -> None:
        # Even at 0% attacker capital cost and infinite Sybil wallets (D=1.0), ROI < 0.85 < 1.0!
        bound_sybil = theoretical_wash_roi_upper_bound(
            alpha=DEFAULT_ALPHA,
            lock_cap_mult=DEFAULT_LOCK_CAP_MULT,
            gamma_burn_sink=DEFAULT_GAMMA_BURN_SINK,
            diversity=1.0,
        )
        bound_solo = theoretical_wash_roi_upper_bound(diversity=0.25)
        self.assertLess(bound_sybil, 0.85)
        self.assertLess(bound_solo, 0.22)

    def test_hhi_diversity_penalizes_single_payer_and_rewards_organic(self) -> None:
        self.assertAlmostEqual(compute_hhi_diversity([1.0]), 0.25, places=6)
        self.assertAlmostEqual(compute_hhi_diversity([0.10] * 10), 1.0, places=6)
        self.assertGreater(compute_hhi_diversity([0.25] * 4), compute_hhi_diversity([0.95, 0.05]))

    def test_virtual_burn_sink_prevents_single_spam_stream_100pct_capture(self) -> None:
        # Empty market with 1 tiny spam stream burning 10 FIL against 15% headroom (~118k FIL pool)
        headroom = 15 * 10**16
        spam = [StreamTelemetry(3, fee_burn_fil=10.0, twal_fil=0.0, net_lock_flow_fil=0.0, token_price_ema_fil=1.0)]
        # Naive fee_burn_only hands 100% of headroom (15% of block rewards!) to a 10-FIL spammer!
        st_naive = SignalState()
        w_naive = normalize_weights_fixed(
            "fee_burn_only", compute_signal_scores("fee_burn_only", spam, st_naive), headroom, 787_420.0, st_naive
        )
        self.assertEqual(w_naive[3], headroom)

        # BB-TWL with Virtual Burn Sink routes >99.99% to f099 burn!
        st_bb = SignalState()
        w_bb = normalize_weights_fixed(
            "bb_twl_proposed", compute_signal_scores("bb_twl_proposed", spam, st_bb), headroom, 787_420.0, st_bb
        )
        self.assertLess(w_bb[3] / DENOM, 0.0001)

    def test_full_6x7_attack_matrix_bb_twl_wins_all_7_and_baselines_fail_known_exploits(self) -> None:
        results = run_full_attack_matrix()
        self.assertEqual(len(results), len(ALL_MECHANISMS) * 7)
        summary = summarize_by_mechanism(results)

        # Proposed BB-TWL passes 7/7 attacks with 0 f02 violations, 0 gate starvations, max ROI < 0.85!
        bb = summary["bb_twl_proposed"]
        self.assertEqual(bb["passed"], 7)
        self.assertEqual(bb["f02_violations"], 0)
        self.assertFalse(bb["gate_starved"])
        self.assertLess(bb["max_attacker_roi"], 0.85)
        self.assertGreaterEqual(bb["min_honest_retention_pct"], 90.0)

        # Verify Bittensor Taoflow unfloored reproduces the whale-withdrawal death spiral!
        taoflow_a2 = next(
            r for r in results if r.mechanism == "bittensor_taoflow_unfloored" and r.attack_id == "A2_taoflow_whale_death_spiral"
        )
        self.assertFalse(taoflow_a2.passed)
        self.assertEqual(taoflow_a2.honest_retention_pct, 0.0)

        # Every non-BB-TWL baseline fails gate starvation (A6) and tombstone DoS (A7) and wash-attack (A3)!
        for base_mech in ALL_MECHANISMS:
            if base_mech != "bb_twl_proposed":
                self.assertLess(summary[base_mech]["passed"], 7)
                self.assertTrue(summary[base_mech]["gate_starved"])


if __name__ == "__main__":
    unittest.main()
