"""CLI benchmark runner: decodes mainnet f02 snapshot & executes full 6x7 adversarial attack suite."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .attacks import run_full_attack_matrix, summarize_by_mechanism
from .mainnet_probe import analyze_snapshot_and_headroom, fetch_live_mainnet_snapshot, load_snapshot
from .signals import theoretical_wash_roi_upper_bound


def main() -> None:
    parser = argparse.ArgumentParser(description="Run fil-swa-autostreams Milestone-0 benchmarks")
    parser.add_argument("--live", action="store_true", help="Fetch live mainnet f02 state via Glif RPC")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to write full JSON report")
    args = parser.parse_args()

    snapshot = fetch_live_mainnet_snapshot() if args.live else load_snapshot()
    mainnet_report = analyze_snapshot_and_headroom(snapshot)
    attack_results = run_full_attack_matrix()
    summary = summarize_by_mechanism(attack_results)
    roi_bound_sybil = theoretical_wash_roi_upper_bound(diversity=1.0)
    roi_bound_solo = theoretical_wash_roi_upper_bound(diversity=0.25)

    print("=== LIVE FILECOIN MAINNET f02 STATE (DECODED CBOR) ===")
    print(
        f"Epoch: {mainnet_report['chain_head_epoch']:,} | SWA: {mainnet_report['swa_actor_id']} | "
        f"Timelock: {mainnet_report['swa_timelock_epochs']:,} epochs (7d) | "
        f"CBOR: {mainnet_report['cbor_bytes_verified']} bytes exact"
    )
    print(
        f"Current Weights: w1={mainnet_report['w1_now_pct']:.4f}%, "
        f"w2={mainnet_report['w2_now_pct']:.4f}%, w0_burn={mainnet_report['w0_burn_now_pct']:.4f}%"
    )
    print(
        f"Q2 Headroom Activation: Epoch {mainnet_report['q2_start_epoch']:,} "
        f"({mainnet_report['epochs_until_q2_headroom']:,} epochs / ~{mainnet_report['days_until_q2_headroom']} days)"
    )
    print(
        f"Block Rewards: {mainnet_report['daily_block_reward_fil']:,.2f} FIL/day "
        f"({mainnet_report['biweekly_block_reward_fil']:,.2f} FIL per 14d rebalance)"
    )
    print(
        f"Closed-Form BB-TWL Wash-Attack ROI Upper Bound (0% Capital Cost): "
        f"<= {roi_bound_sybil:.4f} (unlimited Sybils) | <= {roi_bound_solo:.4f} (solo wallet)"
    )

    print("\n=== 6-SIGNAL x 7-ATTACK ADVERSARIAL SUMMARY ===")
    print(f"{'Mechanism':30s} | {'Pass':5s} | {'Max ROI':8s} | {'Min Hon%':8s} | {'GateStarve':10s} | {'f02Err':6s}")
    print("-" * 82)
    for mech, st in summary.items():
        print(
            f"{mech:30s} | {st['passed']}/{st['total']:<3d} | {st['max_attacker_roi']:8.4f} | "
            f"{st['min_honest_retention_pct']:7.2f}% | {str(st['gate_starved']):10s} | {st['f02_violations']:6d}"
        )

    print("\n=== DETAILED BB-TWL (PROPOSED) ATTACK VECTOR RESULTS ===")
    for r in attack_results:
        if r.mechanism == "bb_twl_proposed":
            print(
                f"  [{('PASS' if r.passed else 'FAIL')}] {r.attack_id:32s} | "
                f"cost={r.attacker_cost_fil:9.2f} | rev={r.attacker_reward_fil:9.2f} | "
                f"ROI={r.attacker_roi:6.4f} | honest={r.honest_retention_pct:6.2f}% | {r.notes}"
            )

    if args.json_out:
        payload = {
            "mainnet": mainnet_report,
            "theoretical_bounds": {
                "wash_roi_upper_bound_sybil_d1": round(roi_bound_sybil, 6),
                "wash_roi_upper_bound_solo_d025": round(roi_bound_solo, 6),
            },
            "summary_by_mechanism": summary,
            "attack_matrix": [r.__dict__ for r in attack_results],
        }
        args.json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
