# Milestone-0 Protocol Specification: Automatic New Streams in the SWA (`f02`)

*Target RFP:* Filecoin PGF R&D — **RFP 5: Automatic New Streams in the SWA**  
*Status:* Milestone-0 Working Prototype & Formal Baseline (`v0.1.0`)  
*License:* Dual MIT / Apache-2.0  

---

## 1. Live Mainnet Grounding (Epoch `6,674,859`, Dec 29, 2026)

Direct RPC inspection of live Filecoin Mainnet `f02` (`StateReadState` + `ChainReadObj(StreamsRoot)`) confirms:

- **SWA Proxy (`f03835943` / `0x66C11A9F6dfEC3c1557958cF9f575a023EB01421`):** Deployed via nv29 (`FIP-0118`) as an ERC-7201 `UnanimousProxied` contract holding `0 FIL` (`SWA_TIMELOCK = 20,160` epochs = 7 days).
- **Live `StreamsRoot` (`bafy2bzaceaiuy3q26aqq7x3vganuzizjsarmvwarnefbhetiazr7ztmad4gki`, 138 bytes exact DAG-CBOR):**
  - **Stream 1 (Consensus, `IMPLICIT`):** `v_start = 0.95`, `slope = -190,132,864,846 / 1e18`, `t_start = 6,470,280`, `floor = 0.50`, `cap = 0.95`. At Epoch `6,674,859`: `w1 = 91.1103%`.
  - **Stream 2 (Service / SRA `f03835939`, `EXPLICIT`):** `v_start = 0.05`, `slope = +190,132,864,846 / 1e18`, `t_start = 6,470,280`, `floor = 0.05`, `cap = 0.10`. At Epoch `6,674,859`: `w2 = 8.8897%` (`276,934.11 FIL` accrued; `276,877.52 FIL` claimed).
  - **Unallocated Burn Residual (`w0`):** `0.0000%` during Q1 bootstrap (`992,434 attoFIL` rounding dust burned).
- **Imminent Q2 Headroom Opening:** At `Start(Q2) = 6,733,254` (**~20.3 days after Epoch `6,674,859`**), `w2` clamps at `10%` (`W2_BASE`) while `w1` continues ramping down by `-5pp/quarter` to `50%` (`Start(Q10) = 8,837,046`). Every missed or delayed SRA volume gate opens permanent burn headroom `w0(t) = 1 - w1(t) - w2(t)` scaling up to **40% of block rewards (~22,500 FIL/day at current issuance)**.

---

## 2. Four Hard `f02` L1 Constraints & Hidden Coupling Hazards

Any automatic SWA mechanism MUST satisfy all L1 invariants enforced in `FIP-0118 §2.4` and `StreamWeightActor.sol`:

1. **Exact Piecewise-Linear Sum Bound (`§2.4.8`):** `sum_i ComputeWeight(W_i, e) <= 10^18` for **every** integer epoch `e >= effective_epoch`. Checking only endpoints fails when ramping streams hit `floor`/`cap` at staggered intermediate epochs; validation MUST evaluate every finite kink (`t_start`, `floor`-hit, `cap`-hit, plus integer ceil/floor brackets) and terminal flat state.
2. **`QuarterlyGateCheck` Headroom Collision (`§3.1.1`):** `QuarterlyGateCheck()` queues `StepWeightRecords` on a fixed `+5pp` grid (`W2_BASE + steps * 0.05`). If automatic streams consume the full residual `1 - w1 - w2`, `f02` **rejects `StepWeightRecords`** and bricks `w2` progression. **Solution:** Protected Gate-Headroom Reservation: `H_avail(t) = max(0, 1 - w1(t) - min(1 - w1(t), w2(t) + 0.05))` whenever `steps < 8`.
3. **Single `SetWeightRecords` Queue Slot & `pendingWeightUntil` Blocking (`§2.4.7`, `StreamWeightActor.sol:77`):** `f02` allows only ONE pending `SetWeightRecords` write in flight across its 7-day (`20,160`-epoch) timelock, AND `StreamWeightActor` blocks `QuarterlyGateCheck` while `pendingWeightUntil` is active. High-frequency Bittensor-style per-block weight updates are impossible and create slot-griefing DoS. **Solution:** Discrete bi-weekly (`40,320`-epoch) permissionless batch crank (`crankAutoRebalance()`) that bundles all auto-stream ramps into a single `SetWeightRecords` call, guarded out of SRA post-verification windows.
4. **8-Stream Cap (`6` Auto Slots) & `MAX_TOMBSTONE_ROWS = 256` Eviction DoS (`§2.4.6`, `§2.4.9`):** Stream 1 (Consensus) and Stream 2 (SRA) occupy 2 of 8 slots, leaving **6 automatic slots**. Each pending `RemoveStream` reserves `max(64, |payable U shares|)` against the global 256-row tombstone cap. Four hostile zombie streams with 64 unclaimed dust recipients saturate all 256 rows and block further evictions. **Solution:** Mandatory permissionless `f02.Claim()` drain pre-flight before `evictAndReplaceAutoStream()` queues `RemoveStream`.

