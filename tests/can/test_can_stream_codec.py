"""The native CAN stream's codec (ser2netweb/can/stream.py): every message type encoded and
decoded back, and what a decoder refuses.

Checked: FRAMES and SEND round-trip field for field (a remote request's length with zero
bytes, data cut or padded to its length, 0 and 64 bytes); FRAMES are split into messages
of MAX_BATCH frames, an empty iterable gives no message; a SEND of more than MAX_BATCH
requests is refused before anything is packed; EVENT and CONTROL carry their JSON object
(compact, non-JSON values as text); PING / PONG keep their 64-bit times; the decoders
refuse an empty message, another type, a message over MAX_MESSAGE, a count cut short or
over MAX_BATCH, a record or its data cut short, a length over 64, bytes after the last
record, JSON that is no object or no UTF-8, and a PING / PONG of the wrong size; a seeded
fuzz of random batches round-trips, and random truncations, bit flips and junk raise
ProtocolError only (never another exception).

Pure Python, no I/O. Run: python3 tests/can/test_can_stream_codec.py
"""
import json
import os
import random
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import stream as st
from ser2netweb.can.stream import ProtocolError, WireFrame, WireRequest

SEED = int(os.environ.get("S2N_FUZZ_SEED", "20261218"))


def refused(fn, message, fragment):
    try:
        fn(message)
    except ProtocolError as e:
        assert fragment in str(e), (fragment, str(e))
        return str(e)
    raise AssertionError(f"{fn.__name__} took {bytes(message[:24]).hex()}")


def test_frames_round_trip():
    frames = [WireFrame(1, 1_700_000_000_000_000_001, 0, 0x123, 0, 3, 0, b"\x01\x02\x03"),
              WireFrame(2**64 - 1, 2**64 - 1, 2**64 - 1, 0x9FFFFFFF, 0xFF, 64, -1,
                        bytes(range(64))),
              WireFrame(3, 5, 6, 0x7DF | 0x40000000, 0, 8, 2**31 - 1, b""),   # remote: no data
              WireFrame(4, 7, 8, 0x100, 0, 0, -2**31, b"")]
    out = st.encode_frames(frames)
    assert len(out) == 1 and out[0][0] == st.FRAMES
    assert struct.unpack_from("<H", out[0], 1)[0] == 4
    back = st.decode_frames(out[0])
    assert back[0] == frames[0] and back[1] == frames[1] and back[3] == frames[3]
    assert back[2].data == b"\0" * 8 and back[2].length == 8, "a remote request: zero bytes"
    # data longer than its length is cut, shorter is padded
    cut = st.decode_frames(st.encode_frames([WireFrame(1, 2, 3, 4, 0, 2, 0, b"abcdef")])[0])
    pad = st.decode_frames(st.encode_frames([WireFrame(1, 2, 3, 4, 0, 4, 0, b"ab")])[0])
    assert cut[0].data == b"ab" and pad[0].data == b"ab\0\0"
    assert st.encode_frames([]) == [], "no frames, no message"
    assert st.decode_frames(st._COUNT.pack(st.FRAMES, 0)) == []
    print("FRAMES: fields round-trip, remote padding, cut / padded data, empty  OK")


def test_frames_split_by_batch():
    n = st.MAX_BATCH * 2 + 5
    frames = (WireFrame(i, i, 0, i & 0x7FF, 0, 1, 0, bytes([i & 0xFF])) for i in range(n))
    out = st.encode_frames(frames)
    counts = [struct.unpack_from("<H", m, 1)[0] for m in out]
    assert counts == [st.MAX_BATCH, st.MAX_BATCH, 5], counts
    seqs = [f.seq for m in out for f in st.decode_frames(m)]
    assert seqs == list(range(n)), "every frame once, in order"
    exact = st.encode_frames(WireFrame(i, 0, 0, 1, 0, 0, 0, b"") for i in range(st.MAX_BATCH))
    assert len(exact) == 1, "exactly MAX_BATCH: one message, no empty one after it"
    print(f"FRAMES: {n} frames in messages of {st.MAX_BATCH}, in order  OK")


