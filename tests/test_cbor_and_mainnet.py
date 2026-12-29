"""Tests verifying exact mainnet f02 StreamsRoot CBOR decoding and Q1-Q12 headroom math."""

import unittest

from swa_sim.cbor_decoder import decode_streams_state
from swa_sim.f02_engine import (
    ACTIVATION_EPOCH_MAINNET,
    DENOM,
    EPOCHS_PER_QUARTER,
    MAINNET_RAMP_SLOPE,
    SWA_TIMELOCK_MAINNET,
)
from swa_sim.mainnet_probe import analyze_snapshot_and_headroom, load_snapshot


class TestMainnetCBORAndHeadroom(unittest.TestCase):
    def setUp(self) -> None:
        self.snap = load_snapshot()

    def test_decode_live_mainnet_streams_root_exact_bytes(self) -> None:
        raw = bytes.fromhex(self.snap["streams_root_cbor_hex"])
        decoded = decode_streams_state(raw)
        self.assertEqual(decoded.raw_bytes_consumed, 138)
        self.assertEqual(len(decoded.streams), 2)
        self.assertEqual(len(decoded.tombstones), 0)
        self.assertEqual(len(decoded.pending_writes_queue), 0)

        s1, s2 = decoded.streams
        self.assertEqual(s1.stream_id, 1)
        self.assertIsNone(s1.distribution)
        self.assertEqual(s1.weight.v_start, 95 * 10**16)
        self.assertEqual(s1.weight.slope, -MAINNET_RAMP_SLOPE)
        self.assertEqual(s1.weight.t_start, ACTIVATION_EPOCH_MAINNET)
        self.assertEqual(s1.weight.floor, 50 * 10**16)
        self.assertEqual(s1.weight.cap, 95 * 10**16)

        self.assertEqual(s2.stream_id, 2)
        self.assertIsNotNone(s2.distribution)
        assert s2.distribution is not None
        self.assertEqual(s2.distribution.writer, "f03835939")
        self.assertEqual(s2.distribution.shares, [("f03825491", DENOM)])
        self.assertEqual(s2.weight.v_start, 5 * 10**16)
        self.assertEqual(s2.weight.slope, MAINNET_RAMP_SLOPE)
        self.assertEqual(s2.weight.cap, 10 * 10**16)

    def test_q1_bootstrap_zero_headroom_and_q2_to_q10_ramp(self) -> None:
        report = analyze_snapshot_and_headroom(self.snap)
        self.assertEqual(report["swa_actor_id"], "f03835943")
        self.assertEqual(report["swa_timelock_epochs"], SWA_TIMELOCK_MAINNET)
        self.assertAlmostEqual(report["w1_now_pct"] + report["w2_now_pct"], 100.0, places=5)
        self.assertEqual(report["w0_burn_now_pct"], 0.0)
        self.assertEqual(report["q2_start_epoch"], ACTIVATION_EPOCH_MAINNET + EPOCHS_PER_QUARTER)
        self.assertGreater(report["epochs_until_q2_headroom"], 0)

        proj = {row["quarter"]: row for row in report["quarterly_projection"]}
        # Q1 and Q2 start: w1 + w2 == 100%, so headroom = 0%
        self.assertEqual(proj["Q1"]["raw_headroom_zero_gates_pct"], 0.0)
        self.assertEqual(proj["Q2"]["raw_headroom_zero_gates_pct"], 0.0)
        # Q3 start: w1=85%, w2=10% => 5% raw headroom, 0% gate-safe (reserved for Q2->Q3 +5pp gate!)
        self.assertEqual(proj["Q3"]["w1_pct"], 85.0)
        self.assertEqual(proj["Q3"]["raw_headroom_zero_gates_pct"], 5.0)
        self.assertEqual(proj["Q3"]["gate_safe_auto_cap_zero_gates_pct"], 0.0)
        # Q10 start: w1 reaches exact 50% floor => 40% raw headroom, 35% gate-safe auto cap!
        self.assertEqual(proj["Q10"]["w1_pct"], 50.0)
        self.assertEqual(proj["Q10"]["raw_headroom_zero_gates_pct"], 40.0)
        self.assertEqual(proj["Q10"]["gate_safe_auto_cap_zero_gates_pct"], 35.0)


if __name__ == "__main__":
    unittest.main()