---

## 3. Weight Signal: Burn-Bounded Time-Weighted Lock (`BB-TWL`) + Virtual Burn Sink

### Why Bittensor `dTAO` and `Taoflow` Fail Directly on `f02`
- **Pre-Nov-2025 dTAO Price EMA:** Thin subnet AMM pools allow low-float wash-buying to capture disproportionate emissions (`A1_flash_lock_price_pump` ROI >> 1.0).
- **Post-Nov-2025 Taoflow Unfloored Net-Flow EMA:** Unfloored negative net-flow persists in the EMA after a whale exit, causing honest subnets to earn `0` emissions across multiple periods (`A2_taoflow_whale_death_spiral`: honest stream starved for 6/6 periods in simulation).
- **Naive Proportional Normalization (`w_i = H * S_i / sum S_j`):** Allows a single spam stream in a quiet market to capture 100% of available headroom `H` with trivial spend.

### Proposed `BB-TWL` Score & Virtual Burn Sink Normalization
For each automatic stream `i`:
1. **Burn Anchor (`B_eff_i`):** EMA (`lambda = 0.25` per 14d window) of verified FIL irreversibly burned to `f099` attributed to stream `i`.
2. **Time-Weighted Active Lock (`L_eff_i`):** Time-weighted FIL locked in isolated `AutoStreamVault` with `>= 14d` unbonding cooldown (zeroes flash-loans).
3. **Burn-Bounded Lock Cap:** `L_bounded_i = min(M * B_eff_i, max(0.15 * B_eff_i, L_eff_i * r_ref))` with `M = 2.0`, `r_ref = 0.01`.
4. **Payer Diversity Multiplier (`D_i`):** `D_i = 0.25 + 0.75 * sqrt(clamp((1/HHI_i - 1) / 9, 0, 1))` (exact `0.25` for 1 payer; `1.00` for `>=10` equal payers) penalizing single-wallet self-dealing.
5. **Composite Score:** `S_i = (B_eff_i)^0.65 * (L_bounded_i)^0.35 * D_i`.
6. **Virtual Burn Sink Normalization:** With `R_avail = H_avail * R_window` and `K_burn = gamma * R_avail` (`gamma = 1.50`):
   `w_target_i = min(w_max, floor(H_avail * S_i / (K_burn + sum_j S_j)))`, rate-limited by `|w_target_i - w_prev_i| <= 2.5pp` and encoded as a smooth linear `WeightRecord` ramp across `40,320` epochs.

### Theorem (Capital-Cost-Independent Wash-Attack Impossibility)
Because `L_bounded_i <= M * B_eff_i`, we have `S_i <= M^(1 - alpha) * B_eff_i * D_i = 2^0.35 * B_eff_i * D_i ~= 1.2746 * B_eff_i * D_i` **even if an attacker's cost of capital is literally 0%**. Therefore:
`Reward_i <= R_avail * S_i / K_burn <= (1.2746 * D_i / 1.50) * B_eff_i <= 0.8497 * B_eff_i` (and `<= 0.2124 * B_eff_i` for a solo wallet `D_i = 0.25`).
Thus **no wash-attacker can ever achieve `ROI >= 1.0`** under any capital cost or Sybil wallet split, while unused headroom automatically flows to `f099` burn and organic streams funded by external users earn positive sustainable subsidies.

---

## 4. Zero-L1-Upgrade Deployment & Coexistence Path

- **No L1 `f02` upgrade required for v1 rollout:** `FIP-0118 §2.4.9` explicitly states that `f02` only checks caller ID `swa_actor == f03835943` and makes no assumptions about SWA implementation code. Deploying `AutoStreamController` behind the existing ERC-7201 `UnanimousProxied` SWA proxy plus a separate `AutoStreamVault` escrow preserves SWA's non-custodial security invariant (`§3`), protects Stream 1 (Consensus) and Stream 2 (SRA) as immutable core streams, and retains single-multisig `f02.CancelPending` veto over every automatic stream write during the 7-day objection window.
- **Optional Future FIP Enhancements (Evaluated in Milestone 2):** Explicit L1 stream-class bit (`core` vs `auto`) and native `f02` burned-fee attribution hooks if governance later elects to move telemetry fully in-protocol.
