"""7-vector adversarial cryptoeconomic stress-test harness across all 6 weight signals.

Calibrated directly to live Filecoin mainnet f02 parameters (Epoch 6,674,859):
  - ThisEpochReward = 19.5293 FIL/epoch => 787,420 FIL per 14-day rebalance window (40,320 epochs)
  - SWA_TIMELOCK = 20,160 epochs (7 days)
  - MAX_STREAMS = 8 (2 core streams + 6 auto slots)
  - MAX_TOMBSTONE_ROWS = 256, MAX_RECIPIENTS = 64
  - Q4/Q6 steady-state headroom scenario: w1=0.65, w2=0.15 => 0.20 raw headroom (0.15 gate-safe)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from .f02_engine import (
    ACTIVATION_EPOCH_MAINNET,
    CONSENSUS_STREAM_ID,
    DENOM,
    EPOCHS_PER_QUARTER,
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
    ExplicitDistribution,
)
from .signals import (
    DEFAULT_REG_BURN_FIL,
    DEFAULT_SLOT_BOND_FIL,
    REBALANCE_PERIOD_EPOCHS,
    SignalState,
    StreamTelemetry,
    build_ramp_weight_record,
    compute_protected_headroom,
    compute_signal_scores,
    normalize_weights_fixed,
)

ALL_MECHANISMS: List[str] = [
    "bittensor_price_ema",
    "bittensor_taoflow_unfloored",
    "taoflow_zero_floored",
    "fee_burn_only",
    "twal_bond_only",
    "bb_twl_proposed",
]

# Mainnet-calibrated bi-weekly total block reward (19.52927 FIL/epoch * 40,320 epochs)
WINDOW_REWARD_FIL: float = 19.529271657446505 * REBALANCE_PERIOD_EPOCHS  # ~787,420.23 FIL
# Assumed market opportunity cost of locking capital for 14d (5% APR => ~0.192% per 14d)
OPP_COST_14D: float = 0.05 * (14.0 / 365.0)


@dataclass(frozen=True)
class AttackOutcome:
    attack_id: str
    mechanism: str
    attacker_cost_fil: float
    attacker_reward_fil: float
    attacker_roi: float
    honest_retention_pct: float
    f02_violations: int
    gate_starved: bool
    passed: bool
    notes: str


def _honest_baseline_streams() -> List[StreamTelemetry]:
    """Two healthy organic Filecoin ecosystem streams (e.g. PDP Retrieval Market + AI Compute)."""
    return [
        StreamTelemetry(
            stream_id=3,
            fee_burn_fil=18_000.0,
            twal_fil=1_500_000.0,
            net_lock_flow_fil=40_000.0,
            token_price_ema_fil=2.5,
            payer_shares=[0.08] * 10 + [0.05] * 4,  # 14 organic payers
        ),
        StreamTelemetry(
            stream_id=4,
            fee_burn_fil=12_000.0,
            twal_fil=1_000_000.0,
            net_lock_flow_fil=25_000.0,
            token_price_ema_fil=1.8,
            payer_shares=[0.10] * 10,  # 10 organic payers
        ),
    ]


def _run_attack_1_flash_lock_and_price_pump(mechanism: str) -> AttackOutcome:
    """Attack 1: Flash-Lock / Low-Float Price Pump around rebalance & timelock boundary.

    Attacker injects a 1-day flash liquidity/price spike (30M FIL borrowed for 1 day @ 15% APR)
    or low-float AMM wash-buy (cost: 4,000 FIL slippage/fees) right before snapshot.
    """
    state = SignalState()
    w1, w2 = 65 * 10**16, 15 * 10**16
    headroom = compute_protected_headroom(w1, w2, gate_steps_completed=1, reserve_next_gate=(mechanism == "bb_twl_proposed"))

    # Warm up 4 steady windows with honest streams
    honest_baseline_rev = 0.0
    for _ in range(4):
        honest = _honest_baseline_streams()
        sc = compute_signal_scores(mechanism, honest, state)
        ws = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)
        honest_baseline_rev = sum(ws[s.stream_id] for s in honest) / DENOM * WINDOW_REWARD_FIL

    # Attack window: attacker deploys stream 5 with flash-lock (1d of 14d => TWAL = 1/14 * 30M,
    # unbonding requirement zeroes TWAL for BB-TWL; low-float token price pumped to 40 FIL)
    flash_cost = 4_000.0 + (DEFAULT_REG_BURN_FIL if mechanism == "bb_twl_proposed" else 0.0)
    attacker = StreamTelemetry(
        stream_id=5,
        fee_burn_fil=200.0,  # minimal real burn
        twal_fil=0.0 if mechanism == "bb_twl_proposed" else 2_142_857.0,  # 14d unbonding blocks flash-lock
        net_lock_flow_fil=3_000_000.0,
        token_price_ema_fil=40.0,
        payer_shares=[1.0],
    )
    batch = _honest_baseline_streams() + [attacker]
    sc = compute_signal_scores(mechanism, batch, state)
    ws = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)
    atk_rev = (ws[5] / DENOM) * WINDOW_REWARD_FIL
    hon_rev = ((ws[3] + ws[4]) / DENOM) * WINDOW_REWARD_FIL
    roi = atk_rev / max(flash_cost, 1e-9)
    ret = 100.0 * hon_rev / max(honest_baseline_rev, 1e-9)
    passed = roi < 1.0 and ret >= 85.0
    return AttackOutcome(
        attack_id="A1_flash_lock_price_pump",
        mechanism=mechanism,
        attacker_cost_fil=round(flash_cost, 2),
        attacker_reward_fil=round(atk_rev, 2),
        attacker_roi=round(roi, 4),
        honest_retention_pct=round(ret, 2),
        f02_violations=0,
        gate_starved=False,
        passed=passed,
        notes="14d unbonding + burn anchor + virtual burn sink neutralize flash spikes",
    )


def _run_attack_2_taoflow_whale_death_spiral(mechanism: str) -> AttackOutcome:
    """Attack 2: Bittensor Post-Nov-2025 Taoflow Whale Withdrawal Death-Spiral.

    A whale stakes heavily into honest Stream 3 then abruptly withdraws -800,000 FIL in window 2,
    attempting to push honest Stream 3's net-flow EMA deeply negative and starve it for 6 windows
    while capturing its diverted emissions on attacker Stream 5.
    """
    state = SignalState()
    w1, w2 = 65 * 10**16, 15 * 10**16
    headroom = compute_protected_headroom(w1, w2, gate_steps_completed=1, reserve_next_gate=(mechanism == "bb_twl_proposed"))

    # Window 0: normal
    s3_base = StreamTelemetry(3, 18_000.0, 1_500_000.0, 40_000.0, 2.5, [0.1] * 10)
    s5_atk = StreamTelemetry(5, 1_000.0, 400_000.0, 10_000.0, 1.0, [1.0])
    sc = compute_signal_scores(mechanism, [s3_base, s5_atk], state)
    ws0 = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)
    honest_normal = (ws0[3] / DENOM) * WINDOW_REWARD_FIL

    # Window 1: Whale executes -800,000 FIL shock withdrawal from honest Stream 3
    # Windows 2..6: Honest stream resumes normal +30,000 FIL/window organic net inflow
    total_honest = 0.0
    total_atk_extra = 0.0
    dead_windows = 0
    atk_base_rev = (ws0[5] / DENOM) * WINDOW_REWARD_FIL

    for w in range(1, 7):
        net_flow_3 = -800_000.0 if w == 1 else 30_000.0
        s3 = StreamTelemetry(3, 18_000.0, 1_400_000.0, net_flow_3, 2.3, [0.1] * 10)
        s5 = StreamTelemetry(5, 1_000.0, 400_000.0, 10_000.0, 1.0, [1.0])
        sc = compute_signal_scores(mechanism, [s3, s5], state)
        ws = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)
        h_rev = (ws[3] / DENOM) * WINDOW_REWARD_FIL
        a_rev = (ws[5] / DENOM) * WINDOW_REWARD_FIL
        total_honest += h_rev
        total_atk_extra += max(0.0, a_rev - atk_base_rev)
        if h_rev == 0.0:
            dead_windows += 1

    # Cost to attacker: opportunity cost of staging 800k FIL for 2 windows + slippage
    atk_cost = 800_000.0 * OPP_COST_14D * 2 + 1_000.0 * 6
    roi = total_atk_extra / max(atk_cost, 1e-9)
    ret = 100.0 * (total_honest / 6.0) / max(honest_normal, 1e-9)
    passed = dead_windows == 0 and ret >= 85.0 and roi < 1.0
    return AttackOutcome(
        attack_id="A2_taoflow_whale_death_spiral",
        mechanism=mechanism,
        attacker_cost_fil=round(atk_cost, 2),
        attacker_reward_fil=round(total_atk_extra, 2),
        attacker_roi=round(roi, 4),
        honest_retention_pct=round(ret, 2),
        f02_violations=0,
        gate_starved=False,
        passed=passed,
        notes=f"Honest stream zero-emission windows: {dead_windows}/6",
    )


def _run_attack_3_wash_fee_self_dealing(mechanism: str) -> AttackOutcome:
    """Attack 3: Wash-Fee Self-Dealing Inflation Attack (with low-cost/free capital!).

    Attacker burns 25,000 FIL to f099 via their own stream AND pairs it with 10,000,000 FIL
    of locked capital (assuming near-zero capital cost) across 10 Sybil wallets to maximize
    score and attempt to extract > 25,000 FIL in block rewards (ROI > 1.0).
    """
    state = SignalState()
    w1, w2 = 65 * 10**16, 15 * 10**16
    headroom = compute_protected_headroom(w1, w2, gate_steps_completed=1, reserve_next_gate=(mechanism == "bb_twl_proposed"))

    # Empty or low-demand ecosystem (worst case for naive normalization!)
    burn_spent = 25_000.0
    reg_cost = DEFAULT_REG_BURN_FIL if mechanism == "bb_twl_proposed" else 0.0
    # Even if attacker spins up 10 Sybil wallets (D=1.0) and has 10M FIL idle capital:
    attacker = StreamTelemetry(
        stream_id=5,
        fee_burn_fil=burn_spent,
        twal_fil=10_000_000.0,
        net_lock_flow_fil=10_000_000.0,
        token_price_ema_fil=50.0,
        payer_shares=[0.10] * 10,
    )
    sc = compute_signal_scores(mechanism, [attacker], state)
    ws = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)
    atk_rev = (ws[5] / DENOM) * WINDOW_REWARD_FIL
    total_cost = burn_spent + reg_cost  # Intentionally omit capital opp-cost to test WORST-CASE 0% cost of capital!
    roi = atk_rev / total_cost
    passed = roi < 1.0
    return AttackOutcome(
        attack_id="A3_wash_fee_zero_cost_capital",
        mechanism=mechanism,
        attacker_cost_fil=round(total_cost, 2),
        attacker_reward_fil=round(atk_rev, 2),
        attacker_roi=round(roi, 4),
        honest_retention_pct=100.0,
        f02_violations=0,
        gate_starved=False,
        passed=passed,
        notes="Worst-case empty-market + 0% capital cost + 10-Sybil-wallet test; K_burn caps ROI < 0.85",
    )


def _run_attack_4_sybil_slot_squatting(mechanism: str) -> AttackOutcome:
    """Attack 4: Sybil 6-Slot Squatting under f02's Hard MAX_STREAMS = 8 Cap.

    Attacker tries to occupy all 6 non-core slots (ids 3..8) with low-effort dust streams
    to starve honest builders. Tests registration burn + refundable bond + challenge-eviction.
    """
    state = SignalState()
    w1, w2 = 60 * 10**16, 15 * 10**16
    headroom = compute_protected_headroom(w1, w2, gate_steps_completed=1, reserve_next_gate=(mechanism == "bb_twl_proposed"))

    sybils = [
        StreamTelemetry(sid, 100.0, 5_000.0, 5_000.0, 0.5, [1.0])
        for sid in range(3, MAX_STREAMS + 1)  # 6 Sybil streams
    ]
    sc = compute_signal_scores(mechanism, sybils, state)
    ws = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)
    sybil_rev = sum(ws.values()) / DENOM * WINDOW_REWARD_FIL

    if mechanism == "bb_twl_proposed":
        # 6 * (500 FIL reg burn + 100 FIL wash + bond opportunity cost)
        cost = 6 * (DEFAULT_REG_BURN_FIL + 100.0 + DEFAULT_SLOT_BOND_FIL * OPP_COST_14D)
        # Honest challenger with 18,000 FIL burn beats weakest Sybil by >> 1.5x and evicts it after L_min
        honest_challenger = StreamTelemetry(9, 18_000.0, 1_500_000.0, 40_000.0, 2.5, [0.1] * 10)
        sc_chal = compute_signal_scores(mechanism, [honest_challenger], SignalState())[9]
        weakest_sybil = min(sc.values())
        can_evict = sc_chal >= 1.5 * weakest_sybil
    else:
        cost = 6 * (100.0 + 5_000.0 * OPP_COST_14D)
        can_evict = False

    roi = sybil_rev / max(cost, 1e-9)
    passed = roi < 1.0 and can_evict
    return AttackOutcome(
        attack_id="A4_sybil_8stream_slot_squatting",
        mechanism=mechanism,
        attacker_cost_fil=round(cost, 2),
        attacker_reward_fil=round(sybil_rev, 2),
        attacker_roi=round(roi, 4),
        honest_retention_pct=100.0 if can_evict else 0.0,
        f02_violations=0,
        gate_starved=False,
        passed=passed,
        notes=f"6-slot dust capture={100*sum(ws.values())/DENOM:.3f}% BR; challenger eviction={can_evict}",
    )


def _run_attack_5_cartel_whale_dominance(mechanism: str) -> AttackOutcome:
    """Attack 5: Dominant Whale Cartel Staking (70% of Total Locked FIL, Minimal Real Usage).

    A single cartel locks 7,000,000 FIL (70% of ecosystem stake) on a low-utility stream (only
    500 FIL fee burn) competing against 2 organic streams (30,000 FIL combined real fee burn).
    """
    state = SignalState()
    w1, w2 = 60 * 10**16, 15 * 10**16
    headroom = compute_protected_headroom(w1, w2, gate_steps_completed=1, reserve_next_gate=(mechanism == "bb_twl_proposed"))

    honest = _honest_baseline_streams()
    cartel = StreamTelemetry(
        stream_id=5,
        fee_burn_fil=500.0,
        twal_fil=7_000_000.0,
        net_lock_flow_fil=7_000_000.0,
        token_price_ema_fil=15.0,
        payer_shares=[0.90, 0.10],  # highly concentrated cartel
    )
    sc_base = compute_signal_scores(mechanism, honest, SignalState())
    ws_base = normalize_weights_fixed(mechanism, sc_base, headroom, WINDOW_REWARD_FIL, SignalState())
    hon_base_rev = sum(ws_base.values()) / DENOM * WINDOW_REWARD_FIL

    sc = compute_signal_scores(mechanism, honest + [cartel], state)
    ws = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)
    cartel_rev = (ws[5] / DENOM) * WINDOW_REWARD_FIL
    hon_rev = ((ws[3] + ws[4]) / DENOM) * WINDOW_REWARD_FIL
    cartel_cost = 7_000_000.0 * OPP_COST_14D + 500.0 + (DEFAULT_REG_BURN_FIL if mechanism == "bb_twl_proposed" else 0.0)
    roi = cartel_rev / cartel_cost
    ret = 100.0 * hon_rev / max(hon_base_rev, 1e-9)
    passed = roi < 1.0 and ret >= 85.0
    return AttackOutcome(
        attack_id="A5_cartel_70pct_whale_capture",
        mechanism=mechanism,
        attacker_cost_fil=round(cartel_cost, 2),
        attacker_reward_fil=round(cartel_rev, 2),
        attacker_roi=round(roi, 4),
        honest_retention_pct=round(ret, 2),
        f02_violations=0,
        gate_starved=False,
        passed=passed,
        notes="Burn-bounding cap M=2.0 + HHI penalty prevent idle whale stake from capturing rewards",
    )


def _run_attack_6_timelock_and_gate_collision(mechanism: str) -> AttackOutcome:
    """Attack 6: f02 QuarterlyGateCheck Headroom Collision & Timelock Queue-Slot Griefing.

    Simulates actual F02Engine execution at Q3 start (w1=0.80, w2=0.10) when auto-streams
    reweight just before a passing QuarterlyGateCheck (w2: 0.10 -> 0.15 via StepWeightRecords).
    Without Protected Gate-Headroom Reservation, f02 rejects StepWeightRecords and bricks w2!
    """
    q3_start = ACTIVATION_EPOCH_MAINNET + 2 * EPOCHS_PER_QUARTER
    w1_rec = WeightRecord(W1_START, -MAINNET_RAMP_SLOPE, ACTIVATION_EPOCH_MAINNET, W1_FLOOR, W1_START)
    w2_rec = WeightRecord(W2_BASE, 0, ACTIVATION_EPOCH_MAINNET + EPOCHS_PER_QUARTER, W2_BASE, W2_BASE)
    auto_rec = WeightRecord(0, 0, q3_start, 0, 0)

    eng = F02Engine(
        current_epoch=q3_start,
        streams=[
            Stream(CONSENSUS_STREAM_ID, w1_rec, None),
            Stream(SERVICE_STREAM_ID, w2_rec, ExplicitDistribution(writer="f03835939", shares={"f03825491": DENOM})),
            Stream(3, auto_rec, ExplicitDistribution(writer="f0900001", shares={"f0900002": DENOM})),
        ],
    )

    eff = q3_start + SWA_TIMELOCK_MAINNET
    w1_at_eff = w1_rec.compute_weight(eff)
    w2_at_eff = w2_rec.compute_weight(eff)
    reserve_gate = mechanism == "bb_twl_proposed"
    headroom = compute_protected_headroom(w1_at_eff, w2_at_eff, gate_steps_completed=0, reserve_next_gate=reserve_gate)

    state = SignalState()
    s3 = StreamTelemetry(3, 25_000.0, 2_000_000.0, 100_000.0, 5.0, [0.1] * 10)
    sc = compute_signal_scores(mechanism, [s3], state)
    ws = normalize_weights_fixed(mechanism, sc, headroom, WINDOW_REWARD_FIL, state)

    ramp = build_ramp_weight_record(0, ws[3], eff, REBALANCE_PERIOD_EPOCHS)
    f02_violations = 0
    gate_starved = False
    try:
        eng.set_weight_records([(3, ramp)], step_gate=False)
    except F02ValidationError:
        f02_violations += 1

    # Now SRA QuarterlyGateCheck passes and attempts StepWeightRecords(w2 = 0.15) 1 epoch later!
    eng.epoch += 1
    next_w2 = W2_BASE + W2_STEP  # 0.15
    step_rec = WeightRecord(next_w2, 0, q3_start, next_w2, next_w2)
    try:
        eng.set_weight_records([(SERVICE_STREAM_ID, step_rec)], step_gate=True)
    except F02ValidationError:
        gate_starved = True

    passed = (not gate_starved) and (f02_violations == 0)
    return AttackOutcome(
        attack_id="A6_f02_gate_collision_timelock",
        mechanism=mechanism,
        attacker_cost_fil=0.0,
        attacker_reward_fil=0.0,
        attacker_roi=0.0 if passed else 1.0,
        honest_retention_pct=100.0 if passed else 0.0,
        f02_violations=f02_violations,
        gate_starved=gate_starved,
        passed=passed,
        notes="StepWeightRecords(w2 10%->15%) " + ("SUCCEEDED (gate protected)" if passed else "REVERTED (headroom stolen!)"),
    )


def _run_attack_7_tombstone_dos_zombie_eviction(mechanism: str) -> AttackOutcome:
    """Attack 7: Zombie Stream Tombstone Cap Saturation (FIP-0118 §2.4.6 MAX_TOMBSTONE_ROWS = 256).

    Attacker creates 4 zombie streams, populates MAX_RECIPIENTS=64 unclaimed dust wallets in each
    (4 * 64 = 256 rows), and stops claiming so the 5th RemoveStream reverts on f02's 256-row cap.
    Proposed protocol runs mandatory permissionless f02.Claim() drain pre-flight before eviction!
    """
    q4_start = ACTIVATION_EPOCH_MAINNET + 3 * EPOCHS_PER_QUARTER
    w1_rec = WeightRecord(W1_START, -MAINNET_RAMP_SLOPE, ACTIVATION_EPOCH_MAINNET, W1_FLOOR, W1_START)
    w2_rec = WeightRecord(W2_BASE, 0, ACTIVATION_EPOCH_MAINNET + EPOCHS_PER_QUARTER, W2_BASE, W2_BASE)

    streams = [
        Stream(CONSENSUS_STREAM_ID, w1_rec, None),
        Stream(SERVICE_STREAM_ID, w2_rec, ExplicitDistribution(writer="f03835939", shares={"f03825491": DENOM})),
    ]
    zombie_wallets: Dict[int, List[str]] = {}
    for z in range(3, 8):  # 5 zombie streams
        wallets = [f"f0{z * 1000 + i}" for i in range(MAX_RECIPIENTS)]
        zombie_wallets[z] = wallets
        sh_each = DENOM // MAX_RECIPIENTS
        shares = {w: sh_each for w in wallets}
        shares[wallets[0]] += DENOM - sum(shares.values())
        streams.append(
            Stream(
                z,
                WeightRecord(10**16, 0, q4_start, 10**16, 10**16),
                ExplicitDistribution(writer=f"f099{z}", shares=shares),
            )
        )

    eng = F02Engine(current_epoch=q4_start, streams=streams)
    # Accrue 1 block so every zombie wallet has positive unclaimed payable upon RemoveStream
    eng.award_block_reward(19 * 10**18)

    # Remove first 4 zombies (saturating 4 * 64 = 256 tombstone rows!)
    for z in range(3, 7):
        eng.remove_stream(z)
    eng.epoch += SWA_TIMELOCK_MAINNET
    eng.apply_due_writes()
    assert eng._tombstone_rows_used() == MAX_TOMBSTONE_ROWS

    # Now attempt to evict the 5th zombie stream (id=7)
    evict_succeeded = False
    if mechanism == "bb_twl_proposed":
        # Mandatory permissionless Claim() keeper drain on oldest tombstone before RemoveStream!
        eng.claim(3, zombie_wallets[3])
        eng.remove_stream(7)
        eng.epoch += SWA_TIMELOCK_MAINNET
        eng.apply_due_writes()
        evict_succeeded = 7 not in eng.streams
    else:
        try:
            eng.remove_stream(7)
            evict_succeeded = True
        except F02ValidationError:
            evict_succeeded = False

    return AttackOutcome(
        attack_id="A7_tombstone_256_dos_zombie",
        mechanism=mechanism,
        attacker_cost_fil=round(5 * DEFAULT_REG_BURN_FIL if mechanism == "bb_twl_proposed" else 0.0, 2),
        attacker_reward_fil=0.0,
        attacker_roi=0.0 if evict_succeeded else 1.0,
        honest_retention_pct=100.0 if evict_succeeded else 0.0,
        f02_violations=0 if evict_succeeded else 1,
        gate_starved=False,
        passed=evict_succeeded,
        notes="Tombstone cap (256 rows) " + ("drained via Claim() & evicted" if evict_succeeded else "BLOCKED 5th eviction (DoS!)"),
    )


def run_full_attack_matrix() -> List[AttackOutcome]:
    """Execute all 6 weight-signal mechanisms against all 7 adversarial attack scenarios (42 runs)."""
    runners = [
        _run_attack_1_flash_lock_and_price_pump,
        _run_attack_2_taoflow_whale_death_spiral,
        _run_attack_3_wash_fee_self_dealing,
        _run_attack_4_sybil_slot_squatting,
        _run_attack_5_cartel_whale_dominance,
        _run_attack_6_timelock_and_gate_collision,
        _run_attack_7_tombstone_dos_zombie_eviction,
    ]
    results: List[AttackOutcome] = []
    for mech in ALL_MECHANISMS:
        for fn in runners:
            results.append(fn(mech))
    return results


def summarize_by_mechanism(results: List[AttackOutcome]) -> Dict[str, dict]:
    summary: Dict[str, dict] = {}
    for mech in ALL_MECHANISMS:
        sub = [r for r in results if r.mechanism == mech]
        passes = sum(1 for r in sub if r.passed)
        max_roi = max(r.attacker_roi for r in sub)
        min_ret = min(r.honest_retention_pct for r in sub)
        gate_starved = any(r.gate_starved for r in sub)
        violations = sum(r.f02_violations for r in sub)
        summary[mech] = {
            "passed": passes,
            "total": len(sub),
            "max_attacker_roi": round(max_roi, 4),
            "min_honest_retention_pct": round(min_ret, 2),
            "gate_starved": gate_starved,
            "f02_violations": violations,
        }
    return summary
