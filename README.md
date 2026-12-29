# `fil-swa-autostreams` — Automatic New Streams in the Filecoin SWA (`f02`)

**Milestone-0 Working Prototype & Formal Baseline for Filecoin PGF R&D — RFP 5 (*Automatic New Streams in the SWA*)**  
*Maintained by [Everlasting Data Labs](https://github.com/everlasting-data-labs) | Dual-Licensed MIT / Apache-2.0*

---

## Why This Prototype Exists

Under **FIP-0118 (Solstice)**, Filecoin's built-in Reward Actor (`f02`) splits block rewards across up to `MAX_STREAMS = 8` streams controlled by the Stream Weights Actor (`SWA`, live mainnet proxy `0x66C11A9F6dfEC3c1557958cF9f575a023EB01421` / `f03835943`). Today, registering any new stream beyond Stream 1 (Consensus) and Stream 2 (SRA Service) requires a full FIP and unanimous SWA multisig write.

Decoding live **Filecoin Mainnet `f02` `StreamsRoot` CBOR** (`bafy2bzaceaiuy3q26aqq7x3vganuzizjsarmvwarnefbhetiazr7ztmad4gki`, 138 bytes exact) at **Epoch `6,674,859`** (Dec 29, 2026) shows:

| Live Mainnet Metric (`f02` @ Epoch `6,674,859`) | Exact Decoded Value |
| :--- | :--- |
| `SWAActor` / `SWATimelockEpochs` | `f03835943` / `20,160` epochs (`7 days`) |
| Stream 1 (Consensus, `IMPLICIT`) | `v_start = 0.95`, `slope = -190,132,864,846 / 1e18`, `floor = 0.50` → **`91.1103%`** live |
| Stream 2 (SRA `f03835939`, `EXPLICIT`) | `v_start = 0.05`, `slope = +190,132,864,846 / 1e18`, `cap = 0.10` → **`8.8897%`** live (`276,934.11 FIL` accrued) |
| Live Burn Residual (`w0`) | `0.0000%` during Q1 bootstrap (`992,434 attoFIL` rounding dust burned) |
| **Q2 Headroom Activation (`Start(Q2)`)** | **Epoch `6,733,254` (`58,395` epochs / `~20.28 days` away!)** |
| Daily / Bi-Weekly Block Reward Issuance | `56,244.30 FIL/day` (`787,420.23 FIL` per 14-day rebalance) |

Once Q2 begins, `w2` clamps at `10%` while `w1` keeps ramping down by `-5pp/quarter` to `50%` (Q10), opening up to **`40%` of block rewards** as unallocated burn headroom whenever SRA volume gates do not consume the full ceiling.

---

## Key Protocol Findings & Architecture

1. **Zero L1 `f02` Upgrade Required for v1 Rollout (`FIP-0118 §2.4.9`):** `f02` checks only `caller == swa_actor` (`f03835943`). Deploying `AutoStreamController` behind the existing ERC-7201 `UnanimousProxied` SWA proxy plus an isolated **`AutoStreamVault`** escrow preserves `FIP-0118 §3`'s zero-balance SWA invariant while keeping `f02`'s native 7-day `CancelPending` single-multisig veto active over every automatic stream write.
2. **Exact Piecewise-Linear Breakpoint Verification (`FIP-0118 §2.4.8`):** `swa_sim/f02_engine.py` implements exact `1e18` arbitrary-precision integer arithmetic (`DENOM = 10**18`) and evaluates all finite slope-clamp kinks (`t_start`, `floor`-hit, `cap`-hit, and integer ceil/floor brackets), catching mid-ramp `sum(w) > 1.0` violations that endpoint-only validators miss.
3. **Four Critical `f02` Coupling Defenses Built-In:**
   - **Protected `w2` Gate-Headroom Reservation (`§3.1.1`):** Reserves `+5pp` (`W2_STEP`) above `w2` while `steps < 8` so automatic streams **never** cause permissionless `QuarterlyGateCheck()` (`StepWeightRecords`) to revert.
   - **Discrete Bi-Weekly Batch Crank (`40,320` epochs):** Prevents single-slot `SetWeightRecords` queue contention (`§2.4.7`) and `pendingWeightUntil` blocking of `QuarterlyGateCheck()`.
   - **Mandatory `f02.Claim()` Tombstone Drain Pre-Flight (`§2.4.6`):** Defeats the 4-zombie-stream × 64-recipient (`256`-row `MAX_TOMBSTONE_ROWS`) eviction DoS attack.
   - **Burn-Bounded Time-Weighted Lock (`BB-TWL`) + Virtual Burn Sink (`K_burn = 1.50 * R_avail`):**
     - `S_i = (EMA_burn_i)^0.65 * min(2.0 * EMA_burn_i, max(0.15 * EMA_burn_i, TWAL_i * 0.01))^0.35 * D_i(HHI)`
     - `w_target_i = min(0.10, floor(H_avail * S_i / (K_burn + sum_j S_j)))`, rate-limited at `±2.5pp` per 14d rebalance.
     - **Closed-Form No-Arbitrage Theorem:** Even at **`0%` attacker cost of capital** and **unlimited Sybil wallets (`D = 1.0`)**, self-dealing wash ROI is strictly bounded by `2^0.35 / 1.50 = 0.8497 < 1.0` (`<= 0.2124` for a solo wallet), while unused headroom flows cleanly to `f099` burn.

---

## Empirical Milestone-0 Benchmark Results (`6` Signals × `7` Attacks = `42` Runs)

Reproducible in `<0.1s` inside a hardened `--network=none` Docker container (calibrated to mainnet Epoch `6,674,859` issuance of `787,420.23 FIL` per 14-day window):

| Weight-Signal Mechanism | Attacks Passed | Worst-Case Attacker ROI | Min Honest Retention | Starves `w2` Gate? | `f02` Violations |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `bittensor_price_ema` (dTAO pre-Nov 2025) | `0 / 7` | `299.38x` | `0.00%` | Yes | `1` |
| `bittensor_taoflow_unfloored` (Taoflow Nov 2025) | `0 / 7` | `299.38x` (`83.36x` spiral) | `0.00%` (`6/6` dead) | Yes | `1` |
| `taoflow_zero_floored` | `0 / 7` | `299.38x` | `0.00%` | Yes | `1` |
| `fee_burn_only` (naive proportional) | `3 / 7` | `299.38x` (`6.30x` wash) | `0.00%` | Yes | `1` |
| `twal_bond_only` (naive proportional) | `0 / 7` | `299.38x` (`10.42x` cartel) | `0.00%` | Yes | `1` |
| **`bb_twl_proposed` (Ours — `BB-TWL` + `K_burn`)** | **`7 / 7`** | **`0.7061x` (`< 1.0`)** | **`97.82%`** | **No** | **`0`** |

### Per-Attack Verification of `bb_twl_proposed`

| Attack Vector | Attacker Cost (FIL) | Extracted Reward (FIL) | Attacker ROI | Honest Retention | Result |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `A1` Flash-Lock / Low-Float Price Pump | `4,500.00` | `14.81` | `0.0033x` | `99.99%` | **PASS** |
| `A2` Taoflow Whale Withdrawal Death-Spiral | `9,068.49` | `2.41` | `0.0003x` | `97.82%` (`0/6` dead) | **PASS** |
| `A3` Wash-Fee + 10M Free Capital + 10 Sybils | `25,500.00` | `18,004.55` | `0.7061x` | `100.00%` | **PASS** |
| `A4` Sybil 6-Slot Squatting (`MAX_STREAMS = 8`) | `3,628.77` | `78.42` | `0.0216x` | `100.00%` (evicted) | **PASS** |
| `A5` 70% Whale Cartel Dominance | `14,424.66` | `139.25` | `0.0097x` | `99.91%` | **PASS** |
| `A6` `QuarterlyGateCheck` Headroom Collision | `0.00` | `0.00` | `0.0000x` | `100.00%` | **PASS** |
| `A7` 256-Row Tombstone Saturation DoS | `2,500.00` | `0.00` | `0.0000x` | `100.00%` (drained) | **PASS** |

---

## Quickstart (Zero External Dependencies — Hardened Docker Verified)

```bash
# 1. Run all 13 unit, CBOR, f02-invariant, and 6x7 attack tests offline in hardened Docker:
docker run --rm --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges --pids-limit=128 --memory=512m \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m --user 65534:65534 \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$(pwd):/app:ro" -w /app python:3.12-alpine \
  python3 -m unittest discover -s tests -v

# 2. Run the full mainnet-calibrated benchmark suite:
docker run --rm --network=none --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges --user 65534:65534 \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$(pwd):/app:ro" -w /app python:3.12-alpine \
  python3 -m swa_sim.run_benchmarks

# 3. Optional: Refresh against live Filecoin Mainnet f02 via public Glif RPC:
python3 -m swa_sim.run_benchmarks --live
```

## Repository Structure

- `swa_sim/cbor_decoder.py` — Zero-dependency canonical Filecoin DAG-CBOR decoder for `f02` `StreamsState`.
- `swa_sim/f02_engine.py` — Exact `1e18` fixed-point `FIP-0118 §2.4` Reward Actor state machine & breakpoint validator.
- `swa_sim/signals.py` — 6 weight-signal engines, `BB-TWL`, Virtual Burn Sink `K_burn`, and Protected Gate-Headroom math.
- `swa_sim/attacks.py` — 7-vector mainnet-calibrated adversarial attack harness.
- `swa_sim/mainnet_probe.py` — Live Glif RPC fetcher + Q1–Q12 headroom projector.
- `contracts/AutoStreamController.sol` — ERC-7201 reference SWA v2 extension & isolated `IAutoStreamVault` interface.
- `docs/SPEC_M0.md` — Milestone-0 protocol specification and wash-attack impossibility proof.
- `snapshots/mainnet_f02_6674859.json` — Verifiable live mainnet `f02` + `StreamsRoot` CBOR snapshot.
- `tests/` — 13 deterministic tests covering CBOR, `f02` invariants, attacks, and Python↔Solidity constant sync.
