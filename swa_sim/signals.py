"""Comparative on-chain weight signals, Virtual Burn Sink normalization, and Gate-Safe scheduling.

Implements 6 candidate weight-signal mechanisms for RFP 5 (Automatic New Streams in the SWA):
  1. bittensor_price_ema        — Pre-Nov-2025 Bittensor dTAO subnet token price EMA (naive norm)
  2. bittensor_taoflow_unfloored — Post-Nov-2025 Bittensor Taoflow unfloored net-flow EMA
  3. taoflow_zero_floored       — Zero-floored net-flow EMA (clamped at 0, naive norm)
  4. fee_burn_only              — Raw protocol fee burn EMA (naive norm)
  5. twal_bond_only             — Time-weighted active FIL lock only (naive norm)
  6. bb_twl_proposed            — Burn-Bounded Time-Weighted Lock (BB-TWL) + HHI diversity +
                                  Virtual Burn Sink (K_burn = gamma * R_avail) +
                                  Protected w2 Gate-Headroom Reservation + Per-Stream Cap +
                                  Rate-Limited Linear Ramp WeightRecord
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Dict, List, Optional, Tuple

from .f02_engine import (
    DENOM,
    GATE_STEPS,
    W2_STEP,
    WeightRecord,
)

# Default proposed BB-TWL safety rails (all verifiable against FIP-0118 §2.4 & §3.1)
REBALANCE_PERIOD_EPOCHS: int = 40_320     # 14 days (2 * SWA_TIMELOCK_MAINNET)
MIN_LIFETIME_EPOCHS: int = 80_640         # 28 days (4 * SWA_TIMELOCK_MAINNET)
DEFAULT_W_MAX: int = 10 * 10**16          # 10% per automatic stream cap
DEFAULT_DELTA_W_MAX: int = 25 * 10**15    # 2.5pp max weight change per rebalance
DEFAULT_ALPHA: float = 0.65               # Weight exponent on irreversible burn anchor
DEFAULT_LOCK_CAP_MULT: float = 2.0        # M: lock-equivalent cap relative to burn (M^(1-alpha) = 1.2746)
DEFAULT_GAMMA_BURN_SINK: float = 1.50     # K_burn = gamma * R_avail => wash ROI <= 1.2746 / 1.50 = 0.8497 < 1.0
DEFAULT_LOCK_REF_RATE: float = 0.01       # 1% per 14d reference capital conversion rate
DEFAULT_EMA_LAMBDA: float = 0.25          # Smoothing factor per rebalance
DEFAULT_EVICTION_MARGIN: float = 1.50     # Challenger must beat weakest stream score by >= 1.5x
DEFAULT_REG_BURN_FIL: float = 500.0       # Non-refundable registration burn to f099
DEFAULT_SLOT_BOND_FIL: float = 2_500.0    # Refundable anti-Sybil bond in isolated AutoStreamVault


@dataclass
class StreamTelemetry:
    """Observed per-rebalance on-chain telemetry for one automatic stream."""

    stream_id: int
    fee_burn_fil: float                  # Verified FIL irreversibly burned to f099 this window
    twal_fil: float                      # Time-weighted active locked FIL (>=14d unbonding)
    net_lock_flow_fil: float             # Net lock inflows minus outflows this window (Taoflow)
    token_price_ema_fil: float           # Synthetic AMM/pool price signal (dTAO pre-Nov-2025)
    payer_shares: List[float] = field(default_factory=lambda: [1.0])  # Fraction of activity per unique payer
    created_epoch: int = 0
    zero_activity_windows: int = 0


@dataclass
class SignalState:
    """Rolling EMA state carried across rebalance windows per stream."""

    ema_burn: Dict[int, float] = field(default_factory=dict)
    ema_net_flow: Dict[int, float] = field(default_factory=dict)
    ema_price: Dict[int, float] = field(default_factory=dict)
    prev_weights: Dict[int, int] = field(default_factory=dict)  # fixed-point 1e18


def compute_hhi_diversity(payer_shares: List[float], target_effective_payers: float = 10.0) -> float:
    """Compute diversity multiplier D_i in [0.25, 1.0] from payer concentration HHI = sum(p_k^2).

    1 unique payer  => HHI = 1.0 => N_eff = 1.0 => D_i = 0.25 (heavy single-actor wash penalty)
    10 equal payers => HHI = 0.1 => N_eff = 10  => D_i = 1.00 (full organic diversity credit)
    """
    if not payer_shares:
        return 0.25
    total = sum(max(0.0, p) for p in payer_shares)
    if total <= 0.0:
        return 0.25
    normed = [max(0.0, p) / total for p in payer_shares if p > 0.0]
    hhi = sum(p * p for p in normed)
    n_eff = 1.0 / max(hhi, 1e-12)
    progress = min(1.0, max(0.0, n_eff - 1.0) / max(1.0, target_effective_payers - 1.0))
    return 0.25 + 0.75 * math.sqrt(progress)


def compute_protected_headroom(
    w1_weight: int,
    w2_weight: int,
    gate_steps_completed: int,
    reserve_next_gate: bool = True,
) -> int:
    """Compute exact 1e18 available headroom for automatic streams.

    CRITICAL FIP-0118 §3.1.1 PROTECTION:
    If reserve_next_gate=True and gate_steps_completed < GATE_STEPS (8), reserves one W2_STEP (5pp)
    above w2_weight so permissionless QuarterlyGateCheck() NEVER reverts due to auto-stream
    headroom collision on f02's queue-time schedule check.
    """
    w2_reserved = w2_weight
    if reserve_next_gate and gate_steps_completed < GATE_STEPS:
        w2_reserved = min(DENOM - w1_weight, w2_weight + W2_STEP)
    return max(0, DENOM - w1_weight - w2_reserved)


def compute_signal_scores(
    mechanism: str,
    telemetry: List[StreamTelemetry],
    state: SignalState,
    ema_lambda: float = DEFAULT_EMA_LAMBDA,
    alpha: float = DEFAULT_ALPHA,
    lock_cap_mult: float = DEFAULT_LOCK_CAP_MULT,
    lock_ref_rate: float = DEFAULT_LOCK_REF_RATE,
) -> Dict[int, float]:
    """Update rolling EMAs and compute raw non-negative stream scores for any of the 6 mechanisms."""
    scores: Dict[int, float] = {}

    for t in telemetry:
        sid = t.stream_id
        # Update EMAs
        prev_b = state.ema_burn.get(sid, t.fee_burn_fil)
        ema_b = (1.0 - ema_lambda) * prev_b + ema_lambda * max(0.0, t.fee_burn_fil)
        state.ema_burn[sid] = ema_b

        prev_f = state.ema_net_flow.get(sid, t.net_lock_flow_fil)
        ema_f = (1.0 - ema_lambda) * prev_f + ema_lambda * t.net_lock_flow_fil
        state.ema_net_flow[sid] = ema_f

        prev_p = state.ema_price.get(sid, t.token_price_ema_fil)
        ema_p = (1.0 - ema_lambda) * prev_p + ema_lambda * max(0.0, t.token_price_ema_fil)
        state.ema_price[sid] = ema_p

        if mechanism == "bittensor_price_ema":
            scores[sid] = max(0.0, ema_p)
        elif mechanism == "bittensor_taoflow_unfloored":
            # Exact Taoflow post-Nov-2025 pathology: negative EMA emits 0 AND persists negative
            # inside state.ema_net_flow, trapping the subnet until future inflows overcome the debt.
            scores[sid] = max(0.0, ema_f)
        elif mechanism == "taoflow_zero_floored":
            # Floor state at 0 each window so one whale exit cannot accumulate negative EMA debt.
            floored = max(0.0, ema_f)
            state.ema_net_flow[sid] = floored
            scores[sid] = floored
        elif mechanism == "fee_burn_only":
            scores[sid] = max(0.0, ema_b)
        elif mechanism == "twal_bond_only":
            scores[sid] = max(0.0, t.twal_fil)
        elif mechanism == "bb_twl_proposed":
            # Burn-Bounded Time-Weighted Lock (BB-TWL):
            #   L_bounded = min(M * ema_b, twal * r_ref)
            #   S_i = (ema_b^alpha) * (L_bounded^(1-alpha)) * D_i(HHI)
            # Upper bound: S_i <= M^(1-alpha) * ema_b * D_i(HHI), INDEPENDENT of attacker capital cost!
            if ema_b <= 0.0:
                scores[sid] = 0.0
            else:
                l_equiv = max(0.0, t.twal_fil * lock_ref_rate)
                # Ensure zero-lock organic burn still scores via a small base floor (0.15 * ema_b)
                # while capped above at lock_cap_mult * ema_b so infinite free capital is strictly bounded.
                l_bounded = min(lock_cap_mult * ema_b, max(0.15 * ema_b, l_equiv))
                diversity = compute_hhi_diversity(t.payer_shares)
                scores[sid] = (ema_b**alpha) * (l_bounded ** (1.0 - alpha)) * diversity
        else:
            raise ValueError(f"Unknown weight signal mechanism: {mechanism}")

    return scores


def normalize_weights_fixed(
    mechanism: str,
    scores: Dict[int, float],
    headroom_fp: int,
    window_total_reward_fil: float,
    state: SignalState,
    w_max_fp: int = DEFAULT_W_MAX,
    delta_w_max_fp: int = DEFAULT_DELTA_W_MAX,
    gamma_burn_sink: float = DEFAULT_GAMMA_BURN_SINK,
) -> Dict[int, int]:
    """Convert raw scores into exact 1e18 fixed-point weights guaranteed to satisfy sum <= headroom_fp.

    For `bb_twl_proposed`:
      - Applies Virtual Burn Sink K_burn = gamma * R_avail (in FIL) so unused headroom naturally
        burns to f099 and no single stream or wash attacker can ever achieve ROI >= 1.0.
      - Enforces per-stream cap w_max_fp and per-rebalance rate limit |w_new - w_prev| <= delta_w_max_fp.
    For baseline mechanisms (`bittensor_*`, `fee_burn_only`, `twal_bond_only`):
      - Uses standard proportional normalization over headroom (exposing single-stream 100% capture
        and uncapped jump vulnerabilities).
    """
    if headroom_fp <= 0 or not scores:
        return {sid: 0 for sid in scores}

    total_score = sum(max(0.0, s) for s in scores.values())
    if total_score <= 0.0:
        return {sid: 0 for sid in scores}

    r_avail_fil = window_total_reward_fil * (headroom_fp / DENOM)
    weights: Dict[int, int] = {}

    if mechanism == "bb_twl_proposed":
        k_burn = max(1e-9, gamma_burn_sink * r_avail_fil)
        denom_score = k_burn + total_score
        for sid, sc in sorted(scores.items()):
            raw_frac = (headroom_fp * max(0.0, sc)) / denom_score
            target_fp = int(math.floor(raw_frac))
            target_fp = min(target_fp, w_max_fp)
            # Rate limit against previous weight
            prev = state.prev_weights.get(sid, 0)
            if target_fp > prev + delta_w_max_fp:
                target_fp = prev + delta_w_max_fp
            elif target_fp < prev - delta_w_max_fp:
                target_fp = max(0, prev - delta_w_max_fp)
            weights[sid] = target_fp
    else:
        for sid, sc in sorted(scores.items()):
            raw_frac = (headroom_fp * max(0.0, sc)) / total_score
            weights[sid] = int(math.floor(raw_frac))

    # Strict safety invariant: scale down proportionally if rounding or rate-limit lags ever push sum > headroom_fp
    total_w = sum(weights.values())
    if total_w > headroom_fp:
        scaled: Dict[int, int] = {}
        for sid, w in weights.items():
            scaled[sid] = (w * headroom_fp) // total_w
        weights = scaled

    assert sum(weights.values()) <= headroom_fp, "Normalized weights must never exceed headroom_fp"
    for sid, w in weights.items():
        state.prev_weights[sid] = w
    return weights


def build_ramp_weight_record(
    current_weight: int,
    target_weight: int,
    effective_epoch: int,
    ramp_epochs: int = REBALANCE_PERIOD_EPOCHS,
) -> WeightRecord:
    """Build a FIP-0118 §2.4.1 clamped-linear WeightRecord transitioning smoothly over ramp_epochs.

    Exact integer slope avoids float rounding errors; clamp bounds guarantee the weight settles
    at exact `target_weight` without overshooting `floor` or `cap`.
    """
    if target_weight == current_weight or ramp_epochs <= 0:
        return WeightRecord(
            v_start=target_weight,
            slope=0,
            t_start=effective_epoch,
            floor=target_weight,
            cap=target_weight,
        )
    diff = target_weight - current_weight
    # Truncate toward zero for conservative slope; ensure non-zero slope if diff != 0
    if diff > 0:
        slope = max(1, diff // ramp_epochs)
        return WeightRecord(
            v_start=current_weight,
            slope=slope,
            t_start=effective_epoch,
            floor=current_weight,
            cap=target_weight,
        )
    slope = -max(1, (-diff) // ramp_epochs)
    return WeightRecord(
        v_start=current_weight,
        slope=slope,
        t_start=effective_epoch,
        floor=target_weight,
        cap=current_weight,
    )


def theoretical_wash_roi_upper_bound(
    alpha: float = DEFAULT_ALPHA,
    lock_cap_mult: float = DEFAULT_LOCK_CAP_MULT,
    gamma_burn_sink: float = DEFAULT_GAMMA_BURN_SINK,
    diversity: float = 1.0,
) -> float:
    """Closed-form upper bound on BB-TWL self-dealing ROI, valid even at 0% attacker cost of capital.

    Proof:
      S_i <= M^(1-alpha) * B_eff * D_i
      Reward_i = R_avail * S_i / (gamma * R_avail + sum_j S_j)
               <= (R_avail / (gamma * R_avail)) * M^(1-alpha) * B_eff * D_i
               = (M^(1-alpha) * D_i / gamma) * B_eff
      => ROI = Reward_i / B_eff <= (M^(1-alpha) * D_i) / gamma.
    """
    return ((lock_cap_mult ** (1.0 - alpha)) * diversity) / gamma_burn_sink