def test_send_round_trip_and_limit():
    reqs = [WireRequest(0, 0x123, 0, 2, 0, 0, b"\xa1\xb2"),
            WireRequest(2**32 - 1, 0x18DAF110 | 0x80000000, 0x03, 64, 2**32 - 1, 2**32 - 1,
                        bytes(64)),
            WireRequest(7, 0x7DF | 0x40000000, 0, 8, 10, 5000, b"")]
    msg = st.encode_send(reqs)
    assert msg[0] == st.SEND and st.message_type(msg) == st.SEND
    back = st.decode_send(msg)
    assert back[:2] == reqs[:2] and back[2].data == bytes(8), back
    assert st.decode_send(st.encode_send([])) == []
    refused(st.encode_send, [WireRequest(0, 1, 0, 0, 0, 0, b"")] * (st.MAX_BATCH + 1),
            f"at most {st.MAX_BATCH} frames in one SEND")
    full = st.encode_send(WireRequest(i, 1, 0, 0, 0, 0, b"") for i in range(st.MAX_BATCH))
    assert len(st.decode_send(full)) == st.MAX_BATCH
    print("SEND: fields round-trip, remote padding, MAX_BATCH exactly, one more refused  OK")


def test_json_ping_pong():
    ev = st.encode_event("hello", protocol=st.PROTOCOL, bus={"id": "x", "n": 1}, t=1.5)
    assert ev[0] == st.EVENT and b" " not in ev, "compact JSON"
    assert st.decode_json(ev, st.EVENT) == {"event": "hello", "protocol": 1,
                                             "bus": {"id": "x", "n": 1}, "t": 1.5}
    odd = st.decode_json(st.encode_event("x", when=st.WireFrame), st.EVENT)
    assert isinstance(odd["when"], str) and "WireFrame" in odd["when"], "default=str"
    ctl = st.encode_control("lock", kinds=["tx"], seconds=30)
    assert st.decode_json(ctl, st.CONTROL) == {"op": "lock", "kinds": ["tx"], "seconds": 30}
    # an EVENT is no CONTROL and back
    refused(lambda m: st.decode_json(m, st.CONTROL), ev, "not a message of type 0x11")
    refused(lambda m: st.decode_json(m, st.EVENT), bytes([st.EVENT]) + b"[1, 2]",
            "not a JSON object")
    refused(lambda m: st.decode_json(m, st.EVENT), bytes([st.EVENT]) + b"{nope",
            "not a JSON object")
    refused(lambda m: st.decode_json(m, st.EVENT), bytes([st.EVENT]) + b"\xff\xfe{}",
            "not a JSON object")
    refused(lambda m: st.decode_json(m, st.CONTROL), bytes([st.CONTROL]), "not a JSON object")
    for t in (0, 1, 2**63, 2**64 - 1):
        assert st.decode_ping(st.encode_ping(t)) == t
        assert st.decode_pong(st.encode_pong(t, 2**64 - 1 - t)) == (t, 2**64 - 1 - t)
    ping, pong = st.encode_ping(5), st.encode_pong(5, 6)
    assert len(ping) == 9 and len(pong) == 17
    refused(st.decode_ping, ping + b"\0", "PING has the wrong length")
    refused(st.decode_ping, ping[:-1], "PING has the wrong length")
    refused(st.decode_pong, pong[:-1], "PONG has the wrong length")
    refused(st.decode_pong, pong + b"\0", "PONG has the wrong length")
    refused(st.decode_pong, ping, "not a message of type 0x03")
    refused(st.decode_ping, pong, "not a message of type 0x12")
    print("EVENT / CONTROL JSON (compact, objects only, UTF-8), PING / PONG sizes  OK")


