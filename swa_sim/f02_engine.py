"""Exact 1e18 fixed-point FIP-0118 §2.4 f02 Reward Actor & §3.1 SWA invariant engine.

All weight math uses exact Python arbitrary-precision integers scaled by DENOM = 10^18,
matching FIP-0118 §2.4.1 (Rust builtin-actors) and solstice FixedU18 (Solidity) with zero
floating-point drift.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from enum import IntEnum
import math
from typing import Dict, List, Optional, Sequence, Tuple

# Canonical FIP-0118 mainnet constants (§2.4.1, §2.4.6, §2.4.9, §2.4.10, §3.1.1)
DENOM: int = 10**18
MAX_STREAMS: int = 8
MAX_RECIPIENTS: int = 64
MAX_PAYABLE_PER_STREAM: int = 2 * MAX_RECIPIENTS  # 128
MAX_TOMBSTONE_ROWS: int = 256
MAX_PENDING_WRITES: int = 26
SWA_TIMELOCK_MAINNET: int = 20_160  # 7 days @ 30s/epoch
EPOCHS_PER_QUARTER: int = 262_974
ACTIVATION_EPOCH_MAINNET: int = 6_470_280

CONSENSUS_STREAM_ID: int = 1
SERVICE_STREAM_ID: int = 2
BURN_ACTOR_ID: str = "f099"

W1_START: int = 95 * 10**16          # 0.95
W1_FLOOR: int = 50 * 10**16          # 0.50
W2_START: int = 5 * 10**16           # 0.05
W2_BASE: int = 10 * 10**16           # 0.10
W2_STEP: int = 5 * 10**16            # 0.05
W2_CAP: int = 50 * 10**16            # 0.50
GATE_STEPS: int = 8                  # (0.50 - 0.10) / 0.05
# Exact mainnet slope decoded from live StreamsRoot CBOR at epoch 6,674,859:
# 450_000_000_000_000_000 // (9 * 262_974) = 190_132_864_846 (rounded to nearest: 190_132_864_846)
MAINNET_RAMP_SLOPE: int = 190_132_864_846


class PendingWriteOp(IntEnum):
    SET_WEIGHT_RECORDS = 0
    STEP_WEIGHT_RECORDS = 1
    REGISTER_STREAM = 2
    REMOVE_STREAM = 3
    SET_DISTRIBUTION = 4


class F02ValidationError(ValueError):
    """Raised when an f02 L1 invariant or queue-time admission check fails."""


@dataclass(frozen=True)
class WeightRecord:
    v_start: int
    slope: int
    t_start: int
    floor: int
    cap: int

    def validate_bounds(self) -> None:
        if not (0 <= self.floor <= self.v_start <= self.cap <= DENOM):
            raise F02ValidationError(
                f"Invalid WeightRecord bounds: 0 <= floor({self.floor}) <= v_start({self.v_start}) "
                f"<= cap({self.cap}) <= DENOM({DENOM})"
            )

    def compute_weight(self, epoch: int) -> int:
        """Exact FIP-0118 §2.4.1 ComputeWeight(w, e) = clamp(v_start + slope * (e - t_start), floor, cap)."""
        raw = self.v_start + self.slope * (epoch - self.t_start)
        if raw < self.floor:
            return self.floor
        if raw > self.cap:
            return self.cap
        return raw

    def critical_epochs(self, start_epoch: int) -> List[int]:
        """Return integer epochs >= start_epoch where this piecewise-linear record can change slope."""
        pts: List[int] = []
        if self.t_start >= start_epoch:
            pts.append(self.t_start)
        if self.slope != 0:
            for bound in (self.floor, self.cap):
                # Solve v_start + slope * (e - t_start) = bound
                num = bound - self.v_start
                # Check both floor and ceil integer epochs around the real intersection so
                # integer quantization can never hide an off-by-1 maximum.
                q_floor = num // self.slope
                q_ceil = -((-num) // self.slope)
                for q in (q_floor, q_ceil):
                    e = self.t_start + q
                    if e >= start_epoch:
                        pts.append(e)
        return pts


def validate_schedule_from(records: Sequence[WeightRecord], start_epoch: int) -> Tuple[int, int]:
    """Exact FIP-0118 §2.4.8 piecewise-linear breakpoint schedule validator.

    Verifies that:
      1. Every record satisfies 0 <= floor <= v_start <= cap <= DENOM.
      2. sum(ComputeWeight(r, e)) <= DENOM for ALL integer epochs e >= start_epoch.

    Returns (max_sum_found, argmax_epoch) or raises F02ValidationError.
    """
    for r in records:
        r.validate_bounds()

    breakpoints = {start_epoch}
    for r in records:
        breakpoints.update(r.critical_epochs(start_epoch))
    # One point past the last finite kink where every record has reached its asymptotic clamp
    # (or if any slope still moves toward an unreached bound after max_bp, compute exact terminal epoch).
    terminal = max(breakpoints) + 1
    for r in records:
        if r.slope > 0 and r.compute_weight(terminal) < r.cap:
            dt = math.ceil((r.cap - r.v_start) / r.slope)
            terminal = max(terminal, r.t_start + dt + 1)
        elif r.slope < 0 and r.compute_weight(terminal) > r.floor:
            dt = math.ceil((r.v_start - r.floor) / (-r.slope))
            terminal = max(terminal, r.t_start + dt + 1)
    breakpoints.add(terminal)

    max_sum = 0
    argmax_e = start_epoch
    for e in sorted(breakpoints):
        total = sum(r.compute_weight(e) for r in records)
        if total > max_sum:
            max_sum = total
            argmax_e = e
        if total > DENOM:
            raise F02ValidationError(
                f"Schedule exceeds DENOM at epoch {e}: sum={total} ({total/DENOM:.8f}) > 1.0"
            )
    return max_sum, argmax_e


@dataclass
class ExplicitDistribution:
    writer: str
    shares: Dict[str, int] = field(default_factory=dict)          # f099 stripped; sum <= DENOM
    payable: Dict[str, int] = field(default_factory=dict)         # positive amounts
    claimed_period: Dict[str, int] = field(default_factory=dict)  # positive amounts

    def stored_share_total(self) -> int:
        return sum(self.shares.values())

    def distinct_recipient_union_count(self) -> int:
        return len(set(self.payable.keys()) | set(self.shares.keys()))


@dataclass
class Stream:
    stream_id: int
    weight: WeightRecord
    distribution: Optional[ExplicitDistribution] = None  # None = IMPLICIT (Consensus)


@dataclass
class PendingWrite:
    stream_id: Optional[int]  # None for schedule-wide ops
    op: PendingWriteOp
    payload: object
    effective_epoch: int
    queue_epoch: int


@dataclass
class AwardResult:
    epoch: int
    block_reward: int
    miner_reward: int
    explicit_accrued: Dict[int, int]
    burn_amount: int
    fold_dust: int
    no_award: bool = False


class F02Engine:
    """Faithful in-memory execution model of Filecoin f02 Reward Actor (FIP-0118 §2.4)."""

    def __init__(
        self,
        current_epoch: int,
        balance: int = 685_870_101 * 10**18,
        swa_timelock: int = SWA_TIMELOCK_MAINNET,
        streams: Optional[List[Stream]] = None,
    ) -> None:
        self.epoch = current_epoch
        self.balance = balance
        self.swa_timelock = swa_timelock
        self.streams: Dict[int, Stream] = {}
        self.accrued: Dict[int, int] = {}
        self.tombstones: Dict[int, Dict[str, int]] = {}  # stream_id -> {wallet: payable}
        self.queue: List[PendingWrite] = []
        self.total_minted_reward: int = 0
        self.total_explicit_minted: int = 0
        self.total_burn_minted: int = 0
        self.events: List[Tuple[int, str, dict]] = []

        if streams is not None:
            for s in streams:
                self.streams[s.stream_id] = deepcopy(s)
                if s.distribution is not None:
                    self.accrued[s.stream_id] = 0

    @classmethod
    def from_mainnet_snapshot(cls, snapshot: dict) -> "F02Engine":
        """Initialize F02Engine directly from live mainnet StateReadState + StreamsRoot CBOR."""
        from .cbor_decoder import decode_streams_state

        decoded = decode_streams_state(bytes.fromhex(snapshot["streams_root_cbor_hex"]))
        streams: List[Stream] = []
        for ds in decoded.streams:
            wr = WeightRecord(
                v_start=ds.weight.v_start,
                slope=ds.weight.slope,
                t_start=ds.weight.t_start,
                floor=ds.weight.floor,
                cap=ds.weight.cap,
            )
            dist = None
            if ds.distribution is not None:
                dist = ExplicitDistribution(
                    writer=ds.distribution.writer,
                    shares=dict(ds.distribution.shares),
                    payable=dict(ds.distribution.payable),
                    claimed_period=dict(ds.distribution.claimed_period),
                )
            streams.append(Stream(stream_id=ds.stream_id, weight=wr, distribution=dist))

        eng = cls(
            current_epoch=int(snapshot["chain_head_epoch"]),
            balance=int(snapshot["f02_balance_attofil"]),
            swa_timelock=int(snapshot["swa_timelock_epochs"]),
            streams=streams,
        )
        for row in snapshot.get("accrued", []):
            eng.accrued[int(row["id"])] = int(row["amount_attofil"])
        eng.total_minted_reward = int(snapshot["total_minted_reward_attofil"])
        eng.total_explicit_minted = int(snapshot["total_explicit_minted_attofil"])
        eng.total_burn_minted = int(snapshot["total_burn_minted_attofil"])
        return eng

    def _slot_key(self, stream_id: Optional[int], op: PendingWriteOp) -> Tuple[Optional[int], PendingWriteOp]:
        if op in (PendingWriteOp.SET_WEIGHT_RECORDS, PendingWriteOp.STEP_WEIGHT_RECORDS):
            if stream_id is not None:
                raise F02ValidationError("Schedule-wide op must have stream_id=None")
            return (None, op)
        if stream_id is None:
            raise F02ValidationError("Per-stream op requires stream_id")
        return (stream_id, op)

    def _has_slot(self, stream_id: Optional[int], op: PendingWriteOp) -> bool:
        key = self._slot_key(stream_id, op)
        return any((pw.stream_id, pw.op) == key for pw in self.queue)

    def _tombstone_rows_used(self) -> int:
        return sum(len(pay) for pay in self.tombstones.values())

    def _tombstone_reserved_rows(self, extra_remove_id: Optional[int] = None) -> int:
        total = self._tombstone_rows_used()
        pending_removals = [pw.stream_id for pw in self.queue if pw.op == PendingWriteOp.REMOVE_STREAM]
        if extra_remove_id is not None:
            pending_removals.append(extra_remove_id)
        for rid in pending_removals:
            st = self.streams.get(rid)  # type: ignore[arg-type]
            if st is not None and st.distribution is not None:
                total += max(MAX_RECIPIENTS, st.distribution.distinct_recipient_union_count())
        return total

    def _clone_for_projection(self) -> Tuple[Dict[int, Stream], Dict[int, Dict[str, int]]]:
        return deepcopy(self.streams), deepcopy(self.tombstones)

    def _apply_one_projected(
        self,
        streams: Dict[int, Stream],
        tombstones: Dict[int, Dict[str, int]],
        pw: PendingWrite,
        strict: bool,
    ) -> bool:
        """Apply one pending write onto a projected state. Returns False if invalid."""
        try:
            if pw.op in (PendingWriteOp.SET_WEIGHT_RECORDS, PendingWriteOp.STEP_WEIGHT_RECORDS):
                updates: List[Tuple[int, WeightRecord]] = pw.payload  # type: ignore[assignment]
                if not updates:
                    raise F02ValidationError("Empty weight record update batch")
                seen = set()
                for sid, wr in updates:
                    if sid in seen:
                        raise F02ValidationError(f"Duplicate stream id {sid} in batch")
                    seen.add(sid)
                    if sid not in streams:
                        raise F02ValidationError(f"Unknown stream id {sid}")
                    wr.validate_bounds()
                    streams[sid].weight = wr
                validate_schedule_from([s.weight for s in streams.values()], pw.effective_epoch)
                return True

            if pw.op == PendingWriteOp.REGISTER_STREAM:
                wr, dist = pw.payload  # type: ignore[misc]
                sid = pw.stream_id
                assert sid is not None
                if sid == 0 or sid in streams or sid in tombstones:
                    raise F02ValidationError(f"Stream id {sid} not unique")
                if len(streams) + 1 > MAX_STREAMS:
                    raise F02ValidationError(f"Exceeds MAX_STREAMS={MAX_STREAMS}")
                wr.validate_bounds()
                streams[sid] = Stream(stream_id=sid, weight=wr, distribution=deepcopy(dist))
                validate_schedule_from([s.weight for s in streams.values()], pw.effective_epoch)
                return True

            if pw.op == PendingWriteOp.REMOVE_STREAM:
                sid = pw.stream_id
                assert sid is not None
                if sid not in streams or sid == CONSENSUS_STREAM_ID:
                    raise F02ValidationError(f"Cannot remove stream {sid}")
                removed = streams.pop(sid)
                if removed.distribution is not None:
                    # Simulate payable carryover presence
                    tombstones[sid] = dict(removed.distribution.payable)
                validate_schedule_from([s.weight for s in streams.values()], pw.effective_epoch)
                return True

            if pw.op == PendingWriteOp.SET_DISTRIBUTION:
                sid = pw.stream_id
                assert sid is not None
                writer: str = pw.payload  # type: ignore[assignment]
                if sid not in streams or streams[sid].distribution is None:
                    raise F02ValidationError(f"Stream {sid} is not EXPLICIT")
                streams[sid].distribution.writer = writer  # type: ignore[union-attr]
                return True
        except F02ValidationError:
            if strict:
                raise
            return False
        return True

    def _validate_queue_admission(self, candidate: PendingWrite) -> None:
        """FIP-0118 §2.4.8 queue-time validation against projected state & no-stranding rule."""
        if len(self.queue) + 1 > MAX_PENDING_WRITES:
            raise F02ValidationError(f"Exceeds MAX_PENDING_WRITES={MAX_PENDING_WRITES}")
        if self._has_slot(candidate.stream_id, candidate.op):
            raise F02ValidationError(f"Queue slot occupied for ({candidate.stream_id}, {candidate.op.name})")

        # Determine which existing queued entries are currently valid (before candidate)
        pre_streams, pre_tombs = self._clone_for_projection()
        valid_before: List[bool] = []
        for pw in self.queue:
            ok = self._apply_one_projected(pre_streams, pre_tombs, pw, strict=False)
            valid_before.append(ok)

        # Insert candidate in canonical order (effective_epoch ascending, admission order on ties)
        merged: List[Tuple[bool, PendingWrite, bool]] = []
        inserted = False
        for pw, was_valid in zip(self.queue, valid_before):
            if not inserted and candidate.effective_epoch < pw.effective_epoch:
                merged.append((True, candidate, True))
                inserted = True
            merged.append((False, pw, was_valid))
        if not inserted:
            merged.append((True, candidate, True))

        # Replay merged queue: candidate MUST succeed AND no previously-valid entry may be stranded
        streams, tombs = self._clone_for_projection()
        for is_cand, pw, was_valid in merged:
            if is_cand:
                self._apply_one_projected(streams, tombs, pw, strict=True)
            else:
                ok = self._apply_one_projected(streams, tombs, pw, strict=False)
                if was_valid and not ok:
                    raise F02ValidationError(
                        f"Admission of {candidate.op.name} would strand previously valid queued {pw.op.name}"
                    )

    def _insert_queue_entry(self, entry: PendingWrite) -> None:
        idx = len(self.queue)
        for i, pw in enumerate(self.queue):
            if entry.effective_epoch < pw.effective_epoch:
                idx = i
                break
        self.queue.insert(idx, entry)
        self.events.append(
            (self.epoch, "write-queued", {"op": entry.op.name, "id": entry.stream_id, "eff": entry.effective_epoch})
        )

    def _fold_period(self, stream_id: int, cause: str) -> int:
        """Exact FIP-0118 §2.4.4 period fold. Returns rounding dust burned to f099."""
        st = self.streams[stream_id]
        if st.distribution is None:
            return 0
        dist = st.distribution
        pool = self.accrued.get(stream_id, 0)
        share_total = dist.stored_share_total()
        earned_sum = 0
        if pool > 0 and share_total > 0:
            for wallet, sh in dist.shares.items():
                earned = (sh * pool) // share_total
                earned_sum += earned
                owed = earned - dist.claimed_period.get(wallet, 0)
                if owed > 0:
                    dist.payable[wallet] = dist.payable.get(wallet, 0) + owed
        dust = pool - earned_sum
        self.accrued[stream_id] = 0
        dist.claimed_period.clear()
        self.events.append((self.epoch, "period-folded", {"id": stream_id, "cause": cause, "pool": pool, "dust": dust}))
        return dust

    def apply_due_writes(self) -> int:
        """Apply all queued writes with effective_epoch <= self.epoch. Returns total fold_dust."""
        fold_dust = 0
        while self.queue and self.queue[0].effective_epoch <= self.epoch:
            pw = self.queue.pop(0)
            # Test validity before committing
            proj_s, proj_t = self._clone_for_projection()
            if not self._apply_one_projected(proj_s, proj_t, pw, strict=False):
                self.events.append((self.epoch, "write-dropped", {"op": pw.op.name, "id": pw.stream_id}))
                continue

            if pw.op in (PendingWriteOp.SET_WEIGHT_RECORDS, PendingWriteOp.STEP_WEIGHT_RECORDS):
                for sid, wr in pw.payload:  # type: ignore[union-attr]
                    self.streams[sid].weight = wr
            elif pw.op == PendingWriteOp.REGISTER_STREAM:
                wr, dist = pw.payload  # type: ignore[misc]
                assert pw.stream_id is not None
                self.streams[pw.stream_id] = Stream(stream_id=pw.stream_id, weight=wr, distribution=deepcopy(dist))
                if dist is not None:
                    self.accrued[pw.stream_id] = 0
            elif pw.op == PendingWriteOp.REMOVE_STREAM:
                assert pw.stream_id is not None
                fold_dust += self._fold_period(pw.stream_id, "RemoveStream")
                removed = self.streams.pop(pw.stream_id)
                self.accrued.pop(pw.stream_id, None)
                if removed.distribution is not None and removed.distribution.payable:
                    self.tombstones[pw.stream_id] = dict(removed.distribution.payable)
            elif pw.op == PendingWriteOp.SET_DISTRIBUTION:
                assert pw.stream_id is not None
                fold_dust += self._fold_period(pw.stream_id, "SetDistribution")
                self.streams[pw.stream_id].distribution.writer = pw.payload  # type: ignore[union-attr, assignment]
            self.events.append((self.epoch, "write-applied", {"op": pw.op.name, "id": pw.stream_id}))
        return fold_dust

    # ---- SWA Methods (FIP-0118 §2.4.9) ----

    def register_stream(
        self,
        stream_id: int,
        weight: WeightRecord,
        activation_epoch: int,
        writer: Optional[str] = None,
        shares: Optional[Dict[str, int]] = None,
    ) -> None:
        self.apply_due_writes()
        if activation_epoch < self.epoch + self.swa_timelock:
            raise F02ValidationError(
                f"activation_epoch {activation_epoch} < current({self.epoch}) + timelock({self.swa_timelock})"
            )
        if stream_id == 0 or stream_id in self.streams or stream_id in self.tombstones:
            raise F02ValidationError(f"Duplicate or reserved stream_id={stream_id}")
        if any(pw.op == PendingWriteOp.REGISTER_STREAM and pw.stream_id == stream_id for pw in self.queue):
            raise F02ValidationError(f"Pending RegisterStream already exists for id={stream_id}")

        dist: Optional[ExplicitDistribution] = None
        if writer is not None:
            if not shares:
                raise F02ValidationError("Explicit stream requires non-empty initial shares")
            if sum(shares.values()) != DENOM:
                raise F02ValidationError(f"Wire shares must sum to DENOM ({DENOM}), got {sum(shares.values())}")
            if any(v <= 0 for v in shares.values()):
                raise F02ValidationError("All wire shares must be positive")
            stripped = {k: v for k, v in shares.items() if k != BURN_ACTOR_ID}
            if len(stripped) > MAX_RECIPIENTS:
                raise F02ValidationError(f"Exceeds MAX_RECIPIENTS={MAX_RECIPIENTS}")
            dist = ExplicitDistribution(writer=writer, shares=stripped)

        entry = PendingWrite(
            stream_id=stream_id,
            op=PendingWriteOp.REGISTER_STREAM,
            payload=(weight, dist),
            effective_epoch=activation_epoch,
            queue_epoch=self.epoch,
        )
        self._validate_queue_admission(entry)
        self._insert_queue_entry(entry)

    def remove_stream(self, stream_id: int) -> None:
        self.apply_due_writes()
        if stream_id not in self.streams or stream_id == CONSENSUS_STREAM_ID:
            raise F02ValidationError(f"Stream {stream_id} cannot be removed")
        reserved = self._tombstone_reserved_rows(extra_remove_id=stream_id)
        if reserved > MAX_TOMBSTONE_ROWS:
            raise F02ValidationError(
                f"Tombstone cap exceeded: reserved={reserved} > MAX_TOMBSTONE_ROWS={MAX_TOMBSTONE_ROWS}; "
                "drain tombstones via permissionless Claim() first"
            )
        entry = PendingWrite(
            stream_id=stream_id,
            op=PendingWriteOp.REMOVE_STREAM,
            payload=(),
            effective_epoch=self.epoch + self.swa_timelock,
            queue_epoch=self.epoch,
        )
        self._validate_queue_admission(entry)
        self._insert_queue_entry(entry)

    def set_weight_records(self, updates: List[Tuple[int, WeightRecord]], step_gate: bool = False) -> None:
        self.apply_due_writes()
        op = PendingWriteOp.STEP_WEIGHT_RECORDS if step_gate else PendingWriteOp.SET_WEIGHT_RECORDS
        entry = PendingWrite(
            stream_id=None,
            op=op,
            payload=list(updates),
            effective_epoch=self.epoch + self.swa_timelock,
            queue_epoch=self.epoch,
        )
        self._validate_queue_admission(entry)
        self._insert_queue_entry(entry)

    def cancel_pending(self, stream_id: Optional[int], op: PendingWriteOp) -> bool:
        """Immediate cancellation inside objection window; StepWeightRecords is UNCANCELLABLE (§2.4.7)."""
        self.apply_due_writes()
        if op == PendingWriteOp.STEP_WEIGHT_RECORDS:
            raise F02ValidationError("StepWeightRecords is uncancellable under FIP-0118 §2.4.7")
        key = self._slot_key(stream_id, op)
        for i, pw in enumerate(self.queue):
            if (pw.stream_id, pw.op) == key:
                self.queue.pop(i)
                self.events.append((self.epoch, "write-cancelled", {"op": op.name, "id": stream_id}))
                return True
        return False

    def set_shares(self, stream_id: int, caller: str, new_shares: Dict[str, int]) -> int:
        """Immediate designated-writer share update with period fold & tombstone cap checks (§2.4.4, §2.4.6)."""
        self.apply_due_writes()
        if stream_id not in self.streams or self.streams[stream_id].distribution is None:
            raise F02ValidationError(f"Stream {stream_id} is not EXPLICIT")
        dist = self.streams[stream_id].distribution
        assert dist is not None
        if caller != dist.writer:
            raise F02ValidationError(f"Caller {caller} != designated writer {dist.writer}")
        if sum(new_shares.values()) != DENOM or any(v <= 0 for v in new_shares.values()):
            raise F02ValidationError("Wire shares must be positive and sum exactly to DENOM")
        stripped = {k: v for k, v in new_shares.items() if k != BURN_ACTOR_ID}
        if len(stripped) > MAX_RECIPIENTS:
            raise F02ValidationError(f"Exceeds MAX_RECIPIENTS={MAX_RECIPIENTS}")

        # Dry-run union cap check
        post_payable_keys = set(dist.payable.keys())
        if self.accrued.get(stream_id, 0) > 0:
            post_payable_keys |= set(dist.shares.keys())
        if len(post_payable_keys | set(stripped.keys())) > MAX_PAYABLE_PER_STREAM:
            raise F02ValidationError(f"Exceeds per-stream payable union cap {MAX_PAYABLE_PER_STREAM}")

        dust = self._fold_period(stream_id, "SetShares")
        dist.shares = stripped
        if self._tombstone_reserved_rows() > MAX_TOMBSTONE_ROWS:
            raise F02ValidationError("Map install violates pending removal tombstone reservation cap")
        return dust

    def claim(self, stream_id: int, wallets: Sequence[str]) -> List[int]:
        """Permissionless batched Claim(id, wallets[]) -> amounts[] (§2.4.5)."""
        if len(wallets) > MAX_RECIPIENTS:
            raise F02ValidationError(f"Claim batch exceeds MAX_RECIPIENTS={MAX_RECIPIENTS}")
        self.apply_due_writes()
        payouts: List[int] = []
        seen = set()

        if stream_id in self.streams and self.streams[stream_id].distribution is not None:
            dist = self.streams[stream_id].distribution
            assert dist is not None
            share_total = dist.stored_share_total()
            acc = self.accrued.get(stream_id, 0)
            for w in wallets:
                if w in seen:
                    payouts.append(0)
                    continue
                seen.add(w)
                live_ent = 0
                if share_total > 0 and w in dist.shares:
                    gross = (dist.shares[w] * acc) // share_total
                    live_ent = max(0, gross - dist.claimed_period.get(w, 0))
                    if live_ent > 0:
                        dist.claimed_period[w] = dist.claimed_period.get(w, 0) + live_ent
                pay_ent = dist.payable.pop(w, 0)
                total = live_ent + pay_ent
                self.balance -= total
                payouts.append(total)
            return payouts

        if stream_id in self.tombstones:
            tb = self.tombstones[stream_id]
            for w in wallets:
                if w in seen:
                    payouts.append(0)
                    continue
                seen.add(w)
                amt = tb.pop(w, 0)
                self.balance -= amt
                payouts.append(amt)
            if not tb:
                del self.tombstones[stream_id]
            return payouts

        return [0 for _ in wallets]

    def current_weights(self, epoch: Optional[int] = None) -> Dict[int, int]:
        e = self.epoch if epoch is None else epoch
        return {sid: st.weight.compute_weight(e) for sid, st in sorted(self.streams.items())}

    def current_burn_weight(self, epoch: Optional[int] = None) -> int:
        return DENOM - sum(self.current_weights(epoch).values())

    def award_block_reward(self, block_reward: int) -> AwardResult:
        """Exact FIP-0118 §2.4.3 award split with atto-exact conservation (miner + explicit + burn == BR)."""
        fold_dust = self.apply_due_writes()
        evaluated = self.current_weights(self.epoch)
        if sum(evaluated.values()) > DENOM:
            return AwardResult(self.epoch, 0, 0, {}, 0, fold_dust, no_award=True)

        miner_reward = 0
        allocated = 0
        burn = 0
        exp_map: Dict[int, int] = {}

        for sid in sorted(self.streams.keys()):
            st = self.streams[sid]
            portion = (evaluated[sid] * block_reward) // DENOM
            allocated += portion
            if st.distribution is None:
                miner_reward += portion
            else:
                share_total = st.distribution.stored_share_total()
                acc = (portion * share_total) // DENOM
                self.accrued[sid] = self.accrued.get(sid, 0) + acc
                self.total_explicit_minted += acc
                exp_map[sid] = acc
                burn += portion - acc

        burn += block_reward - allocated
        self.total_minted_reward += block_reward
        self.total_burn_minted += burn
        self.balance -= miner_reward + burn + fold_dust
        return AwardResult(
            epoch=self.epoch,
            block_reward=block_reward,
            miner_reward=miner_reward,
            explicit_accrued=exp_map,
            burn_amount=burn,
            fold_dust=fold_dust,
        )
