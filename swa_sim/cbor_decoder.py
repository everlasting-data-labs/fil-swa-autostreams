"""Zero-dependency canonical Filecoin DAG-CBOR decoder for f02 StreamsState (FIP-0118 §2.4.2)."""

from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Any, List, Optional, Tuple


def decode_cbor_item(data: bytes, pos: int = 0) -> Tuple[Any, int]:
    """Decode one canonical DAG-CBOR item starting at `pos`."""
    if pos >= len(data):
        raise ValueError("Unexpected EOF while decoding CBOR")
    initial = data[pos]
    pos += 1
    major = initial >> 5
    ai = initial & 0x1F

    if ai < 24:
        val = ai
    elif ai == 24:
        val = data[pos]
        pos += 1
    elif ai == 25:
        val = struct.unpack(">H", data[pos : pos + 2])[0]
        pos += 2
    elif ai == 26:
        val = struct.unpack(">I", data[pos : pos + 4])[0]
        pos += 4
    elif ai == 27:
        val = struct.unpack(">Q", data[pos : pos + 8])[0]
        pos += 8
    else:
        raise ValueError(f"Unsupported CBOR additional info: {ai}")

    if major == 0:  # unsigned int
        return val, pos
    if major == 1:  # negative int
        return -1 - val, pos
    if major == 2:  # byte string
        end = pos + val
        if end > len(data):
            raise ValueError("Truncated CBOR byte string")
        return data[pos:end], end
    if major == 3:  # text string
        end = pos + val
        if end > len(data):
            raise ValueError("Truncated CBOR text string")
        return data[pos:end].decode("utf-8"), end
    if major == 4:  # array
        out: List[Any] = []
        for _ in range(val):
            item, pos = decode_cbor_item(data, pos)
            out.append(item)
        return out, pos
    if major == 5:  # map
        out_map = {}
        for _ in range(val):
            k, pos = decode_cbor_item(data, pos)
            v, pos = decode_cbor_item(data, pos)
            out_map[k] = v
        return out_map, pos
    if major == 6:  # tag (e.g. tag 42 CID)
        tagged, pos = decode_cbor_item(data, pos)
        return (val, tagged), pos
    if major == 7:  # simple / null / bool
        if ai == 20:
            return False, pos
        if ai == 21:
            return True, pos
        if ai == 22:
            return None, pos
        raise ValueError(f"Unsupported CBOR simple value: {ai}")
    raise ValueError(f"Unsupported CBOR major type: {major}")


def decode_id_address(addr_bytes: bytes) -> str:
    """Decode a Filecoin protocol-0 ID address (0x00 || unsigned LEB128)."""
    if not addr_bytes or addr_bytes[0] != 0:
        raise ValueError(f"Expected ID address (protocol 0x00), got {addr_bytes.hex()}")
    actor_id = 0
    shift = 0
    for b in addr_bytes[1:]:
        actor_id |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return f"f0{actor_id}"
        shift += 7
    raise ValueError("Unterminated LEB128 in Filecoin ID address")


def decode_fil_bigint(raw: bytes) -> int:
    """Decode Filecoin CBOR BigInt bytes: empty = 0; else sign byte (0=+, 1=-) + big-endian magnitude."""
    if not raw:
        return 0
    sign_byte = raw[0]
    if sign_byte not in (0, 1):
        raise ValueError(f"Invalid Filecoin BigInt sign byte: {sign_byte}")
    mag = int.from_bytes(raw[1:], "big")
    return -mag if sign_byte == 1 else mag


@dataclass(frozen=True)
class DecodedWeightRecord:
    v_start: int
    slope: int
    t_start: int
    floor: int
    cap: int


@dataclass(frozen=True)
class DecodedDistribution:
    writer: str
    shares: List[Tuple[str, int]]
    payable: List[Tuple[str, int]]
    claimed_period: List[Tuple[str, int]]


@dataclass(frozen=True)
class DecodedStream:
    stream_id: int
    weight: DecodedWeightRecord
    distribution: Optional[DecodedDistribution]


@dataclass(frozen=True)
class DecodedStreamsState:
    streams: List[DecodedStream]
    tombstones: List[Tuple[int, List[Tuple[str, int]]]]
    pending_writes_queue: List[Tuple[Optional[int], int, bytes, int]]
    raw_bytes_consumed: int


def decode_streams_state(cbor_bytes: bytes) -> DecodedStreamsState:
    """Decode FIP-0118 §2.4.2 StreamsState = [streams, tombstones, pending_writes_queue]."""
    root, consumed = decode_cbor_item(cbor_bytes, 0)
    if consumed != len(cbor_bytes):
        raise ValueError(f"Trailing bytes in StreamsState: consumed {consumed}/{len(cbor_bytes)}")
    if not isinstance(root, list) or len(root) != 3:
        raise ValueError("StreamsState must be a 3-element CBOR tuple")

    raw_streams, raw_tombstones, raw_queue = root
    streams: List[DecodedStream] = []
    for entry in raw_streams:
        sid, wr, dist = entry
        wrec = DecodedWeightRecord(
            v_start=int(wr[0]),
            slope=int(wr[1]),
            t_start=int(wr[2]),
            floor=int(wr[3]),
            cap=int(wr[4]),
        )
        decoded_dist: Optional[DecodedDistribution] = None
        if dist is not None:
            writer_b, shares_raw, payable_raw, claimed_raw = dist
            decoded_dist = DecodedDistribution(
                writer=decode_id_address(writer_b),
                shares=[(decode_id_address(r), int(s)) for r, s in shares_raw],
                payable=[(decode_id_address(r), decode_fil_bigint(a)) for r, a in payable_raw],
                claimed_period=[(decode_id_address(r), decode_fil_bigint(a)) for r, a in claimed_raw],
            )
        streams.append(DecodedStream(stream_id=int(sid), weight=wrec, distribution=decoded_dist))

    tombstones: List[Tuple[int, List[Tuple[str, int]]]] = []
    for tb in raw_tombstones:
        tid, pay_raw = tb
        tombstones.append((int(tid), [(decode_id_address(r), decode_fil_bigint(a)) for r, a in pay_raw]))

    queue: List[Tuple[Optional[int], int, bytes, int]] = []
    for pw in raw_queue:
        qid, op, payload, eff = pw
        queue.append((None if qid is None else int(qid), int(op), bytes(payload), int(eff)))

    return DecodedStreamsState(
        streams=streams,
        tombstones=tombstones,
        pending_writes_queue=queue,
        raw_bytes_consumed=consumed,
    )