def test_refusals():
    one = st.encode_frames([WireFrame(1, 2, 3, 0x100, 0, 4, 0, b"abcd")])[0]
    req = st.encode_send([WireRequest(1, 0x100, 0, 4, 0, 0, b"abcd")])
    refused(st.message_type, b"", "empty message")
    for decode, msg, name in ((st.decode_frames, one, "FRAMES"), (st.decode_send, req, "SEND")):
        kind = msg[0]
        refused(decode, b"", f"not a message of type 0x{kind:02x}")
        refused(decode, bytes([0x7F]) + msg[1:], f"not a message of type 0x{kind:02x}")
        refused(decode, bytes([kind]), "message cut short")         # no count
        refused(decode, bytes([kind, 1]), "message cut short")
        refused(decode, st._COUNT.pack(kind, st.MAX_BATCH + 1),
                f"at most {st.MAX_BATCH} frames in one message")
        refused(decode, msg[:5], f"{name} message cut short")       # the record cut
        refused(decode, msg[:-1], f"{name} message cut short")      # its data cut
        refused(decode, msg + b"\0", f"{name} message too long")
        # a count of 2 with one record
        two = st._COUNT.pack(kind, 2) + msg[3:]
        refused(decode, two, f"{name} message cut short")
        # a length over 64 with that much data behind it
        rec = bytearray(msg)
        length_at = 3 + (st._FRAME.size - 5 if decode is st.decode_frames else 9)
        assert rec[length_at] == 4, rec.hex()
        rec[length_at] = 65
        refused(decode, bytes(rec) + bytes(61), f"{name} message cut short")
        big = bytes([kind]) + bytes(st.MAX_MESSAGE)
        refused(decode, big, "message too long")
    refused(lambda m: st.decode_json(m, st.EVENT), bytes([st.EVENT]) + b" " * st.MAX_MESSAGE,
            "message too long")
    print("refusals: empty, wrong type, too long, count cut / over the batch, record and "
          "data cut, length over 64, trailing bytes  OK")


def test_fuzz():
    rnd = random.Random(SEED)
    try:
        for _ in range(300):
            frames = []
            for _ in range(rnd.randint(1, 20)):
                length = rnd.choice((0, 1, 8, 12, 64, rnd.randint(0, 64)))
                frames.append(WireFrame(rnd.getrandbits(64), rnd.getrandbits(64),
                                        rnd.getrandbits(64), rnd.getrandbits(32),
                                        rnd.getrandbits(8), length,
                                        rnd.randint(-2**31, 2**31 - 1),
                                        rnd.randbytes(length)))
            (msg,) = st.encode_frames(frames)
            assert st.decode_frames(msg) == frames
            reqs = [WireRequest(f.seq & 0xFFFFFFFF, f.can_id, f.flags, f.length,
                                f.ts & 0xFFFFFFFF, f.hw & 0xFFFFFFFF, f.data) for f in frames]
            sent = st.encode_send(reqs)
            assert st.decode_send(sent) == reqs
            # damaged copies: a ProtocolError or a decoded list, never anything else
            for base, decode in ((msg, st.decode_frames), (sent, st.decode_send)):
                for damaged in (base[:rnd.randrange(len(base))],
                                base + rnd.randbytes(rnd.randint(1, 30)),
                                _flip(rnd, base), rnd.randbytes(rnd.randint(0, 200))):
                    try:
                        out = decode(damaged)
                    except ProtocolError:
                        continue
                    assert isinstance(out, list) and all(len(x.data) == x.length for x in out)
            for decode in (st.decode_ping, st.decode_pong, lambda m: st.decode_json(m, st.EVENT)):
                junk = rnd.randbytes(rnd.randint(0, 40))
                try:
                    decode(junk)
                except ProtocolError:
                    pass
    except Exception:
        print(f"fuzz seed {SEED} (S2N_FUZZ_SEED to repeat)")
        raise
    print(f"fuzz (seed {SEED}): 300 random batches round-trip; damaged and junk messages "
          "raise ProtocolError only  OK")


def _flip(rnd, data: bytes) -> bytes:
    b = bytearray(data)
    for _ in range(rnd.randint(1, 4)):
        i = rnd.randrange(len(b))
        b[i] ^= 1 << rnd.randrange(8)
    return bytes(b)


def main():
    test_frames_round_trip()
    test_frames_split_by_batch()
    test_send_round_trip_and_limit()
    test_json_ping_pong()
    test_refusals()
    test_fuzz()
    assert json.loads(st.encode_event("x")[1:]) == {"event": "x"}
    print("\nPASS: the CAN stream codec")


if __name__ == "__main__":
    main()
