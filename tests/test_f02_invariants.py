"""Exhaustive tests for FIP-0118 §2.4 f02 L1 invariants, breakpoints, queue, tombstones & burn conservation."""

import unittest

from swa_sim.f02_engine import (
    ACTIVATION_EPOCH_MAINNET,
    CONSENSUS_STREAM_ID,
    DENOM,
    EPOCHS_PER_QUARTER,
    ExplicitDistribution,
    F02Engine,
    F02ValidationError,
    MAINNET_RAMP_SLOPE,
    MAX_RECIPIENTS,
    MAX_STREAMS,
    MAX_TOMBSTONE_ROWS,
    PendingWriteOp,
    SERVICE_STREAM_ID,
    SWA_TIMELOCK_MAINNET,
    Stream,
    W1_FLOOR,
    W1_START,
    W2_BASE,
    W2_STEP,
    WeightRecord,
    validate_schedule_from,
)


class TestF02Invariants(unittest.TestCase):
    def _base_engine(self, epoch: int) -> F02Engine:
        return F02Engine(
            current_epoch=epoch,
            streams=[
                Stream(
                    CONSENSUS_STREAM_ID,
                    WeightRecord(W1_START, -MAINNET_RAMP_SLOPE, ACTIVATION_EPOCH_MAINNET, W1_FLOOR, W1_START),
                    None,
                ),
                Stream(
                    SERVICE_STREAM_ID,
                    WeightRecord(W2_BASE, 0, ACTIVATION_EPOCH_MAINNET + EPOCHS_PER_QUARTER, W2_BASE, W2_BASE),
                    ExplicitDistribution(writer="f03835939", shares={"f03825491": DENOM}),
                ),
            ],
        )

    def test_breakpoint_validator_catches_mid_ramp_overshoot_that_endpoints_miss(self) -> None:
        """Two ramping streams can sum <= 1.0 at t=0 AND t=1000 yet exceed 1.0 at t=500!"""
        # Stream A rises fast: 0.40 -> 0.70 over [0, 500], then flat at 0.70
        a = WeightRecord(v_start=40 * 10**16, slope=6 * 10**14, t_start=0, floor=40 * 10**16, cap=70 * 10**16)
        # Stream B falls slowly: 0.60 -> 0.30 over [0, 1000]
        b = WeightRecord(v_start=60 * 10**16, slope=-3 * 10**14, t_start=0, floor=30 * 10**16, cap=60 * 10**16)

        # Endpoint check passes at both t=0 (1.00) and t=1000 (1.00), yet t=500 sums to 1.15!
        self.assertEqual(a.compute_weight(0) + b.compute_weight(0), DENOM)
        self.assertEqual(a.compute_weight(1000) + b.compute_weight(1000), DENOM)
        self.assertEqual(a.compute_weight(500) + b.compute_weight(500), 115 * 10**16)

        with self.assertRaises(F02ValidationError):
            validate_schedule_from([a, b], start_epoch=0)

    def test_max_streams_8_enforced_and_6_auto_slots_usable(self) -> None:
        t0 = ACTIVATION_EPOCH_MAINNET + 4 * EPOCHS_PER_QUARTER  # Q5: w1=0.75, w2=0.10 => 0.15 headroom
        eng = self._base_engine(t0)
        eff = t0 + SWA_TIMELOCK_MAINNET

        for sid in range(3, MAX_STREAMS + 1):  # ids 3..8 (6 auto streams)
            eng.register_stream(
                sid,
                WeightRecord(0, 0, eff, 0, 0),
                activation_epoch=eff,
                writer=f"f0800{sid}",
                shares={f"f0900{sid}": DENOM},
            )
        # 9th stream must fail MAX_STREAMS=8 at queue-time projection!
        with self.assertRaises(F02ValidationError):
            eng.register_stream(
                9,
                WeightRecord(0, 0, eff, 0, 0),
                activation_epoch=eff,
                writer="f08009",
                shares={"f09009": DENOM},
            )

        eng.epoch = eff
        eng.apply_due_writes()
        self.assertEqual(len(eng.streams), MAX_STREAMS)

    def test_timelock_single_slot_and_step_weight_uncancellable(self) -> None:
        t0 = ACTIVATION_EPOCH_MAINNET + 4 * EPOCHS_PER_QUARTER
        eng = self._base_engine(t0)

        # Reject activation_epoch below current + SWA_TIMELOCK
        with self.assertRaises(F02ValidationError):
            eng.register_stream(3, WeightRecord(0, 0, t0 + 100, 0, 0), activation_epoch=t0 + 100)

        # Queue SetWeightRecords -> second SetWeightRecords into occupied slot must reject!
        eng.register_stream(
            3, WeightRecord(0, 0, t0 + SWA_TIMELOCK_MAINNET, 0, 0), activation_epoch=t0 + SWA_TIMELOCK_MAINNET
        )
        eng.epoch += SWA_TIMELOCK_MAINNET
        eng.apply_due_writes()

        w_auto = WeightRecord(5 * 10**16, 0, eng.epoch + SWA_TIMELOCK_MAINNET, 5 * 10**16, 5 * 10**16)
        eng.set_weight_records([(3, w_auto)], step_gate=False)
        with self.assertRaises(F02ValidationError):
            eng.set_weight_records([(3, w_auto)], step_gate=False)

        # Governance can cancel SetWeightRecords inside 7d objection window
        self.assertTrue(eng.cancel_pending(None, PendingWriteOp.SET_WEIGHT_RECORDS))

        # StepWeightRecords (QuarterlyGateCheck) is strictly UNCANCELLABLE (§2.4.7)
        w2_step = WeightRecord(W2_BASE + W2_STEP, 0, eng.epoch, W2_BASE + W2_STEP, W2_BASE + W2_STEP)
        eng.set_weight_records([(SERVICE_STREAM_ID, w2_step)], step_gate=True)
        with self.assertRaises(F02ValidationError):
            eng.cancel_pending(None, PendingWriteOp.STEP_WEIGHT_RECORDS)

    def test_exact_attofil_burn_conservation_under_awards_and_folds(self) -> None:
        t0 = ACTIVATION_EPOCH_MAINNET + 5 * EPOCHS_PER_QUARTER  # w1=0.70, w2=0.10 => 0.20 burn
        eng = self._base_engine(t0)
        br = 19_529_271_657_446_505_173  # Odd prime-like attoFIL block reward
        res = eng.award_block_reward(br)
        self.assertFalse(res.no_award)
        self.assertEqual(res.miner_reward + sum(res.explicit_accrued.values()) + res.burn_amount, br)
        # Ensure non-zero burn residual (~20% of BR)
        self.assertGreater(res.burn_amount, (19 * br) // 100)

    def test_tombstone_cap_256_blocks_and_claim_unblocks(self) -> None:
        t0 = ACTIVATION_EPOCH_MAINNET + 4 * EPOCHS_PER_QUARTER
        eng = self._base_engine(t0)
        eff = t0 + SWA_TIMELOCK_MAINNET
        wallet_map = {}
        for sid in range(3, 8):
            wallets = [f"f0{sid * 1000 + i}" for i in range(MAX_RECIPIENTS)]
            wallet_map[sid] = wallets
            sh = DENOM // MAX_RECIPIENTS
            shares = {w: sh for w in wallets}
            shares[wallets[0]] += DENOM - sum(shares.values())
            eng.register_stream(
                sid,
                WeightRecord(10**16, 0, eff, 10**16, 10**16),
                activation_epoch=eff,
                writer=f"f077{sid}",
                shares=shares,
            )
        eng.epoch = eff
        eng.award_block_reward(10 * DENOM)

        for sid in range(3, 7):  # 4 * 64 = 256 tombstone rows
            eng.remove_stream(sid)
        eng.epoch += SWA_TIMELOCK_MAINNET
        eng.apply_due_writes()
        self.assertEqual(eng._tombstone_rows_used(), MAX_TOMBSTONE_ROWS)

        # 5th removal MUST fail until tombstones are drained
        with self.assertRaises(F02ValidationError):
            eng.remove_stream(7)

        # Permissionless Claim() drains stream 3's 64 tombstone rows -> stream 7 eviction succeeds!
        payouts = eng.claim(3, wallet_map[3])
        self.assertTrue(all(p > 0 for p in payouts))
        self.assertNotIn(3, eng.tombstones)
        eng.remove_stream(7)
        eng.epoch += SWA_TIMELOCK_MAINNET
        eng.apply_due_writes()
        self.assertNotIn(7, eng.streams)


if __name__ == "__main__":
    unittest.main()
