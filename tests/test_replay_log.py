"""replay_log against synthesized dm-log-writes images.

The log format is simple enough to build byte-exact in a temp file: per logged bio one
metadata sector (ENTRY struct) followed by the data sectors; marks carry their name
inline; the written log ends at an all-zero metadata sector; the kernel leaves a
run-dependent zero superblock region before the first entry.
"""
import json

from harness import replay_log as rl

SS = 512


def sector(data=b""):
    assert len(data) <= SS
    return data + bytes(SS - len(data))


def entry(sector_no, nr_sectors, flags, inline=b""):
    return sector(rl.ENTRY.pack(sector_no, nr_sectors, flags, len(inline)) + inline)


def write_e(sector_no, payload, flags=0):
    assert len(payload) % SS == 0
    return entry(sector_no, len(payload) // SS, flags) + payload


def mark_e(name):
    return entry(0, 0, rl.F_MARK, inline=name.encode() + b"\x00")


def build_log(*chunks, lead_zero_sectors=4):
    return bytes(SS * lead_zero_sectors) + b"".join(chunks) + sector()


def payload(ch):
    return ch * SS


def run_replay(tmp_path, log_bytes, dev_sectors=64, **kw):
    logf, devf = tmp_path / "log.img", tmp_path / "dev.img"
    logf.write_bytes(log_bytes)
    devf.write_bytes(bytes(dev_sectors * SS))
    res = rl.replay(str(logf), str(devf), sectorsize=SS, **kw)
    return res, devf.read_bytes()


def test_replay_to_mark_keeps_pre_mark_drops_post_mark(tmp_path):
    log = build_log(
        write_e(0, payload(b"A")),
        write_e(8, payload(b"B"), flags=rl.F_FLUSH),
        mark_e("CRASH"),
        write_e(16, payload(b"C")),
    )
    res, dev = run_replay(tmp_path, log, end_mark="CRASH", upto="mark")
    assert dev[0:SS] == payload(b"A")
    assert dev[8 * SS:9 * SS] == payload(b"B")
    assert dev[16 * SS:17 * SS] == bytes(SS)        # written after the mark: never applied
    assert res["mark_found"] is True
    assert res["writes_applied"] == 2
    assert res["marks"] == ["CRASH"]


def test_upto_last_flush_drops_the_unflushed_tail(tmp_path):
    log = build_log(
        write_e(0, payload(b"A")),
        write_e(8, payload(b"B"), flags=rl.F_FLUSH),
        write_e(16, payload(b"D")),                  # after the last flush, before the mark
        mark_e("CRASH"),
    )
    res, dev = run_replay(tmp_path, log, end_mark="CRASH", upto="last-flush")
    assert dev[0:SS] == payload(b"A")
    assert dev[8 * SS:9 * SS] == payload(b"B")
    assert dev[16 * SS:17 * SS] == bytes(SS)
    assert res["writes_applied"] == 2
    assert res["cutoff_index"] == res["last_flush_index"] == 1


def test_missing_mark_is_flagged_and_replays_all(tmp_path):
    log = build_log(
        write_e(0, payload(b"A")),
        write_e(8, payload(b"C")),
    )
    res, dev = run_replay(tmp_path, log, end_mark="CRASH", upto="mark")
    assert res["mark_found"] is False               # the validity contract rejects this run
    assert res["writes_applied"] == 2
    assert dev[8 * SS:9 * SS] == payload(b"C")


def test_multi_sector_write_lands_byte_exact(tmp_path):
    body = payload(b"1") + payload(b"2") + payload(b"3")
    log = build_log(write_e(5, body), mark_e("CRASH"))
    res, dev = run_replay(tmp_path, log, end_mark="CRASH", upto="mark")
    assert dev[5 * SS:8 * SS] == body
    assert res["bytes_written"] == len(body)


def test_skips_lazy_superblock_zero_region(tmp_path):
    log = build_log(write_e(0, payload(b"A")), mark_e("CRASH"), lead_zero_sectors=64)
    res, dev = run_replay(tmp_path, log, end_mark="CRASH", upto="mark", dev_sectors=8)
    assert dev[0:SS] == payload(b"A")
    assert res["writes_applied"] == 1


def test_info_counts_writes_flushes_and_marks(tmp_path):
    log = build_log(
        write_e(0, payload(b"A")),
        write_e(8, payload(b"B"), flags=rl.F_FLUSH),
        write_e(16, payload(b"D")),
        mark_e("CRASH"),
    )
    logf = tmp_path / "log.img"
    logf.write_bytes(log)
    info = rl.info(str(logf), sectorsize=SS)
    assert info["writes"] == 3
    assert info["flush_or_fua"] == 1
    assert info["marks"] == ["CRASH"]
    json.dumps(info)  # info() output must stay JSON-serializable (CLI prints it)
