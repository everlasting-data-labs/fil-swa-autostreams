"""Live Filecoin mainnet f02 RPC probe & Q1-Q12 unallocated burn-headroom projector."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Dict, List
import urllib.request

from .cbor_decoder import decode_streams_state
from .f02_engine import (
    ACTIVATION_EPOCH_MAINNET,
    DENOM,
    EPOCHS_PER_QUARTER,
    F02Engine,
    W2_BASE,
    W2_STEP,
)
from .signals import compute_protected_headroom

DEFAULT_RPC_URL = "https://api.node.glif.io/rpc/v1"
DEFAULT_SNAPSHOT_PATH = Path(__file__).resolve().parent.parent / "snapshots" / "mainnet_f02_6674859.json"


def _rpc_call(rpc_url: str, method: str, params: list) -> Any:
    payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1}).encode()
    req = urllib.request.Request(
        rpc_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "fil-swa-autostreams/0.1.0"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if "error" in data and data["error"]:
        raise RuntimeError(f"RPC error on {method}: {data['error']}")
    return data["result"]


def fetch_live_mainnet_snapshot(rpc_url: str = DEFAULT_RPC_URL) -> Dict[str, Any]:
    """Query live Filecoin mainnet f02 state and StreamsRoot CBOR directly from public RPC."""
    state_res = _rpc_call(rpc_url, "Filecoin.StateReadState", ["f02", None])
    st = state_res["State"]
    streams_cid = st["StreamsRoot"]["/"]
    cbor_b64 = _rpc_call(rpc_url, "Filecoin.ChainReadObj", [{"/": streams_cid}])
    cbor_hex = base64.b64decode(cbor_b64).hex()
    swa_eth = _rpc_call(rpc_url, "Filecoin.FilecoinAddressToEthAddress", [st["SWAActor"]])
    return {
        "network": "filecoin-mainnet",
        "rpc_source": rpc_url,
        "chain_head_epoch": int(st["Epoch"]),
        "f02_balance_attofil": str(state_res["Balance"]),
        "f02_code_cid": state_res["Code"]["/"],
        "swa_actor_id": st["SWAActor"],
        "swa_eth_id_address": swa_eth,
        "swa_timelock_epochs": int(st["SWATimelockEpochs"]),
        "activation_epoch": ACTIVATION_EPOCH_MAINNET,
        "epochs_per_quarter": EPOCHS_PER_QUARTER,
        "this_epoch_reward_attofil": str(st["ThisEpochReward"]),
        "total_minted_reward_attofil": str(st["TotalMintedReward"]),
        "total_explicit_minted_attofil": str(st["TotalExplicitMinted"]),
        "total_burn_minted_attofil": str(st["TotalBurnMinted"]),
        "accrued": [{"id": int(a["ID"]), "amount_attofil": str(a["Amount"])} for a in st.get("Accrued", [])],
        "streams_root_cid": streams_cid,
        "streams_root_cbor_hex": cbor_hex,
    }


def load_snapshot(path: Path = DEFAULT_SNAPSHOT_PATH) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def analyze_snapshot_and_headroom(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Decode mainnet snapshot and project quarterly w1/w2/w0 headroom under 0-gate vs 50%-gate paths."""
    decoded = decode_streams_state(bytes.fromhex(snapshot["streams_root_cbor_hex"]))
    eng = F02Engine.from_mainnet_snapshot(snapshot)
    head_epoch = int(snapshot["chain_head_epoch"])
    weights_now = eng.current_weights(head_epoch)
    burn_now = eng.current_burn_weight(head_epoch)

    q2_start = ACTIVATION_EPOCH_MAINNET + EPOCHS_PER_QUARTER
    epochs_to_q2 = max(0, q2_start - head_epoch)
    days_to_q2 = epochs_to_q2 / 2880.0
    daily_br_fil = (int(snapshot["this_epoch_reward_attofil"]) / DENOM) * 2880.0

    quarterly_projection: List[Dict[str, Any]] = []
    for q in range(1, 13):
        q_start = ACTIVATION_EPOCH_MAINNET + (q - 1) * EPOCHS_PER_QUARTER
        w1_q = eng.streams[1].weight.compute_weight(q_start)
        # Path A: w2 remains at W2_BASE (0.10) after Q1 (0 gates passed => max burn headroom)
        w2_zero_gates = eng.streams[2].weight.compute_weight(q_start)
        raw_headroom_zero = DENOM - w1_q - w2_zero_gates
        safe_headroom_zero = compute_protected_headroom(w1_q, w2_zero_gates, gate_steps_completed=0, reserve_next_gate=True)

        # Path B: w2 passes half of gates (1 step every 2 quarters starting Q3 => realistic adoption)
        steps_half = min(8, max(0, (q - 2) // 2))
        w2_half = w2_zero_gates if q <= 2 else W2_BASE + steps_half * W2_STEP
        raw_headroom_half = max(0, DENOM - w1_q - w2_half)
        safe_headroom_half = compute_protected_headroom(w1_q, w2_half, gate_steps_completed=steps_half, reserve_next_gate=True)

        quarterly_projection.append(
            {
                "quarter": f"Q{q}",
                "start_epoch": q_start,
                "w1_pct": round(100.0 * w1_q / DENOM, 2),
                "w2_zero_gates_pct": round(100.0 * w2_zero_gates / DENOM, 2),
                "raw_headroom_zero_gates_pct": round(100.0 * raw_headroom_zero / DENOM, 2),
                "gate_safe_auto_cap_zero_gates_pct": round(100.0 * safe_headroom_zero / DENOM, 2),
                "w2_half_gates_pct": round(100.0 * w2_half / DENOM, 2),
                "gate_safe_auto_cap_half_gates_pct": round(100.0 * safe_headroom_half / DENOM, 2),
            }
        )

    return {
        "chain_head_epoch": head_epoch,
        "swa_actor_id": snapshot["swa_actor_id"],
        "swa_timelock_epochs": int(snapshot["swa_timelock_epochs"]),
        "streams_decoded": len(decoded.streams),
        "tombstones_decoded": len(decoded.tombstones),
        "pending_queue_decoded": len(decoded.pending_writes_queue),
        "cbor_bytes_verified": decoded.raw_bytes_consumed,
        "w1_now_pct": round(100.0 * weights_now[1] / DENOM, 6),
        "w2_now_pct": round(100.0 * weights_now[2] / DENOM, 6),
        "w0_burn_now_pct": round(100.0 * burn_now / DENOM, 6),
        "q2_start_epoch": q2_start,
        "epochs_until_q2_headroom": epochs_to_q2,
        "days_until_q2_headroom": round(days_to_q2, 2),
        "daily_block_reward_fil": round(daily_br_fil, 2),
        "biweekly_block_reward_fil": round(daily_br_fil * 14.0, 2),
        "quarterly_projection": quarterly_projection,
    }
